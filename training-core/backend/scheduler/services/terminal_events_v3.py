"""Real completion and cancellation event adapters for declared scheduler data."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from decimal import Decimal

from src.plugin_sdk import Log
from src.plugin_sdk.events import PluginEvent
from src.plugin_sdk.time import system_now

from ...dtos import SchedulerServiceActor
from ...repositories.job_queries import JobQueryRepository
from ..repositories import CANCEL_RUNNER_REQUESTED_MARKER, SchedulerDataRepository
from ...repositories.cancellation_fence import (
    ACK_EVENT, accept_cleanup, cleanup_receipt, pending_fence, wire_fence,
)
from .cancellation_v3 import JobCancellationRequest, request_job_or_gang_cancellation
from .completion_v3 import TerminalJobCompletion, complete_terminal_job


_RUNNER_FIELDS = frozenset({
    "handle_id",
    "exec_handle",
    "runner_exec_handle",
    "job_id",
    "state",
    "node_uuid",
    "service_endpoints",
    "started_at",
    "finished_at",
    "exit_code",
    "ts",
    "error",
    "failure_type",
    "failure_reason",
    "actor_context",
    "runner_kind",
    "gpu_count",
    "gang_id",
    "member_id",
    # 终态日志尾部（各 2048B 上限）：runner 在 completed/failed 时附带，
    # 用于失败归因。调度侧只做状态投影、不消费这两个字段，但必须接受——
    # 拒绝会让整条终态事件失效，任务状态永远停在派发态。
    "stdout_tail",
    "stderr_tail",
    # 终态日志未完整落盘：runner 等待日志存储超过宽限后放行结算时置为 True，
    # 调度侧同样只放行不消费，由时间线诊断向用户呈现。
    "logs_incomplete",
    "cancel_cleanup_ack", "dispatch_id", "queue_entry_version",
})
_CANCEL_FIELDS = frozenset({
    "job_id",
    "project_id",
    "state",
    "cancelled_by_user_id",
    "actor_context",
    "runner_kind",
    "runner_exec_handle",
    "exec_handle",
    "reason",
    "cancel_cleanup_required", "dispatch_id", "queue_entry_version", "node_uuid",
})
_TERMINAL_MAP = {
    "completed": "completed",
    "failed": "failed",
    "killed": "cancelled",
    "cancelled": "cancelled",
}


def _data(value: object, *, event_name: str, allowed: frozenset[str]) -> dict[str, object]:
    if type(value) is PluginEvent:
        if value.name != event_name or type(value.data) is not dict:
            raise ValueError(f"{event_name} 事件信封无效")
        data = dict(value.data)
    elif type(value) is dict:
        data = dict(value)
    else:
        raise TypeError(f"{event_name} payload 必须是精确 dict")
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ValueError(f"{event_name} 包含未知字段: {', '.join(unknown)}")
    return data


def _identity(value: object, *, field_name: str, maximum: int = 128) -> str:
    if (
        type(value) is not str
        or value != value.strip()
        or not value
        or len(value) > maximum
        or any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise ValueError(f"{field_name} 无效")
    value.encode("utf-8")
    return value


def _exact_nonnegative_int(value: object, *, field_name: str) -> int:
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ValueError(f"{field_name} 无效")
    return value


def _actor(data: Mapping[str, object]) -> dict[str, object]:
    raw = data.get("actor_context")
    actor = dict(raw) if type(raw) is dict else {}
    user_id = actor.get("user_id", 0)
    if type(user_id) is not int or user_id < 0:
        raise ValueError("actor_context.user_id 无效")
    return {
        "user_id": user_id,
        "service_caller_plugin_id": "training-scheduler",
    }


def _runner_kind(data: Mapping[str, object]) -> str | None:
    if 'runner_kind' not in data:
        return None
    value = data['runner_kind']
    if type(value) is not str or value not in {'docker', 'venv'}:
        raise ValueError('runner_kind 无效')
    return value


def _core_call(plugin: object, api_name: str, **kwargs):
    # 合并后调度器与 core 同进程：直调 core 服务函数（身份校验由 core 认证层
    # 按受信内部身份完成），保留 plugin 形参以兼容既有调用点。
    from .. import call_training_core
    del plugin
    return call_training_core(api_name, **kwargs)


def _push_terminal_state(
    plugin: object,
    *,
    job_id: str,
    target_state: str,
    actor_context: dict[str, object],
    data: Mapping[str, object],
    assigned_node_uuids: tuple[str, ...],
    assigned_gpu_alloc_ids: tuple[str, ...],
) -> None:
    handle = str(
        data.get("handle_id")
        or data.get("exec_handle")
        or data.get("runner_exec_handle")
        or ""
    )
    runner_kind = _runner_kind(data)
    started_at = _exact_nonnegative_int(data.get("started_at", 0), field_name="started_at")
    finished_at = _exact_nonnegative_int(data.get("finished_at", 0), field_name="finished_at")
    common = {
        "actor_context": actor_context,
        "job_id": job_id,
        "runner_exec_handle": handle,
        "runner_kind": runner_kind,
        "started_at_ts": started_at,
    }
    # A terminal preparation failure/cancellation is not evidence that a
    # training process ever started. Only a real process start may repair a
    # fast running→terminal event race.
    if started_at > 0:
        try:
            _core_call(plugin, "training.job.update_state", new_state="running", **common)
        except Exception:
            pass
    _core_call(
        plugin,
        "training.job.update_state",
        new_state=target_state,
        finished_at_ts=finished_at,
        exit_code=data.get("exit_code"),
        failure_type=str(data.get("failure_type") or ""),
        failure_reason=str(data.get("error") or data.get("failure_reason") or ""),
        assigned_node_uuids=assigned_node_uuids,
        assigned_gpu_alloc_ids=assigned_gpu_alloc_ids,
        **common,
    )


def _release_gang_rendezvous(
    plugin: object,
    repository: SchedulerDataRepository,
    gang_id: str,
) -> None:
    from .rendezvous_secret_binding_v3 import release_persisted_gang_rendezvous_secret

    clock_value = system_now()
    released_at = datetime.fromtimestamp(clock_value.timestamp(), tz=timezone.utc)
    repository.release_gang_rendezvous_port_for_gang(
        gang_id=gang_id,
        released_at=released_at,
    )
    release_persisted_gang_rendezvous_secret(
        plugin,
        repository,
        gang_id=gang_id,
        released_at=released_at,
    )


def _cancel_gang_runners(plugin, repository, gang_id: str, member_job_ids, reason: str) -> int:
    plans = repository.list_gang_member_dispatch_plans(gang_id)
    if plans:
        job_id = repository.get_gang_set(gang_id).root_job_id
        for plan in plans:
            plugin.publish_event("training.scheduler.job.cancel_requested", {
                "job_id": job_id,
                "gang_id": gang_id,
                "runner_kind": plan.runner_kind,
                "exec_handle": f"dispatch-{plan.dispatch_id}",
                "reason": reason,
            })
        return len(plans)
    for job_id in member_job_ids:
        plugin.publish_event("training.scheduler.job.cancel_requested", {
            "job_id": job_id,
            "gang_id": gang_id,
            "reason": reason,
        })
    return len(member_job_ids)


def _handle_gang_runner_state(
    plugin: object,
    data: dict[str, object],
) -> dict[str, object]:
    gang_id = _identity(data.get("gang_id"), field_name="gang_id")
    job_id = _identity(data.get("job_id"), field_name="job_id")
    member_id = _identity(
        data.get("handle_id") or data.get("member_id") or job_id,
        field_name="gang member_id",
    )
    state = data.get("state")
    if type(state) is not str:
        raise ValueError("runner state 无效")
    repository = SchedulerDataRepository(plugin.ctx.data)
    gang = repository.get_gang_set(gang_id)
    plans = repository.list_gang_member_dispatch_plans(gang_id)
    plan = next((item for item in plans if member_id == 'dispatch-' + item.dispatch_id), None)
    if (job_id != gang.root_job_id or plan is None or data.get('runner_kind') != plan.runner_kind
            or data.get('node_uuid') != plan.node_uuid):
        raise ValueError('Gang 成员回执与冻结派发计划不匹配')
    current = _core_call(plugin, 'training.job.get', job_id=job_id, actor_context=_actor(data))
    from .gang_live_v3 import gang_root_handle
    root_handle = gang_root_handle(gang_id)
    if (type(current) is not dict or current.get('id') != job_id
            or current.get('runner_exec_handle') != root_handle
            or current.get('runner_kind') != plan.runner_kind):
        raise ValueError('Gang 回执不属于当前任务执行')
    if state == "running":
        result = repository.mark_gang_member_ready(gang_id, member_id)
        if result.gang.state == "ready":
            started_at_val = _exact_nonnegative_int(
                data.get("started_at", 0),
                field_name="started_at",
            )
            try:
                _core_call(
                    plugin,
                    "training.job.update_state",
                    actor_context=_actor(data),
                    job_id=result.gang.root_job_id,
                    new_state="running",
                    runner_exec_handle=root_handle,
                    runner_kind=_runner_kind(data),
                    started_at_ts=started_at_val,
                )
            except Exception as exc:
                # 与单机路径一致：Gang 成员在 dispatch commit 落库前全部就绪时，
                # allocating -> running 会被状态机拒绝，延迟重放一次以完成迁移。
                if "非法状态迁移" not in str(exc) or "running" not in str(exc):
                    raise
                try:
                    plugin.host_enqueue_task(
                        "default",
                        "training_core.scheduler_apply_runner_running",
                        {
                            "job_id": result.gang.root_job_id,
                            "handle_id": root_handle,
                            "runner_kind": _runner_kind(data),
                            "started_at": started_at_val,
                            "actor_context": _actor(data),
                        },
                        idempotency_key=f"runner-running:{result.gang.root_job_id}:{root_handle}",
                        delay_seconds=2,
                    )
                except Exception as enqueue_exc:
                    Log.warning(
                        "[training-scheduler] Gang running 迁移延迟重放入队失败 "
                        f"job_id={result.gang.root_job_id} error={type(enqueue_exc).__name__}: {enqueue_exc}"
                    )
                    raise exc from enqueue_exc
        return {
            "job_id": job_id,
            "gang_id": gang_id,
            "state": result.gang.state,
            "applied": result.applied,
            "replayed": result.replayed,
        }
    if state in _TERMINAL_MAP:
        outcome = _TERMINAL_MAP[state]
        result = repository.mark_gang_member_completed(gang_id, member_id, outcome=outcome)
        if result.gang.state == "aborted":
            return {"job_id": job_id, "gang_id": gang_id, "state": "aborted"}
        if result.gang.state != "completed":
            if outcome != "completed":
                _cancel_gang_runners(plugin, repository, gang_id, (), "gang_member_failed")
            return {"job_id": job_id, "gang_id": gang_id, "state": result.gang.state}
        terminal_data = {
            **{key: value for key, value in data.items() if key not in {"gang_id", "member_id"}},
            "handle_id": root_handle,
            "state": repository.gang_terminal_outcome(gang_id),
        }
        terminal = handle_runner_exec_state_changed_v3(plugin, terminal_data, gang_root=True)
        _release_gang_rendezvous(plugin, repository, gang_id)
        return {**terminal, "gang_id": gang_id, "gang_completed": True}
    return {"job_id": job_id, "gang_id": gang_id, "state": state, "terminal": False}


def handle_runner_exec_state_changed_v3(plugin: object, value: object, *, gang_root: bool = False,
                                        verified_cleanup: bool = False) -> dict[str, object]:
    data = _data(
        value,
        event_name="runner.exec.state_changed",
        allowed=_RUNNER_FIELDS,
    )
    kind = _runner_kind(data)
    if type(value) is PluginEvent and value.source_plugin:
        expected_kind = {'training-runner-docker': 'docker', 'training-runner-venv': 'venv'}.get(value.source_plugin)
        if expected_kind is None or (kind is not None and kind != expected_kind):
            raise ValueError('runner_kind 与可信事件发布方不一致')
    if "logs_incomplete" in data and type(data["logs_incomplete"]) is not bool:
        raise ValueError('logs_incomplete 无效')
    if data.get("gang_id"):
        return _handle_gang_runner_state(plugin, data)
    job_id = _identity(data.get("job_id"), field_name="job_id")
    state = data.get("state")
    if type(state) is not str:
        raise ValueError("runner state 无效")
    actor = _actor(data)
    billing_reserved_at = None
    fence = pending_fence(plugin.ctx.data, job_id)
    if fence is not None:
        if not verified_cleanup:
            if data.get("cancel_cleanup_ack") is not True:
                # Any old terminal/running frame may predate cancellation.
                return {"job_id": job_id, "state": state, "terminal": False,
                        "cancel_cleanup_pending": True}
            if type(value) is not PluginEvent or value.source_plugin != "training-runner-venv":
                raise ValueError("取消清理回执必须来自可信 Venv Runner")
            repository = SchedulerDataRepository(plugin.ctx.data)
            with plugin.ctx.data.transaction() as transaction:
                repository._acquire_job_allocation_guard(transaction, job_id)
                accept_cleanup(transaction, job_id=job_id, data=data)
            # The persisted receipt is published by outbox after commit; if
            # this call crashes, the durable event converges the same cleanup.
            verified_cleanup = True
        if verified_cleanup:
            receipt = cleanup_receipt(plugin.ctx.data, job_id)
            if not receipt or any(receipt.get(key) != val for key, val in fence.items()):
                raise ValueError("取消清理回执没有持久凭据")
            state = "cancelled"
            billing_reserved_at = receipt.get("reserved_started_at") or receipt["confirmed_at"]
            data = dict(data, state=state, error="", failure_type="user_cancelled",
                        failure_reason="用户已取消训练任务", finished_at=receipt["confirmed_at"],
                        started_at=0)
    elif data.get("cancel_cleanup_ack"):
        raise ValueError("取消清理回执没有匹配的持久请求")
    if state == "running":
        try:
            _core_call(
                plugin,
                "training.job.update_state",
                actor_context=actor,
                job_id=job_id,
                new_state="running",
                runner_exec_handle=str(data.get("handle_id") or ""),
                runner_kind=kind,
                started_at_ts=_exact_nonnegative_int(
                    data.get("started_at", 0),
                    field_name="started_at",
                ),
            )
        except Exception as exc:
            # Runner 在 launch 返回后立即发布 running，而 Core 的
            # dispatch commit 事务紧接着才把 allocating 推到 dispatching。
            # 两个动作并发时 running 会先到并被状态机拒绝；延迟重放一次，
            # 等 commit 落库后再完成 running 迁移，避免任务卡在 dispatching。
            if "非法状态迁移" not in str(exc) or "running" not in str(exc):
                raise
            try:
                plugin.host_enqueue_task(
                    "default",
                    "training_core.scheduler_apply_runner_running",
                    {
                        "job_id": job_id,
                        "handle_id": str(data.get("handle_id") or ""),
                        "runner_kind": kind,
                        "started_at": data.get("started_at", 0),
                        "actor_context": actor,
                    },
                    idempotency_key=f"runner-running:{job_id}:{data.get('handle_id') or ''}",
                    delay_seconds=2,
                )
            except Exception as enqueue_exc:
                Log.warning(
                    "[training-scheduler] running 迁移延迟重放入队失败 "
                    f"job_id={job_id} error={type(enqueue_exc).__name__}: {enqueue_exc}"
                )
                raise exc from enqueue_exc
            return {"job_id": job_id, "state": "running", "deferred": True}
        return {"job_id": job_id, "state": "running", "terminal": False}
    if state not in _TERMINAL_MAP:
        return {"job_id": job_id, "state": state, "terminal": False}

    from ...services.reliable_exit import current_exit, delivery_complete
    exit_job = JobQueryRepository(plugin.ctx.data).get(job_id)
    exit_facts = current_exit(plugin.ctx.data, exit_job)
    if exit_facts is not None:
        handle = data.get("handle_id") or data.get("exec_handle") or data.get("runner_exec_handle")
        if handle != exit_facts["handle"] or data.get("node_uuid") != exit_facts["node_uuid"] or kind != "venv":
            raise ValueError("终态与可靠退出绑定不匹配")
        if not delivery_complete(plugin.ctx.data, exit_job, exit_facts):
            return {"job_id": job_id, "state": "collecting", "terminal": False, "deferred": True}
        if not verified_cleanup and (data.get("finished_at") != exit_facts["process"]["finished_at"]):
            raise ValueError("可靠退出结束时间不可改写")

    if state == "completed":
        from ...services.artifact_delivery import stage_process_terminal
        job = JobQueryRepository(plugin.ctx.data).get(job_id)
        if job is not None:
            # Normalize timestamps before freezing the actual process exit.
            normalized_event = dict(data)
            normalized_event['finished_at'] = _exact_nonnegative_int(data.get('finished_at', 0), field_name='finished_at') or int(system_now().timestamp())
            normalized_event['started_at'] = _exact_nonnegative_int(data.get('started_at', 0), field_name='started_at')
            decision = stage_process_terminal(job, normalized_event, data=plugin.ctx.data, gang_root=gang_root)
            if decision is None:
                return {"job_id": job_id, "state": "collecting", "terminal": False, "deferred": True}
            data = decision
            state = data['state']

    repository = SchedulerDataRepository(plugin.ctx.data)
    allocations = tuple(
        allocation
        for allocation in repository.list_job_gpu_allocations(job_id)
        if allocation.state in {"reserved", "active"}
    )
    if allocations:
        devices = tuple(repository.get_gpu_device(item.gpu_device_id) for item in allocations)
        if any(device is None for device in devices):
            raise ValueError("终态分配引用不存在的 GPU 设备")
        assigned_nodes = tuple(sorted({device.node_uuid for device in devices if device is not None}))
    else:
        # CPU 任务零 GPU 分配：节点归属取 Runner 事件上报的 node_uuid。
        event_node = str(data.get("node_uuid") or "").strip()
        assigned_nodes = (event_node,) if event_node else ()
    assigned_allocations = tuple(item.id for item in allocations)
    finished_at = _exact_nonnegative_int(data.get("finished_at", 0), field_name="finished_at")
    if finished_at == 0:
        finished_at = int(system_now().timestamp())
    # Distinguish observed training start from the duration of reserved GPU
    # resources. A prep failure may have a real allocation but no process.
    entry = repository.get_queue_entry_by_job(job_id)
    started_at = _exact_nonnegative_int(data.get("started_at", 0), field_name="started_at")
    job = None
    if started_at == 0:
        from src.plugin_sdk.time import parse_datetime_value
        job = JobQueryRepository(plugin.ctx.data).get(job_id)
        observed = parse_datetime_value(job.started_at) if job is not None else None
        started_at = int(observed.timestamp()) if observed is not None else 0
    billing_started_at = billing_reserved_at or started_at
    if not billing_started_at and allocations and entry is not None:
        # The current allocation claim timestamps are durable and version
        # scoped, unlike GpuAllocation.reserved_at reused on retries.
        from ..lifecycle_facts import read_queue_lifecycle
        facts = read_queue_lifecycle(plugin.ctx.data, job, entry) if job is not None else {}
        reserved = facts.get("initializing") or (
            entry.state_changed_at if entry.state in {"allocating", "ready", "dispatched"} else None
        )
        billing_started_at = int(reserved.timestamp()) if reserved is not None else 0
    duration = max(0, finished_at - (billing_started_at or finished_at))
    actual_gpu_hours = Decimal(len(allocations)) * Decimal(duration) / Decimal(3600)
    if exit_facts is not None and exit_facts["released"]:
        if allocations:
            raise ValueError("已静止执行不允许重新出现GPU分配")
        assigned_nodes = (exit_facts["node_uuid"],)
        assigned_allocations = tuple(exit_facts["allocation_ids"])
        actual_gpu_hours = Decimal(exit_facts["actual_gpu_hours"])
        finished_at = exit_facts["process"]["finished_at"]
        started_at = exit_facts["started_at"]
    target = _TERMINAL_MAP[state]
    normalized = dict(data)
    if entry and entry.state == "done" and not allocations:
        job = JobQueryRepository(plugin.ctx.data).get(job_id)
        handle = data.get("handle_id") or data.get("exec_handle") or data.get("runner_exec_handle")
        if (job and job.actual_gpu_hours is not None and job.state in _TERMINAL_MAP.values()
                and handle and handle == job.runner_exec_handle and kind == job.runner_kind):
            return {"job_id": job_id, "state": job.state, "terminal": True,
                    "released_allocations": 0, "already_done": True}
    if (target in {"failed", "cancelled"} and entry and entry.state == "dispatched"
            and entry.last_error == CANCEL_RUNNER_REQUESTED_MARKER):
        target = "cancelled"
        normalized.update(error="", failure_type="user_cancelled", failure_reason="用户已取消训练任务")
    normalized["started_at"] = started_at
    normalized["finished_at"] = finished_at
    _push_terminal_state(
        plugin,
        job_id=job_id,
        target_state=target,
        actor_context=actor,
        data=normalized,
        assigned_node_uuids=assigned_nodes,
        assigned_gpu_alloc_ids=assigned_allocations,
    )
    settlement = _core_call(
        plugin,
        "training.budget.settle",
        actor_context=SchedulerServiceActor(user_id=0),
        job_id=job_id,
        actual_gpu_hours=str(actual_gpu_hours),
        outcome=target,
        idempotency_token=f"settle:{job_id}:{finished_at}",
    )
    if isinstance(settlement, dict) and settlement.get("final_state") == "cancelled":
        target = "cancelled"
    completed = complete_terminal_job(
        repository,
        completion=TerminalJobCompletion(
            job_id=job_id,
            state=target,
            last_error="" if target == "cancelled" else str(data.get("error") or data.get("failure_reason") or "")[:1_000],
        ),
    )
    event_name = "training.scheduler.job.completed" if target == "completed" else "training.scheduler.job.failed"
    plugin.publish_event(event_name, {
        "job_id": job_id,
        "state": target,
        "released_allocations": completed.completion.released_allocations,
        "actual_gpu_hours": str(actual_gpu_hours),
    })
    return {
        "job_id": job_id,
        "state": target,
        "terminal": True,
        "released_allocations": completed.completion.released_allocations,
        "already_done": completed.completion.already_done,
    }


def handle_training_job_cancelled_v3(plugin: object, value: object) -> dict[str, object]:
    event_name = (
        value.name
        if type(value) is PluginEvent
        and value.name in {"training.job.cancelled", "training.job.cancel_requested"}
        else "training.job.cancelled"
    )
    data = _data(value, event_name=event_name, allowed=_CANCEL_FIELDS)
    job_id = _identity(data.get("job_id"), field_name="job_id")
    if "project_id" in data:
        _identity(data["project_id"], field_name="project_id")
    expected_states = (
        {"allocating", "dispatching", "running"}
        if event_name == "training.job.cancel_requested"
        else {"cancelled"}
    )
    if data.get("state") not in expected_states:
        raise ValueError("state 无效")
    actor = _actor(data)
    repository = SchedulerDataRepository(plugin.ctx.data)
    entry = repository.get_queue_entry_by_job(job_id)
    if event_name == "training.job.cancel_requested" and data.get("runner_kind") == "venv":
        current_handle = str(data.get("runner_exec_handle") or data.get("exec_handle") or "")
        if data.get("cancel_cleanup_required") is True:
            if type(value) is not PluginEvent or value.source_plugin != "training-core":
                raise ValueError("取消清理请求必须来自 Core 持久事件")
            fence = pending_fence(plugin.ctx.data, job_id)
            if (fence is None or fence["project_id"] != data.get("project_id")
                    or fence["exec_handle"] != current_handle
                    or fence["dispatch_id"] != data.get("dispatch_id")
                    or fence["queue_entry_version"] != data.get("queue_entry_version")
                    or fence["node_uuid"] != data.get("node_uuid")):
                raise ValueError("迟到的取消请求与当前执行不匹配")
        else:
            current = JobQueryRepository(plugin.ctx.data).get(job_id)
            if current is None or current.runner_exec_handle != current_handle:
                return {"job_id": job_id, "gang": False, "action": "stale_cancel_ignored"}
    if event_name == "training.job.cancel_requested" and entry is not None and entry.gang_id is not None:
        count = _cancel_gang_runners(plugin, repository, entry.gang_id, (), "gang_cancelled")
        return {"job_id": job_id, "gang": True, "gang_id": entry.gang_id, "runner_cancellations": count}
    try:
        result = request_job_or_gang_cancellation(
            repository,
            request=JobCancellationRequest(job_id),
        )
    except LookupError as exc:
        # ``training.job.cancelled`` is a terminal fact, not an imperative
        # cancellation request.  Historical jobs and already-cleaned replays
        # may legitimately have no scheduler row left, so redelivery must
        # converge instead of poisoning the Core outbox forever.  Keep the
        # stricter missing-entry error for ``cancel_requested`` because that
        # event still asks the scheduler to perform work.
        if event_name == "training.job.cancelled" and str(exc) == "队列条目不存在":
            return {
                "job_id": job_id,
                "gang": False,
                "action": "already_absent",
            }
        raise
    if result.single is not None:
        if result.single.request_runner_cancellation_after_commit:
            fence = pending_fence(plugin.ctx.data, job_id)
            if fence is not None:
                if (str(data.get("runner_exec_handle") or data.get("exec_handle") or "") != fence["exec_handle"]
                        or data.get("project_id") != fence["project_id"]):
                    raise ValueError("取消请求不是当前派发")
                # The urgent dispatch and periodic scan enqueue the same exact
                # durable generation task. No duplicate in-flight Node cleanup.
                from .cancellation_reconcile import enqueue_cancel_fence
                enqueue_cancel_fence(plugin, job_id)
            else:
                request = {"job_id": job_id,
                           "runner_kind": str(data.get("runner_kind") or ""),
                           "exec_handle": str(data.get("runner_exec_handle") or data.get("exec_handle") or "")}
                plugin.publish_event("training.scheduler.job.cancel_requested", request)
            action = "runner_cancel_requested"
        elif result.single.settle_budget_after_commit:
            _core_call(
                plugin,
                "training.budget.settle",
                actor_context=actor,
                job_id=job_id,
                actual_gpu_hours="0",
                outcome="cancelled",
                idempotency_token=f"cancel-before-dispatch:{job_id}",
            )
            action = "settled"
        else:
            action = "replayed"
        return {"job_id": job_id, "gang": False, "action": action}

    gang_id = result.gang.gang.id
    runner_cancellations = _cancel_gang_runners(
        plugin, repository, gang_id, result.runner_job_ids_after_commit, "gang_cancelled",
    )
    # Always replay idempotent rendezvous cleanup. The gang transition may
    # have committed before a Host Secret deletion failed, so the transition
    # flag alone is not a sufficient recovery signal on redelivery.
    _release_gang_rendezvous(plugin, repository, gang_id)
    return {
        "job_id": job_id,
        "gang": True,
        "gang_id": gang_id,
        "runner_cancellations": runner_cancellations,
        "rendezvous_release_required": result.release_rendezvous_after_commit,
    }


def handle_cancel_cleanup_confirmed_v3(plugin: object, value: object) -> dict[str, object]:
    if type(value) is not PluginEvent or value.source_plugin != "training-core" or value.name != ACK_EVENT:
        raise ValueError("取消清理确认必须来自 Core 持久事件")
    job_id = _identity(value.data.get("job_id"), field_name="job_id")
    receipt = cleanup_receipt(plugin.ctx.data, job_id)
    if receipt is None or dict(value.data) != receipt:
        raise ValueError("取消清理确认与持久凭据不匹配")
    data = {"job_id": job_id, "state": "cancelled", "runner_kind": "venv",
            "handle_id": receipt["exec_handle"], "node_uuid": receipt["node_uuid"],
            "dispatch_id": receipt["dispatch_id"], "queue_entry_version": receipt["queue_entry_version"],
            "cancel_cleanup_ack": True}
    return handle_runner_exec_state_changed_v3(plugin, data, verified_cleanup=True)


def apply_runner_running_handler_v3(plugin: object, value: object) -> dict[str, object]:
    """延迟重放 Runner running 事件，等待 dispatch commit 落库。"""
    if type(value) is not dict:
        raise ValueError("runner running retry payload 必须是对象")
    job_id = _identity(value.get("job_id"), field_name="job_id")
    actor = value.get("actor_context")
    if type(actor) is not dict:
        raise ValueError("runner running retry actor_context 必须是对象")
    kind = _runner_kind(value)
    _core_call(
        plugin,
        "training.job.update_state",
        actor_context=actor,
        job_id=job_id,
        new_state="running",
        runner_exec_handle=str(value.get("handle_id") or ""),
        runner_kind=kind,
        started_at_ts=_exact_nonnegative_int(
            value.get("started_at", 0),
            field_name="started_at",
        ),
    )
    return {"job_id": job_id, "state": "running", "deferred": False}


__all__ = (
    "apply_runner_running_handler_v3",
    "handle_runner_exec_state_changed_v3",
    "handle_training_job_cancelled_v3",
)
