"""monitor — 容器状态轮询 + 日志流转（worker tick 模式）。

架构
====

沙箱禁止 ``threading``，所以无法用后台守护线程；改用 worker tick 模式：

- 每个 launched ExecHandle 注册到已声明的活动执行命名空间
- 周期 worker handler ``training_runner_docker.monitor_tick``（1s）从集合
  里读出所有 handle_id，对每个调用 ``poll_once_for_handle``
- 单次 poll 同步 inspect + logs + flush + 事件；命中终态时从集合移除
- cleanup 时也从集合移除（重复 remove 是 idempotent）

测试约定：
- ``poll_once_for_handle(handle_id, deps)`` 可独立调用；不依赖 worker scheduler
- 注入 ``MonitorDeps`` 提供 inspect/logs/publish/save_state seam
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Optional

from src.plugin_sdk import Log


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

# 运行时长上限看门狗：到期后先请求优雅终止，宽限内未退出再强制终止；强制终止后
# 仍未观察到终态（节点失联或容器无法结束）时按超时失败结算，避免任务永久停留
# 在运行态并占住资源分配。节点 docker 执行器不消费创建载荷里的 timeout_seconds，
# 时限只在这里执行。
RUNTIME_LIMIT_KILL_GRACE_SECONDS = 30
RUNTIME_LIMIT_KILL_RETRY_SECONDS = 120
RUNTIME_LIMIT_FAILURE_TYPE = "timeout"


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
        f"[training-runner-docker] terminal log persistence failed beyond grace "
        f"job={ctx.job_id}: settling with incomplete logs"
    )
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
            f"[training-runner-docker] runtime limit {signal} failed "
            f"job={ctx.job_id}: {type(exc).__name__}"
        )
        return False
    return True


def _runtime_limit_reason(ctx: MonitorContext) -> str:
    """生成运行时长上限超时的失败原因文案。"""
    return f"任务超过运行时长上限（{ctx.timeout_seconds} 秒），已终止"


def _apply_runtime_limit(
    ctx: MonitorContext, deps: MonitorDeps, new_state: str,
) -> tuple[str, bool]:
    """执行运行时长上限看门狗并归一终态分类。

    容器仍在运行时按时间推进终止请求；已观察到终态时，看门狗请求终止后的非零
    退出归为超时失败。

    Args:
        ctx: 当前执行的监控上下文。
        deps: 本次轮询的依赖。
        new_state: 解析容器状态得到的原始状态。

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
    timed_out = (
        ctx.runtime_limit_requested_ms > 0
        and new_state in TERMINAL_STATES and new_state != STATE_COMPLETED
    )
    if not timed_out or new_state == STATE_COMPLETED:
        return new_state, False
    # 超时终止属于失败而非取消：不能按 killed 上报，否则 Core 会落成「已取消」。
    return STATE_FAILED, True


def add_active_exec(handle_id: str) -> None:
    """把执行句柄注册到活动执行命名空间。"""
    from . import state_cache
    state_cache.add_active_exec(handle_id)


def remove_active_exec(handle_id: str) -> None:
    """把执行句柄移出活动执行命名空间（幂等）。"""
    from . import state_cache
    state_cache.remove_active_exec(handle_id)


def list_active_execs() -> list:
    """列出活动执行命名空间中的全部句柄。"""
    from . import state_cache
    return state_cache.list_active_execs()


@dataclass
class MonitorDeps:
    """单次轮询所需的全部外部能力回调（测试用 Mock 替换）。"""

    docker_inspect: Callable[[str, str], dict]
    docker_logs: Callable[[str, str, int, int], dict]
    publish_event: Callable[[str, dict], None]
    flush_stdout: Callable[[bytes], None]
    flush_stderr: Callable[[bytes], None]
    maybe_flush_buffers: Callable[[], list]
    save_state: Callable[[str], None]
    flush_terminal_buffers: Callable[[], list] | None = None
    # 可选的容器资源快照；仅在心跳点调用一次，缺失时心跳退化为原载荷。
    docker_stats: Callable[[str, str], dict] | None = None
    clock: Callable[[], float] = time.monotonic
    # 审计写入（action_id, module, content）；缺失时状态转换不落审计。
    write_audit: Callable[[str, str, str], None] | None = None
    # 运行时长上限到期后请求终止（"TERM" / "KILL"）；缺失时看门狗只结算不终止。
    request_termination: Callable[[str], None] | None = None


@dataclass
class MonitorContext:
    """单个执行的可变监控上下文；跨 tick 经执行状态缓存保留关键字段。"""

    job_id: str
    handle_id: str
    node_uuid: str
    container_id: str
    started_at_ms: int
    last_state: str = STATE_PREPARING
    last_heartbeat_ts: float = 0.0
    stdout_offset_local: int = 0
    stderr_offset_local: int = 0
    # 终态日志首次落盘失败的墙钟毫秒；0 表示未处于失败等待，跨 tick 经执行状态缓存保留。
    terminal_log_failed_since_ms: int = 0
    # 最近一次 stats 归一后的资源用量，随心跳上报。
    last_resource: dict | None = None
    gang_compatibility: bool = False
    # 运行时长上限（秒）；0 表示不限制。
    timeout_seconds: int = 0
    # 因超出运行时长上限首次请求终止、随后请求强制终止的墙钟毫秒；0 表示尚未发生。
    # 两个时间点跨 tick 经执行状态缓存保留，Panel 重启后看门狗不从头计时。
    runtime_limit_requested_ms: int = 0
    runtime_kill_requested_ms: int = 0


def poll_once(ctx: MonitorContext, deps: MonitorDeps,
              *, heartbeat_interval_seconds: int = DEFAULT_HEARTBEAT_INTERVAL_SECONDS) -> dict:
    """对单个执行做一轮同步轮询：inspect + 日志增量 + 刷盘 + 事件。

    解析容器状态并执行运行时长看门狗；按本地偏移拉取日志增量并刷盘；
    终态时携带日志尾部与失败归因提交状态转换事件，日志落盘失败时在
    宽限内保持活跃重试；运行态按心跳间隔上报心跳与资源快照。

    Args:
        ctx: 当前执行的监控上下文（就地更新）。
        deps: 本次轮询的依赖回调集合。
        heartbeat_interval_seconds: 心跳最小间隔秒数。

    Returns:
        含 state/exit_code/transitions/log_flush_results/
        heartbeat_emitted/terminal_committed 的结果字典。
    """
    outcome = {
        "state": ctx.last_state,
        "exit_code": None,
        "transitions": [],
        "log_flush_results": [],
        "heartbeat_emitted": False,
        "terminal_committed": False,
    }
    try:
        inspect = deps.docker_inspect(ctx.node_uuid, ctx.container_id) or {}
    except Exception as exc:
        Log.warning(f"[training-runner-docker] inspect failed for "
                    f"container={ctx.container_id}: {exc}")
        return outcome

    new_state, exit_code = _parse_inspect_state(inspect)
    new_state, timed_out = _apply_runtime_limit(ctx, deps, new_state)
    outcome["state"] = new_state
    outcome["exit_code"] = exit_code

    try:
        logs = deps.docker_logs(
            ctx.node_uuid, ctx.container_id,
            ctx.stdout_offset_local, ctx.stderr_offset_local,
        ) or {}
    except Exception as exc:
        Log.warning(f"[training-runner-docker] logs fetch failed for "
                    f"container={ctx.container_id}: {exc}")
        if new_state in TERMINAL_STATES:
            if str(ctx.handle_id).startswith("dispatch-") and not ctx.gang_compatibility:
                return outcome
            if _wait_for_terminal_logs(ctx):
                return outcome
            outcome["logs_incomplete"] = True
        logs = {}

    stdout_data = logs.get("stdout") or b""
    stderr_data = logs.get("stderr") or b""
    if stdout_data:
        deps.flush_stdout(stdout_data)
        ctx.stdout_offset_local += len(stdout_data)
    if stderr_data:
        deps.flush_stderr(stderr_data)
        ctx.stderr_offset_local += len(stderr_data)

    try:
        flush = deps.flush_terminal_buffers if new_state in TERMINAL_STATES and logs.get("has_more") is not True and deps.flush_terminal_buffers is not None else deps.maybe_flush_buffers
        flush_results = flush() or []
    except Exception as exc:
        Log.warning(f"[training-runner-docker] log buffer flush failed job={ctx.job_id}: {type(exc).__name__}")
        if new_state in TERMINAL_STATES:
            if _wait_for_terminal_logs(ctx):
                return outcome
            outcome["logs_incomplete"] = True
        flush_results = []
    else:
        if new_state in TERMINAL_STATES and logs.get("has_more") is not True:
            ctx.terminal_log_failed_since_ms = 0
    outcome["log_flush_results"] = list(flush_results)
    for r in flush_results:
        if r:
            _emit_artifact_ready(ctx, deps, r)

    if new_state in TERMINAL_STATES and logs.get("has_more") is True:
        if ctx.gang_compatibility or logs.get("capture_closed") is not True or _wait_for_terminal_logs(ctx):
            return outcome
        # 采集已完整排空到节点加密日志；等待 ACK 有界。
        outcome["logs_incomplete"] = True
    if new_state not in TERMINAL_STATES and logs.get("logs_incomplete") is True:
        outcome["logs_incomplete"] = True
        # 已认证采集因完整性/轮转失败而关闭。受管容器不得无限期继续
        # 产生输出，走既有的受限 runner 信号路径终止。
        if deps.request_termination is not None:
            try:
                deps.request_termination("TERM")
            except Exception:
                Log.warning(f"[training-runner-docker] log-integrity stop deferred handle={ctx.handle_id}")
        return outcome
    if new_state in TERMINAL_STATES and logs.get("logs_incomplete") is True:
        outcome["logs_incomplete"] = True
    if new_state == STATE_COMPLETED and outcome.get("logs_incomplete") is True:
        new_state = STATE_FAILED
        outcome["state"] = new_state

    if new_state != ctx.last_state or new_state in TERMINAL_STATES:
        outcome["transitions"].append((ctx.last_state, new_state))
        if _emit_state_changed(ctx, deps, new_state, exit_code,
                finished_at=_container_finished_at(inspect, ctx) if new_state in TERMINAL_STATES else 0,
                stdout_tail=_log_tail_text(stdout_data) if new_state in TERMINAL_STATES else '',
                stderr_tail=(logs.get('stderr_tail','') if isinstance(logs.get('stderr_tail'),str) else '') or (_log_tail_text(stderr_data) if new_state in TERMINAL_STATES else ''),
                logs_incomplete=bool(outcome.get("logs_incomplete")),
                failure_type=RUNTIME_LIMIT_FAILURE_TYPE if timed_out else ('logs_incomplete' if outcome.get('logs_incomplete') else ''),
                failure_reason=_runtime_limit_reason(ctx) if timed_out else ('训练日志捕获不完整' if outcome.get('logs_incomplete') else '')):
            ctx.last_state = new_state
            outcome["terminal_committed"] = new_state in TERMINAL_STATES
    if timed_out:
        outcome["runtime_limit_enforced"] = True

    now = deps.clock()
    if (new_state == STATE_RUNNING
            and now - ctx.last_heartbeat_ts >= heartbeat_interval_seconds):
        # 每次只取一次 stats 快照（与心跳同频，约 1s），失败不影响心跳本身。
        ctx.last_resource = _sample_container_resource(ctx, deps, inspect) if deps.docker_stats else None
        _emit_heartbeat(ctx, deps)
        ctx.last_heartbeat_ts = now
        outcome["heartbeat_emitted"] = True

    return outcome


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


def _emit_state_changed(ctx: MonitorContext, deps: MonitorDeps,
                        new_state: str, exit_code, *, finished_at: int | None = None,
                        stdout_tail: str = '', stderr_tail: str = '',
                        logs_incomplete: bool = False, failure_type: str = '',
                        failure_reason: str = '') -> bool:
    """提交状态转换事件并持久化新状态；发布或持久化失败时返回 False。

    终态载荷附带日志尾部、日志不完整标记与失败归因（超时按 timeout
    类型上报）；成功提交后落审计（只记指纹级信息）。

    Args:
        ctx: 当前执行的监控上下文。
        deps: 本次轮询的依赖回调集合。
        new_state: 目标状态。
        exit_code: 终态退出码（非终态为 None）。
        finished_at: 终态完成时间（秒）。
        stdout_tail: stdout 尾部文本。
        stderr_tail: stderr 尾部文本。
        logs_incomplete: 日志是否不完整。
        failure_type: 失败类型（空表示无归因）。
        failure_reason: 失败原因文案。

    Returns:
        事件发布与状态持久化均成功返回 True。
    """
    payload = {
        "handle_id": ctx.handle_id,
        "job_id": ctx.job_id,
        "runner_kind": "docker",
        "state": new_state,
        # CPU 任务零 GPU 分配，终态节点归属依赖此字段回填运行节点。
        "node_uuid": ctx.node_uuid,
        "started_at": ctx.started_at_ms // 1000 if ctx.started_at_ms else 0,
        "finished_at": (finished_at if finished_at is not None else int(time.time())) if new_state in TERMINAL_STATES else 0,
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
        Log.warning(f"[training-runner-docker] publish state_changed failed: {exc}")
        return False
    try:
        deps.save_state(new_state)
    except Exception as exc:
        Log.warning(f"[training-runner-docker] save_state failed: {exc}")
        return False
    # 状态转换审计：只记 handle/job/状态与退出码，不含容器内命令原文。
    if deps.write_audit is not None:
        try:
            deps.write_audit(
                "runner.docker.state_change",
                "TrainingRunnerDocker",
                (
                    f"handle={ctx.handle_id} job={ctx.job_id} state={new_state} "
                    f"exit_code={payload.get('exit_code')}"
                ),
            )
        except Exception as exc:
            # 审计失败不得影响状态机推进。
            Log.warning(f"[training-runner-docker] audit state_change failed: {exc}")
    return True


def _container_finished_at(inspect: dict, ctx: MonitorContext) -> int:
    """从 inspect 输出解析容器完成时间（秒），异常或越界时回退当前时间。"""
    now = int(time.time())
    state = inspect.get('State')
    raw = state.get('FinishedAt') if isinstance(state, dict) else inspect.get('finished_at')
    try:
        if type(raw) is str and len(raw) <= 64:
            parsed = datetime.fromisoformat(raw.replace('Z', '+00:00'))
            value = int(parsed.timestamp()) if parsed.tzinfo is not None else 0
        else:
            value = raw if type(raw) is int else 0
        if max(1, ctx.started_at_ms // 1000 - 5) <= value <= now:
            return value
    except (ValueError, OverflowError, OSError):
        pass
    return now


def _emit_heartbeat(ctx: MonitorContext, deps: MonitorDeps) -> None:
    """发布执行心跳事件（可选携带最近资源快照）。"""
    payload = {
        "handle_id": ctx.handle_id,
        "job_id": ctx.job_id,
        "runner_kind": "docker",
        "started_at": ctx.started_at_ms // 1000 if ctx.started_at_ms else 0,
        "ts": int(time.time() * 1000),
    }
    if ctx.last_resource:
        payload["resource"] = ctx.last_resource
    try:
        deps.publish_event("runner.exec.heartbeat", payload)
    except Exception as exc:
        Log.debug(f"[training-runner-docker] heartbeat publish failed: {exc}")


def _sample_container_resource(ctx: MonitorContext, deps: MonitorDeps, inspect: dict | None = None) -> dict | None:
    """获取一次容器资源快照并归一为上报字段。

    ``docker stats`` 单次快照自带 ``precpu_stats``，可直接用同一响应的前后
    计数差分算出 CPU 百分比，无需跨轮保存状态。
    """
    stats_fn = deps.docker_stats
    if stats_fn is None:
        return None
    try:
        stats = stats_fn(ctx.node_uuid, ctx.container_id) or {}
    except Exception as exc:
        Log.debug(f"[training-runner-docker] stats unavailable for {ctx.container_id}: {exc}")
        return None
    if not isinstance(stats, dict) or not stats:
        return None

    cpu_usage_pct = _cpu_usage_percent(stats)
    host_config = (inspect or {}).get("HostConfig")
    configured_limit = _finite_number(host_config.get("Memory")) if isinstance(host_config, dict) else None
    memory = stats.get("memory_stats")
    memory_used_bytes = None
    memory_limit_bytes = None
    if isinstance(memory, dict):
        limit = _finite_number(memory.get("limit"))
        usage = _finite_number(memory.get("usage"))
        if usage is not None:
            # 与 docker CLI 一致：扣掉 page cache 才是实际进程占用。
            cache = _finite_number((memory.get("stats") or {}).get("cache")) if isinstance(
                memory.get("stats"), dict,
            ) else None
            memory_used_bytes = max(0.0, usage - (cache or 0.0))
        # Docker 对未限内存的容器在 stats.limit 里上报宿主内存。
        if configured_limit is not None and configured_limit > 0 and limit is not None and limit > 0:
            memory_limit_bytes = min(configured_limit, limit)
    resource = {"cpu_usage_pct": cpu_usage_pct, "memory_used_bytes": memory_used_bytes,
                "memory_limit_bytes": memory_limit_bytes, "source": "docker"}
    blkio = stats.get("blkio_stats")
    io_rows = blkio.get("io_service_bytes_recursive") if isinstance(blkio, dict) else None
    if isinstance(io_rows, list):
        for operation, field in (("read", "disk_read_bytes"), ("write", "disk_write_bytes")):
            values = [_finite_number(row.get("value")) for row in io_rows
                      if isinstance(row, dict) and str(row.get("op", "")).lower() == operation]
            if values and all(value is not None and value >= 0 for value in values):
                resource[field] = sum(values)
    # Docker 网络计数器属于网络命名空间，host/container 模式下多容器共享。
    mode = str(host_config.get("NetworkMode") or "") if isinstance(host_config, dict) else ""
    networks = stats.get("networks")
    if mode and mode not in {"host", "none"} and not mode.startswith("container:") and isinstance(networks, dict) and networks:
        for counter, field in (("rx_bytes", "network_rx_bytes"), ("tx_bytes", "network_tx_bytes")):
            values = [_finite_number(net.get(counter)) if isinstance(net, dict) else None for net in networks.values()]
            if values and all(value is not None and value >= 0 for value in values):
                resource[field] = sum(values)
    return resource if any(value is not None for key, value in resource.items() if key not in {"source", "memory_limit_bytes"}) else None


def _cpu_usage_percent(stats: dict) -> float | None:
    """按 docker 官方公式从 cpu_stats/precpu_stats 计算使用率。"""
    current = stats.get("cpu_stats")
    previous = stats.get("precpu_stats")
    if not isinstance(current, dict) or not isinstance(previous, dict):
        return None
    cpu_total = _finite_number(
        (current.get("cpu_usage") or {}).get("total_usage")
        if isinstance(current.get("cpu_usage"), dict) else None
    )
    pre_total = _finite_number(
        (previous.get("cpu_usage") or {}).get("total_usage")
        if isinstance(previous.get("cpu_usage"), dict) else None
    )
    system_total = _finite_number(current.get("system_cpu_usage"))
    pre_system_total = _finite_number(previous.get("system_cpu_usage"))
    if None in (cpu_total, pre_total, system_total, pre_system_total):
        return None
    cpu_delta = cpu_total - pre_total
    system_delta = system_total - pre_system_total
    if system_delta <= 0 or cpu_delta < 0:
        return None
    online_cpus = current.get("online_cpus")
    if isinstance(online_cpus, bool) or not isinstance(online_cpus, int) or online_cpus <= 0:
        per_cpu = (current.get("cpu_usage") or {}).get("percpu_usage")
        online_cpus = len(per_cpu) if isinstance(per_cpu, list) and per_cpu else 1
    return cpu_delta / system_delta * online_cpus * 100.0


def _finite_number(value) -> float | None:
    """把输入归一为有限浮点数，否则返回 ``None``。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _emit_artifact_ready(ctx: MonitorContext, deps: MonitorDeps, flush_meta: dict) -> None:
    """发布日志刷盘产物就绪事件（kind 为 log/<stream>）。"""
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
        Log.debug(f"[training-runner-docker] artifact_ready publish failed: {exc}")


def _parse_inspect_state(inspect: dict) -> tuple[str, Optional[int]]:
    """从 docker inspect 输出解析 (状态, 退出码)；兼容平铺与 State 包装。"""
    if not isinstance(inspect, dict):
        return STATE_PREPARING, None
    direct_state = inspect.get("state")
    if isinstance(direct_state, str):
        return _normalize_state(direct_state, inspect.get("exit_code"), inspect.get("oom_killed"))
    state_dict = inspect.get("State") or {}
    if not isinstance(state_dict, dict):
        return STATE_PREPARING, None
    raw = str(state_dict.get("Status") or "").lower()
    return _normalize_state(raw, state_dict.get("ExitCode"), state_dict.get("OOMKilled"))


def _normalize_state(raw: str, exit_code, oom_killed) -> tuple[str, Optional[int]]:
    """把 Docker 原始状态字符串归一为内部状态与退出码。

    OOM 击杀归为 killed；exited 按退出码细分（0 为 completed、
    137/143 为 killed、其余为 failed）；未知状态按 preparing 处理。
    """
    raw = str(raw or "").lower()
    if raw in ("created", "preparing"):
        return STATE_PREPARING, None
    if raw in ("running", "restarting"):
        return STATE_RUNNING, None
    if raw == STATE_COMPLETED:
        return STATE_COMPLETED, _coerce_int(exit_code, 0)
    if raw == STATE_FAILED:
        return STATE_FAILED, _coerce_int(exit_code, 1)
    if raw == "paused":
        return STATE_PAUSED, None
    if raw in ("exited", "dead", "removing"):
        ec = _coerce_int(exit_code, 0)
        if oom_killed:
            return STATE_KILLED, ec
        if ec == 0:
            return STATE_COMPLETED, ec
        if ec in (137, 143):
            return STATE_KILLED, ec
        return STATE_FAILED, ec
    if raw == "killed":
        return STATE_KILLED, _coerce_int(exit_code, 137)
    return STATE_PREPARING, None


def _coerce_int(value, default=0) -> int:
    """把输入强转为 int；None 或不可转换时返回默认值。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def reset_registry() -> None:
    """测试 seam：清空 active execs set（向后兼容老 API 名）。"""
    from . import state_cache
    try:
        state_cache.clear_active_execs()
    except RuntimeError:
        # 未绑定 SDK 运行时的纯函数测试没有可清理的宿主缓存。
        pass


__all__ = [
    "MonitorDeps",
    "MonitorContext",
    "poll_once",
    "STATE_PREPARING",
    "STATE_RUNNING",
    "STATE_PAUSED",
    "STATE_COMPLETED",
    "STATE_FAILED",
    "STATE_KILLED",
    "TERMINAL_STATES",
    "add_active_exec",
    "remove_active_exec",
    "list_active_execs",
    "reset_registry",
    "_apply_runtime_limit",
    "_parse_inspect_state",
    "_runtime_limit_decision",
    "DEFAULT_POLL_INTERVAL_SECONDS",
    "DEFAULT_HEARTBEAT_INTERVAL_SECONDS",
    "RUNTIME_LIMIT_KILL_GRACE_SECONDS",
    "RUNTIME_LIMIT_KILL_RETRY_SECONDS",
    "RUNTIME_LIMIT_FAILURE_TYPE",
]
