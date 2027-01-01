"""event_handlers — 订阅 scheduler 事件，触发 runner 生命周期。

Handlers wired in manifest under ``events``:
- ``training.scheduler.job.dispatched`` → ``on_scheduler_job_dispatched``
- ``training.scheduler.job.cancel_requested`` → ``on_scheduler_job_cancel_requested``

架构说明：
- 沙箱禁止 ``threading``；后台监控以周期 worker tick 模式运行
  （manifest ``scheduler_jobs`` 注册 ``training_runner_docker.monitor_tick``）。
- dispatched 事件处理：prepare + launch（同步，由事件总线 worker 线程承担）+
  把 exec_handle 加入 Redis active 集合 → 下一次 monitor_tick 自动接管。
- cancel_requested 事件：对正在运行的 exec_handle 发 TERM signal。
"""
from __future__ import annotations

from src.plugin_sdk.optional_member import read_optional_member
import base64
import hashlib
import json
import math
from time import time
from typing import Any, Callable, Mapping

from src.plugin_sdk import Log


CLEANUP_TASK_TYPE = "training_runner_docker.cleanup"
ACTIVE_RECOVERY_PAGE_SIZE = 500
ACTIVE_RECOVERY_MAX_PAGES = 100


def _build_audit_writer(plugin, actor_context: dict):
    """构造 runner.docker.* 审计写入回调。

    插件在 hooks.py 声明了 6 个 ``runner.docker.*`` 审计动作，历史上只声明
    不写入。生命周期与监控的写点经此回调落审计：actor 取事件 actor_context
    的 user_id（缺失时 0 表示系统动作），正文只带 handle/job/状态等指纹级
    信息，不落命令原文或凭据。

    返回 None 表示宿主未提供 ctx（如纯单元测试的 fake plugin），调用方据此
    跳过审计而不报错。
    """

    try:
        sdk_context = plugin.ctx
    except (AttributeError, RuntimeError):
        return None

    actor_id = 0
    try:
        actor_id = int((actor_context or {}).get("user_id") or 0)
    except (TypeError, ValueError):
        actor_id = 0

    def write_audit(action_id: str, module: str, content: str) -> None:
        """写入 runner.docker.* 审计；失败只记日志，绝不中断容器生命周期。"""
        from src.plugin_sdk.runtime import bind_context as bind_sdk_context

        try:
            with bind_sdk_context(sdk_context):
                sdk_context.audit.write(actor_id, action_id, module, content)
        except Exception as exc:
            # 审计写入失败绝不能中断训练容器生命周期；只记类型不打全文。
            Log.warning(
                f"[training-runner-docker] audit write failed "
                f"action={action_id} error={type(exc).__name__}"
            )

    return write_audit


def _default_build_lifecycle_deps(plugin, actor_context: dict):
    """构造默认 LifecycleDeps：绑定宿主 Docker/Node 动作、事件、实时流与审计回调。"""
    from .services.lifecycle import LifecycleDeps

    sdk_context = None
    try:
        sdk_context = plugin.ctx
    except (AttributeError, RuntimeError):
        pass

    def bind_context(callback):
        """把回调包装为绑定 SDK 上下文后执行的函数；无回调或无上下文时原样返回。"""
        if callback is None or sdk_context is None:
            return callback

        def bound(*args, **kwargs):
            """在 SDK 上下文绑定下执行原回调。"""
            from src.plugin_sdk.runtime import bind_context as bind_sdk_context

            with bind_sdk_context(sdk_context):
                return callback(*args, **kwargs)

        return bound

    dispatch_docker_action = bind_context(plugin.host_dispatch_docker_action)
    get_node_operation_result = bind_context(plugin.host_get_node_operation_result)
    publish_event = bind_context(plugin.publish_event)
    open_realtime_stream = _build_sse_stream_opener(plugin)
    open_realtime_stream = bind_context(open_realtime_stream)
    close_realtime_stream = bind_context(plugin.host_close_realtime_stream)

    return LifecycleDeps(
        actor_context=dict(actor_context or {}),
        dispatch_docker_action=dispatch_docker_action,
        dispatch_node_action=bind_context(read_optional_member(plugin, lambda member: member.host_dispatch_node_action, None)),
        get_node_operation_result=get_node_operation_result,
        publish_event=publish_event,
        open_realtime_stream=open_realtime_stream,
        close_realtime_stream=close_realtime_stream,
        # 采样是增强能力；宿主未提供端口时以 None 表示不可用。
        enable_gpu_sampling=bind_context(plugin.host_enable_per_process_gpu),
        disable_gpu_sampling=bind_context(plugin.host_disable_per_process_gpu),
        read_gpu_sampling=bind_context(plugin.host_get_per_process_gpu_config),
        # 审计写入：6 个 runner.docker.* 动作的真实写入方。
        write_audit=_build_audit_writer(plugin, actor_context),
        publish_preparation_log=bind_context(
            lambda job_id, handle, stream, offset, text: plugin.call_plugin_api(
                "training-core", "training.logs.store_chunk", job_id,
                stream=stream, offset=offset, exec_handle_id=handle, preparation=True,
                data_base64=base64.b64encode((text + "\n").encode()).decode("ascii"),
            )),
    )


def _build_sse_stream_opener(plugin) -> Callable[[str, object], object] | None:
    """把宿主实时流能力固定为浏览器日志使用的 SSE transport。"""
    opener = plugin.host_open_realtime_stream
    if not callable(opener):
        return None

    def open_stream(stream_id: str, owner_actor: object) -> object:
        """打开路径绑定、可跨进程签票的 SSE 日志流。"""
        return opener(stream_id, owner_actor, transport="sse")

    return open_stream


_build_lifecycle_deps = _default_build_lifecycle_deps


def configure_event_handlers(build_lifecycle_deps=None) -> None:
    """注入 LifecycleDeps 构造器（测试接缝）；传 None 保持不变。"""
    global _build_lifecycle_deps
    if build_lifecycle_deps is not None:
        _build_lifecycle_deps = build_lifecycle_deps


def reset_event_handlers() -> None:
    """恢复默认 LifecycleDeps 构造器。"""
    global _build_lifecycle_deps
    _build_lifecycle_deps = _default_build_lifecycle_deps


_on_exec_launched = None


def configure_start_monitor(start_monitor=None) -> None:
    """Test seam — 注入 launch 后回调（生产使用 active set / monitor_tick）。"""
    global _on_exec_launched
    _on_exec_launched = start_monitor


def reset_start_monitor() -> None:
    """清除 launch 后回调注入，恢复生产 monitor_tick 行为。"""
    global _on_exec_launched
    _on_exec_launched = None


def handle_scheduler_job_dispatched(plugin, event_payload: Any) -> None:
    """``training.scheduler.job.dispatched`` → prepare + launch + 加入 active set。"""
    data = _coerce_payload(event_payload)
    runner_kind = str(data.get("runner_kind") or "").strip().lower()
    if runner_kind != "docker":
        return

    runner_plugin_id = str(data.get("runner_plugin_id") or "").strip()
    if runner_plugin_id and runner_plugin_id != plugin.plugin_id:
        Log.debug(
            f"[{plugin.plugin_id}] dispatched event 指向 plugin_id="
            f"{runner_plugin_id!r}; 跳过"
        )
        return

    # Legacy event has no durable V3 execution identity. Do not prepare,
    # read credentials, or create a container that cannot be reliably followed.
    job_spec_payload=data.get("job_spec") or {}
    job_id=job_spec_payload.get("job_id") if isinstance(job_spec_payload,Mapping) else ""
    if job_id:
        _publish_failure(plugin,job_id,"Docker 新任务必须通过正式 V3 派发")
    else:
        Log.warning(f"[{plugin.plugin_id}] rejected legacy Docker dispatch without formal identity")


def handle_scheduler_job_cancel_requested(plugin, event_payload: Any) -> None:
    """``training.scheduler.job.cancel_requested`` → 对正在运行的 exec_handle 发 TERM。"""
    data = _coerce_payload(event_payload)
    runner_kind = str(data.get("runner_kind") or "").strip().lower()
    if runner_kind and runner_kind != "docker":
        return

    job_id = str(data.get("job_id") or "").strip()
    exec_handle_id = str(data.get("exec_handle") or "").strip()
    if not job_id and not exec_handle_id:
        Log.warning(
            f"[{plugin.plugin_id}] cancel_requested 缺少 job_id/exec_handle; 忽略"
        )
        return

    actor = data.get("actor_context") or {}
    deps = _build_lifecycle_deps(plugin, actor)

    target_handle = exec_handle_id or _lookup_exec_handle_by_job_id(job_id)
    if not target_handle:
        Log.warning(
            f"[{plugin.plugin_id}] cancel_requested 无法定位 exec_handle "
            f"for job_id={job_id}"
        )
        return

    try:
        from .services.lifecycle import do_signal
        do_signal(target_handle, "TERM", deps)
    except Exception as exc:
        Log.exception(
            f"[{plugin.plugin_id}] cancel signal failed for job_id={job_id}: {exc}"
        )


def _terminal_log_failed_since_ms(exec_state: Mapping[str, object]) -> int:
    """读取执行状态里记录的终态日志失败起点。

    Args:
        exec_state: 执行状态缓存中的当前记录。

    Returns:
        失败起点的墙钟毫秒；未记录或记录非法时返回 0。
    """
    value = exec_state.get("terminal_log_failed_since_ms")
    return value if type(value) is int and value > 0 else 0


def _positive_int_field(exec_state: Mapping[str, object], name: str) -> int:
    """读取执行状态里的正整数时间点字段，缺失或非法时返回 0。"""
    value = exec_state.get(name)
    return value if type(value) is int and value > 0 else 0


def _timeout_seconds(exec_state: Mapping[str, object]) -> int:
    """读取执行的运行时长上限（秒）；旧执行状态没有该字段时从启动规格回退。"""
    value = exec_state.get("timeout_seconds")
    if type(value) is int and value >= 0:
        return value
    spec = exec_state.get("spec")
    if isinstance(spec, Mapping):
        value = spec.get("timeout_seconds")
        if type(value) is int and value >= 0:
            return value
    return 0


def monitor_tick_handler(plugin, payload: Mapping[str, Any] | None = None) -> dict:
    """Worker handler — 从 Core 权威执行投影分页取回 handle 并逐个 poll。"""
    from .services import state_cache
    from .services.lifecycle import (
        DOCKER_OP_INSPECT,
        DOCKER_OP_LOGS,
        DOCKER_OP_STATS,
        LifecycleDeps,
        _dispatch_and_wait,
    )
    from .services.log_buffer_registry import get_or_create as get_buf, close_and_drop as drop_bufs
    from .services.monitor import (
        MonitorContext,
        MonitorDeps,
        TERMINAL_STATES,
        poll_once,
        remove_active_exec,
    )

    from src.plugin_sdk.schedule_demand import begin_observation
    idle_epoch = begin_observation()
    recovered, handles = _recover_active_execs(plugin, state_cache, runner_kind="docker", idle_epoch=idle_epoch)
    stats = {
        "scanned": len(handles), "polled": 0, "terminated": 0,
        "errors": 0, "recovered": recovered, "runtime_limit_enforced": 0,
    }

    for handle_id in handles:
        exec_state = state_cache.load_exec_state(handle_id)
        if exec_state is None:
            from .services.log_buffer_registry import drop as discard_bufs
            _drop_secret_redactions(handle_id)
            discard_bufs(handle_id)
            remove_active_exec(handle_id)
            continue

        job_id = str(exec_state.get("job_id") or "")
        node_uuid = str(exec_state.get("node_uuid") or "")
        container_id = str(exec_state.get("container_id") or "")
        actor = dict(exec_state.get("actor_context") or {})
        started_at_ms = int(exec_state.get("started_at_ms") or 0)
        last_state = str(exec_state.get("last_known_state") or "preparing")
        gang_compatibility = bool(exec_state.get("gang_id"))
        formal_follow = str(handle_id).startswith("dispatch-") and not gang_compatibility
        if not formal_follow and not gang_compatibility:
            Log.warning(f"[{plugin.plugin_id}] legacy Docker execution requires drain handle={handle_id}")
            stats["errors"] += 1
            continue
        if gang_compatibility:
            missing_memory_context = handle_id not in _SECRET_REDACTIONS
            if missing_memory_context or exec_state.get("recovered_without_log_context") is True:
                _LOG_RESUME_PENDING.add(handle_id)
            recovered_without_log_context = not _restore_secret_redactions(plugin, handle_id)
            if recovered_without_log_context:
                stats["errors"] += 1
                continue
            if not recovered_without_log_context and handle_id in _LOG_RESUME_PENDING:
                try:
                    offsets = plugin.call_plugin_api("training-core", "training.logs.resume_offsets",
                        job_id, exec_handle_id=handle_id)
                    if (type(offsets) is not dict or set(offsets) != {"stdout", "stderr"}
                            or any(type(value) is not int or not 0 <= value <= 2**63 - 1 for value in offsets.values())):
                        raise ValueError("日志恢复位置非法")
                    from .services.log_buffer_registry import drop as discard_bufs
                    discard_bufs(handle_id)
                    for stream, offset in offsets.items():
                        state_cache.save_log_offset(handle_id, stream, offset)
                    state_cache.update_exec_state(handle_id, recovered_without_log_context=False)
                    _LOG_RESUME_PENDING.discard(handle_id)
                except Exception as exc:
                    Log.warning(f"[{plugin.plugin_id}] log resume failed handle={handle_id} error={type(exc).__name__}")
                    stats["errors"] += 1
                    continue
        elif not _restore_secret_redactions(plugin, handle_id):
            stats["errors"] += 1
            continue
        if not (job_id and node_uuid and container_id):
            from .services.log_buffer_registry import drop as discard_bufs
            _drop_secret_redactions(handle_id)
            discard_bufs(handle_id)
            remove_active_exec(handle_id)
            continue

        deps_local = LifecycleDeps(
            actor_context=actor,
            dispatch_docker_action=plugin.host_dispatch_docker_action,
            get_node_operation_result=plugin.host_get_node_operation_result,
            publish_event=plugin.publish_event,
        )

        observed_container_state = None

        def inspect_call(node_uuid_arg, container_id_arg, _deps=deps_local, _actor=actor):
            """派发一次 Docker inspect 并记录观测到的容器状态供超时策略使用。"""
            nonlocal observed_container_state
            from .services.monitor import _parse_inspect_state
            result = _dispatch_and_wait(
                _deps, _actor, node_uuid_arg, DOCKER_OP_INSPECT,
                {"container": container_id_arg, "container_id": container_id_arg},
            ) or {}
            data = _unwrap_docker_data(result)
            observed_container_state, _ = _parse_inspect_state(data)
            return data

        def gang_compatibility_logs_call(node_uuid_arg, container_id_arg, off_out, off_err,
                      _deps=deps_local, _actor=actor):
            """Gang 兼容路径的日志拉取：按偏移续读原始日志并即时脱敏。"""
            redactor = _LOG_REDACTORS[handle_id]
            start_out, start_err = max(0, off_out - redactor.overlap), max(0, off_err - redactor.overlap)
            result = _dispatch_and_wait(
                _deps, _actor, node_uuid_arg, DOCKER_OP_LOGS,
                {
                    "container": container_id_arg,
                    "container_id": container_id_arg,
                    "stdout_offset": start_out,
                    "stderr_offset": start_err,
                    "encoding": "base64",
                },
            ) or {}
            logs = _unwrap_docker_logs(result)
            return {
                "stdout": redactor.redact(_as_bytes(logs.get("stdout")), skip=off_out - start_out),
                "stderr": redactor.redact(_as_bytes(logs.get("stderr")), skip=off_err - start_err),
                "has_more": logs["has_more"],
            }

        def logs_call(node_uuid_arg, container_id_arg, off_out, off_err):
            """正式执行路径的日志状态拉取：只取状态与 ACK 回执，经可靠捕获通道确认终态。"""
            if gang_compatibility:
                return gang_compatibility_logs_call(node_uuid_arg,container_id_arg,off_out,off_err)
            # Status and ACK receipt only. No node log byte reads.
            from .services.reliable_log_control import (
                command, capture_state, seal_capture,
                DEFAULT_COMMAND_TIMEOUT_SECONDS, RUNNING_FOLLOW_TIMEOUT_SECONDS,
            )
            from .services.monitor import STATE_RUNNING, STATE_PAUSED
            timeout = (RUNNING_FOLLOW_TIMEOUT_SECONDS
                       if observed_container_state in (STATE_RUNNING, STATE_PAUSED)
                       else DEFAULT_COMMAND_TIMEOUT_SECONDS)
            result = command(plugin.host_dispatch_node_action,
                             plugin.host_get_node_operation_result, exec_state, "follow",
                             timeout_seconds=timeout)
            closed,done,incomplete = capture_state(result)
            stderr_tail=""
            if closed:
                # Every idempotent seal confirms exact captured final sequence,
                # never extrapolated from partial ACK cursor.
                sealed=seal_capture(plugin,exec_state,result)
                incomplete=incomplete or sealed["capture_incomplete"]
                if isinstance(sealed.get("stderr_tail"),str) and len(sealed["stderr_tail"])<=2048:
                    stderr_tail=sealed["stderr_tail"]
                state_cache.update_exec_state(handle_id,reliable_log_capture_closed=True,
                                             reliable_log_capture_done=done)
            return {"has_more": not done, "capture_closed":closed,
                    "logs_incomplete": incomplete if closed else False,"stderr_tail":stderr_tail}

        def stats_call(node_uuid_arg, container_id_arg, _deps=deps_local, _actor=actor):
            """取一次容器资源快照；失败只返回空，由心跳退化为原载荷。"""
            result = _dispatch_and_wait(
                _deps, _actor, node_uuid_arg, DOCKER_OP_STATS,
                {"container": container_id_arg, "container_id": container_id_arg},
            ) or {}
            return _unwrap_docker_data(result)

        if gang_compatibility:
            # B6 修复：buffer 跨 tick 复用，让 LogBuffer 内置的 10s 时间阈值生效。
            # 之前每 tick 新建 buffer，_last_flush_ts 每 5s 重置，时间阈值永不满足，
            # 低速日志运行期间永不刷盘。现在 buffer 持久化到 registry，第 3 个 tick
            # (10s 后) 自然命中时间阈值 → 运行时刷盘。
            stdout_buf = get_buf(
                handle_id, job_id, "stdout",
                flush_fn=lambda s, off, data, _job=job_id, _handle=handle_id: _flush_log_to_s3(
                    plugin, _job, s, off, data, exec_handle_id=_handle,
                ),
                initial_offset=state_cache.load_log_offset(handle_id, "stdout"),
            )
            stderr_buf = get_buf(
                handle_id, job_id, "stderr",
                flush_fn=lambda s, off, data, _job=job_id, _handle=handle_id: _flush_log_to_s3(
                    plugin, _job, s, off, data, exec_handle_id=_handle,
                ),
                initial_offset=state_cache.load_log_offset(handle_id, "stderr"),
            )

            def flush_buffers(_handle=handle_id):
                """按 LogBuffer 阈值循环刷出待写日志并保存偏移；刷盘失败即停止。"""
                results = []
                for buf in (stdout_buf, stderr_buf):
                    while buf.should_flush():
                        try:
                            result = buf.maybe_flush()
                        except Exception as exc:
                            Log.warning(f"[{plugin.plugin_id}] log flush failed error={type(exc).__name__}")
                            break
                        if not result:
                            break
                        state_cache.save_log_offset(_handle, result["stream"], result["new_offset"])
                        results.append(result)
                return results

            def flush_terminal_buffers(_handle=handle_id):
                """终态时强制刷出缓冲区残余尾部日志并保存偏移。"""
                results = []
                for buf in (stdout_buf, stderr_buf):
                    while buf.pending_bytes:
                        result = buf.force_flush()
                        if result:
                            state_cache.save_log_offset(_handle, result["stream"], result["new_offset"])
                            results.append(result)
                return results

        else:
            stdout_buf=stderr_buf=None
            def flush_buffers():
                """非 Gang 兼容路径不维护日志缓冲，恒返回空结果。"""
                return []
            def flush_terminal_buffers():
                """非 Gang 兼容路径无尾部缓冲可刷，恒返回空结果。"""
                return []

        ctx = MonitorContext(
            job_id=job_id, handle_id=handle_id, node_uuid=node_uuid,
            container_id=container_id, started_at_ms=started_at_ms,
            last_state=last_state,
            gang_compatibility=gang_compatibility,
            stdout_offset_local=(stdout_buf.offset+stdout_buf.pending_bytes) if gang_compatibility else 0,
            stderr_offset_local=(stderr_buf.offset+stderr_buf.pending_bytes) if gang_compatibility else 0,
            terminal_log_failed_since_ms=_terminal_log_failed_since_ms(exec_state),
            timeout_seconds=_timeout_seconds(exec_state),
            runtime_limit_requested_ms=_positive_int_field(
                exec_state, "runtime_limit_requested_ms"),
            runtime_kill_requested_ms=_positive_int_field(
                exec_state, "runtime_kill_requested_ms"),
        )
        def publish_monitored_event(name, data, _handle=handle_id):
            """发布监控事件：Gang 终态时附带 gang_id、标记待投递并通知成员终态。"""
            gang_id = exec_state.get("gang_id")
            if name == "runner.exec.state_changed" and gang_id:
                data = {**data, "gang_id": gang_id}
            if name == "runner.exec.state_changed" and data.get("state") in TERMINAL_STATES:
                state_cache.update_exec_state(_handle, terminal_delivery_pending=True)
            result = plugin.publish_event_strict(name, data)
            if name == "runner.exec.state_changed" and gang_id and data.get("state") in TERMINAL_STATES:
                plugin.call_plugin_api(
                    "training-core", "training.runner.gang.member.terminal",
                    job_id=job_id, handle=_handle, resource_id=container_id,
                )
            return result

        def request_termination(signal, _handle=handle_id, _deps=deps_local):
            """运行时长上限到期后停止或强制终止容器。"""
            from .services.lifecycle import do_signal
            do_signal(_handle, signal, _deps)

        deps_mon = MonitorDeps(
            docker_inspect=inspect_call,
            docker_logs=logs_call,
            docker_stats=stats_call,
            publish_event=publish_monitored_event,
            flush_stdout=lambda data: stdout_buf.append(data) if gang_compatibility else None,
            flush_stderr=lambda data: stderr_buf.append(data) if gang_compatibility else None,
            maybe_flush_buffers=flush_buffers,
            flush_terminal_buffers=flush_terminal_buffers,
            save_state=lambda s, _handle=handle_id: state_cache.update_exec_state(
                _handle, last_known_state=s,
            ),
            request_termination=request_termination,
            write_audit=_build_audit_writer(plugin, actor),
        )

        try:
            outcome = poll_once(ctx, deps_mon)
            stats["polled"] += 1
            if ctx.terminal_log_failed_since_ms != _terminal_log_failed_since_ms(exec_state):
                state_cache.update_exec_state(
                    handle_id, terminal_log_failed_since_ms=ctx.terminal_log_failed_since_ms)
            # 看门狗的终止请求时间点必须落盘：下一 tick 以及 Panel 重启后的恢复
            # 都据此推进到强制终止与结算，而不是每轮重新请求优雅终止。
            if ctx.runtime_limit_requested_ms != _positive_int_field(
                    exec_state, "runtime_limit_requested_ms"):
                state_cache.update_exec_state(
                    handle_id, runtime_limit_requested_ms=ctx.runtime_limit_requested_ms)
            if ctx.runtime_kill_requested_ms != _positive_int_field(
                    exec_state, "runtime_kill_requested_ms"):
                state_cache.update_exec_state(
                    handle_id, runtime_kill_requested_ms=ctx.runtime_kill_requested_ms)
            if outcome.get("runtime_limit_enforced") is True:
                stats["runtime_limit_enforced"] += 1
            if outcome.get("terminal_committed") is True:
                stats["terminated"] += 1
                # Existing gang members retain supported compatibility capture.
                if gang_compatibility:
                    # A1 修复：进程进入终态时强制刷出缓冲区里的尾部日志。
                    # B6 修复：buffer 现在跨 tick 持久化，低速日志运行期间已能刷盘，
                    # 终态时仍需 force_flush 残余尾部，并从 registry 移除避免残留。
                    for buf in (stdout_buf, stderr_buf):
                        try:
                            r = buf.force_flush()
                        except Exception as exc:
                            Log.warning(
                                f"[training-runner-docker] terminal force_flush failed "
                                f"handle={handle_id}: {exc}"
                            )
                            continue
                        if r:
                            state_cache.save_log_offset(handle_id, r["stream"], r["new_offset"])
                    _drop_secret_redactions(handle_id)
                    drop_bufs(handle_id)
                # Singleton encrypted redaction context remains until ACK.
                if _enqueue_cleanup_task(plugin, handle_id):
                    remove_active_exec(handle_id)
        except Exception as exc:
            Log.error(f"[training-runner-docker] poll error handle={handle_id} error={type(exc).__name__}")
            stats["errors"] += 1

    return stats


def _recover_active_execs(plugin, state_cache, *, runner_kind: str, idle_epoch=None) -> tuple[int, list[str]]:
    """从 training-core 持久投影重建 Redis 活动索引。"""

    page_size = ACTIVE_RECOVERY_PAGE_SIZE
    page = 1
    expected_total: int | None = None
    max_page = 1
    items: list[dict[str, object]] = []
    required = {
        "job_id", "project_id", "exec_handle_id", "resource_id", "node_uuid",
        "runner_kind", "runner_plugin_id", "started_at_ms", "actor_context",
    }
    while True:
        try:
            response = plugin.call_plugin_api(
                "training-core", "training.runner.execution.list_active",
                page=page, page_size=page_size,
            )
        except Exception as exc:
            Log.warning(
                f"[{plugin.plugin_id}] active execution recovery failed: {type(exc).__name__}"
            )
            return 0, state_cache.list_active_execs()
        if type(response) is not dict or set(response) != {"items", "total", "next_page"}:
            Log.warning(f"[{plugin.plugin_id}] active execution recovery response invalid")
            return 0, state_cache.list_active_execs()
        page_items = response["items"]
        total = response["total"]
        next_page = response["next_page"]
        if (
            type(page_items) is not list
            or type(total) is not int
            or total < 0
            or len(page_items) > page_size
        ):
            Log.warning(f"[{plugin.plugin_id}] active execution recovery page invalid")
            return 0, state_cache.list_active_execs()
        if expected_total is None:
            expected_total = total
            max_page = max(1, (total + page_size - 1) // page_size)
            if max_page > ACTIVE_RECOVERY_MAX_PAGES:
                Log.warning(f"[{plugin.plugin_id}] active execution recovery budget exceeded")
                return 0, state_cache.list_active_execs()
        expected_next_page = page + 1 if page < max_page else None
        if total != expected_total or next_page != expected_next_page:
            Log.warning(f"[{plugin.plugin_id}] active execution recovery pagination invalid")
            return 0, state_cache.list_active_execs()
        if any(type(item) is not dict or set(item) - {"collect_artifacts"} != required for item in page_items):
            Log.warning(f"[{plugin.plugin_id}] active execution recovery item invalid")
            return 0, state_cache.list_active_execs()
        items.extend(page_items)
        if next_page is None:
            if len(items) > total:
                Log.warning(f"[{plugin.plugin_id}] active execution recovery total invalid")
                return 0, state_cache.list_active_execs()
            break
        page = next_page

    recovered = 0
    handles: list[str] = []
    gang_items, gang_idle = _recover_gang_items(plugin, page_size)
    items.extend(gang_items or [])
    try:
        for item in items:
            if item["runner_kind"] != runner_kind or item["runner_plugin_id"] != plugin.plugin_id:
                continue
            handle_id = item["exec_handle_id"]
            if type(handle_id) is not str:
                continue
            handles.append(handle_id)
            if state_cache.load_exec_state(handle_id) is None:
                state_cache.save_exec_state(handle_id, {
                    "handle_id": handle_id,
                    "container_id": item["resource_id"],
                    "node_uuid": item["node_uuid"],
                    "job_id": item["job_id"],
                    "project_id": item["project_id"],
                    "started_at_ms": item["started_at_ms"],
                    "actor_context": item["actor_context"],
                    **({"collect_artifacts": True} if item.get("collect_artifacts") is True else {}),
                    **({"gang_id": item["gang_id"]} if item.get("gang_id") else {}),
                    "last_known_state": "preparing",
                    "exit_code": None,
                    "recovered_without_log_context": True,
                })
            recovered += 1
        for pending_handle in state_cache.list_active_execs():
            if pending_handle not in handles:
                pending_state = state_cache.load_exec_state(pending_handle)
                if (pending_state is not None and pending_state.get("handle_id") == pending_handle
                        and (pending_state.get("terminal_delivery_pending") is True
                             or (gang_items is None and pending_state.get("gang_id")))):
                    handles.append(pending_handle)
        state_cache.replace_active_execs(handles)
    except Exception as exc:
        Log.warning(
            f"[{plugin.plugin_id}] active execution cache rebuild failed: {type(exc).__name__}"
        )
        return 0, state_cache.list_active_execs()
    if expected_total == 0 and not items and not handles and gang_idle:
        from src.plugin_sdk.schedule_demand import record_verified_idle
        record_verified_idle(idle_epoch, job_id="runner-docker-monitor-tick", index="active_execs")
    return recovered, handles


def _recover_gang_items(plugin, page_size) -> tuple[list[dict] | None, bool]:
    """分页读取 Gang 执行记录和空闲状态。"""
    required = {
        "job_id", "project_id", "exec_handle_id", "resource_id", "node_uuid", "gang_id",
        "runner_kind", "runner_plugin_id", "started_at_ms", "actor_context",
    }
    items = []
    try:
        for page in range(1, ACTIVE_RECOVERY_MAX_PAGES + 1):
            result = plugin.call_plugin_api(
                "training-core", "training.runner.execution.list_active",
                page=page, page_size=page_size, gang=True,
            )
            rows = result["items"]
            if type(rows) is not list or len(rows) > page_size or any(
                type(item) is not dict or set(item) != required for item in rows
            ):
                raise ValueError("invalid gang recovery page")
            items.extend(rows)
            if result["next_page"] is None:
                idle = (
                    page == 1 and not items and type(result) is dict
                    and set(result) == {"items", "total", "next_page"}
                    and type(result["total"]) is int and result["total"] == 0
                )
                return items, idle
            if result["next_page"] != page + 1:
                raise ValueError("invalid gang recovery cursor")
    except Exception as exc:
        Log.warning(f"[{plugin.plugin_id}] gang execution recovery failed: {type(exc).__name__}")
    return None, False


def _enqueue_cleanup_task(plugin, exec_handle_id: str) -> bool:
    """把终态资源清理派发到独立 Worker，失败时由下一次监控 tick 重试。"""
    enqueue = plugin.host_enqueue_task
    if not callable(enqueue):
        Log.error(
            f"[training-runner-docker] cleanup enqueue unavailable "
            f"handle={exec_handle_id}"
        )
        return False
    try:
        enqueue(
            "default",
            CLEANUP_TASK_TYPE,
            {"exec_handle_id": exec_handle_id, "retain_artifacts": False},
            idempotency_key=f"runner-docker-cleanup:{exec_handle_id}",
        )
    except Exception as exc:
        Log.warning(
            f"[training-runner-docker] cleanup enqueue failed "
            f"handle={exec_handle_id}: {exc}"
        )
        return False
    return True


def cleanup_task_handler(plugin, payload: Mapping[str, object]) -> dict[str, object]:
    """Worker handler：幂等清理终态容器、节点工作目录和 Runner 缓存。"""
    data = dict(payload or {})
    unknown_fields = set(data) - {
        "exec_handle_id", "retain_artifacts", "redactions_only", "collection_attempt",
        "collection_request_id", "collection_transfer_id", "collection_error",
        "log_delivery_only", "delivery_attempt",
    }
    if unknown_fields:
        names = ", ".join(sorted(str(field) for field in unknown_fields))
        raise ValueError(f"cleanup payload 包含未知字段: {names}")
    exec_handle_id = str(data.get("exec_handle_id") or "").strip()
    if not exec_handle_id:
        raise ValueError("cleanup payload 缺少 exec_handle_id")
    retain_artifacts = data.get("retain_artifacts", False)
    if not isinstance(retain_artifacts, bool):
        raise ValueError("cleanup payload.retain_artifacts 必须是 bool")
    redactions_only = data.get("redactions_only", False)
    if type(redactions_only) is not bool:
        raise ValueError("cleanup payload.redactions_only 必须是 bool")
    if redactions_only:
        _delete_secret_redactions(plugin, exec_handle_id)
        return {"cleaned": True, "exec_handle_id": exec_handle_id}

    from .services.lifecycle import do_cleanup
    from .services import state_cache

    if data.get("log_delivery_only") is True:
        return _recover_late_docker_logs(plugin,state_cache,exec_handle_id,data.get("delivery_attempt",0))
    deps = _build_lifecycle_deps(plugin, {})
    execution = state_cache.load_exec_state(exec_handle_id)
    collection_error = ""
    collection_failed = False
    # A formal execution is not a post-completion output recovery workspace.
    if execution and str(exec_handle_id).startswith("dispatch-") and not execution.get("gang_id"):
        retain_artifacts=False
    if execution and not execution.get("gang_id") and execution.get("collect_artifacts") is True and execution.get("last_known_state") == "completed":
        attempt = data.get("collection_attempt", 0)
        if type(attempt) is not int or not 0 <= attempt <= 60:
            raise ValueError("collection_attempt 无效")
        state_cache.update_exec_state(exec_handle_id, collection_activity_at=int(time()))
        binding = {"job_id": execution["job_id"], "exec_handle_id": exec_handle_id,
                   "node_uuid": execution["node_uuid"]}
        request_id = None
        transfer_id = None
        collection_error = str(data.get("collection_error") or "")[:500]
        pending = False
        collection_failed = False
        progress = False
        try:
            from .services.guarded_artifact_delivery import collect_batch
            plan = plugin.call_plugin_api("training-core", "training.artifacts.prepare", **binding)
            pending = plan.get("pending") is True
            if plan.get("expired") is True:
                collection_failed = True
                collection_error = "产物收集超时，请检查任务输出目录或对象存储"
            elif plan["files"]:
                transfer_id=plan.get("transfer_id")
                batch=collect_batch(plugin,execution,plan)
                pending=batch["pending"] is True
                progress=batch.get("progress") is True
                if not pending:
                    collection_error=""
                    finish=batch["finish"]
                    if finish.get("failed_required"):
                        collection_failed=True
                        collection_error=("必需产物收集失败："+ "、".join(finish.get("failed_paths") or finish["failed_required"]))[:500]
                else:
                    collection_error=""
            elif not pending:
                collection_error=""
            if plan.get("legacy_unresolved") is True:
                # An old direct upload cannot be converted into a trusted
                # immutable claim. No new direct URL or fallback is issued.
                collection_error="历史直接上传意图待确认"
        except Exception as exc:
            collection_error=f"产物受控收集暂未完成（{type(exc).__name__}）"
            Log.warning(f"[training-runner-docker] guarded artifact collection deferred handle={exec_handle_id} error={type(exc).__name__}")
            pending=True
        if pending and attempt < 60:
            plugin.host_enqueue_task("default", CLEANUP_TASK_TYPE,
                {**data, "collection_attempt": attempt + 1,
                 "collection_request_id": request_id, "collection_transfer_id": transfer_id,
                 "collection_error": collection_error}, delay_seconds=1 if progress else 10,
                idempotency_key=f"runner-docker-collect:{exec_handle_id}:{attempt + 1}")
            return {"cleaned": False, "exec_handle_id": exec_handle_id}
        if pending:
            # Collection failure is final; no later workspace replay or
            # rescan. Guarded partial claims remain durable for tombstone.
            collection_failed = True
            retain_artifacts = False
            if not collection_error:
                collection_error = "产物收集超时，请检查节点工作目录与对象存储"
        try:
            final = plugin.call_plugin_api("training-core", "training.artifacts.cleanup_done", **binding,
                reason=collection_error, finalize_only=True)
            if not final.get("finalized"):
                raise RuntimeError("产物终态尚未确认")
        except Exception as exc:
            Log.warning(f"[training-runner-docker] 产物终态提交失败 error={type(exc).__name__}")
            # Do not reclaim before terminal outcome is persisted. Recovery job
            # rehydrates this durable process-terminal attempt if core is unavailable.
            return {"cleaned": False, "exec_handle_id": exec_handle_id}
    cleaned = do_cleanup(exec_handle_id, retain_artifacts, deps)
    if cleaned and execution and execution.get("gang_id"):
        from .services.gang_network import remove_network_if_empty
        network_deps = _build_lifecycle_deps(plugin, execution["actor_context"])
        member = plugin.call_plugin_api(
            "training-core", "training.runner.execution.get",
            job_id=execution["job_id"], exec_handle_id=exec_handle_id,
        )
        if type(member) is dict and member.get("gang_id") == execution["gang_id"]:
            remove_network_if_empty(network_deps, member["network_owner_node"], execution["gang_id"])
    if cleaned and execution and not execution.get("gang_id") and execution.get("collect_artifacts") is True and (
        not retain_artifacts or collection_failed
    ):
        plugin.call_plugin_api("training-core", "training.artifacts.cleanup_done",
            job_id=execution["job_id"], exec_handle_id=exec_handle_id, node_uuid=execution["node_uuid"],
            reason=collection_error)
    retained=state_cache.load_exec_state(exec_handle_id)
    if retained and retained.get("reliable_log_delivery_pending") is True:
        _enqueue_late_docker_logs(plugin,exec_handle_id,0)
    else:
        _delete_secret_redactions(plugin, exec_handle_id)
    return {"cleaned": cleaned, "exec_handle_id": exec_handle_id}


def _enqueue_late_docker_logs(plugin,handle,attempt):
    """把迟到的可靠日志投递任务入队：30–300 秒退避、有界重试，超时不删除。"""
    # Bounded seven-day recovery, 30–300 sec backoff, no deletion on timeout.
    if type(attempt) is not int or not 0<=attempt<2016:
        Log.warning(f"[training-runner-docker] encrypted late-log retention requires review handle={handle}")
        return
    delay=min(30*(2**min(attempt,4)),300)
    plugin.host_enqueue_task("default",CLEANUP_TASK_TYPE,
       {"exec_handle_id":handle,"log_delivery_only":True,"delivery_attempt":attempt},
       delay_seconds=delay,idempotency_key=f"runner-docker-delivery:{handle}:{attempt}")


def _recover_late_docker_logs(plugin,state_cache,handle,attempt):
    """执行一次迟到日志投递恢复：确认捕获完成并释放节点绑定后清理；未完成则退避重试。"""
    if type(attempt) is not int or not 0<=attempt<2016:
        raise ValueError("invalid late Docker delivery retry")
    execution=state_cache.load_exec_state(handle)
    if not execution or execution.get("reliable_log_delivery_pending") is not True:
        return {"cleaned":False,"exec_handle_id":handle}
    from .services.reliable_log_control import command,capture_state,seal_capture
    try:
        result=command(plugin.host_dispatch_node_action,plugin.host_get_node_operation_result,
                       execution,"follow_status")
        closed,done,_=capture_state(result)
        if closed:
            seal_capture(plugin,execution,result)
        if done:
            # Once the container is gone, follow_stop can discard its exact
            # binding. Resolve a pending artifact/input metadata receipt first.
            if execution.get("artifact_plan_release_pending") is True:
                if execution.get("docker_container_removed") is not True:
                    raise RuntimeError("container cleanup proof pending")
                from .services.guarded_artifact_delivery import release_metadata
                release_metadata(plugin.host_dispatch_node_action,execution)
                state_cache.update_exec_state(handle,artifact_plan_release_pending=False,artifact_plan_released=True)
            released=command(plugin.host_dispatch_node_action,plugin.host_get_node_operation_result,
                             execution,"follow_stop")
            if released.get("released") is True:
                command(plugin.host_dispatch_node_action,plugin.host_get_node_operation_result,
                        execution,"follow_stop")
                _delete_secret_redactions(plugin,handle)
                if execution.get("reliable_log_resources_released") is True:
                    state_cache.delete_exec_state(handle)
                else:
                    state_cache.update_exec_state(handle,reliable_log_delivery_pending=False,
                                                  reliable_log_capture_released=True)
                return {"cleaned":True,"exec_handle_id":handle}
    except Exception as exc:
        Log.warning(f"[training-runner-docker] reliable late log retry deferred handle={handle} error={type(exc).__name__}")
    _enqueue_late_docker_logs(plugin,handle,attempt+1)
    return {"cleaned":False,"exec_handle_id":handle}


def recover_artifact_cleanup(plugin, payload: Mapping[str, object]) -> dict:
    """恢复产物清理：从 training-core 拉取待回收项，重建执行缓存并派发清理任务。"""
    if payload:
        raise ValueError("产物清理恢复参数无效")
    from .services import state_cache

    result = plugin.call_plugin_api("training-core", "training.artifacts.recover")
    count = 0
    for item in result["items"]:
        handle = item["exec_handle_id"]
        cached = state_cache.load_exec_state(handle)
        if cached is not None:
            if not item.get("process_terminal") or int(time()) - int(cached.get("collection_activity_at") or 0) < 90:
                continue
            if cached.get("last_known_state") != "completed" and not cached.get("terminal_delivery_pending"):
                continue
        state_cache.save_exec_state(handle, {
            **(cached or {}), "collection_activity_at": int(time()),
            "handle_id": handle, "job_id": item["job_id"], "project_id": item["project_id"],
            "node_uuid": item["node_uuid"], "container_id": item["resource_id"],
            "last_known_state": item["state"], "actor_context": item["actor_context"], "collect_artifacts": True,
        })
        try:
            plugin.host_enqueue_task("default", CLEANUP_TASK_TYPE,
                {"exec_handle_id": handle, "retain_artifacts": False},
                idempotency_key=f"runner-docker-artifact-recovery:{handle}:{int(time()) // 30}",
                coalesce_key="artifact-recovery:" + hashlib.sha256(handle.encode("utf-8")).hexdigest())
        except Exception:
            state_cache.delete_exec_state(handle)
            raise
        count += 1
    return {"recovered": count}


def _coerce_payload(event_payload) -> dict:
    """把事件载荷统一为字典：映射直接用，事件对象取 .data，其余返回空字典。"""
    if isinstance(event_payload, Mapping):
        return dict(event_payload)
    data = event_payload.data
    if isinstance(data, Mapping):
        return dict(data)
    return {}


_SECRET_REDACTIONS: dict[str, tuple[bytes, ...]] = {}
_LOG_REDACTORS: dict[str, object] = {}
_LOG_RESUME_PENDING: set[str] = set()


def _inject_secret_env_vars(plugin, job_spec_payload: Mapping) -> tuple[dict, tuple[str, ...]]:
    """解析任务 Secret 引用并把明文值注入 env_vars，返回 (规约, 需脱敏值元组)。"""
    payload = dict(job_spec_payload or {})
    refs = payload.get("secret_refs") or ()
    bindings = payload.get("secret_bindings") or ()
    if not refs and not bindings:
        return payload, ()
    job_id = str(payload.get("job_id") or "").strip()
    if not job_id:
        raise ValueError("secret_refs 需要 job_id")
    result = plugin.call_plugin_api(
        "training-core",
        "training.secrets.resolve_for_job",
        job_id,
    )
    items = result.get("items") if isinstance(result, Mapping) else None
    if not isinstance(items, list):
        raise ValueError("Secret 解析结果格式错误")

    env_vars_raw = payload.get("env_vars") or ()
    env_vars = [
        (str(kv[0]), str(kv[1]))
        for kv in env_vars_raw
        if isinstance(kv, (list, tuple)) and len(kv) == 2
    ]
    existing_keys = {key for key, _value in env_vars}
    redaction_values = []
    for item in items:
        if not isinstance(item, Mapping):
            raise ValueError("Secret 解析项格式错误")
        name = str(item.get("env_name") or item.get("name") or "").strip()
        value = item.get("value")
        if not name or not isinstance(value, str):
            raise ValueError("Secret 解析项缺少 name/value")
        if name in existing_keys:
            raise ValueError(f"Secret 环境变量与 env_vars 冲突: {name}")
        env_vars.append((name, value))
        existing_keys.add(name)
        redaction_values.append(value)
    payload["env_vars"] = tuple(env_vars)
    return payload, tuple(redaction_values)


def _inject_tracking_env_vars(
    plugin,
    job_spec_payload: Mapping,
    *,
    runner_kind: str,
    runner_exec_handle: str = "",
    node_uuid: str = "",
    attempt_generation: int | None = None,
) -> tuple[dict, tuple[str, ...]]:
    """为训练进程注入 Tracking Run 环境变量。"""
    from .services.docker_spec import (
        ENV_ATTEMPT_ID_KEY,
        ENV_RUN_ID_KEY,
        ENV_TRACKING_TOKEN_KEY,
        ENV_TRACKING_URI_KEY,
        INTERNAL_SYSTEM_ENV_VARS_KEY,
    )

    payload = dict(job_spec_payload or {})
    job_id = str(payload.get("job_id") or "").strip()
    if not job_id:
        raise ValueError("tracking run 需要 job_id")

    binding = {} if attempt_generation is None else {
        "runner_exec_handle": runner_exec_handle, "node_uuid": node_uuid,
        "project_id": str(payload.get("project_id") or ""),
        "attempt_generation": attempt_generation,
    }
    result = plugin.call_plugin_api(
        "training-core",
        "training.tracking.start_run_for_job",
        job_id,
        runner_kind=runner_kind,
        framework=_tracking_framework(payload),
        name=f"{runner_kind}:{job_id}",
        issue_token=True,
        **binding,
    )
    if not isinstance(result, Mapping):
        raise ValueError("TrackingRun 创建结果格式错误")

    run_id = str(result.get("id") or "").strip()
    attempt = result.get("attempt") if isinstance(result.get("attempt"), Mapping) else {}
    attempt_id = str(attempt.get("id") or "").strip()
    token_payload = result.get("tracking_token") if isinstance(result.get("tracking_token"), Mapping) else {}
    token = str(token_payload.get("token") or "").strip()
    if not run_id or not attempt_id or not token:
        raise ValueError("TrackingRun 创建结果缺少 run/attempt/token")

    system_env = []
    tracking_uri = _resolve_tracking_uri(plugin)
    if tracking_uri:
        system_env.append((ENV_TRACKING_URI_KEY, tracking_uri))
    else:
        Log.warning(
            f"[{plugin.plugin_id}] tracking_uri 未配置；训练进程需自行提供 SM_TRACKING_URI"
        )
    system_env.extend((
        (ENV_RUN_ID_KEY, run_id),
        (ENV_ATTEMPT_ID_KEY, attempt_id),
        (ENV_TRACKING_TOKEN_KEY, token),
    ))

    env_spec = dict(payload.get("env_preset_version_spec") or {})
    env_spec[INTERNAL_SYSTEM_ENV_VARS_KEY] = tuple(system_env)
    payload["env_preset_version_spec"] = env_spec
    return payload, (token,)


def _inject_code_snapshot_ref(plugin, job_spec_payload: Mapping) -> tuple[dict, tuple[str, ...]]:
    """为 Docker Runner 换取代码快照的短期下载地址。"""
    payload = dict(job_spec_payload or {})
    raw_ref = payload.get('code_repo_ref') or {}
    if not isinstance(raw_ref, Mapping) or not raw_ref:
        return payload, ()
    snapshot_id = str(raw_ref.get('snapshot_id') or '').strip()
    if not snapshot_id:
        raise ValueError('code_repo_ref 缺少 snapshot_id')
    result = plugin.call_plugin_api(
        'training-core',
        'training.code_snapshot.resolve_for_runner',
        snapshot_id,
    )
    if not isinstance(result, Mapping):
        raise ValueError('代码快照下载描述格式错误')
    resolved = {str(key): str(value) for key, value in result.items()}
    download_url = str(resolved.get('presigned_url') or '').strip()
    if not download_url:
        raise ValueError('代码快照下载描述缺少 presigned_url')
    payload['code_repo_ref'] = resolved
    return payload, (download_url,)


def _tracking_framework(job_spec_payload: Mapping) -> str:
    """从任务规约中提取训练框架名称。"""
    env_spec = job_spec_payload.get("env_preset_version_spec") or {}
    if isinstance(env_spec, Mapping):
        for key in ("training_framework", "framework", "kind"):
            value = str(env_spec.get(key) or "").strip()
            if value:
                return value[:64]
    repro = job_spec_payload.get("repro_bundle") or {}
    if isinstance(repro, Mapping):
        value = str(repro.get("framework") or "").strip()
        if value:
            return value[:64]
    return ""


def _resolve_tracking_uri(plugin) -> str:
    """读取训练 SDK 可访问的 tracking 根地址。"""
    getter = plugin.get_setting
    if not callable(getter):
        return ""
    for key in ("tracking_uri", "panel_base_url", "public_base_url"):
        try:
            raw = getter(key, "")
        except Exception as exc:
            Log.warning(f"[{plugin.plugin_id}] 读取 {key} 设置失败: {exc}")
            continue
        value = str(raw or "").strip().rstrip("/")
        if not value:
            continue
        if not (value.startswith("http://") or value.startswith("https://")):
            Log.warning(f"[{plugin.plugin_id}] tracking_uri 不是 HTTP(S) URL，已忽略")
            continue
        return value
    return ""


def _register_secret_redactions(handle_id: str, values) -> None:
    """把脱敏值与日志脱敏器登记到内存注册表；handle 为空时跳过。"""
    needles = tuple(
        str(value).encode("utf-8")
        for value in (values or ())
        if isinstance(value, str) and value
    )
    if handle_id:
        from .services.log_redactor import LogRedactor
        _SECRET_REDACTIONS[str(handle_id)] = needles
        _LOG_REDACTORS[str(handle_id)] = LogRedactor(needles)


def _persist_secret_redactions(plugin, handle_id: str, values) -> None:
    """持久化脱敏上下文并同步登记内存脱敏器。"""
    from .services.log_redaction_context import store
    normalized = store(plugin, handle_id, values)
    _register_secret_redactions(handle_id, normalized)


def _restore_secret_redactions(plugin, handle_id: str) -> bool:
    """恢复 handle 的脱敏上下文；可重试错误向上抛出，其余失败返回 False。"""
    if handle_id in _SECRET_REDACTIONS:
        return True
    from .services.log_redaction_context import restore
    try:
        _register_secret_redactions(handle_id, restore(plugin, handle_id))
    except Exception as exc:
        from src.plugin_sdk.errors import PluginError
        if isinstance(exc, PluginError) and exc.retryable:
            raise
        Log.warning(f"[{plugin.plugin_id}] log redaction context unavailable handle={handle_id} error={type(exc).__name__}")
        return False
    return True


def _delete_secret_redactions(plugin, handle_id: str) -> None:
    """删除持久化脱敏上下文并清除内存登记；清理不可用时抛 PluginUnavailableError。"""
    from .services.log_redaction_context import delete
    try:
        delete(plugin, handle_id)
    except Exception:
        from src.plugin_sdk.errors import PluginUnavailableError
        raise PluginUnavailableError('日志脱敏上下文清理暂不可用', retry_after=10) from None
    _drop_secret_redactions(handle_id)


def _cleanup_compensated_redactions(plugin, handle_id: str) -> None:
    """资源已补偿时独立重试脱敏上下文清理。"""
    try:
        _delete_secret_redactions(plugin, handle_id)
    except Exception:
        try:
            plugin.host_enqueue_task("default", CLEANUP_TASK_TYPE,
                {"exec_handle_id": handle_id, "redactions_only": True},
                idempotency_key="redaction-cleanup:" + handle_id)
        except Exception:
            Log.error(f"[{plugin.plugin_id}] redaction cleanup deferred until expiry handle={handle_id}")
    finally:
        _drop_secret_redactions(handle_id)


def _drop_secret_redactions(handle_id: str) -> None:
    """从内存注册表移除 handle 的脱敏值、脱敏器与日志恢复标记。"""
    if handle_id:
        _SECRET_REDACTIONS.pop(str(handle_id), None)
        _LOG_REDACTORS.pop(str(handle_id), None)
        _LOG_RESUME_PENDING.discard(str(handle_id))


def _redact_for_handle(handle_id: str, data: bytes) -> bytes:
    """用 handle 登记的脱敏器对字节数据做脱敏。"""
    return _LOG_REDACTORS[str(handle_id)].redact(_as_bytes(data))


def _coerce_dtos(job_spec_payload: Mapping, alloc_payload: Mapping):
    """把任务规约与 GPU 分配原始映射转换为类型化 DTO（含分布式主节点地址校验）。"""
    from src.plugin_sdk.workload import (
        GpuAllocationForRunner,
        JobSpecForRunner,
        NodeGpuAssignment,
        RendezvousSpec,
        ServiceEndpointForRunner,
        SecretEnvBindingForRunner,
    )

    assignments_raw = alloc_payload.get("assignments") or ()
    assignments = []
    for a in assignments_raw:
        if not isinstance(a, Mapping):
            raise ValueError("allocation.assignments 元素必须是 mapping")
        rendezvous = RendezvousSpec(**a["rendezvous"]) if a.get("rendezvous") else None
        if rendezvous is not None and rendezvous.master_addr != f"sm-training-{rendezvous.gang_id}-0":
            raise ValueError("分布式任务的主节点地址与任务网络不匹配")
        assignments.append(NodeGpuAssignment(
            node_uuid=str(a.get("node_uuid") or ""),
            gpu_indices=tuple(int(i) for i in (a.get("gpu_indices") or ())),
            rendezvous=rendezvous,
        ))
    allocation = GpuAllocationForRunner(
        job_id=str(alloc_payload.get("job_id") or ""),
        assignments=tuple(assignments),
    )

    env_vars_raw = job_spec_payload.get("env_vars") or ()
    env_vars = tuple(
        (str(kv[0]), str(kv[1]))
        for kv in env_vars_raw
        if isinstance(kv, (list, tuple)) and len(kv) == 2
    )

    job_spec = JobSpecForRunner(
        job_id=str(job_spec_payload.get("job_id") or ""),
        project_id=str(job_spec_payload.get("project_id") or ""),
        env_preset_version_spec=dict(job_spec_payload.get("env_preset_version_spec") or {}),
        entrypoint=str(job_spec_payload.get("entrypoint") or "/bin/true"),
        args=tuple(str(a) for a in (job_spec_payload.get("args") or ())),
        env_vars=env_vars,
        working_dir=str(job_spec_payload.get("working_dir") or "/"),
        timeout_seconds=int(
            job_spec_payload.get("timeout_seconds")
            if job_spec_payload.get("timeout_seconds") is not None
            else 3600
        ),
        repro_bundle=dict(job_spec_payload.get("repro_bundle") or {}),
        dataset_version_refs=tuple(
            dict(r) for r in (job_spec_payload.get("dataset_version_refs") or ())
        ),
        secret_refs=tuple(str(ref) for ref in (job_spec_payload.get("secret_refs") or ())),
        secret_bindings=tuple(
            SecretEnvBindingForRunner(
                env_name=str(binding.get('env_name') or ''),
                secret_ref=str(binding.get('secret_ref') or ''),
            )
            for binding in (job_spec_payload.get('secret_bindings') or ())
            if isinstance(binding, Mapping)
        ),
        code_repo_ref={
            str(key): str(value)
            for key, value in dict(job_spec_payload.get('code_repo_ref') or {}).items()
        },
        service_endpoints=tuple(
            ServiceEndpointForRunner(
                name=str(endpoint.get('name') or ''),
                protocol=str(endpoint.get('protocol') or ''),
                container_port=int(endpoint.get('container_port') or 0),
                base_path=str(endpoint.get('base_path') or '/'),
            )
            for endpoint in (job_spec_payload.get('service_endpoints') or ())
            if isinstance(endpoint, Mapping)
        ),
        submitted_by_user_id=int(job_spec_payload.get('submitted_by_user_id') or 0),
    )
    return job_spec, allocation


def _publish_failure(plugin, job_id: str, reason: str) -> None:
    """尽力发布 runner.exec.state_changed 失败事件；发布失败只记日志。"""
    try:
        plugin.publish_event("runner.exec.state_changed", {
            "handle_id": "",
            "job_id": job_id,
            "runner_kind": "docker",
            "state": "failed",
            "exit_code": -1,
            "error": reason[:500],
            "failure_type": "infrastructure",
            "failure_reason": reason[:500],
            "ts": _now_ms(),
        })
    except Exception as exc:
        Log.warning(f"[training-runner-docker] publish failure event failed job={job_id}: {exc}")


def _now_ms() -> int:
    """返回当前墙钟毫秒。"""
    import time as _t
    return int(_t.time() * 1000)


def _as_bytes(value) -> bytes:
    """把 None/bytes/str 统一转换为 bytes；其它类型返回空字节。"""
    if value is None:
        return b""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8", errors="replace")
    return b""


def _unwrap_docker_data(result) -> dict:
    """从 Node Docker 结果信封中取出原生 data 对象；无信封时返回原映射。"""
    if not isinstance(result, Mapping):
        return {}
    data = result.get("data")
    if isinstance(data, Mapping):
        return dict(data)
    return dict(result)


_DUAL_LOG_BASE64_FIELDS = frozenset({
    "stdout_base64",
    "stderr_base64",
    "stdout_has_more",
    "stderr_has_more",
})


def _is_docker_log_payload(source: Mapping) -> bool:
    """判断映射是否已是 Node 返回的日志载荷而非 RPC 信封。"""
    return any(
        key in source
        for key in ("stdout_base64", "stderr_base64", "stdout", "stderr")
    )


def _decode_dual_stream_base64(source: Mapping) -> dict:
    """解码 Node 双流 base64 分页形态。"""
    if set(source) != _DUAL_LOG_BASE64_FIELDS:
        raise ValueError("Docker 日志双流 base64 字段集合非法")
    if type(source["stdout_has_more"]) is not bool or type(source["stderr_has_more"]) is not bool:
        raise ValueError("Docker 日志分页状态非法")
    try:
        decoded = {
            stream: base64.b64decode(source[stream + "_base64"], validate=True)
            for stream in ("stdout", "stderr")
        }
    except (TypeError, ValueError):
        raise ValueError("Docker 日志字节响应非法") from None
    return {
        **decoded,
        "has_more": source["stdout_has_more"] or source["stderr_has_more"],
    }


def _decode_dual_stream_text(source: Mapping) -> dict:
    """解码 Node 双流 utf-8 形态；该形态不截断，因此没有更多分页。"""
    if set(source) - {"stdout", "stderr"}:
        raise ValueError("Docker 日志文本响应包含未知字段")
    values = {}
    for stream in ("stdout", "stderr"):
        value = source.get(stream, "")
        if not isinstance(value, (str, bytes, bytearray)):
            raise ValueError("Docker 日志文本响应字段类型非法")
        values[stream] = _as_bytes(value)
    return {**values, "has_more": False}


def _unwrap_docker_logs(result) -> dict:
    """解析 Node 真实 Docker 日志回包的四种形态。

    Node 的 ``_container_log_delta`` 只会返回双流 base64（四字段）、双流
    utf-8（``stdout``/``stderr``）或单流裸字符串三种载荷；外层再包一层
    ``DockerResultResponse``（``{request_id, ok, data}``）。runner 固定请求
    双流 base64，其余形态仅用于兼容单流回退，不能静默猜测流归属。
    """
    source = result
    if isinstance(source, Mapping) and not _is_docker_log_payload(source):
        nested = source.get("data")
        if isinstance(nested, (Mapping, str, bytes, bytearray)):
            source = nested
    if isinstance(source, Mapping):
        if "stdout_base64" in source or "stderr_base64" in source:
            return _decode_dual_stream_base64(source)
        if "stdout" in source or "stderr" in source:
            return _decode_dual_stream_text(source)
        raise ValueError(f"节点返回了不支持的 Docker 日志响应: {repr(result)[:400]}")
    if isinstance(source, str):
        try:
            decoded = base64.b64decode(source, validate=True)
        except (ValueError, TypeError):
            raise ValueError("Docker 日志单流响应不是合法 base64") from None
        return {"stdout": decoded, "stderr": b"", "has_more": False}
    if isinstance(source, (bytes, bytearray)):
        return {"stdout": bytes(source), "stderr": b"", "has_more": False}
    raise ValueError(f"Docker 日志响应必须是对象或单流字符串，实际为 {type(source).__name__}")


def _lookup_exec_handle_by_job_id(job_id: str) -> str:
    """从 active set 查找匹配 job_id 的 exec_handle_id。"""
    if not job_id:
        return ""
    from .services import state_cache
    from .services.monitor import list_active_execs
    for handle_id in list_active_execs():
        exec_state = state_cache.load_exec_state(handle_id)
        if exec_state and str(exec_state.get("job_id") or "") == job_id:
            return handle_id
    return ""


def _flush_log_to_s3(plugin, job_id: str, stream: str, offset: int, data: bytes, *, exec_handle_id: str) -> str:
    """经 training-core API 持久化日志分块，并发布 log_chunk 事件。"""
    digest = hashlib.sha256(data).hexdigest()
    object_key = f"jobs/{job_id}/executions/{exec_handle_id}/logs/{stream}/{digest}/{offset:020d}.bin"
    result = plugin.call_plugin_api(
        "training-core",
        "training.logs.store_chunk",
        job_id,
        stream=stream,
        offset=offset,
        data_base64=base64.b64encode(bytes(data)).decode("ascii"),
        exec_handle_id=exec_handle_id,
    )
    stored_key = str(result.get("object_key") or "") if isinstance(result, Mapping) else ""
    if stored_key != object_key:
        raise RuntimeError("training.logs.store_chunk 返回了不匹配的 object_key")
    realtime_pusher = plugin.host_push_realtime_event
    if callable(realtime_pusher):
        try:
            realtime_pusher(
                f"jobs/{job_id}/{stream}",
                "log",
                {"text": bytes(data).decode("utf-8", errors="replace"), "offset": offset},
                seq=offset,
            )
        except Exception as exc:
            Log.warning(f"[training-runner-docker] realtime log push failed: {exc}")
    try:
        plugin.publish_event("runner.exec.log_chunk", {
            "job_id": job_id,
            "stream": stream,
            "offset": offset,
            "byte_size": len(data),
            "lines_count": _line_count(data),
            "metrics": _extract_json_metrics(data) if stream == "stdout" else [],
            "s3_key": object_key,
            "runner_plugin_id": str(plugin.plugin_id or ""),
            "ts": _now_ms(),
        })
    except Exception as exc:
        Log.warning(f"[training-runner-docker] log_chunk publish failed: {exc}")
    # 日志刷盘审计：只记 job/stream/offset/字节数（分块指纹），不落日志正文。
    audit_writer = _build_audit_writer(plugin, {})
    if audit_writer is not None:
        audit_writer(
            "runner.docker.log_flushed",
            "TrainingRunnerDocker",
            f"job={job_id} handle={exec_handle_id} stream={stream} offset={offset} bytes={len(data)}",
        )
    return object_key


_RESERVED_METRIC_KEYS = frozenset({
    "step",
    "global_step",
    "iteration",
    "iter",
    "i",
    "epoch",
    "e",
    "timestamp",
    "time",
    "ts",
    "wall_time",
    "metrics",
    "metric",
    "value",
    "event",
})
_METRIC_EVENT_TYPES = frozenset({"step", "metric", "metrics", "train_step", "eval_step"})


def _line_count(data: bytes) -> int:
    """统计字节流的行数；末行无换行符时也计一行。"""
    payload = bytes(data or b"")
    if not payload:
        return 0
    return payload.count(b"\n") + (0 if payload.endswith(b"\n") else 1)


def _metric_step(record: Mapping) -> int:
    """按常见键名顺序提取步数（负值归零）；全部缺失时返回 0。"""
    for key in ("step", "global_step", "iteration", "iter", "i", "epoch"):
        try:
            return max(int(record[key]), 0)
        except (KeyError, TypeError, ValueError):
            continue
    return 0


def _scalar_metric_value(value):
    """把值规范化为标量指标；bool 与非有限 float 返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return None


def _metric_items(record: Mapping):
    """从日志记录提取指标键值对：支持 metrics 映射、单指标对象或扁平键值（排除保留键）。"""
    metrics = record.get("metrics")
    if isinstance(metrics, Mapping):
        return metrics.items()
    if record.get("metric") not in (None, "") and "value" in record:
        return ((record.get("metric"), record.get("value")),)
    event_type = str(record.get("e") or record.get("event") or "").strip().lower()
    if event_type and event_type not in _METRIC_EVENT_TYPES:
        return ()
    return (
        (key, value)
        for key, value in record.items()
        if str(key) not in _RESERVED_METRIC_KEYS
    )


def _extract_json_metrics(data: bytes) -> list[dict]:
    """从 stdout 字节流提取 JSON 行指标，输出 {step, name, value} 列表；非法行跳过。"""
    payload = bytes(data or b"")
    if not payload:
        return []
    rows: list[dict] = []
    for line in payload.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, Mapping):
            continue
        step = _metric_step(record)
        for raw_name, raw_value in _metric_items(record):
            value = _scalar_metric_value(raw_value)
            name = str(raw_name or "").strip()[:100]
            if name and value is not None:
                rows.append({"step": step, "name": name, "value": value})
    return rows


__all__ = [
    "handle_scheduler_job_dispatched",
    "handle_scheduler_job_cancel_requested",
    "monitor_tick_handler",
    "configure_event_handlers",
    "reset_event_handlers",
    "configure_start_monitor",
    "reset_start_monitor",
]
