"""Venv 派发的持久化精确取消与带认证的清理回执。

所有写入都复用既有 JobOutboxEvent 存储：内部事实提前标记为已发布，清理回执
则是普通持久化 outbox 事件，供重启后重放。
"""
from __future__ import annotations

import re
from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, RecordKey, UpdateRecord
from src.plugin_sdk.errors import PluginConflictError
from src.plugin_sdk.time import system_now, parse_datetime_value

MARKER = "__scheduler_cancel_intent_v1__:cleanup"
ACK_EVENT = "training.job.cancel_cleanup_confirmed"
_DISPATCH_EVENT = "training.job.dispatch_identity"
_PREPARED_EVENT = "training.job.dispatch_prepared_before_issue"
_RECOVERED_EVENT = "training.job.dispatch_preissue_requeued"
_FENCE_EVENT = "training.job.cancel_cleanup_pending"
_HANDLE = re.compile(r"dispatch-[a-f0-9]{64}\Z")
_FIELDS = ("id", "aggregate_id", "project_id", "event_type", "payload_json", "idempotency_key")


def _row(data, key, event):
    """按幂等键读取唯一的取消事实记录。

    Raises:
        ValueError: 命中多条记录，或记录身份与键、事件类型不符。
    """
    page = data.repository("JobOutboxEvent").list(DataQuery(
        filters=(DataFilter("idempotency_key", "eq", key),), page_size=2, select=_FIELDS,
    ))
    if not page.records:
        return None
    if len(page.records) != 1:
        raise ValueError("ambiguous cancellation fact")
    row = page.records[0]
    if row.fields["idempotency_key"] != key or row.fields["event_type"] != event:
        raise ValueError("cancellation fact identity mismatch")
    return row


def _payload(row, job_id):
    """取出取消事实的载荷，并复验任务与项目归属一致。

    Raises:
        ValueError: 任务或项目归属不匹配。
    """
    if row is None:
        return None
    payload = dict(row.fields["payload_json"])
    if str(row.fields["aggregate_id"]) != job_id or payload.get("job_id") != job_id:
        raise ValueError("cancellation fact job mismatch")
    if str(row.fields["project_id"]) != payload.get("project_id"):
        raise ValueError("cancellation fact project mismatch")
    return payload


def _create(transaction, payload, key, event, *, published):
    """幂等写入取消事实：已存在且载荷一致时复用，否则新建。

    Raises:
        ValueError: 已存在记录但载荷被改动。
    """
    repo = transaction.repository("JobOutboxEvent")
    existing = _row(transaction, key, event)
    if existing is not None:
        if _payload(existing, payload["job_id"]) != payload:
            raise ValueError("cancellation fact changed")
        return str(existing.key.id)
    row = repo.create(CreateRecord({
        "aggregate_id": payload["job_id"], "project_id": payload["project_id"],
        "event_type": event, "payload_json": payload, "published": published,
    }), idempotency_key=key, select=("event_type",))
    return str(row.key.id)


def pending_fence(data, job_id):
    """读取待清理的取消围栏事实。"""
    return _payload(_row(data, "cancel-cleanup:" + job_id, _FENCE_EVENT), job_id)


def cleanup_receipt(data, job_id):
    """读取清理确认回执事实。"""
    return _payload(_row(data, "cancel-cleanup-ack:" + job_id, ACK_EVENT), job_id)


def require_cleanup(data, job_id):
    """要求清理回执与围栏完全一致后才允许释放资源。

    Raises:
        PluginConflictError: 回执缺失或与围栏不一致。
    """
    fence = pending_fence(data, job_id)
    if fence is not None:
        receipt = cleanup_receipt(data, job_id)
        if receipt is None or any(receipt.get(key) != value for key, value in fence.items()):
            raise PluginConflictError("训练环境仍在停止及清理，确认完成前不得释放资源")


def record_preissue_prepare(transaction, *, binding, job_version):
    """Record the prepared job before the Venv scheduler can issue any RPC."""
    payload = {
        "job_id": binding.job_id, "project_id": binding.project_id,
        "exec_handle": binding.exec_handle_id, "node_uuid": binding.node_uuid,
        "runner_kind": "venv", "job_version": job_version,
        "allocation_ids": list(binding.allocation_ids),
    }
    _create(transaction, payload, "dispatch-prepared:" + binding.dispatch_id,
            _PREPARED_EVENT, published=True)


def preissue_requeue_proof(transaction, *, entry, intent, dispatch_id):
    """Return the previous prepared handle only when it is proven unissued."""
    from .dispatch_ledger import _lookup

    if (entry is None or entry.id != intent.entry_id or entry.job_id != intent.job_id
            or entry.state != "allocating" or entry.gang_id is not None
            or entry.version != intent.entry_version or entry.state_changed_at != intent.transitioned_at
            or entry.last_error or intent.runner_kind != "venv"
            or pending_fence(transaction, intent.job_id) is not None
            or cleanup_receipt(transaction, intent.job_id) is not None):
        return None
    job = transaction.repository("TrainingJob").get(key=RecordKey(intent.job_id), select=(
        "project_id", "state", "runner_exec_handle", "runner_kind", "assigned_node_uuids_json",
        "assigned_gpu_alloc_ids_json", "started_at", "finished_at", "exit_code",
    ))
    allocation_ids = tuple(item.allocation_id for item in intent.allocations)
    if (job is None or str(job.fields["project_id"]) != intent.project_id
            or job.fields["state"] != "allocating" or job.fields["runner_kind"] != "venv"
            or job.version != intent.job_version + 1
            or tuple(job.fields["assigned_node_uuids_json"]) != (intent.node_uuid,)
            or tuple(job.fields["assigned_gpu_alloc_ids_json"]) != allocation_ids
            or any(job.fields.get(field) is not None for field in ("started_at", "finished_at", "exit_code"))):
        return None
    previous = str(job.fields["runner_exec_handle"] or "")
    current = "dispatch-" + dispatch_id
    if not _HANDLE.fullmatch(previous) or not _HANDLE.fullmatch(current) or previous == current:
        return None
    witness = _payload(_row(transaction, "dispatch-prepared:" + previous[9:], _PREPARED_EVENT), intent.job_id)
    if witness is None or {
        **witness, "allocation_ids": tuple(witness["allocation_ids"]),
    } != {
        "job_id": intent.job_id, "project_id": intent.project_id, "exec_handle": previous,
        "node_uuid": intent.node_uuid, "runner_kind": "venv", "job_version": job.version,
        "allocation_ids": allocation_ids,
    }:
        return None
    # Identity is written under the same job lock *before* any Venv RPC.
    # A missing identity without this positive prepare witness is not evidence.
    for handle in (previous, current):
        if (_row(transaction, "dispatch-identity:" + handle[9:], _DISPATCH_EVENT) is not None
                or _lookup(transaction, handle) is not None):
            return None
    for model in ("TrainingJobAttempt", "TrainingReliableOutputCursor"):
        page = transaction.repository(model).list(DataQuery(
            filters=(DataFilter("job_id", "eq", intent.job_id),), page_size=1, select=("job_id",),
        ))
        if page.total or page.records:
            return None
    if _row(transaction, "dispatch-preissue-requeued:" + previous[9:], _RECOVERED_EVENT) is not None:
        return None
    return previous


def record_preissue_requeue(transaction, *, intent, previous):
    _create(transaction, {
        "job_id": intent.job_id, "project_id": intent.project_id,
        "exec_handle": previous, "node_uuid": intent.node_uuid,
        "runner_kind": "venv", "queue_entry_version": intent.entry_version,
    }, "dispatch-preissue-requeued:" + previous[9:], _RECOVERED_EVENT, published=True)


def record_dispatch(transaction, *, entry, job_id, project_id, dispatch_id, node_uuid, queue_entry_version):
    """在派发事务内登记精确的派发身份事实。

    Raises:
        PluginConflictError: 队列版本已变化、任务已请求取消或执行绑定不一致。
    """
    handle = "dispatch-" + dispatch_id
    if (not _HANDLE.fullmatch(handle) or entry.state != "allocating"
            or entry.version != queue_entry_version or entry.job_id != job_id):
        raise PluginConflictError("派发队列版本已变化")
    if pending_fence(transaction, job_id) is not None:
        raise PluginConflictError("训练任务已请求取消")
    job = transaction.repository("TrainingJob").get(
        key=RecordKey(job_id), select=("project_id", "state", "runner_exec_handle", "runner_kind", "assigned_node_uuids_json"),
    )
    if (job is None or str(job.fields["project_id"]) != project_id or job.fields["state"] not in {"allocating", "dispatching"}
            or job.fields["runner_exec_handle"] != handle or job.fields["runner_kind"] != "venv"
            or tuple(job.fields["assigned_node_uuids_json"]) != (node_uuid,)):
        raise PluginConflictError("派发执行绑定已经变化")
    payload = {
        "job_id": job_id, "project_id": project_id, "entry_id": entry.id,
        "queue_entry_version": queue_entry_version, "dispatch_id": dispatch_id,
        "exec_handle": handle, "node_uuid": node_uuid, "runner_kind": "venv",
        "reserved_started_at": int(entry.state_changed_at.timestamp()) if entry.state_changed_at else None,
    }
    _create(transaction, payload, "dispatch-identity:" + dispatch_id, _DISPATCH_EVENT, published=True)


def prepare_fence(transaction, entry, *, job_id):
    """捕获确切的活跃 Venv 执行，绝不推断后续队列世代。

    非 Venv 或尚未绑定执行的任务返回 None。缺少持久派发身份的历史存活执行
    可以被围栏保护，但没有凭据不得释放资源。

    Raises:
        PluginConflictError: 执行句柄或节点绑定无法确认。
        ValueError: 派发绑定或队列身份发生变化。
    """
    if entry is None or entry.gang_id is not None or entry.state not in {"allocating", "dispatched"}:
        return None
    if entry.last_error == MARKER:
        current = pending_fence(transaction, job_id)
        if current is None or current["entry_id"] != entry.id:
            raise ValueError("cancel fence queue identity changed")
        return current
    job = transaction.repository("TrainingJob").get(
        key=RecordKey(job_id),
        select=("project_id", "state", "runner_kind", "runner_exec_handle", "assigned_node_uuids_json", "started_at"),
    )
    if job is None or job.fields.get("runner_kind") != "venv":
        return None
    if job.fields.get("state") not in {"allocating", "dispatching", "running"}:
        return None
    handle = str(job.fields.get("runner_exec_handle") or "")
    nodes = job.fields.get("assigned_node_uuids_json") or []
    if not _HANDLE.fullmatch(handle) or len(nodes) != 1:
        raise PluginConflictError("运行环境仍在初始化，无法确认取消目标")
    dispatch_id = handle[len("dispatch-"):]
    project_id = str(job.fields["project_id"])
    identity = _payload(_row(transaction, "dispatch-identity:" + dispatch_id, _DISPATCH_EVENT), job_id)
    actual_started = parse_datetime_value(job.fields.get("started_at"))
    reservation_started = int(actual_started.timestamp()) if actual_started else None
    if identity is not None:
        if (identity["entry_id"] != entry.id or identity["node_uuid"] != str(nodes[0])
                or identity["project_id"] != project_id or identity["exec_handle"] != handle
                or identity["queue_entry_version"] > entry.version):
            raise ValueError("cancel dispatch binding mismatch")
        generation = identity["queue_entry_version"]
        if reservation_started is None:
            reservation_started = identity.get("reserved_started_at")
    else:
        # 旧版本可能缺少精确的派发回执。分配事务的生命周期标记是唯一可信的
        # 世代凭据；不得根据可变的 QueueEntry 最新版本猜测。
        from ..scheduler.lifecycle_facts import fact_key, _version
        page = transaction.repository("TrainingJobTimelineEvent").list(DataQuery(
            filters=(DataFilter("source_key", "eq", fact_key(job_id, entry.id, "initializing")),),
            page_size=2, select=("job_id", "project_id", "phase", "source", "actor", "started_at"),
        ))
        generation = None
        if len(page.records) == 1:
            marker = page.records[0].fields
            value = _version(marker)
            if (str(marker["job_id"]) == job_id and str(marker["project_id"]) == project_id
                    and marker["phase"] == "initializing" and marker["source"] == "scheduler-lifecycle"
                    and value is not None and value <= entry.version):
                generation = value
                if reservation_started is None:
                    at = parse_datetime_value(marker.get("started_at"))
                    reservation_started = int(at.timestamp()) if at else None
    attempts = transaction.repository("TrainingJobAttempt").list(DataQuery(
        filters=(DataFilter("job_id", "eq", job_id), DataFilter("runner_exec_handle", "eq", handle)),
        page_size=2, select=("job_id", "project_id", "runner_exec_handle"),
    ))
    if len(attempts.records) > 1:
        raise ValueError("取消目标存在多个相同执行尝试")
    attempt_id = None
    if attempts.records:
        attempt = attempts.records[0]
        if str(attempt.fields["project_id"]) != project_id:
            raise ValueError("取消尝试不属于当前项目")
        attempt_id = str(attempt.key.id)
    payload = {
        "job_id": job_id, "project_id": project_id, "entry_id": entry.id,
        "queue_entry_version": generation, "dispatch_id": dispatch_id,
        "exec_handle": handle, "node_uuid": str(nodes[0]), "runner_kind": "venv",
        "attempt_id": attempt_id, "reserved_started_at": reservation_started,
    }
    _create(transaction, payload, "cancel-cleanup:" + job_id, _FENCE_EVENT, published=True)
    return payload


def wire_fence(fence):
    """把围栏事实收敛为可下发给节点的线格式字段。

    Raises:
        PluginConflictError: 派发代次不确定，拒绝下发。
    """
    if not fence or type(fence.get("queue_entry_version")) is not int:
        raise PluginConflictError("取消目标的派发代次不确定，保留资源等待安全清理")
    return {key: fence[key] for key in (
        "job_id", "runner_kind", "exec_handle", "dispatch_id", "queue_entry_version", "node_uuid",
    )}


def mark_pending(transaction, entry, fence):
    """在队列条目上打取消意图标记，供重启后重放识别。"""
    if entry.last_error == MARKER:
        return entry
    rows = transaction.repository("QueueEntry")
    return rows.update(RecordKey(entry.id), UpdateRecord({"last_error": MARKER}), expected_version=entry.version)


def accept_cleanup(transaction, *, job_id, data):
    """校验并落库节点回报的清理回执。

    Args:
        transaction: 当前数据事务。
        job_id: 任务 ID。
        data: 节点回报的回执数据。

    Returns:
        回执事件 ID；已存在一致回执时复用原事件。

    Raises:
        ValueError: 缺少持久请求、回执与派发或执行尝试不匹配、代次冲突。
    """
    fence = pending_fence(transaction, job_id)
    if fence is None:
        raise ValueError("取消清理回执没有持久请求")
    expected = wire_fence(fence)
    if (data.get("state") != "cancelled" or data.get("cancel_cleanup_ack") is not True
            or data.get("handle_id") != expected["exec_handle"]
            or any(data.get(k) != expected[k] for k in ("job_id", "dispatch_id", "queue_entry_version", "node_uuid", "runner_kind"))
            or type(data.get("queue_entry_version")) is not int):
        raise ValueError("取消清理回执与当前派发不匹配")
    job = transaction.repository("TrainingJob").get(
        key=RecordKey(job_id), select=("project_id", "runner_exec_handle", "runner_kind"),
    )
    if (job is None or str(job.fields["project_id"]) != fence["project_id"]
            or job.fields["runner_exec_handle"] != fence["exec_handle"] or job.fields["runner_kind"] != "venv"):
        raise ValueError("取消清理回执不属于当前执行")
    if fence.get("attempt_id"):
        attempt = transaction.repository("TrainingJobAttempt").get(
            key=RecordKey(fence["attempt_id"]), select=("job_id", "project_id", "runner_exec_handle"),
        )
        if (attempt is None or str(attempt.fields["job_id"]) != job_id
                or str(attempt.fields["project_id"]) != fence["project_id"]
                or attempt.fields["runner_exec_handle"] != fence["exec_handle"]):
            raise ValueError("取消清理回执不属于原执行尝试")
    prior = _row(transaction, "cancel-cleanup-ack:" + job_id, ACK_EVENT)
    if prior is not None:
        receipt = _payload(prior, job_id)
        if any(receipt.get(k) != v for k, v in fence.items()):
            raise ValueError("取消清理回执代次冲突")
        return str(prior.key.id)
    entry = transaction.repository("QueueEntry").get(
        key=RecordKey(fence["entry_id"]), select=("job_id", "state", "last_error"),
    )
    if (entry is None or str(entry.fields["job_id"]) != job_id or entry.fields["state"] not in {"allocating", "dispatched"}
            or entry.fields["last_error"] != MARKER):
        raise ValueError("取消清理回执不属于当前等待清理的队列")
    payload = dict(fence, cancel_cleanup_ack=True, confirmed_at=int(system_now().timestamp()))
    return _create(transaction, payload, "cancel-cleanup-ack:" + job_id, ACK_EVENT, published=False)
