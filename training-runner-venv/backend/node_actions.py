"""Venv Runner 插件拥有的节点回传 action 处理器。"""
from __future__ import annotations

import base64
import math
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
    "cache_reused",
    "receipts",
    "started_at",
    "last_heartbeat_ms",
    # probe 阶段可选的进程资源用量；缺失或非有限数按无值处理。
    "cpu_usage_pct",
    "memory_used_bytes",
    "memory_limit_bytes",
})
_OUTPUT_FIELDS = frozenset({
    "request_id",
    "job_id",
    "phase",
    "stream",
    "seq",
    "bytes_b64",
})
# probe 回传的可选进程资源字段，与节点运行时端口 probe_process 返回约定一致。
_RESOURCE_FIELDS = (
    "cpu_usage_pct",
    "memory_used_bytes",
    "memory_limit_bytes",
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


def handle_output(plugin, payload: object) -> dict[str, object]:
    """把节点输出保存到本插件缓存命名空间。"""
    data = _object(payload, "output")
    _reject_unknown(data, _OUTPUT_FIELDS, "output")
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


__all__ = ["handle_state_changed", "handle_output"]
