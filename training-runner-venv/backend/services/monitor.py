"""监控服务 — venv 进程状态轮询与日志落盘。"""
from __future__ import annotations

import time
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Callable, Optional

from src.plugin_sdk import Log


# 执行状态枚举与终态集合，以及轮询与心跳的默认间隔秒数。
STATE_PREPARING = "preparing"
STATE_RUNNING = "running"
STATE_PAUSED = "paused"
STATE_COMPLETED = "completed"
STATE_FAILED = "failed"
STATE_KILLED = "killed"
TERMINAL_STATES = frozenset({STATE_COMPLETED, STATE_FAILED, STATE_KILLED})
DEFAULT_POLL_INTERVAL_SECONDS = 1
DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 1

# 终态事件里携带的日志尾部长度。Core 的故障归因（FAULT_PATTERNS）只读事件
# 载荷，不带尾部时所有基于 stderr 关键词的规则都无法命中，用户只能看到
# 泛化的 nonzero_exit。
LOG_TAIL_MAX_BYTES = 2048

# 终态日志落盘失败的宽限秒数：宽限内不提交终态、逐 tick 重试，保证终态日志
# 先于终态事件落盘；持续失败超过宽限才放行结算，避免确定性故障让任务永久
# 停留在运行态并占住资源分配。
TERMINAL_LOG_GRACE_SECONDS = 60

# 短任务/失败任务进入终态时尚未收到任何异步 PUSH 输出时的短宽限秒数：
# 节点侧 output 推送与 probe RPC 走不同异步通道，终态同 tick 立即清理会丢弃
# 迟到的日志输出（E141）；在宽限内延迟提交与清理，收到输出立即推进。
TERMINAL_EMPTY_LOG_GRACE_SECONDS = 5
_SHORT_JOB_EMPTY_LOG_WINDOW_MS = 300_000

# 运行时长上限看门狗：到期后先请求优雅终止，宽限内未退出再强制终止；强制终止后
# 仍未观察到终态（节点失联或进程无法结束）时按超时失败结算，避免任务永久停留
# 在运行态并占住资源分配。
# 运行时长上限看门狗的宽限与重试间隔，以及进程丢失时的失败分类与原因文案。
RUNTIME_LIMIT_KILL_GRACE_SECONDS = 30
RUNTIME_LIMIT_KILL_RETRY_SECONDS = 120
RUNTIME_LIMIT_FAILURE_TYPE = "timeout"
PROCESS_LOST_FAILURE_TYPE = "infrastructure"
PROCESS_LOST_FAILURE_REASON = "训练进程已丢失（节点重启或进程不存在），无法确认训练结果"


def _wait_for_terminal_logs(ctx: MonitorContext) -> bool:
    """判断已进入终态的执行是否应继续等待日志落盘。

    宽限内返回 True，调用方保持执行活跃并在下个 tick 重试；超过宽限返回
    False 并记录告警，由调用方标记日志不完整后照常提交终态。

    Args:
        ctx: 当前执行的监控上下文，失败起点记录在其上并跨 tick 保留。

    Returns:
        是否应继续等待日志落盘而不提交终态。
    """
    now_ms = int(time.time() * 1000)
    if ctx.terminal_log_failed_since_ms <= 0:
        ctx.terminal_log_failed_since_ms = now_ms
    if now_ms - ctx.terminal_log_failed_since_ms < TERMINAL_LOG_GRACE_SECONDS * 1000:
        return True
    Log.warning(
        f"[training-runner-venv] terminal log persistence failed beyond grace "
        f"job={ctx.job_id}: settling with incomplete logs"
    )
    return False


def _wait_for_empty_terminal_logs(ctx: MonitorContext, grace_seconds: int) -> bool:
    """短任务或失败任务进入终态时尚未捕获任何日志时，在短宽限内等待迟到 PUSH 输出。"""
    if grace_seconds <= 0:
        return False
    now_ms = int(time.time() * 1000)
    if ctx.terminal_empty_log_since_ms <= 0:
        ctx.terminal_empty_log_since_ms = now_ms
        return True
    if now_ms - ctx.terminal_empty_log_since_ms < grace_seconds * 1000:
        return True
    ctx.terminal_empty_log_since_ms = 0
    return False


def _runtime_limit_decision(ctx: MonitorContext, now_ms: int) -> str:
    """按已持续时间决定本轮终止信号。"""
    if ctx.timeout_seconds <= 0 or ctx.started_at_ms <= 0:
        return "none"
    if now_ms < ctx.started_at_ms + ctx.timeout_seconds * 1000:
        return "none"
    if ctx.runtime_limit_requested_ms <= 0:
        ctx.runtime_limit_requested_ms = now_ms
        return "term"
    if ctx.runtime_kill_requested_ms > 0:
        if now_ms - ctx.runtime_kill_requested_ms >= RUNTIME_LIMIT_KILL_RETRY_SECONDS * 1000:
            ctx.runtime_kill_requested_ms = now_ms
            return "kill"
        return "none"
    if now_ms - ctx.runtime_limit_requested_ms >= RUNTIME_LIMIT_KILL_GRACE_SECONDS * 1000:
        ctx.runtime_kill_requested_ms = now_ms
        return "kill"
    return "none"


def _request_termination(ctx: MonitorContext, deps: MonitorDeps, signal: str) -> bool:
    """向执行发送终止信号；未接入终止能力或发送失败时返回 False，不中断轮询。"""
    if deps.request_termination is None:
        return False
    try:
        deps.request_termination(signal)
    except Exception as exc:
        Log.warning(
            f"[training-runner-venv] runtime limit {signal} failed "
            f"job={ctx.job_id}: {type(exc).__name__}"
        )
        return False
    return True


def _probe_reported_timeout(probe: Mapping[str, object]) -> bool:
    """判断节点是否上报了「进程因运行超时被终止」。"""
    nested = probe.get("result")
    source = nested if isinstance(nested, dict) else probe
    return str(source.get("state") or source.get("status") or "").lower() == "timeout"


def _probe_reports_process_lost(probe: Mapping[str, object]) -> bool:
    """判断节点是否无法再追踪此前启动的进程（重启后内存态丢失或进程已消失）。"""
    nested = probe.get("result")
    source = nested if isinstance(nested, dict) else probe
    raw = str(source.get("state") or source.get("status") or "").lower()
    return raw in ("lost", "missing", "unknown", "not_found")


def _runtime_limit_reason(ctx: MonitorContext) -> str:
    """生成运行时长超限的失败原因文案。

    Args:
        ctx: 当前执行的监控上下文。

    Returns:
        含上限秒数的中文失败原因。
    """
    return f"任务超过运行时长上限（{ctx.timeout_seconds} 秒），已终止"


def _apply_runtime_limit(
    ctx: MonitorContext, deps: MonitorDeps, probe: Mapping[str, object], new_state: str,
) -> tuple[str, bool]:
    """执行运行时长上限看门狗并归一终态分类。

    进程仍在运行时按时间推进终止请求；已观察到终态时，节点上报的超时以及看门狗
    请求终止后的非零退出都归为超时失败。

    Args:
        ctx: 当前执行的监控上下文。
        deps: 本次轮询的依赖。
        probe: 本次探测结果。
        new_state: 解析探测结果得到的原始状态。

    Returns:
        (归一后的状态, 是否按超时终止)。
    """
    if new_state in (STATE_RUNNING, STATE_PAUSED):
        action = _runtime_limit_decision(ctx, int(time.time() * 1000))
        if action == "term":
            _request_termination(ctx, deps, "TERM")
        elif action == "kill":
            _request_termination(ctx, deps, "KILL")
        return new_state, False
    timed_out = _probe_reported_timeout(probe) or (
        ctx.runtime_limit_requested_ms > 0
        and new_state in TERMINAL_STATES and new_state != STATE_COMPLETED
    )
    if not timed_out or new_state == STATE_COMPLETED:
        return new_state, False
    # 超时终止属于失败而非取消：不能按 killed 上报，否则 Core 会落成「已取消」。
    return STATE_FAILED, True


def add_active_exec(handle_id: str) -> None:
    """把执行句柄登记到活跃执行注册表。"""
    from . import state_cache
    state_cache.add_active_exec(handle_id)


def remove_active_exec(handle_id: str) -> None:
    """把执行句柄从活跃执行注册表移除。"""
    from . import state_cache
    state_cache.remove_active_exec(handle_id)


def list_active_execs() -> list:
    """列出当前注册表中的全部活跃执行句柄。"""
    from . import state_cache
    return state_cache.list_active_execs()


@dataclass
class MonitorDeps:
    """单次轮询所需的外部依赖集合，便于纯函数测试注入替身。"""

    venv_probe: Callable[[str, str], dict]
    venv_logs: Callable[[str, str, int, int], dict]
    publish_event: Callable[[str, dict], None]
    flush_stdout: Callable[[bytes], None]
    flush_stderr: Callable[[bytes], None]
    maybe_flush_buffers: Callable[[], list]
    save_state: Callable[[str, Optional[int], Optional[int]], None]
    flush_terminal_buffers: Callable[[], list] | None = None
    clock: Callable[[], float] = time.monotonic
    # 运行时长上限到期后请求终止（"TERM" / "KILL"）；缺失时看门狗只结算不终止。
    request_termination: Callable[[str], None] | None = None
    seal_reliable_output: Callable[[int,bool,int], dict] | None = None


@dataclass
class MonitorContext:
    """单个训练执行的监控上下文，跨轮询与 Panel 重启保留关键时间点。"""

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
    # 终态日志首次落盘失败的墙钟毫秒；0 表示未处于失败等待，跨 tick 经执行状态缓存保留。
    terminal_log_failed_since_ms: int = 0
    # 终态首次观察到零字节输出的墙钟毫秒；0 表示未处于迟到输出宽限等待。
    terminal_empty_log_since_ms: int = 0
    # 最近一次 probe 得到的进程资源用量，随心跳上报；无可用采样时为空。
    last_resource: dict | None = None
    # 运行时长上限（秒）；0 表示不限制。
    timeout_seconds: int = 0
    # 因超出运行时长上限首次请求终止、随后请求强制终止的墙钟毫秒；0 表示尚未发生。
    # 两个时间点跨 tick 经执行状态缓存保留，Panel 重启后看门狗不从头计时。
    runtime_limit_requested_ms: int = 0
    runtime_kill_requested_ms: int = 0
    reliable_output: bool = False
    reliable_terminal_final_seq: int | None = None
    reliable_terminal_ack_seq: int = -1
    reliable_terminal_stalled: bool = False
    reliable_terminal_receipt: dict | None = None


def validate_quiescence(receipt, *, job_id, handle_id):
    """校验经认证的负载静默证明结构，绝不从缺失推断静默。

    Args:
        receipt: 节点返回的终态回执。
        job_id: 期望的任务标识。
        handle_id: 期望的执行句柄标识；为 None 时不校验句柄一致。

    Returns:
        静默证明字典；回执未声明静默时返回 None。

    Raises:
        ValueError: 静默声明字段或证明字段与回执不一致时抛出。
    """
    if "workload_quiescent" not in receipt and "quiescence_receipt" not in receipt:
        return None
    if receipt.get("workload_quiescent") is not True:
        raise ValueError("invalid workload quiescence declaration")
    proof = receipt.get("quiescence_receipt")
    keys = {"version", "workload_id", "exec_handle_id", "attempt_id", "generation",
            "pid", "finished_at", "status", "exit_code", "output_final_seq", "output_capture_incomplete"}
    if (not isinstance(proof, Mapping) or set(proof) != keys or type(proof["version"]) is not int
            or proof["version"] != 1 or proof["workload_id"] != job_id
            or proof["exec_handle_id"] != proof["attempt_id"]
            or (handle_id is not None and proof["exec_handle_id"] != handle_id)
            or type(proof["generation"]) is not int or proof["generation"] < 1
            or any(type(proof[k]) is not int or type(receipt.get(k)) is not int or proof[k] != receipt.get(k)
                   for k in ("pid", "exit_code", "output_final_seq"))
            or type(proof["finished_at"]) is not int or proof["finished_at"] != int(receipt.get("finished_at") or 0)
            or proof["status"] != receipt.get("status")
            or type(proof["output_capture_incomplete"]) is not bool
            or type(receipt.get("output_capture_incomplete")) is not bool
            or proof["output_capture_incomplete"] != receipt.get("output_capture_incomplete")):
        raise ValueError("invalid workload quiescence receipt")
    return dict(proof)


def poll_once(
    ctx: MonitorContext,
    deps: MonitorDeps,
    *,
    heartbeat_interval_seconds: int = DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
    empty_log_grace_seconds: int = 0,
) -> dict:
    """执行一次进程状态轮询：探测状态、拉取日志、发布事件与心跳并返回本轮结论。

    终态处理分两条路径：可靠输出路径要求 Core 侧完成持久化封装并给出终态 ACK，
    未确认前保留执行租约且不做破坏性清理；普通路径按宽限规则等待日志落盘后再
    提交终态。运行时长上限由看门狗在轮询内推进 TERM 与 KILL。

    Args:
        ctx: 当前执行的监控上下文。
        deps: 本次轮询的依赖集合。
        heartbeat_interval_seconds: 心跳最小间隔秒数。
        empty_log_grace_seconds: 终态零字节日志的等待宽限秒数；0 表示不等待。

    Returns:
        本轮结论字典，含状态、退出码、状态迁移、日志落盘结果、心跳与终态提交标记。
    """
    outcome = {"state": ctx.last_state, "exit_code": None, "transitions": [], "log_flush_results": [], "heartbeat_emitted": False, "terminal_committed": False}
    try:
        probe = deps.venv_probe(ctx.node_uuid, ctx.process_id) or {}
    except Exception as exc:
        Log.warning(f"[training-runner-venv] probe failed for process={ctx.process_id}: {exc}")
        if not (ctx.reliable_output and ctx.reliable_terminal_receipt):
            return outcome
        probe = dict(ctx.reliable_terminal_receipt)
    # 只有此前已认证、且归属本执行句柄的终态回执，
    # 才能在节点易失的 PID 注册表丢失后继续生效。
    if (ctx.reliable_output and ctx.reliable_terminal_receipt
            and _probe_reports_process_lost(probe)):
        probe = dict(ctx.reliable_terminal_receipt)
    new_state, exit_code = _parse_probe_state(probe)
    lost = _probe_reports_process_lost(probe)
    new_state, timed_out = _apply_runtime_limit(ctx, deps, probe, new_state)
    outcome["state"] = new_state
    outcome["exit_code"] = exit_code
    ctx.last_resource = _extract_probe_resource(probe) if new_state == STATE_RUNNING else None
    if new_state in TERMINAL_STATES:
        observed = (probe["result"] if isinstance(probe.get("result"), Mapping) else probe).get("finished_at")
        now = time.time()
        if (type(observed) in (int, float) and math.isfinite(observed)
                and 0 < observed <= now and observed >= ctx.started_at_ms / 1000 - 5):
            ctx.terminal_finished_at = int(observed)

    reliable_tails = {}
    if ctx.reliable_output and new_state in TERMINAL_STATES:
        nested = probe.get("result")
        receipt = nested if isinstance(nested, dict) else probe
        final_seq, ack_seq = receipt.get("output_final_seq"), receipt.get("output_ack_seq")
        valid_receipt = (
            receipt.get("reliable_output") is True
            and type(final_seq) is int and -1 <= final_seq <= 2**53 - 1
            and type(ack_seq) is int and -1 <= ack_seq <= final_seq
            and type(receipt.get("output_capture_incomplete")) is bool
            and (ctx.reliable_terminal_final_seq is None or ctx.reliable_terminal_final_seq == final_seq)
        )
        outcome["reliable_output_final_seq"] = final_seq if valid_receipt else ctx.reliable_terminal_final_seq
        # 失败或不完整的响应不能授权破坏性清理。
        outcome["reliable_output_ack_pending"] = True
        sealed = None
        if valid_receipt and deps.seal_reliable_output is not None:
            ctx.reliable_terminal_final_seq = final_seq
            try:
                quiescence = validate_quiescence(receipt, job_id=ctx.job_id, handle_id=ctx.handle_id)
                terminal_process = None
                raw_status = receipt.get("status") or receipt.get("state")
                pid = receipt.get("pid")
                if (type(pid) is int and pid > 0 and type(exit_code) is int
                        and ctx.terminal_finished_at > 0 and raw_status in ("completed", "failed", "killed", "timeout")):
                    terminal_process = {"status": raw_status, "exit_code": exit_code,
                        "finished_at": ctx.terminal_finished_at, "pid":pid,
                        "quiescence_receipt": quiescence}
                candidate = (deps.seal_reliable_output(final_seq, receipt["output_capture_incomplete"], ack_seq,
                                                       terminal_process=terminal_process)
                             if terminal_process is not None else
                             deps.seal_reliable_output(final_seq, receipt["output_capture_incomplete"], ack_seq))
                if not (
                    isinstance(candidate, Mapping)
                    and candidate.get("sealed") is True
                    and candidate.get("final_sequence") == final_seq
                    and type(candidate.get("capture_incomplete")) is bool
                    and type(candidate.get("ack_global_seq")) is int
                    and type(candidate.get("terminal_ack_sequence")) is int
                    and -1 <= candidate["terminal_ack_sequence"] <= candidate["ack_global_seq"] <= final_seq
                    and candidate["terminal_ack_sequence"] >= ack_seq
                ):
                    raise ValueError("durable output seal proof invalid")
                sealed = candidate
            except Exception:
                Log.warning("[training-runner-venv] durable output seal deferred")
        if sealed is not None:
            # Core 侧的终态 ACK 本身由经认证的节点 RPC（含迟到重放）背书，
            # 它可能比本次探测更新，但绝不会超过已提交的连续游标。
            progress = sealed["terminal_ack_sequence"]
            ctx.reliable_terminal_receipt = {
                "status": raw_status or ("timeout" if timed_out else new_state), "exit_code": exit_code,
                "finished_at": ctx.terminal_finished_at or int(time.time()),
                **({"pid":pid} if type(pid) is int else {}),
                **({"workload_quiescent":True,"quiescence_receipt":quiescence} if quiescence else {}),
                "reliable_output": True, "output_final_seq": final_seq,
                "output_ack_seq": progress,
                "output_capture_incomplete": bool(receipt["output_capture_incomplete"] or sealed["capture_incomplete"]),
                "logs_incomplete": bool(receipt["output_capture_incomplete"] or sealed["capture_incomplete"] or progress < final_seq),
            }
            if progress > ctx.reliable_terminal_ack_seq:
                ctx.reliable_terminal_ack_seq = progress
                ctx.terminal_log_failed_since_ms = 0
                ctx.reliable_terminal_stalled = False
            if progress == final_seq:
                reliable_tails = {field: sealed[field] for field in ("stdout_tail", "stderr_tail")
                                  if type(sealed.get(field)) is str and len(sealed[field].encode("utf-8")) <= 8192}
                outcome["reliable_output_ack_pending"] = False
                outcome["logs_incomplete"] = bool(
                    receipt["output_capture_incomplete"] or sealed["capture_incomplete"]
                )
        if outcome["reliable_output_ack_pending"]:
            now_ms = int(time.time() * 1000)
            if ctx.terminal_log_failed_since_ms <= 0:
                ctx.terminal_log_failed_since_ms = now_ms
            if (now_ms - ctx.terminal_log_failed_since_ms >= TERMINAL_LOG_GRACE_SECONDS * 1000
                    and not ctx.reliable_terminal_stalled):
                Log.warning(f"[training-runner-venv] reliable terminal output stalled job={ctx.job_id}; "
                            "retaining execution and artifacts pending verified recovery")
                ctx.reliable_terminal_stalled = True
            outcome["reliable_output_stalled"] = ctx.reliable_terminal_stalled
            # 进程已退出，但其持久输出尚未结算。保持受保护 executions 租约存活，
            # 同时不再上报新的资源读数，也不再重发训练命令。
            now = deps.clock()
            if now - ctx.last_heartbeat_ts >= heartbeat_interval_seconds:
                _emit_heartbeat(ctx, deps)
                ctx.last_heartbeat_ts = now
                outcome["heartbeat_emitted"] = True
            return outcome
    try:
        logs = reliable_tails if ctx.reliable_output else deps.venv_logs(ctx.node_uuid, ctx.process_id, ctx.stdout_offset_local, ctx.stderr_offset_local) or {}
    except Exception as exc:
        Log.warning(f"[training-runner-venv] logs fetch failed for process={ctx.process_id}: {exc}")
        if new_state in TERMINAL_STATES:
            if _wait_for_terminal_logs(ctx):
                return outcome
            outcome["logs_incomplete"] = True
        logs = {}
    stdout_data = _as_bytes(logs.get("stdout"))
    stderr_data = _as_bytes(logs.get("stderr"))
    stdout_tail_bytes = _as_bytes(logs.get("stdout_tail"))
    stderr_tail_bytes = _as_bytes(logs.get("stderr_tail"))
    has_captured_logs = bool(
        ctx.stdout_offset_local > 0
        or ctx.stderr_offset_local > 0
        or stdout_data
        or stderr_data
        or stdout_tail_bytes
        or stderr_tail_bytes
    )
    if not ctx.reliable_output and new_state in TERMINAL_STATES and empty_log_grace_seconds > 0 and not outcome.get("logs_incomplete"):
        if has_captured_logs:
            ctx.terminal_empty_log_since_ms = 0
        else:
            now_ms = int(time.time() * 1000)
            is_short_job = ctx.started_at_ms > 0 and 0 <= now_ms - ctx.started_at_ms <= _SHORT_JOB_EMPTY_LOG_WINDOW_MS
            if (new_state == STATE_FAILED or is_short_job or ctx.terminal_empty_log_since_ms > 0) and _wait_for_empty_terminal_logs(ctx, empty_log_grace_seconds):
                return outcome
    if stdout_data:
        deps.flush_stdout(stdout_data)
        ctx.stdout_offset_local += len(stdout_data)
    if stderr_data:
        deps.flush_stderr(stderr_data)
        ctx.stderr_offset_local += len(stderr_data)
    try:
        flush = deps.flush_terminal_buffers if new_state in TERMINAL_STATES and deps.flush_terminal_buffers is not None else deps.maybe_flush_buffers
        flush_results = [] if ctx.reliable_output else flush() or []
    except Exception as exc:
        Log.warning(f"[training-runner-venv] log buffer flush failed job={ctx.job_id}: {type(exc).__name__}")
        if new_state in TERMINAL_STATES:
            if _wait_for_terminal_logs(ctx):
                return outcome
            outcome["logs_incomplete"] = True
        flush_results = []
    else:
        if (new_state in TERMINAL_STATES and not outcome.get("logs_incomplete")
                and not outcome.get("reliable_output_ack_pending")):
            ctx.terminal_log_failed_since_ms = 0
    outcome["log_flush_results"] = list(flush_results)
    for item in flush_results:
        if item:
            _emit_artifact_ready(ctx, deps, item)

    capture_unverified = False
    if ctx.reliable_output and new_state == STATE_COMPLETED and outcome.get("logs_incomplete"):
        receipt = ctx.reliable_terminal_receipt or {}
        if exit_code != 0:
            new_state = STATE_FAILED
            outcome["state"] = new_state
        else:
            capture_unverified = not (
                receipt.get("workload_quiescent") is True
                and receipt.get("status") == STATE_COMPLETED
                and type(receipt.get("exit_code")) is int and receipt["exit_code"] == 0
                and receipt.get("output_ack_seq") == receipt.get("output_final_seq")
                and not timed_out and not lost
            )
    if new_state != ctx.last_state or new_state in TERMINAL_STATES:
        outcome["transitions"].append((ctx.last_state, new_state))
        if _emit_state_changed(ctx, deps, new_state, exit_code,
                stdout_tail=_log_tail_text(_as_bytes(logs.get("stdout_tail")) or stdout_data) if new_state in TERMINAL_STATES else '',
                stderr_tail=_log_tail_text(_as_bytes(logs.get("stderr_tail")) or stderr_data) if new_state in TERMINAL_STATES else '',
                logs_incomplete=bool(outcome.get("logs_incomplete")),
                failure_type=(
                    RUNTIME_LIMIT_FAILURE_TYPE if timed_out
                    else PROCESS_LOST_FAILURE_TYPE if lost else 'logs_incomplete' if capture_unverified else ''
                ),
                failure_reason=(
                    _runtime_limit_reason(ctx) if timed_out
                    else PROCESS_LOST_FAILURE_REASON if lost else '训练日志捕获不完整' if capture_unverified else ''
                )):
            ctx.last_state = new_state
            outcome["terminal_committed"] = new_state in TERMINAL_STATES
    if timed_out:
        outcome["runtime_limit_enforced"] = True
    now = deps.clock()
    if new_state == STATE_RUNNING and now - ctx.last_heartbeat_ts >= heartbeat_interval_seconds:
        _emit_heartbeat(ctx, deps)
        ctx.last_heartbeat_ts = now
        outcome["heartbeat_emitted"] = True
    return outcome


def _parse_probe_state(probe: dict) -> tuple[str, Optional[int]]:
    """把节点探测结果归一为内部执行状态与退出码。

    Args:
        probe: 节点动作返回的探测结果，可能带统一信封。

    Returns:
        二元组：内部状态字符串与退出码（无退出码时为 None）。
    """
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
    # 节点宿主按任务时限终止进程后上报 timeout；不识别该状态会落回 preparing，
    # 进程已被终止而任务在 Panel 侧永远停在运行态。
    if raw == "timeout":
        return STATE_FAILED, _coerce_int(exit_code, 137)
    if raw in ("lost", "missing", "unknown", "not_found"):
        return STATE_FAILED, None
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
                        exit_code, *, stdout_tail: str = '', stderr_tail: str = '',
                        logs_incomplete: bool = False, failure_type: str = '',
                        failure_reason: str = '') -> bool:
    """发布状态变更事件并持久化执行状态；事件发布失败时返回 False。

    Args:
        ctx: 当前执行的监控上下文。
        deps: 本次轮询的依赖集合。
        new_state: 本轮解析出的状态。
        exit_code: 本轮退出码。
        stdout_tail: 终态标准输出尾部文本。
        stderr_tail: 终态标准错误尾部文本。
        logs_incomplete: 日志是否捕获不完整。
        failure_type: 失败类型，如 timeout、infrastructure、logs_incomplete。
        failure_reason: 失败原因文案。

    Returns:
        事件发布成功返回 True；发布失败返回 False，由调用方保留原状态待重试。
    """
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
        if logs_incomplete:
            payload["logs_incomplete"] = True
        if failure_type:
            # 超时终止必须带明确的失败类型：既用于任务失败原因，也让时间线按
            # timeout 而不是「异常退出」归因。error 与 failure_reason 同文，
            # 保证队列条目的 last_error 与任务失败原因一致。
            payload["failure_type"] = failure_type
            payload["failure_reason"] = failure_reason
            payload["error"] = failure_reason
        elif new_state == STATE_FAILED:
            payload["failure_type"] = "process_exit"
            reason = (stderr_tail or stdout_tail).strip() or f"训练进程异常退出（退出码：{exit_code}）"
            payload["failure_reason"] = reason[-1000:]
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
    """发布执行心跳事件，并在有可用采样时附带最近一次资源用量。

    Args:
        ctx: 当前执行的监控上下文。
        deps: 本次轮询的依赖集合。
    """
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


# 探测结果中允许承载进程资源用量的字段白名单。
_RESOURCE_PROBE_FIELDS = frozenset({
    "resource_scope", "cpu_usage_pct", "memory_used_bytes", "memory_limit_bytes",
    "disk_read_bytes", "disk_write_bytes", "network_rx_bytes", "network_tx_bytes",
})


def validate_resource_probe_envelope(result, *, plugin_id, action, request_id, pid, require_proof):
    """只有精确匹配的同步节点动作才允许携带进程资源计量。

    Args:
        result: 节点动作返回的信封结果。
        plugin_id: 期望的插件标识。
        action: 期望的动作名。
        request_id: 期望的请求标识。
        pid: 期望的进程标识。
        require_proof: 为真时校验失败直接抛错，为假时剔除未验证的资源字段。

    Returns:
        校验通过的原结果，或剔除资源字段后的结果。

    Raises:
        RuntimeError: require_proof 为真且信封校验不通过时抛出。
    """
    proof = result.get("result") if isinstance(result, Mapping) else None
    verified = (
        isinstance(result, Mapping) and result.get("ok") is True
        and result.get("plugin_id") == plugin_id and result.get("action") == action
        and result.get("request_id") == request_id and isinstance(proof, Mapping)
        and proof.get("pid") == pid and proof.get("ok") is True
    )
    if verified:
        return result
    if require_proof:
        raise RuntimeError("reliable output probe proof invalid")
    if not isinstance(result, Mapping):
        return result
    # 保留旧版状态字段的兼容性，但不保留未经校验的资源字段。
    sanitized = {key: value for key, value in result.items() if key not in _RESOURCE_PROBE_FIELDS}
    if isinstance(proof, Mapping):
        sanitized["result"] = {key: value for key, value in proof.items() if key not in _RESOURCE_PROBE_FIELDS}
    return sanitized


def _extract_probe_resource(probe: dict) -> dict | None:
    """从 probe 结果提取进程资源用量。

    节点侧采样是可选能力：字段缺失、非数值或非有限数时返回 ``None``，
    心跳退化为原载荷，不影响状态推进。
    """
    if not isinstance(probe, dict):
        return None
    if "result" in probe:
        # 派发调用方已在校验过精确的请求与 pid 后才返回该信封。
        nested = probe.get("result")
        if (not isinstance(nested, Mapping) or probe.get("ok") is not True
                or probe.get("plugin_id") != "training-runner-venv"
                or probe.get("action") != "plugin:training-runner-venv:probe"
                or not probe.get("request_id") or nested.get("ok") is not True):
            return None
        probe = nested
    fields = ("cpu_usage_pct", "memory_used_bytes", "memory_limit_bytes")
    extras = ("disk_read_bytes", "disk_write_bytes", "network_rx_bytes", "network_tx_bytes")
    cgroup = probe.get("resource_scope") == "cgroup"
    resource = {field: _finite_or_none(probe.get(field)) for field in fields}
    if cgroup:
        resource.update({field: _finite_or_none(probe.get(field)) for field in extras if field in probe})
    if not any(value is not None and value >= 0 for field, value in resource.items() if field != "memory_limit_bytes"):
        return None
    return {**resource, "source": "venv_cgroup" if cgroup else "venv"}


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
    """为一次日志落盘发布产物就绪事件，供 Core 记录对象存储位置。

    Args:
        ctx: 当前执行的监控上下文。
        deps: 本次轮询的依赖集合。
        flush_meta: 落盘元数据，含 stream、object_key、size 与 offset。
    """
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
    """把输入尽力转为整数，无法转换时返回默认值。

    Args:
        value: 待转换的原始值。
        default: 转换失败时返回的默认值。

    Returns:
        转换后的整数或默认值。
    """
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_bytes(value) -> bytes:
    """把输入归一为字节串，字符串按 UTF-8 编码且非法字节以替换符处理。

    Args:
        value: 待归一的原始值。

    Returns:
        字节串；类型不支持时返回空字节串。
    """
    if value is None:
        return b""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8", errors="replace")
    return b""


def reset_registry() -> None:
    """清空活跃执行注册表，供插件停用或测试复位使用。"""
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
    "_apply_runtime_limit",
    "_parse_probe_state",
    "_probe_reported_timeout",
    "_runtime_limit_decision",
    "RUNTIME_LIMIT_KILL_GRACE_SECONDS",
    "RUNTIME_LIMIT_KILL_RETRY_SECONDS",
    "RUNTIME_LIMIT_FAILURE_TYPE",
]
