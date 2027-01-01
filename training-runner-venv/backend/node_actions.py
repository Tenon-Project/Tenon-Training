"""Venv Runner 插件拥有的节点回传 action 处理器。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import math
import json
import time
import unicodedata
from collections.abc import Mapping

from .services import state_cache


_STATE_FIELDS = frozenset({
    "request_id",
    "job_id",
    "workload_id",
    "phase",
    "status",
    "timestamp",
    "pid",
    "exit_code",
    "finished_at",
    "error",
    "signal",
    "retain_artifacts",
    "attempt_id", "attempt_generation", "cleaned",
    "reliable_output", "output_final_seq", "output_ack_seq", "logs_incomplete", "output_capture_incomplete",
    "workload_quiescent", "quiescence_receipt",
    "resource_scope",
    "cache_reused",
    "preparation_logs_incomplete",
    "receipts",
    "started_at",
    "last_heartbeat_ms",
    # probe 阶段可选的进程资源用量；缺失或非有限数按无值处理。
    "cpu_usage_pct",
    "memory_used_bytes",
    "memory_limit_bytes",
    "disk_read_bytes",
    "disk_write_bytes",
    "network_rx_bytes",
    "network_tx_bytes",
})
_OUTPUT_FIELDS = frozenset({
    "request_id",
    "job_id",
    "phase",
    "stream",
    "seq",
    "bytes_b64",
    "stage",
    "progress_token",
    "stdout_bytes",
    "stderr_bytes",
    "elapsed_seconds",
    "finished",
    "exit_code",
    "timed_out",
    "records",
    "skipped_lines",
    "installer",
    "size_bytes",
})
# probe 回传的可选进程资源字段，与节点运行时端口 probe_process 返回约定一致。
_RESOURCE_FIELDS = (
    "cpu_usage_pct",
    "memory_used_bytes",
    "memory_limit_bytes",
    "disk_read_bytes",
    "disk_write_bytes",
    "network_rx_bytes",
    "network_tx_bytes",
)


def _object(payload: object, label: str) -> dict[str, object]:
    """解析节点回传对象并拒绝非对象。"""
    if not isinstance(payload, Mapping):
        raise ValueError(f"{label} payload must be an object")
    return {str(key): value for key, value in payload.items()}


def _reject_unknown(data: Mapping[str, object], allowed: frozenset[str], label: str) -> None:
    """拒绝节点回传未知字段。"""
    unknown = set(data) - allowed
    if unknown:
        raise ValueError(f"unknown {label} fields: {', '.join(sorted(unknown))}")


def _operation_status(data: Mapping[str, object]) -> str:
    """把插件业务状态映射为通用 pending operation 状态。"""
    phase = str(data.get("phase") or "").lower()
    status = str(data.get("status") or "").lower()
    if phase == "probe":
        # probe 的 status 描述被探测工作负载，而不是本次 operation 是否成功。
        # 即使工作负载已失败，也必须先完成 operation，让 monitor 消费 exit_code。
        return "completed"
    if status in {"failed", "error"}:
        return "failed"
    if phase == "prepare":
        return "completed" if status == "ready" else "running"
    if phase == "launch":
        return "completed" if status in {"running", "completed", "failed", "timeout"} else "running"
    if phase in {"signal", "cleanup", "collect"}:
        return "completed"
    return "completed" if status in {"ready", "completed", "cleaned", "signalled"} else "running"


def handle_state_changed(plugin, payload: object) -> dict[str, object]:
    """完成对应节点 operation，并保留插件业务结果。"""
    data = _object(payload, "state_changed")
    _reject_unknown(data, _STATE_FIELDS, "state_changed")
    if "preparation_logs_incomplete" in data and (
            type(data["preparation_logs_incomplete"]) is not bool or data.get("phase") != "prepare"
            or data.get("status") not in {"ready", "failed"}):
        raise ValueError("invalid preparation log completeness receipt")
    if "workload_quiescent" in data or "quiescence_receipt" in data:
        from .services.monitor import validate_quiescence
        validate_quiescence(data, job_id=str(data.get("job_id") or ""), handle_id=None)
    request_id = str(data.get("request_id") or "").strip()
    if not request_id:
        raise ValueError("request_id is required")
    result = dict(data)
    status = str(data.get("status") or "").lower()
    result["ok"] = status not in {"failed", "error"}
    result["state"] = status
    if data.get("pid") is not None:
        result["process_id"] = data.get("pid")
    if data.get("timestamp") is not None:
        try:
            result["last_heartbeat_ms"] = int(float(data["timestamp"]) * 1000)
        except (TypeError, ValueError):
            pass
    _apply_resource_fields(data, result)
    if data.get("resource_scope") != "cgroup":
        result.pop("resource_scope", None)
    operation_status = _operation_status(data)
    return plugin.host_complete_node_operation(
        {},
        request_id,
        operation_status,
        result,
        str(data.get("error") or ""),
    )


def _apply_resource_fields(data: Mapping[str, object], result: dict[str, object]) -> None:
    """把 probe 回报的资源用量写入结果，非有限数视为无值。

    节点侧资源采样是可选增强：缺失、``None``、非数值或 NaN/Inf 一律归一为
    ``None``，避免把统计噪声或畸形载荷写入任务结果。
    """
    for field in _RESOURCE_FIELDS:
        if field not in data and field not in {"cpu_usage_pct", "memory_used_bytes", "memory_limit_bytes"}:
            continue
        raw = data.get(field)
        if raw is None:
            result[field] = None
            continue
        if isinstance(raw, bool):
            result[field] = None
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            result[field] = None
            continue
        result[field] = value if math.isfinite(value) else None


# 稳定的、与 locale 无关的阶段记录。查看器按用户 locale 渲染严格识别的
# 元数据；第三方输出保持字面原样。
_PREP_STAGES = {
    "code": 1, "datasets": 2, "inputs": 3, "cache_hit": 4, "cache_miss": 5,
    "archive_download": 6, "archive_extract": 7, "venv_create": 8, "venv_verify": 9,
    "requirements": 10, "wheelhouse_download": 11, "wheelhouse_extract": 12,
    "pip_install": 13, "pip_complete": 14, "launch_isolation": 15,
    "code_verified": 16, "code_extracted": 17, "code_download_failed": 18, "code_extract_failed": 19,
}
_PROCESS_STAGES = frozenset({"venv_create", "venv_verify", "pip_install"})
_PREP_MARKER = "[TENON_PREP_V1] "
_INSTALLER_OFFSET = 20_000_000
_INSTALLER_MAX_SEQUENCE = 69_999_999
_INSTALLER_MAX_BYTES = 1900
_CREDENTIAL = re.compile(r"(?i)(?<![A-Za-z0-9])(?:authorization|proxy-authorization|(?:set-)?cookie|password|passwd|token|access[_-]?key(?:[_-]?id)?|secret(?:[_-]?key)?|api[_-]?key|client[_-]?secret|signature|credential|x-amz-[a-z0-9-]+|x-goog-[a-z0-9-]+)\s*[:=]\s*")
_PRIVATE_PATH = re.compile(r"(?<![A-Za-z0-9_])(?:[A-Za-z]:[/\\]|\\\\|/|~[/\\]|\.\.[/\\])[^\s<>\"']+")


def _prep_record(**fields: object) -> str:
    """构造 [TENON_PREP_V1] 前缀的准备阶段 JSON 记录行。"""
    return _PREP_MARKER + json.dumps(fields, ensure_ascii=True, separators=(",", ":"))

_PROJECTED_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,112}")


def _projected_records(data, stage):
    """把 pip_install 的包名投影记录切批为有界日志行。

    仅接受 kind + tokens 的固定结构；token 限长且匹配安全字符集，
    按每批 12 个切分，kind 3-7 归入 stderr，其余归入 stdout。

    Args:
        data: 节点回传载荷。
        stage: 当前阶段（仅 pip_install 允许 records）。

    Returns:
        (流名, 记录文本) 二元组列表。

    Raises:
        ValueError: 记录结构或 token 非法时。
    """
    records = data.get("records")
    if not isinstance(records, list) or len(records) > 16 or (records and stage != "pip_install"):
        raise ValueError("invalid preparation records")
    result = []
    for record in records:
        if type(record) is not dict or set(record) != {"kind", "tokens"}:
            raise ValueError("invalid preparation record")
        kind = _bounded_counter(record, "kind", 8)
        tokens = record["tokens"]
        if (type(tokens) is not list or len(tokens) > 64
                or any(type(token) is not str or _PROJECTED_TOKEN.fullmatch(token) is None for token in tokens)):
            raise ValueError("invalid preparation package token")
        # 不渲染任何调用方提供的前缀、消息、路径、URL 或参数。
        for start in range(0, max(1, len(tokens)), 12):
            batch = tokens[start:start + 12]
            result.append(("stderr" if 3 <= kind <= 7 else "stdout",
                           _prep_record(stage="pip_install", state="projection", kind=kind, tokens=batch)))
    return result


def _bounded_counter(data: Mapping[str, object], field: str, upper: int) -> int:
    """读取有界非负整数计数器；越界、非有限数或非整数时拒绝。"""
    value = data.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("invalid preparation counter")
    if not math.isfinite(value) or value < 0 or value > upper or int(value) != value:
        raise ValueError("invalid preparation counter")
    return int(value)


def _handle_preparation_output(plugin, data: Mapping[str, object]) -> dict[str, object]:
    """校验并存储准备阶段（stage/process/installer）的结构化日志。

    核验 request_id 与 prepare/launch 操作绑定、progress_token 与缓存
    中的令牌摘要、阶段与操作的匹配性，以及各 phase 的固定载荷形状；
    通过后按固定阶段偏移写入准备日志命名空间。

    Args:
        plugin: 插件服务对象。
        data: 节点回传载荷。

    Returns:
        {"accepted": True/False}；绑定不匹配或超窗时返回 False。

    Raises:
        ValueError: 身份、请求格式或载荷形状非法时。
    """
    request_id = data.get("request_id")
    job_id = data.get("job_id")
    proof = data.get("progress_token")
    stage = data.get("stage")
    phase = data.get("phase")
    if (type(request_id) is not str or type(job_id) is not str
            or type(proof) is not str or re.fullmatch(r"[0-9a-f]{32}", proof) is None
            or type(stage) is not str or stage not in _PREP_STAGES):
        raise ValueError("invalid preparation identity")
    match = re.fullmatch(r"(dispatch-[0-9a-f]{64})-(prepare|launch)", request_id)
    if match is None:
        raise ValueError("invalid preparation request")
    handle_id, operation = match.groups()
    binding = state_cache.load_prep_state(f"log-{handle_id}-{operation}")
    if (not binding or binding.get("job_id") != job_id
            or not hmac.compare_digest(str(binding.get("token_sha256", "")),
                                       hashlib.sha256(proof.encode("ascii")).hexdigest())):
        return {"accepted": False}
    if binding.get("closed_at") is not None and time.time() > float(binding["closed_at"]) + 120:
        return {"accepted": False}
    if (operation == "launch") != (stage == "launch_isolation"):
        raise ValueError("preparation stage does not match operation")
    stage_id = _PREP_STAGES[stage]
    if phase == "preparation.installer":
        return _handle_installer_output(plugin, data, job_id, handle_id, stage)
    sequence = _bounded_counter(data, "seq", 240)
    text = _prep_record(stage=stage)
    records = []
    stream = "stdout"
    if phase == "preparation.stage":
        fields = {"request_id", "job_id", "progress_token", "stage", "phase", "stream", "seq"}
        if stage == "code_verified" and "size_bytes" in data:
            size = _bounded_counter(data, "size_bytes", 2**40)
            fields.add("size_bytes")
            text = _prep_record(stage=stage, size_bytes=size)
        if stage in {"code_download_failed", "code_extract_failed"}:
            stream = "stderr"
        if (sequence != 0 or data.get("stream") != stream or set(data) != fields):
            raise ValueError("invalid preparation stage shape")
    elif phase == "preparation.process":
        if (stage not in _PROCESS_STAGES or sequence < 1 or data.get("stream") != "stdout"
                or type(data.get("finished")) is not bool
                or set(data) != {"request_id", "job_id", "progress_token", "stage", "phase", "stream", "seq",
                                 "stdout_bytes", "stderr_bytes", "elapsed_seconds", "finished",
                                 "exit_code", "timed_out", "records", "skipped_lines"}):
            raise ValueError("invalid preparation process shape")
        stdout = _bounded_counter(data, "stdout_bytes", 2**40)
        stderr = _bounded_counter(data, "stderr_bytes", 2**40)
        elapsed = _bounded_counter(data, "elapsed_seconds", 3600)
        skipped = _bounded_counter(data, "skipped_lines", 2**40)
        if type(data["timed_out"]) is not bool:
            raise ValueError("invalid preparation timeout")
        code = data["exit_code"]
        if data["finished"]:
            if (isinstance(code, bool) or not isinstance(code, (int, float))
                    or not math.isfinite(code) or int(code) != code or not -255 <= code <= 2**32):
                raise ValueError("invalid preparation exit code")
            stream = "stderr" if code or data["timed_out"] else "stdout"
        elif code is not None or data["timed_out"]:
            raise ValueError("active process cannot have a final result")
        records = _projected_records(data, stage)
        text = _prep_record(stage=stage, state="finished" if data["finished"] else "active",
                            elapsed=elapsed, stdout=stdout, stderr=stderr, skipped=skipped,
                            exit=int(code) if code is not None else None, timeout=data["timed_out"])
    else:
        raise ValueError("invalid preparation phase")
    from .event_handlers import _store_preparation_log
    # 固定阶段偏移与序号是幂等的，与训练日志偏移相互独立。
    offset = stage_id * 1_000_000 + sequence * 4096
    for index, (record_stream, record_text) in enumerate(records):
        _store_preparation_log(plugin, job_id, handle_id, record_stream, offset + index + 1, record_text)
    _store_preparation_log(plugin, job_id, handle_id, stream, offset, text)
    return {"accepted": True}


def _handle_installer_output(plugin, data: Mapping[str, object], job_id: str, handle_id: str, stage: str) -> dict[str, object]:
    """校验并存储 pip/uv 安装器的整行安全过滤输出。

    独立的签名/绑定 phase、固定载荷形状与保留偏移区间；源字节已由
    Node 宿主做过整行安全过滤，这里再做凭据形态与私有路径的纵深
    校验，未脱敏内容一律拒绝。

    Args:
        plugin: 插件服务对象。
        data: 节点回传载荷。
        job_id: 任务 ID。
        handle_id: 执行句柄 ID。
        stage: 当前阶段（仅 pip_install）。

    Returns:
        {"accepted": True}。

    Raises:
        ValueError: 载荷形状、编码、边界或脱敏校验失败时。
    """
    # 独立的签名/绑定 phase、固定形状与保留偏移区间。
    # 源字节已由 Node 宿主做过整行安全过滤。
    if (stage != "pip_install" or type(data.get("installer")) is not str or data.get("installer") not in {"pip", "uv"}
            or type(data.get("stream")) is not str or data.get("stream") not in {"stdout", "stderr"}
            or set(data) != {"request_id", "job_id", "progress_token", "stage", "phase", "stream", "seq", "installer", "bytes_b64"}):
        raise ValueError("invalid installer output shape")
    sequence = _bounded_counter(data, "seq", _INSTALLER_MAX_SEQUENCE)
    encoded = data["bytes_b64"]
    if type(encoded) is not str or len(encoded) > 2540:
        raise ValueError("invalid installer output encoding")
    try:
        raw = base64.b64decode(encoded, validate=True)
        text = raw.decode("utf-8", errors="strict")
    except (ValueError, UnicodeError) as exc:
        raise ValueError("invalid installer output encoding") from exc
    if not 0 < len(raw) <= _INSTALLER_MAX_BYTES or not text.endswith("\n"):
        raise ValueError("invalid installer output bounds")
    prefix = f"[{data['installer']}] "
    for line in text[:-1].split("\n"):
        if not line.startswith(prefix) or any(unicodedata.category(char).startswith("C") for char in line):
            raise ValueError("invalid installer output frame")
        if "://" in line or _PRIVATE_PATH.search(line) or re.search(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]+", line):
            raise ValueError("unredacted installer output refused")
        # 凭据形态行的纵深防御；Node 从不回传原始 header 值，并移除
        # 全部继承环境中的秘密值。
        credential = _CREDENTIAL.search(line)
        if credential and line[credential.end():].strip() != "[REDACTED]":
            raise ValueError("unredacted installer credential refused")
    from .event_handlers import _store_preparation_log
    _store_preparation_log(plugin, job_id, handle_id, str(data["stream"]),
                           _INSTALLER_OFFSET + sequence, text[:-1])
    return {"accepted": True}


def handle_output(plugin, payload: object) -> dict[str, object]:
    """把节点输出保存到本插件缓存命名空间。"""
    data = _object(payload, "output")
    _reject_unknown(data, _OUTPUT_FIELDS, "output")
    if data.get("phase") in ("preparation.stage", "preparation.process", "preparation.installer"):
        return _handle_preparation_output(plugin, data)
    request_id = str(data.get("request_id") or "").strip()
    stream = str(data.get("stream") or "").strip()
    encoded = str(data.get("bytes_b64") or "").strip()
    if not request_id:
        raise ValueError("request_id is required")
    if stream not in {"stdout", "stderr"}:
        raise ValueError("stream is invalid")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError) as exc:
        raise ValueError("bytes_b64 is invalid") from exc
    size = state_cache.append_node_output(request_id, stream, raw)
    return {"request_id": request_id, "stream": stream, "size_bytes": size}


def handle_output_frame(plugin, payload, *, batch=False):
    """处理可靠日志帧入口：恢复脱敏器并交由 reliable_log_ingress 提交。

    执行身份优先取缓存中的可靠输出执行；缓存缺失或非可靠输出时，向
    training-core 查询可信 Node 来源建立的作用域（当前打开或历史封章
    执行），核验后构造最小执行上下文。

    Args:
        plugin: 插件服务对象。
        payload: 节点日志帧载荷。

    Returns:
        含 ack_global_seq 的回执字典。

    Raises:
        PermissionError: 来源非法或作用域不匹配时。
        ValueError: 帧解析失败时。
        RuntimeError: 脱敏不可用或提交回执非法时。
    """
    from src.plugin_sdk.runtime import get_node_action_origin
    from .event_handlers import _restore_secret_redactions, _LOG_REDACTORS
    from .services.reliable_log_ingress import on_output_frame
    def redactor(handle):
        """恢复 handle 的日志脱敏器；不可用时返回 None。"""
        return _LOG_REDACTORS.get(handle) if _restore_secret_redactions(plugin, handle) else None
    def execution(handle,job,node_uuid):
        """恢复可靠输出执行上下文：优先缓存，否则核验 Core 作用域。"""
        cached=state_cache.load_exec_state(handle)
        if cached and cached.get("reliable_output") is True:
            return cached
        # 当前打开或不可变历史封章执行的精确身份由 Core 依据可信 Node
        # 来源建立，而非可变的 Redis 缓存。
        scope=plugin.call_plugin_api("training-core","training.logs.output_scope",job,
            exec_handle_id=handle,node_uuid=node_uuid)
        if scope == {'status': 'deferred', 'reason': 'unknown_job'}:
            return scope
        if (not isinstance(scope,Mapping) or scope.get("job_id")!=job or scope.get("exec_handle_id")!=handle
                or scope.get("node_uuid")!=node_uuid or scope.get("runner_kind")!="venv"
                or type(scope.get("owner_user_id")) is not int or scope["owner_user_id"]<=0
                or type(scope.get("history_only")) is not bool):
            return None
        final=scope.get("terminal_final_sequence")
        if scope["history_only"] and (type(final) is not int or final<-1):
            return None
        return {"handle_id":handle,"job_id":job,"node_uuid":node_uuid,"reliable_output":True,
                "actor_context":{"user_id":scope["owner_user_id"]},
                **({"reliable_output_ack_pending":True,"reliable_output_final_seq":final} if type(final) is int else {})}
    return on_output_frame(plugin, payload, origin=get_node_action_origin(),
                           load_execution=execution, load_redactor=redactor, batch=batch)


__all__ = ["handle_state_changed", "handle_output", "handle_output_frame"]
