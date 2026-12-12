"""monitor — venv process state polling plus log flushing."""
from __future__ import annotations

import time
import math
from dataclasses import dataclass
from typing import Callable, Optional

from src.plugin_sdk import Log


STATE_PREPARING = "preparing"
STATE_RUNNING = "running"
STATE_PAUSED = "paused"
STATE_COMPLETED = "completed"
STATE_FAILED = "failed"
STATE_KILLED = "killed"
TERMINAL_STATES = frozenset({STATE_COMPLETED, STATE_FAILED, STATE_KILLED})
DEFAULT_POLL_INTERVAL_SECONDS = 5
DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 30

# 终态事件里携带的日志尾部长度。Core 的故障归因（FAULT_PATTERNS）只读事件
# 载荷，不带尾部时所有基于 stderr 关键词的规则都无法命中，用户只能看到
# 泛化的 nonzero_exit。
LOG_TAIL_MAX_BYTES = 2048


def add_active_exec(handle_id: str) -> None:
    from . import state_cache
    state_cache.add_active_exec(handle_id)


def remove_active_exec(handle_id: str) -> None:
    from . import state_cache
    state_cache.remove_active_exec(handle_id)


def list_active_execs() -> list:
    from . import state_cache
    return state_cache.list_active_execs()


@dataclass
class MonitorDeps:
    venv_probe: Callable[[str, str], dict]
    venv_logs: Callable[[str, str, int, int], dict]
    publish_event: Callable[[str, dict], None]
    flush_stdout: Callable[[bytes], None]
    flush_stderr: Callable[[bytes], None]
    maybe_flush_buffers: Callable[[], list]
    save_state: Callable[[str, Optional[int], Optional[int]], None]
    flush_terminal_buffers: Callable[[], list] | None = None
    clock: Callable[[], float] = time.monotonic


@dataclass
class MonitorContext:
    job_id: str
    handle_id: str
    node_uuid: str
    process_id: str
    started_at_ms: int
    last_state: str = STATE_PREPARING
    last_heartbeat_ts: float = 0.0
    stdout_offset_local: int = 0
    stderr_offset_local: int = 0
    terminal_finished_at: int = 0
    # 最近一次 probe 得到的进程资源用量，随心跳上报；无可用采样时为空。
    last_resource: dict | None = None


def poll_once(ctx: MonitorContext, deps: MonitorDeps, *, heartbeat_interval_seconds: int = DEFAULT_HEARTBEAT_INTERVAL_SECONDS) -> dict:
    outcome = {"state": ctx.last_state, "exit_code": None, "transitions": [], "log_flush_results": [], "heartbeat_emitted": False, "terminal_committed": False}
    try:
        probe = deps.venv_probe(ctx.node_uuid, ctx.process_id) or {}
    except Exception as exc:
        Log.warning(f"[training-runner-venv] probe failed for process={ctx.process_id}: {exc}")
        return outcome
    new_state, exit_code = _parse_probe_state(probe)
    outcome["state"] = new_state
    outcome["exit_code"] = exit_code
    ctx.last_resource = _extract_probe_resource(probe) if new_state == STATE_RUNNING else None
    if new_state in TERMINAL_STATES:
        observed = probe.get("finished_at")
        now = time.time()
        if (type(observed) in (int, float) and math.isfinite(observed)
                and 0 < observed <= now and observed >= ctx.started_at_ms / 1000 - 5):
            ctx.terminal_finished_at = int(observed)

    try:
        logs = deps.venv_logs(ctx.node_uuid, ctx.process_id, ctx.stdout_offset_local, ctx.stderr_offset_local) or {}
    except Exception as exc:
        Log.warning(f"[training-runner-venv] logs fetch failed for process={ctx.process_id}: {exc}")
        if new_state in TERMINAL_STATES:
            return outcome
        logs = {}
    stdout_data = _as_bytes(logs.get("stdout"))
    stderr_data = _as_bytes(logs.get("stderr"))
    if stdout_data:
        deps.flush_stdout(stdout_data)
        ctx.stdout_offset_local += len(stdout_data)
    if stderr_data:
        deps.flush_stderr(stderr_data)
        ctx.stderr_offset_local += len(stderr_data)
    try:
        flush = deps.flush_terminal_buffers if new_state in TERMINAL_STATES and deps.flush_terminal_buffers is not None else deps.maybe_flush_buffers
        flush_results = flush() or []
    except Exception as exc:
        Log.warning(f"[training-runner-venv] log buffer flush failed: {exc}")
        if new_state in TERMINAL_STATES:
            return outcome
        flush_results = []
    outcome["log_flush_results"] = list(flush_results)
    for item in flush_results:
        if item:
            _emit_artifact_ready(ctx, deps, item)

    if new_state != ctx.last_state or new_state in TERMINAL_STATES:
        outcome["transitions"].append((ctx.last_state, new_state))
        if _emit_state_changed(ctx, deps, new_state, exit_code,
                stdout_tail=_log_tail_text(stdout_data) if new_state in TERMINAL_STATES else '',
                stderr_tail=_log_tail_text(stderr_data) if new_state in TERMINAL_STATES else ''):
            ctx.last_state = new_state
            outcome["terminal_committed"] = new_state in TERMINAL_STATES
    now = deps.clock()
    if new_state == STATE_RUNNING and now - ctx.last_heartbeat_ts >= heartbeat_interval_seconds:
        _emit_heartbeat(ctx, deps)
        ctx.last_heartbeat_ts = now
        outcome["heartbeat_emitted"] = True
    return outcome


def _parse_probe_state(probe: dict) -> tuple[str, Optional[int]]:
    if not isinstance(probe, dict):
        return STATE_PREPARING, None
    # 节点动作结果可能被宿主包在统一信封里（action/ok/request_id/result）；
    # 终态字段在 result 内，必须解包后再判定，否则永远停在 preparing。
    nested = probe.get("result")
    if isinstance(nested, dict):
        probe = nested
    elif probe.get("ok") is False:
        return STATE_FAILED, _coerce_int(probe.get("exit_code"), None)
    raw = str(probe.get("state") or probe.get("status") or "").lower()
    exit_code = _coerce_int(probe.get("exit_code"), None)
    if raw in ("preparing", "created", "starting"):
        return STATE_PREPARING, None
    if raw == "paused":
        return STATE_PAUSED, None
    if raw == "running":
        return STATE_RUNNING, None
    if raw in ("completed", "succeeded", "success", "exited"):
        ec = _coerce_int(exit_code, 0)
        if ec == 0:
            return STATE_COMPLETED, ec
        if ec in (137, 143):
            return STATE_KILLED, ec
        # 节点按 Python 惯例上报负数退出码（returncode = -信号号，如 -15 = 被 SIGTERM）。
        # 被信号杀死属「终止」而非「运行失败」：归为 KILLED，使 Core 终态映射
        # （killed→cancelled）在事件链第 1 步原子落 cancelled，不依赖延迟的预算
        # 结算纠偏，避免取消任务中途短暂显示 failed 且无原因（E62）。
        if ec is not None and ec < 0:
            return STATE_KILLED, ec
        return STATE_FAILED, ec
    if raw in ("failed", "error"):
        return STATE_FAILED, _coerce_int(exit_code, 1)
    if raw in ("killed", "cancelled", "terminated"):
        return STATE_KILLED, _coerce_int(exit_code, 137)
    return STATE_PREPARING, None


def _log_tail_text(data: bytes) -> str:
    """把日志字节流截成尾部文本，供终态事件携带。

    只保留最后 ``LOG_TAIL_MAX_BYTES`` 字节：故障原因在日志尾部，全量会撑大
    事件载荷并随 outbox 落库。解码用 replace，避免非法字节让事件发布失败。

    Args:
        data: 本次轮询读到的日志字节。

    Returns:
        尾部文本；无内容时返回空串。
    """
    if not data:
        return ''
    return data[-LOG_TAIL_MAX_BYTES:].decode('utf-8', errors='replace')


def _emit_state_changed(ctx: MonitorContext, deps: MonitorDeps, new_state: str,
                        exit_code, *, stdout_tail: str = '', stderr_tail: str = '') -> bool:
    payload = {
        "handle_id": ctx.handle_id,
        "job_id": ctx.job_id,
        "runner_kind": "venv",
        "state": new_state,
        # CPU 任务零 GPU 分配，终态节点归属依赖此字段回填运行节点。
        "node_uuid": ctx.node_uuid,
        "started_at": ctx.started_at_ms // 1000 if ctx.started_at_ms else 0,
        "finished_at": (ctx.terminal_finished_at or int(time.time())) if new_state in TERMINAL_STATES else 0,
        "exit_code": exit_code if new_state in TERMINAL_STATES else None,
        "ts": int(time.time() * 1000),
    }
    # 终态附带日志尾部，使 Core 的故障归因规则（缺数据集、显存不足、依赖安装
    # 失败等）能在事件语料上命中，而不是只报一个泛化的退出码。
    if new_state in TERMINAL_STATES:
        if stdout_tail:
            payload["stdout_tail"] = stdout_tail
        if stderr_tail:
            payload["stderr_tail"] = stderr_tail
    try:
        deps.publish_event("runner.exec.state_changed", payload)
    except Exception as exc:
        Log.warning(f"[training-runner-venv] publish state_changed failed: {exc}")
        return False
    try:
        deps.save_state(
            new_state,
            exit_code,
            ctx.terminal_finished_at or None,
        )
    except Exception as exc:
        Log.warning(f"[training-runner-venv] save_state failed: {exc}")
    return True


def _emit_heartbeat(ctx: MonitorContext, deps: MonitorDeps) -> None:
    payload = {
        "handle_id": ctx.handle_id,
        "job_id": ctx.job_id,
        "ts": int(time.time() * 1000),
    }
    if ctx.last_resource:
        payload["resource"] = ctx.last_resource
    try:
        deps.publish_event("runner.exec.heartbeat", payload)
    except Exception as exc:
        Log.debug(f"[training-runner-venv] heartbeat publish failed: {exc}")


def _extract_probe_resource(probe: dict) -> dict | None:
    """从 probe 结果提取进程资源用量。

    节点侧采样是可选能力：字段缺失、非数值或非有限数时返回 ``None``，
    心跳退化为原载荷，不影响状态推进。
    """
    if not isinstance(probe, dict):
        return None
    cpu = _finite_or_none(probe.get("cpu_usage_pct"))
    memory_used = _finite_or_none(probe.get("memory_used_bytes"))
    memory_limit = _finite_or_none(probe.get("memory_limit_bytes"))
    if cpu is None and memory_used is None:
        return None
    return {
        "cpu_usage_pct": cpu,
        "memory_used_bytes": memory_used,
        "memory_limit_bytes": memory_limit,
        "source": "venv",
    }


def _finite_or_none(value) -> float | None:
    """把输入归一为有限浮点数，否则返回 ``None``。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _emit_artifact_ready(ctx: MonitorContext, deps: MonitorDeps, flush_meta: dict) -> None:
    try:
        deps.publish_event("runner.exec.artifact_ready", {
            "handle_id": ctx.handle_id,
            "job_id": ctx.job_id,
            "kind": f"log/{flush_meta.get('stream', '')}",
            "s3_key": flush_meta.get("object_key", ""),
            "size": flush_meta.get("size", 0),
            "offset": flush_meta.get("offset", 0),
            "ts": int(time.time() * 1000),
        })
    except Exception as exc:
        Log.debug(f"[training-runner-venv] artifact_ready publish failed: {exc}")


def _coerce_int(value, default=0):
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_bytes(value) -> bytes:
    if value is None:
        return b""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8", errors="replace")
    return b""


def reset_registry() -> None:
    from . import state_cache
    try:
        state_cache.clear_active_execs()
    except RuntimeError:
        # 纯函数测试没有绑定插件 SDK 上下文。
        pass


__all__ = [
    "MonitorDeps",
    "MonitorContext",
    "poll_once",
    "STATE_PREPARING",
    "STATE_RUNNING",
    "STATE_COMPLETED",
    "STATE_FAILED",
    "STATE_KILLED",
    "TERMINAL_STATES",
    "add_active_exec",
    "remove_active_exec",
    "list_active_execs",
    "reset_registry",
    "_parse_probe_state",
]
