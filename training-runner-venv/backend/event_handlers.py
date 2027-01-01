"""event_handlers — venv runner 的调度器事件订阅与 worker 处理器。"""
from __future__ import annotations

from src.plugin_sdk.optional_member import read_optional_member
import base64
import hashlib
import json
import math
import re
from time import time
import uuid
from typing import Any, Callable, Mapping

from src.plugin_sdk import Log


ACTIVE_RECOVERY_PAGE_SIZE = 500
ACTIVE_RECOVERY_MAX_PAGES = 100
CLEANUP_TASK_TYPE = "training_runner_venv.cleanup"


def _default_build_lifecycle_deps(plugin, actor_context: dict):
    """把插件宿主能力绑定为 LifecycleDeps（默认实现，可经 seam 替换）。"""
    from .services.lifecycle import LifecycleDeps

    return LifecycleDeps(
        actor_context=dict(actor_context or {}),
        execute_command_on_node=plugin.host_execute_command_on_node,
        get_node_operation_result=plugin.host_get_node_operation_result,
        publish_event=plugin.publish_event,
        dispatch_node_action=plugin.host_dispatch_node_action,
        presign_requirements=_build_requirements_presigner(plugin),
        publish_preparation_log=lambda job_id, handle_id, stream, offset, text:
            _store_preparation_log(plugin, job_id, handle_id, stream, offset, text),
        check_cancellation=lambda job_id, handle_id, generation, node_uuid:
            _check_dispatch_cancellation(plugin, job_id, handle_id, generation, node_uuid),
        publish_cancellation_receipt=read_optional_member(plugin, lambda member: member.publish_event_strict, None),
        reliable_output_enabled=lambda job,handle,node: _reliable_output_enabled(plugin,job,handle,node),
        open_reliable_output=lambda job,handle,node: _open_reliable_output(plugin,job,handle,node),
        seal_cleanup_output=lambda job,handle,node,proof: _seal_cleanup_output(plugin,job,handle,node,proof),
        open_realtime_stream=_build_sse_stream_opener(plugin),
        close_realtime_stream=plugin.host_close_realtime_stream,
        # 采样是增强能力；缺失配置时由策略层判定为不可用。
        enable_gpu_sampling=plugin.host_enable_per_process_gpu,
        disable_gpu_sampling=plugin.host_disable_per_process_gpu,
        read_gpu_sampling=plugin.host_get_per_process_gpu_config,
    )


def _seal_cleanup_output(plugin,job,handle,node,proof):
    """清理阶段向 Core 提交可靠输出的最终封章并核验回执。"""
    no_capture=proof.get("output_no_capture") is True
    result=plugin.call_plugin_api("training-core","training.logs.seal_output",job,
        exec_handle_id=handle,node_uuid=node,final_sequence=proof["output_final_seq"],
        ack_sequence=proof["output_ack_seq"],capture_incomplete=proof["output_capture_incomplete"],no_capture=no_capture)
    if (not isinstance(result,Mapping) or result.get("final_sequence")!=proof["output_final_seq"]
            or not (result.get("sealed") is True or no_capture and result.get("not_opened") is True)):
        raise RuntimeError("durable signed output cleanup seal unconfirmed")


def _open_reliable_output(plugin,job,handle,node):
    """向 Core 登记可靠输出意图并核验 opened 回执（游标非空、序号为 0）。"""
    receipt=plugin.call_plugin_api("training-core","training.logs.open_reliable_output",job,
        exec_handle_id=handle,node_uuid=node)
    if (not isinstance(receipt,Mapping) or receipt.get("opened") is not True
            or receipt.get("job_id")!=job or receipt.get("exec_handle_id")!=handle or receipt.get("node_uuid")!=node
            or type(receipt.get("cursor_id")) is not str or not receipt["cursor_id"]
            or type(receipt.get("next_sequence")) is not int or receipt["next_sequence"]!=0):
        raise RuntimeError("durable reliable output intent proof invalid")


def _reliable_output_enabled(plugin,job,handle,node):
    """判断任务是否启用可靠输出：仅接受恰好一个权威节点+句柄的派发。

    Gang/多节点兼容场景沿用既有日志路径，返回 False；派发绑定与
    Core 投影不一致时报错。

    Raises:
        RuntimeError: 任务快照不可用或派发绑定不匹配时。
    """
    snapshot=plugin.call_plugin_api("training-core","training.job.get",
        actor_context={"user_id":0,"service_caller_plugin_id":"training-runner-venv"},job_id=job,include_dataset_refs=False)
    if type(snapshot) is not dict or str(snapshot.get("id") or "")!=job:
        raise RuntimeError("reliable output dispatch identity unavailable")
    assigned=tuple(str(value) for value in (snapshot.get("assigned_node_uuids") or snapshot.get("assigned_node_uuids_json") or ()))
    # Gang/多节点兼容沿用既有日志路径；新回执只接受恰好一个权威
    # 节点+句柄。
    if len(assigned)>1:
        return False
    if assigned!=(node,) or snapshot.get("runner_exec_handle")!=handle:
        raise RuntimeError("reliable output dispatch binding mismatch")
    return True


def _check_dispatch_cancellation(plugin, job_id: str, handle_id: str, generation: int, node_uuid: str) -> bool:
    """核验 Core 的持久取消投影与当前派发绑定是否一致。

    cancel_requested 为真时要求取消尝试的句柄/代际/节点与入参完全
    一致；否则要求当前执行句柄与节点归属匹配。

    Args:
        plugin: 插件服务对象。
        job_id: 任务 ID。
        handle_id: 执行句柄 ID。
        generation: 尝试代际。
        node_uuid: 节点 UUID。

    Returns:
        取消请求已持久挂起时返回 True，否则 False。

    Raises:
        RuntimeError: 取消投影不可用、尝试身份不匹配或派发绑定不符时。
    """
    snapshot = plugin.call_plugin_api(
        "training-core", "training.job.get",
        actor_context={"user_id": 0, "service_caller_plugin_id": "training-runner-venv"},
        job_id=job_id, include_dataset_refs=False,
    )
    if type(snapshot) is not dict or str(snapshot.get("id") or "") != job_id or type(snapshot.get("cancel_requested")) is not bool:
        raise RuntimeError("durable job cancellation projection unavailable")
    if snapshot["cancel_requested"]:
        if (snapshot.get("cancel_attempt_id") != handle_id
                or snapshot.get("cancel_attempt_generation") != generation
                or snapshot.get("cancel_node_uuid") != node_uuid):
            raise RuntimeError("durable cancellation attempt identity mismatch")
        return True
    if snapshot.get("runner_exec_handle") != handle_id or node_uuid not in (snapshot.get("assigned_node_uuids") or snapshot.get("assigned_node_uuids_json") or ()):
        raise RuntimeError("current dispatch binding mismatch")
    return False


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
_on_exec_launched = None


def configure_event_handlers(build_lifecycle_deps=None) -> None:
    """测试 seam：注入自定义 LifecycleDeps 构建器；None 恢复默认。"""
    global _build_lifecycle_deps
    if build_lifecycle_deps is not None:
        _build_lifecycle_deps = build_lifecycle_deps


def reset_event_handlers() -> None:
    """恢复默认事件处理器构建器（测试收尾用）。"""
    global _build_lifecycle_deps
    _build_lifecycle_deps = _default_build_lifecycle_deps


def configure_start_monitor(start_monitor=None) -> None:
    """测试 seam：注入 launch 后回调（生产使用 active set / monitor tick）。"""
    global _on_exec_launched
    _on_exec_launched = start_monitor


def reset_start_monitor() -> None:
    """清空 launch 后回调（测试收尾用）。"""
    global _on_exec_launched
    _on_exec_launched = None


def handle_scheduler_job_dispatched(plugin, event_payload: Any) -> None:
    """处理调度器派发事件：注入密钥/Tracking 变量后 prepare + launch。

    仅处理 runner_kind=venv 且指向本插件的事件；DTO 校验失败或启动
    失败时发布 failed 状态事件，确定性失败路径尽力清理脱敏上下文并
    入队清理任务。

    Args:
        plugin: 插件服务对象。
        event_payload: 调度器派发事件载荷。
    """
    data = _coerce_payload(event_payload)
    runner_kind = str(data.get("runner_kind") or "").strip().lower()
    if runner_kind != "venv":
        return
    runner_plugin_id = str(data.get("runner_plugin_id") or "").strip()
    if runner_plugin_id and runner_plugin_id != plugin.plugin_id:
        Log.debug(f"[{plugin.plugin_id}] dispatched event 指向 plugin_id={runner_plugin_id!r}; 跳过")
        return

    job_spec_payload = data.get("job_spec") or {}
    alloc_payload = data.get("allocation") or {}
    actor = data.get("actor_context") or {}
    if not isinstance(job_spec_payload, Mapping) or not isinstance(alloc_payload, Mapping):
        Log.warning(f"[{plugin.plugin_id}] dispatched event payload 字段缺失/非 mapping; 忽略")
        return
    try:
        job_spec_payload, secret_redactions = _inject_secret_env_vars(plugin, job_spec_payload)
        job_spec_payload, tracking_redactions = _inject_tracking_env_vars(
            plugin,
            job_spec_payload,
            runner_kind="venv",
        )
        redaction_values = tuple(secret_redactions) + tuple(tracking_redactions)
        job_spec, allocation = _coerce_dtos(job_spec_payload, alloc_payload)
    except Exception as exc:
        Log.error(f"[{plugin.plugin_id}] dispatched event DTO 校验失败 error={type(exc).__name__}")
        _publish_failure(plugin, job_spec_payload.get("job_id") or "", str(exc))
        return

    deps = _build_lifecycle_deps(plugin, actor)
    prepared_log_handles = []

    def persist_log_context(handle):
        """launch 前持久化脱敏上下文并记录句柄用于失败回滚。"""
        prepared_log_handles.append(handle)
        _persist_secret_redactions(plugin, handle, redaction_values)

    try:
        from .services.lifecycle import VenvDispatchUncertainError, do_launch, do_prepare
        prep = do_prepare(job_spec, allocation, deps)
        exec_handle = do_launch(prep.handle_id, deps,
            before_launch=persist_log_context)
    except Exception as exc:
        if not isinstance(exc, VenvDispatchUncertainError):
            for handle in prepared_log_handles:
                try:
                    _delete_secret_redactions(plugin, handle)
                except Exception:
                    plugin.host_enqueue_task("plugin-cleanup", CLEANUP_TASK_TYPE,
                        {"exec_handle_id": handle, "redactions_only": True},
                        idempotency_key="redaction-cleanup:" + handle)
        Log.error(f"[{plugin.plugin_id}] launch failed job_id={job_spec.job_id} error={type(exc).__name__}")
        _publish_failure(plugin, job_spec.job_id, "任务启动失败")
        return

    if _on_exec_launched is not None:
        try:
            _on_exec_launched(plugin, exec_handle, job_spec.job_id, actor)
        except Exception as exc:
            Log.warning(f"[{plugin.plugin_id}] exec-launched callback failed: {exc}")


def handle_scheduler_job_cancel_requested(plugin, event_payload: Any) -> None:
    """处理调度器取消请求事件。

    携带 queue_entry_version/dispatch_id 的预处理尝试取消走 Core 可信
    事件 + 持久取消核验路径（cancel_proven_attempt）；其余按 job_id/
    exec_handle 定位活跃执行并发送 TERM。

    Args:
        plugin: 插件服务对象。
        event_payload: 取消请求事件载荷。

    Raises:
        PermissionError: 预处理尝试取消事件来源不可信时。
        ValueError: 取消身份缺失或与持久状态不匹配时。
    """
    data = _coerce_payload(event_payload)
    runner_kind = str(data.get("runner_kind") or "").strip().lower()
    if runner_kind and runner_kind != "venv":
        return
    job_id = str(data.get("job_id") or "").strip()
    exec_handle_id = str(data.get("exec_handle") or "").strip()
    if "queue_entry_version" in data or "dispatch_id" in data:
        from src.plugin_sdk.events import PluginEvent
        from .services.lifecycle import cancel_proven_attempt
        from .services import state_cache

        if not isinstance(event_payload, PluginEvent) or event_payload.source_plugin != "training-core":
            raise PermissionError("untrusted prepared-attempt cancellation event")
        dispatch_id, generation = data.get("dispatch_id"), data.get("queue_entry_version")
        node_uuid = str(data.get("node_uuid") or "")
        if (type(dispatch_id) is not str or exec_handle_id != f"dispatch-{dispatch_id}"
                or type(generation) is not int or not job_id or not node_uuid):
            raise ValueError("prepared-attempt cancellation identity missing")
        persisted = state_cache.load_prep_state(exec_handle_id) or state_cache.load_exec_state(exec_handle_id)
        if persisted is not None and (str(persisted.get("job_id") or "") != job_id
                or persisted.get("node_uuid") != node_uuid or persisted.get("attempt_generation") != generation):
            raise ValueError("prepared-attempt state does not match cancellation")
        actor = dict((persisted or {}).get("actor_context") or data.get("actor_context") or {})
        deps = _build_lifecycle_deps(plugin, actor)
        if not _check_dispatch_cancellation(plugin, job_id, exec_handle_id, generation, node_uuid):
            raise ValueError("durable cancellation is not pending")
        cancel_proven_attempt(deps, actor=actor, job_id=job_id, node_uuid=node_uuid,
                              handle_id=exec_handle_id, generation=generation)
        return
    if not job_id and not exec_handle_id:
        Log.warning(f"[{plugin.plugin_id}] cancel_requested 缺少 job_id/exec_handle; 忽略")
        return
    target_handle = exec_handle_id or _lookup_exec_handle_by_job_id(job_id)
    if not target_handle:
        Log.warning(f"[{plugin.plugin_id}] cancel_requested 无法定位 exec_handle for job_id={job_id}")
        return
    deps = _build_lifecycle_deps(plugin, data.get("actor_context") or {})
    try:
        from .services.lifecycle import do_signal
        do_signal(target_handle, "TERM", deps)
    except Exception as exc:
        Log.exception(f"[{plugin.plugin_id}] cancel signal failed for job_id={job_id}: {exc}")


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


def _enqueue_terminal_cleanup(plugin, state_cache, handle):
    """入队终态清理任务并移除活动执行索引。"""
    plugin.host_enqueue_task("plugin-cleanup", CLEANUP_TASK_TYPE,
        {"exec_handle_id": handle, "retain_artifacts": False},
        idempotency_key="venv-cleanup-" + handle)
    state_cache.remove_active_exec(handle)


def monitor_tick_handler(plugin, payload: Mapping[str, Any] | None = None) -> dict:
    """worker tick：轮询全部活跃执行并推进状态机与日志流转。

    先从 Core 持久投影恢复活动索引，再对每个句柄恢复脱敏上下文与
    日志偏移，构造 probe/logs/flush 回调后调用 poll_once；终态时强制
    刷出尾部日志、清理缓冲与脱敏上下文并入队清理任务。运行时长看
    门狗的终止请求时间点跨 tick 落盘。

    Args:
        plugin: 插件服务对象。
        payload: worker 任务载荷（未使用，保留签名兼容）。

    Returns:
        含 scanned/polled/terminated/errors/recovered/
        runtime_limit_enforced 统计的字典。
    """
    from .services import state_cache
    from .services.lifecycle import LifecycleDeps, NODE_VENV_PROBE, _dispatch_and_wait, _pid_value
    from .services.log_buffer_registry import get_or_create as get_buf, close_and_drop as drop_bufs
    from .services.monitor import (
        MonitorContext,
        MonitorDeps,
        LOG_TAIL_MAX_BYTES,
        TERMINAL_EMPTY_LOG_GRACE_SECONDS,
        TERMINAL_STATES,
        poll_once,
        remove_active_exec,
        validate_resource_probe_envelope,
    )

    from src.plugin_sdk.schedule_demand import begin_observation
    idle_epoch = begin_observation()
    recovered, handles = _recover_active_execs(plugin, state_cache, runner_kind="venv", idle_epoch=idle_epoch)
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
        if exec_state.get("cleanup_enqueue_pending") is True:
            try:
                _enqueue_terminal_cleanup(plugin, state_cache, handle_id)
            except Exception as exc:
                stats["errors"] += 1
                Log.warning(f"清理投递失败 handle={handle_id} error={type(exc).__name__}")
            continue
        job_id = str(exec_state.get("job_id") or "")
        node_uuid = str(exec_state.get("node_uuid") or "")
        process_id = str(exec_state.get("process_id") or "")
        actor = dict(exec_state.get("actor_context") or {})
        reliable_output = exec_state.get("reliable_output") is True
        if job_id and exec_state.get("preparation_logs_incomplete") is True and exec_state.get("preparation_log_warning_committed") is not True:
            from .services.lifecycle import _prep_record
            try:
                _store_preparation_log(plugin, job_id, handle_id, "stderr", 90_500_000,
                    _prep_record(stage="preparation_logs_incomplete"))
                state_cache.update_exec_state(handle_id, preparation_log_warning_committed=True)
            except Exception as exc:
                Log.warning(f"[{plugin.plugin_id}] preparation warning deferred handle={handle_id} error={type(exc).__name__}")
        missing_memory_context = handle_id not in _SECRET_REDACTIONS
        if not reliable_output and (missing_memory_context or exec_state.get("recovered_without_log_context") is True):
            _LOG_RESUME_PENDING.add(handle_id)
        recovered_without_log_context = not _restore_secret_redactions(plugin, handle_id)
        if recovered_without_log_context:
            stats["errors"] += 1
            continue
        if not reliable_output and not recovered_without_log_context and handle_id in _LOG_RESUME_PENDING:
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
        if not (job_id and node_uuid and process_id):
            from .services.log_buffer_registry import drop as discard_bufs
            _drop_secret_redactions(handle_id)
            discard_bufs(handle_id)
            remove_active_exec(handle_id)
            continue

        deps_local = LifecycleDeps(
            actor_context=actor,
            execute_command_on_node=plugin.host_execute_command_on_node,
            get_node_operation_result=plugin.host_get_node_operation_result,
            publish_event=plugin.publish_event,
            dispatch_node_action=plugin.host_dispatch_node_action,
        )

        def probe_call(node_uuid_arg, process_id_arg, _deps=deps_local, _actor=actor):
            """派发 venv 探针动作并校验资源探测信封。"""
            probe_request_id=str(uuid.uuid4())
            result=_dispatch_and_wait(
                _deps,
                _actor,
                node_uuid_arg,
                NODE_VENV_PROBE,
                {
                    "request_id": probe_request_id,
                    "job_id": job_id,
                    "pid": _pid_value(process_id_arg),
                    **({"handle_id":handle_id} if reliable_output else {}),
                },
            ) or {}
            return validate_resource_probe_envelope(
                result, plugin_id=plugin.plugin_id, action=NODE_VENV_PROBE,
                request_id=probe_request_id, pid=_pid_value(process_id_arg),
                require_proof=reliable_output,
            )


        def logs_call(node_uuid_arg, process_id_arg, off_out, off_err):
            """按偏移窗口读取日志并做脱敏与尾部截断。"""
            del node_uuid_arg, process_id_arg
            redactor = _LOG_REDACTORS[handle_id]
            result = {}
            for stream, offset in (("stdout", off_out), ("stderr", off_err)):
                base, window = state_cache.output_window(handle_id, stream)
                key = f"{stream}_skipped_bytes"
                source = offset + int(exec_state.get(key, 0))
                start = max(0, source - base)
                if base and start < redactor.overlap:
                    start = max(start, min(redactor.overlap, len(window)))
                if base + start > source:
                    skipped = base + start - offset
                    state_cache.update_exec_state(handle_id, **{key: skipped})
                    exec_state[key] = skipped
                overlap = min(start, redactor.overlap)
                result[stream] = redactor.redact(window[start - overlap:], skip=overlap)
                tail_start = max(0, len(window) - LOG_TAIL_MAX_BYTES, redactor.overlap if base else 0)
                tail_overlap = min(tail_start, redactor.overlap)
                result[f"{stream}_tail"] = redactor.redact(
                    window[tail_start - tail_overlap:], skip=tail_overlap,
                )
            return result

        # B6 修复：buffer 跨 tick 复用，让 LogBuffer 内置的 10s 时间阈值生效。
        # 之前每 tick 新建 buffer，_last_flush_ts 每 5s 重置，时间阈值永不满足，
        # 低速日志运行期间永不刷盘。现在 buffer 持久化到 registry，第 3 个 tick
        # (10s 后) 自然命中时间阈值 → 运行时刷盘。
        stdout_buf = get_buf(
            handle_id, job_id, "stdout",
            flush_fn=lambda s, off, data, _job=job_id, _handle=handle_id: _flush_log_to_s3(plugin, _job, s, off, data, exec_handle_id=_handle),
            initial_offset=state_cache.load_log_offset(handle_id, "stdout"),
        )
        stderr_buf = get_buf(
            handle_id, job_id, "stderr",
            flush_fn=lambda s, off, data, _job=job_id, _handle=handle_id: _flush_log_to_s3(plugin, _job, s, off, data, exec_handle_id=_handle),
            initial_offset=state_cache.load_log_offset(handle_id, "stderr"),
        )

        def flush_buffers(_handle=handle_id):
            """按阈值刷出 stdout/stderr 缓冲并落盘偏移。"""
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
            """终态强制刷出全部待写日志；写入失败时报错。"""
            results = []
            for buf in (stdout_buf, stderr_buf):
                while buf.pending_bytes:
                    before = buf.pending_bytes
                    result = buf.force_flush()
                    if buf.pending_bytes >= before:
                        raise RuntimeError("终态日志未写入")
                    if result:
                        state_cache.save_log_offset(_handle, result["stream"], result["new_offset"])
                        results.append(result)
            return results

        ctx = MonitorContext(
            job_id=job_id,
            handle_id=handle_id,
            node_uuid=node_uuid,
            process_id=process_id,
            started_at_ms=int(exec_state.get("started_at_ms") or 0),
            last_state=str(exec_state.get("last_known_state") or "preparing"),
            stdout_offset_local=stdout_buf.offset + stdout_buf.pending_bytes,
            stderr_offset_local=stderr_buf.offset + stderr_buf.pending_bytes,
            terminal_log_failed_since_ms=_terminal_log_failed_since_ms(exec_state),
            terminal_empty_log_since_ms=_positive_int_field(exec_state, "terminal_empty_log_since_ms"),
            timeout_seconds=_timeout_seconds(exec_state),
            reliable_output=reliable_output,
            reliable_terminal_final_seq=(exec_state.get("reliable_terminal_final_seq")
                if type(exec_state.get("reliable_terminal_final_seq")) is int else None),
            reliable_terminal_ack_seq=(exec_state.get("reliable_terminal_ack_seq")
                if type(exec_state.get("reliable_terminal_ack_seq")) is int else -1),
            reliable_terminal_stalled=exec_state.get("reliable_terminal_stalled") is True,
            reliable_terminal_receipt=(exec_state.get("reliable_terminal_receipt")
                if isinstance(exec_state.get("reliable_terminal_receipt"), dict) else None),
            runtime_limit_requested_ms=_positive_int_field(
                exec_state, "runtime_limit_requested_ms"),
            runtime_kill_requested_ms=_positive_int_field(
                exec_state, "runtime_kill_requested_ms"),
        )
        def publish_monitored_event(name, data, _handle=handle_id):
            """发布监控事件；终态前标记日志不完整并挂起投递。"""
            if name == "runner.exec.state_changed" and data.get("state") in TERMINAL_STATES:
                if exec_state.get("stdout_skipped_bytes") or exec_state.get("stderr_skipped_bytes"):
                    data = {**data, "logs_incomplete": True}
                state_cache.update_exec_state(_handle, terminal_delivery_pending=True, terminal_flush_pending=True)
            return plugin.publish_event_strict(name, data)

        def request_termination(signal, _handle=handle_id, _deps=deps_local):
            """运行时长上限到期后向节点进程发送终止信号。"""
            from .services.lifecycle import do_signal
            do_signal(_handle, signal, _deps)

        def seal_reliable_output(final_seq,partial,ack,*,terminal_process=None):
            """向 Core 提交可靠输出终态封章并核验回执。"""
            result=plugin.call_plugin_api("training-core","training.logs.seal_output",job_id,
                exec_handle_id=handle_id,node_uuid=node_uuid,final_sequence=final_seq,capture_incomplete=partial,ack_sequence=ack,
                **({"terminal_process":terminal_process} if terminal_process is not None else {}))
            if not isinstance(result,Mapping) or result.get("sealed") is not True or result.get("final_sequence")!=final_seq:
                raise RuntimeError("durable output seal unconfirmed")
            return dict(result)

        deps_mon = MonitorDeps(
            venv_probe=probe_call,
            seal_reliable_output=seal_reliable_output if reliable_output else None,
            venv_logs=logs_call,
            publish_event=publish_monitored_event,
            request_termination=request_termination,
            flush_stdout=lambda data, _handle=handle_id, _buf=stdout_buf: _buf.append(
                data
            ),
            flush_stderr=lambda data, _handle=handle_id, _buf=stderr_buf: _buf.append(
                data
            ),
            maybe_flush_buffers=flush_buffers,
            flush_terminal_buffers=flush_terminal_buffers,
            save_state=lambda s, ec, finished_at, _handle=handle_id: state_cache.update_exec_state(
                _handle,
                last_known_state=s,
                exit_code=ec,
                finished_at=finished_at,
            ),
        )
        try:
            outcome = poll_once(
                ctx, deps_mon, empty_log_grace_seconds=TERMINAL_EMPTY_LOG_GRACE_SECONDS,
            )
            stats["polled"] += 1
            if ctx.terminal_log_failed_since_ms != _terminal_log_failed_since_ms(exec_state):
                state_cache.update_exec_state(
                    handle_id, terminal_log_failed_since_ms=ctx.terminal_log_failed_since_ms)
            if reliable_output:
                # 跨调度 tick 与进程 worker 重启跟踪进度；终态事件提交
                # 之前不得翻转历史的 ACK-pending 清理标记。
                fields = {
                    "reliable_terminal_final_seq": ctx.reliable_terminal_final_seq,
                    "reliable_terminal_ack_seq": ctx.reliable_terminal_ack_seq,
                    "reliable_terminal_stalled": ctx.reliable_terminal_stalled,
                    "reliable_terminal_receipt": ctx.reliable_terminal_receipt,
                }
                if any(exec_state.get(key) != value for key, value in fields.items()):
                    state_cache.update_exec_state(handle_id, **fields)
            if ctx.terminal_empty_log_since_ms != _positive_int_field(exec_state, "terminal_empty_log_since_ms"):
                state_cache.update_exec_state(
                    handle_id, terminal_empty_log_since_ms=ctx.terminal_empty_log_since_ms)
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
                if reliable_output and outcome.get("reliable_output_ack_pending"):
                    state_cache.update_exec_state(
                        handle_id, reliable_output_ack_pending=True,
                        reliable_output_final_seq=outcome.get("reliable_output_final_seq"),
                    )
                if not outcome.get("logs_incomplete"):
                    flush_terminal_buffers()
                drop_bufs(handle_id)
                saved = state_cache.update_exec_state(
                    handle_id, last_known_state=outcome["state"], terminal_delivery_pending=False,
                    terminal_flush_pending=False, cleanup_enqueue_pending=True,
                )
                if saved is None:
                    raise RuntimeError("执行状态不可用")
                _drop_secret_redactions(handle_id)
                _enqueue_terminal_cleanup(plugin, state_cache, handle_id)
        except Exception as exc:
            Log.error(f"[training-runner-venv] poll error handle={handle_id} error={type(exc).__name__}")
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
                page=page, page_size=page_size, include_terminal_receipt=True,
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
        if any(type(item) is not dict or set(item) - {"collect_artifacts", "reliable_terminal_receipt"} != required for item in page_items):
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
                    "process_id": item["resource_id"],
                    "node_uuid": item["node_uuid"],
                    "job_id": item["job_id"],
                    "project_id": item["project_id"],
                    "started_at_ms": item["started_at_ms"],
                    "actor_context": item["actor_context"],
                    **({"collect_artifacts": True} if item.get("collect_artifacts") is True else {}),
                    "last_known_state": "preparing",
                    "exit_code": None,
                    "recovered_without_log_context": True,
                    **({"reliable_terminal_receipt": item["reliable_terminal_receipt"], "reliable_output": True}
                       if isinstance(item.get("reliable_terminal_receipt"), dict) else
                       ({"reliable_output": True} if re.fullmatch(r"dispatch-[0-9a-f]{64}",handle_id)
                        and _reliable_output_enabled(plugin,item["job_id"],handle_id,item["node_uuid"]) else {})),
                })
            recovered += 1
        for pending_handle in state_cache.list_active_execs():
            if pending_handle not in handles:
                pending_state = state_cache.load_exec_state(pending_handle)
                if (pending_state is not None and pending_state.get("handle_id") == pending_handle
                        and (pending_state.get("terminal_delivery_pending") is True
                             or pending_state.get("cleanup_enqueue_pending") is True)):
                    handles.append(pending_handle)
        state_cache.replace_active_execs(handles)
    except Exception as exc:
        Log.warning(
            f"[{plugin.plugin_id}] active execution cache rebuild failed: {type(exc).__name__}"
        )
        return 0, state_cache.list_active_execs()
    if expected_total == 0 and not items and not handles:
        from src.plugin_sdk.schedule_demand import record_verified_idle
        record_verified_idle(idle_epoch, job_id="runner-venv-monitor-tick", index="active_execs")
    return recovered, handles


def _coerce_payload(event_payload) -> dict:
    """把事件载荷归一为字典；兼容 Mapping 与 PluginEvent 包装。"""
    if isinstance(event_payload, Mapping):
        return dict(event_payload)
    data = event_payload.data
    if isinstance(data, Mapping):
        return dict(data)
    return {}


def cleanup_task_handler(plugin, payload: Mapping[str, object]) -> dict[str, object]:
    """cleanup worker 任务：受控产物收集收敛后执行任务清理。

    校验载荷字段后，对声明 collect_artifacts 且已 completed 的执行先
    走 training-core 产物准备/冻结/收集流程（有界重试与轮次上限），
    终态确认后再调用 do_cleanup；redactions_only 模式只清理脱敏上下文。

    Args:
        plugin: 插件服务对象。
        payload: 清理任务载荷。

    Returns:
        含 cleaned/exec_handle_id 及暂停/过期标记的字典。

    Raises:
        ValueError: 载荷字段非法或包含未知字段时。
    """
    data = dict(payload or {})
    if set(data) - {"exec_handle_id", "retain_artifacts", "redactions_only", "collection_attempt",
                    "collection_request_id", "collection_transfer_id", "collection_error", "collection_round", "publication_epoch"}:
        raise ValueError("cleanup payload 包含未知字段")
    handle = data.get("exec_handle_id")
    retain = data.get("retain_artifacts", False)
    if type(handle) is not str or not handle.strip() or type(retain) is not bool:
        raise ValueError("cleanup payload 非法")
    redactions_only = data.get("redactions_only", False)
    if type(redactions_only) is not bool:
        raise ValueError("cleanup payload.redactions_only 必须是 bool")
    if redactions_only:
        _delete_secret_redactions(plugin, handle)
        return {"cleaned": True, "exec_handle_id": handle}
    from .services.lifecycle import do_cleanup
    from .services.guarded_artifact_collection import collect_guarded_batch, finish_guarded_metadata
    from .services import state_cache

    deps = _build_lifecycle_deps(plugin, {})
    execution = state_cache.load_exec_state(handle)
    from .services.monitor import TERMINAL_STATES
    if execution and (
        execution.get("terminal_flush_pending") or execution.get("terminal_delivery_pending")
        or execution.get("last_known_state") not in TERMINAL_STATES
    ):
        return {"cleaned": False, "exec_handle_id": handle, "delivery_pending": True}
    collection_error = ""
    collection_failed = False
    epoch = data.get("publication_epoch", 0)
    if type(epoch) is not int or epoch < 0:
        raise ValueError("publication_epoch 无效")
    if execution and execution.get("collect_artifacts") is True and execution.get("last_known_state") == "completed":
        attempt = data.get("collection_attempt", 0)
        collection_round = data.get("collection_round", 0)
        if type(attempt) is not int or not 0 <= attempt <= 60 or type(collection_round) is not int or not 0 <= collection_round <= 16384:
            raise ValueError("collection_attempt 无效")
        state_cache.update_exec_state(handle, collection_activity_at=int(time()))
        binding = {"job_id": execution["job_id"], "exec_handle_id": handle, "node_uuid": execution["node_uuid"]}
        collection_error = str(data.get("collection_error") or "")[:500]
        pending = False
        progressed = False
        try:
            plan = plugin.call_plugin_api("training-core", "training.artifacts.prepare", **binding)
            if plan.get("delivery_pending") is True:
                return {"cleaned": False, "exec_handle_id": handle, "delivery_pending": True}
            if plan.get("publication_paused") is True:
                return {"cleaned": False, "exec_handle_id": handle, "publication_paused": True}
            if plan.get("publication_epoch", 0) != epoch:
                return {"cleaned": False, "exec_handle_id": handle, "stale_collection": True}
            confirmed_bytes = plan.get("publication_progress_bytes")
            last_confirmed = execution.get("collection_progress_bytes")
            if type(confirmed_bytes) is int and confirmed_bytes >= 0:
                if type(last_confirmed) is int and confirmed_bytes > last_confirmed:
                    progressed = True
                state_cache.update_exec_state(handle, collection_progress_bytes=confirmed_bytes)
            frozen_receipts = plan.get("finalizing_receipts")
            if frozen_receipts is not None:
                if type(frozen_receipts) is not list or type(plan.get("transfer_id")) is not str:
                    raise RuntimeError("受控产物冻结终态回执无效")
                finish = finish_guarded_metadata(plugin,binding,plan["transfer_id"],frozen_receipts,plan.get("files",[]))
                collection_error = ""
                if finish.get("failed_required"):
                    collection_failed = True
                    retain = False
                    collection_error = ("必需产物收集失败：" + "、".join(map(str,finish.get("failed_paths") or finish["failed_required"])))[:500]
            elif plan.get("expired") is True:
                collection_failed = True
                retain = False
                collection_error = "产物收集超时，请检查任务输出目录或对象存储"
            elif plan["files"]:
                result = collect_guarded_batch(plugin,deps,execution,binding,plan)
                pending = result["pending"]
                progressed = progressed or result["progressed"]
                collection_error = ""
                if not pending:
                    finish = result["finish"]
                    if finish.get("failed_required"):
                        collection_failed = True
                        retain = False
                        collection_error = ("必需产物收集失败：" + "、".join(map(str,finish.get("failed_paths") or finish["failed_required"])))[:500]
                        Log.warning(f"job={execution['job_id']} {collection_error}")
            else:
                pending = plan.get("pending") is True
                if not pending:
                    collection_error = ""
        except Exception as exc:
            collection_error = f"产物收集暂未完成（{type(exc).__name__}）"
            Log.warning(
                f"[training-runner-venv] 产物收集未完成 handle={handle} "
                f"error={type(exc).__name__} detail={collection_error}"
            )
            pending = True
        if pending and (progressed or attempt < 60) and collection_round < 16384:
            plugin.host_enqueue_task("plugin-cleanup", CLEANUP_TASK_TYPE,
                {"exec_handle_id":handle, "retain_artifacts":retain,
                 "collection_attempt": 0 if progressed else attempt + 1,
                 "collection_round": collection_round + 1,
                 **({"publication_epoch":epoch} if epoch else {}), "collection_error": collection_error}, delay_seconds=1 if progressed else 10,
                idempotency_key=f"runner-venv-collect:{handle}:{epoch}:{collection_round + 1}" if epoch else f"runner-venv-collect:{handle}:{collection_round + 1}")
            return {"cleaned": False, "exec_handle_id": handle}
        if pending:
            collection_failed = True
            retain = False
            if not collection_error:
                collection_error = "产物收集超时，请检查节点工作目录与对象存储"
        try:
            final = plugin.call_plugin_api("training-core", "training.artifacts.cleanup_done", **binding,
                reason=collection_error, finalize_only=True, **({"publication_epoch":epoch} if epoch else {}))
            if final.get("delivery_pending") is True:
                return {"cleaned": False, "exec_handle_id": handle, "delivery_pending": True}
            if final.get("publication_paused") is True or collection_failed:
                return {"cleaned": False, "exec_handle_id": handle, "publication_paused": True}
            if not final.get("finalized"):
                raise RuntimeError("产物终态尚未确认")
        except Exception as exc:
            Log.warning(f"[training-runner-venv] 产物终态提交失败 error={type(exc).__name__}")
            # 终态结果持久化之前不得回收；Core 不可用时由恢复任务
            # 重新拉起这个持久的进程终态尝试。
            return {"cleaned": False, "exec_handle_id": handle}
    cleaned = do_cleanup(handle, retain, deps)
    if not cleaned:
        from src.plugin_sdk.errors import PluginUnavailableError
        raise PluginUnavailableError("节点清理尚未确认", retry_after=5)
    if cleaned and execution and execution.get("collect_artifacts") is True and (
        not retain or collection_failed
    ):
        plugin.call_plugin_api("training-core", "training.artifacts.cleanup_done",
            job_id=execution["job_id"], exec_handle_id=handle, node_uuid=execution["node_uuid"],
            reason=collection_error, **({"publication_epoch":epoch} if epoch else {}))
    latest = state_cache.load_exec_state(handle)
    if not (latest and latest.get("reliable_output_ack_pending") is True):
        _delete_secret_redactions(plugin, handle)
    return {"cleaned": cleaned, "exec_handle_id": handle}


def recover_artifact_cleanup(plugin, payload: Mapping[str, object]) -> dict:
    """周期恢复任务：从 Core 拉取待恢复的产物收集并重入清理队列。

    对进程已终态且活动冷却超过 90 秒（或终态投递挂起）的执行重建
    exec state 并入队 cleanup 任务；入队失败时回滚刚写入的状态。

    Args:
        plugin: 插件服务对象。
        payload: 必须为空的对象。

    Returns:
        含 recovered 计数的字典。

    Raises:
        ValueError: 载荷非空时。
    """
    if payload:
        raise ValueError("产物清理恢复参数无效")
    from .services import state_cache

    result = plugin.call_plugin_api("training-core", "training.artifacts.recover")
    count = 0
    for item in result["items"]:
        handle = item["exec_handle_id"]
        cached = state_cache.load_exec_state(handle)
        if not item.get("process_terminal"):
            continue
        if cached is not None:
            if cached.get("terminal_flush_pending") or int(time()) - int(cached.get("collection_activity_at") or 0) < 90:
                continue
            if any(cached.get(field) and cached[field] != item.get(field) for field in (
                "job_id", "node_uuid", "attempt_generation",
            )):
                continue
            if cached.get("last_known_state") != "completed" and not cached.get("terminal_delivery_pending"):
                continue
        state_cache.save_exec_state(handle, {
            **(cached or {}), "collection_activity_at": int(time()), "terminal_delivery_pending": False,
            "handle_id": handle, "job_id": item["job_id"], "project_id": item["project_id"],
            "node_uuid": item["node_uuid"], "process_id": item["resource_id"],
            "last_known_state": item["state"], "actor_context": item["actor_context"], "collect_artifacts": True,
            **({"attempt_generation": item["attempt_generation"]} if type(item.get("attempt_generation")) is int and item["attempt_generation"] > 0 else {}),
        })
        try:
            plugin.host_enqueue_task("plugin-cleanup", CLEANUP_TASK_TYPE,
                {"exec_handle_id": handle, "retain_artifacts": False, **({"publication_epoch":item["publication_epoch"]} if item.get("publication_epoch") else {})},
                idempotency_key=f"runner-venv-artifact-recovery:{handle}:{int(time()) // 30}",
                coalesce_key="artifact-recovery:" + hashlib.sha256(handle.encode("utf-8")).hexdigest())
        except Exception:
            state_cache.delete_exec_state(handle)
            raise
        count += 1
    return {"recovered": count}


_SECRET_REDACTIONS: dict[str, tuple[bytes, ...]] = {}
_LOG_REDACTORS: dict[str, object] = {}
_LOG_RESUME_PENDING: set[str] = set()


def _inject_secret_env_vars(plugin, job_spec_payload: Mapping) -> tuple[dict, tuple[str, ...]]:
    """向任务规约注入 Secret 解析出的环境变量并返回脱敏值列表。

    经 training-core 按 job 解析 Secret；解析项与已有 env_vars 键冲突
    时报错，防止覆盖用户显式环境变量。

    Args:
        plugin: 插件服务对象。
        job_spec_payload: 任务规约载荷。

    Returns:
        (注入后的规约, 需脱敏的值元组)。

    Raises:
        ValueError: 缺 job_id、解析结果格式错误或键冲突时。
    """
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


def _register_secret_redactions(handle_id: str, values) -> None:
    """把脱敏值注册为进程内 LogRedactor（handle 维度）。"""
    needles = tuple(
        str(value).encode("utf-8")
        for value in (values or ())
        if isinstance(value, str) and value
    )
    if handle_id:
        from .services.log_redactor import LogRedactor
        _SECRET_REDACTIONS[str(handle_id)] = needles
        _LOG_REDACTORS[str(handle_id)] = LogRedactor(needles)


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
    from .services.venv_spec import (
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


def _persist_secret_redactions(plugin, handle_id: str, values) -> None:
    """把脱敏值持久化到宿主 Secret 存储并注册进程内脱敏器。"""
    from .services.log_redaction_context import store
    normalized = store(plugin, handle_id, values)
    _register_secret_redactions(handle_id, normalized)


def _restore_secret_redactions(plugin, handle_id: str) -> bool:
    """恢复 handle 的脱敏上下文：内存命中直接返回，否则从宿主存储还原。

    可重试的 PluginError 原样上抛；其余失败记告警并返回 False。
    """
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
    """删除宿主存储中的脱敏上下文并清理进程内注册表。"""
    from .services.log_redaction_context import delete
    try:
        delete(plugin, handle_id)
    except Exception:
        from src.plugin_sdk.errors import PluginUnavailableError
        raise PluginUnavailableError('日志脱敏上下文清理暂不可用', retry_after=10) from None
    _drop_secret_redactions(handle_id)


def _cleanup_compensated_redactions(plugin, handle_id: str) -> None:
    """资源已补偿时独立重试脱敏上下文清理。"""
    from .services import state_cache
    if (state_cache.load_exec_state(handle_id) or {}).get("reliable_output_ack_pending") is True:
        return
    try:
        _delete_secret_redactions(plugin, handle_id)
    except Exception:
        try:
            plugin.host_enqueue_task("plugin-cleanup", CLEANUP_TASK_TYPE,
                {"exec_handle_id": handle_id, "redactions_only": True},
                idempotency_key="redaction-cleanup:" + handle_id)
        except Exception:
            Log.error(f"[{plugin.plugin_id}] redaction cleanup deferred until expiry handle={handle_id}")
    finally:
        _drop_secret_redactions(handle_id)


def _drop_secret_redactions(handle_id: str) -> None:
    """仅清理进程内脱敏注册表（不动宿主存储）。"""
    if handle_id:
        _SECRET_REDACTIONS.pop(str(handle_id), None)
        _LOG_REDACTORS.pop(str(handle_id), None)
        _LOG_RESUME_PENDING.discard(str(handle_id))


def _redact_for_handle(handle_id: str, data: bytes) -> bytes:
    """用 handle 对应的脱敏器脱敏一段字节。"""
    return _LOG_REDACTORS[str(handle_id)].redact(_as_bytes(data))


def _coerce_dtos(job_spec_payload: Mapping, alloc_payload: Mapping):
    """把派发载荷规约为 SDK 类型化的 JobSpecForRunner 与 GpuAllocationForRunner。

    Args:
        job_spec_payload: 任务规约载荷。
        alloc_payload: 资源分配载荷。

    Returns:
        (job_spec, allocation) 二元组。

    Raises:
        ValueError: 载荷字段类型非法时。
    """
    from src.plugin_sdk.workload import (
        GpuAllocationForRunner,
        JobSpecForRunner,
        NodeGpuAssignment,
        ServiceEndpointForRunner,
        SecretEnvBindingForRunner,
    )

    assignments = []
    for item in alloc_payload.get("assignments") or ():
        if not isinstance(item, Mapping):
            raise ValueError("allocation.assignments 元素必须是 mapping")
        assignments.append(NodeGpuAssignment(
            node_uuid=str(item.get("node_uuid") or ""),
            gpu_indices=tuple(int(i) for i in (item.get("gpu_indices") or ())),
            rendezvous=None,
        ))
    allocation = GpuAllocationForRunner(job_id=str(alloc_payload.get("job_id") or ""), assignments=tuple(assignments))
    env_vars = tuple(
        (str(kv[0]), str(kv[1]))
        for kv in (job_spec_payload.get("env_vars") or ())
        if isinstance(kv, (list, tuple)) and len(kv) == 2
    )
    job_spec = JobSpecForRunner(
        job_id=str(job_spec_payload.get("job_id") or ""),
        project_id=str(job_spec_payload.get("project_id") or ""),
        env_preset_version_spec=dict(job_spec_payload.get("env_preset_version_spec") or {}),
        entrypoint=str(job_spec_payload.get("entrypoint") or "python"),
        args=tuple(str(a) for a in (job_spec_payload.get("args") or ())),
        env_vars=env_vars,
        working_dir=str(job_spec_payload.get("working_dir") or "/"),
        timeout_seconds=int(
            job_spec_payload.get("timeout_seconds")
            if job_spec_payload.get("timeout_seconds") is not None
            else 3600
        ),
        repro_bundle=dict(job_spec_payload.get("repro_bundle") or {}),
        dataset_version_refs=tuple(dict(ref) for ref in (job_spec_payload.get("dataset_version_refs") or ())),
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
        # 旧调度器不带该字段（0）：Runner 回退按任务隔离，不建平台用户。
        submitted_by_user_id=int(job_spec_payload.get("submitted_by_user_id") or 0),
    )
    return job_spec, allocation


def _build_requirements_presigner(plugin):
    """构造 requirements 预签名回调：已有 URL 直接返回，文本先落对象存储。"""
    def presign(job):
        """为任务解析 requirements 预签名 URL；文本先物化到对象存储。"""
        env_spec = job.env_preset_version_spec or {}
        existing = str(env_spec.get("requirements_url") or env_spec.get("requirements_presigned_url") or "").strip()
        if existing:
            return existing
        key = str(env_spec.get("requirements_object_key") or env_spec.get("requirements_key") or "").strip()
        if not key:
            text = str(env_spec.get("requirements_text") or "").strip()
            if not text:
                return ""
            data = text.encode("utf-8")
            digest = hashlib.sha256(data).hexdigest()
            key = (
                f"training-runner-venv/requirements/{job.project_id}/"
                f"{job.job_id}/{digest}.txt"
            )
            try:
                plugin.host_storage_write(key, data, content_type="text/plain")
            except Exception as exc:
                Log.warning(
                    f"[training-runner-venv] requirements_text materialize failed "
                    f"job={job.job_id}: {exc}"
                )
                return ""
        return plugin.host_storage_presigned_get(key, expires_seconds=3600, absolute=True)
    return presign


def _lookup_exec_handle_by_job_id(job_id: str) -> str:
    """在活动执行集合中按 job_id 反查执行句柄；未找到返回空串。"""
    if not job_id:
        return ""
    from .services import state_cache
    from .services.monitor import list_active_execs
    for handle_id in list_active_execs():
        exec_state = state_cache.load_exec_state(handle_id)
        if exec_state and str(exec_state.get("job_id") or "") == job_id:
            return handle_id
    return ""


def _publish_failure(plugin, job_id: str, reason: str) -> None:
    """发布基础设施类 failed 状态事件；发布失败只记日志。"""
    try:
        plugin.publish_event("runner.exec.state_changed", {
            "handle_id": "",
            "job_id": job_id,
            "runner_kind": "venv",
            "state": "failed",
            "exit_code": -1,
            "error": reason[:500],
            "failure_type": "infrastructure",
            "failure_reason": reason[:500],
            "ts": _now_ms(),
        })
    except Exception as exc:
        Log.warning(
            f"[training-runner-venv] failed to publish failure state "
            f"job={job_id}: {exc}"
        )


def _store_preparation_log(plugin, job_id: str, handle_id: str, stream: str,
                           offset: int, text: str) -> dict:
    """经 training-core 存储准备阶段日志分块（preparation 标记）。"""
    return plugin.call_plugin_api(
        "training-core", "training.logs.store_chunk", job_id,
        stream=stream, offset=offset,
        data_base64=base64.b64encode((text + "\n").encode("utf-8")).decode("ascii"),
        exec_handle_id=handle_id, preparation=True,
    )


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
            Log.warning(f"[training-runner-venv] realtime log push failed: {exc}")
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
        Log.warning(f"[training-runner-venv] log_chunk publish failed: {exc}")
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
    """统计日志字节的行数（末行无换行符也计一行）。"""
    payload = bytes(data or b"")
    if not payload:
        return 0
    return payload.count(b"\n") + (0 if payload.endswith(b"\n") else 1)


def _metric_step(record: Mapping) -> int:
    """从指标记录中提取步数（常见键名依次回退）；缺失返回 0。"""
    for key in ("step", "global_step", "iteration", "iter", "i", "epoch"):
        try:
            return max(int(record[key]), 0)
        except (KeyError, TypeError, ValueError):
            continue
    return 0


def _scalar_metric_value(value):
    """把指标值归一为有限标量；bool 与非数值返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return None


def _metric_items(record: Mapping):
    """从指标记录中提取 (名称, 值) 迭代器，排除保留键与非指标事件。"""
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
    """从 stdout 日志中提取 JSON 行指标，归一为 step/name/value 列表。"""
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


def _as_bytes(value) -> bytes:
    """把任意输入归一为 bytes；None 与不支持类型返回空串。"""
    if value is None:
        return b""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8", errors="replace")
    return b""


def _now_ms() -> int:
    """返回当前墙钟毫秒。"""
    import time as _t
    return int(_t.time() * 1000)


__all__ = [
    "handle_scheduler_job_dispatched",
    "handle_scheduler_job_cancel_requested",
    "monitor_tick_handler",
    "configure_event_handlers",
    "reset_event_handlers",
    "configure_start_monitor",
    "reset_start_monitor",
]
