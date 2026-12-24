"""Retry exact fenced cancellation and persisted cleanup after worker/Node restart."""
from __future__ import annotations

from datetime import timedelta
from src.plugin_sdk import Log
from src.plugin_sdk.data import DataFilter, DataQuery, DataSort, RecordKey, UpdateRecord
from src.plugin_sdk.errors import PluginConflictError
from src.plugin_sdk.events import PluginEvent
from src.plugin_sdk.time import parse_datetime_value, system_now
from ...repositories.cancellation_fence import (
    ACK_EVENT, MARKER, _FENCE_EVENT, _payload, cleanup_receipt, pending_fence, wire_fence,
)
from ..repositories import SchedulerDataRepository
from ..compute_resources import active_reservations

SCAN_TASK = "training_core.scan_pending_cancellations"
RETRY_TASK = "training_core.retry_pending_cancellation"
_PENDING = "cancel-reconcile-pending"
_DONE = "cancel-reconcile-done"
# Node stop 60s + serial cleanup 600s, allow transport/worker overhead.
_CLAIM_SECONDS = 900
_BACKOFF = (5, 15, 30, 60, 120, 300)
_FIELDS = ("id", "aggregate_id", "project_id", "event_type", "payload_json", "idempotency_key",
           "published", "publish_claim_token", "publish_claimed_at", "failure_count", "last_attempted_at")


def _backoff(attempts: int) -> int:
    return _BACKOFF[min(max(attempts - 1, 0), len(_BACKOFF) - 1)]


def _eligible(row, now) -> bool:
    if row is None or row.fields["event_type"] != _FENCE_EVENT or row.fields["published"] is not True:
        return False
    if row.fields.get("publish_claim_token") not in ("", _PENDING):
        return False
    due = parse_datetime_value(row.fields.get("publish_claimed_at"))
    return due is None or due <= now


def _get(data, fence_id):
    return data.repository("JobOutboxEvent").get(key=RecordKey(str(fence_id)), select=_FIELDS)


def _current(data, fence):
    job = data.repository("TrainingJob").get(key=RecordKey(fence["job_id"]),
        select=("project_id", "state", "runner_kind", "runner_exec_handle", "assigned_node_uuids_json",
                "submitted_by_user_id", "actual_gpu_hours"))
    entry = data.repository("QueueEntry").get(key=RecordKey(fence["entry_id"]),
        select=("job_id", "state", "last_error"))
    if (job is None or entry is None or str(job.fields["project_id"]) != fence["project_id"]
            or str(entry.fields["job_id"]) != fence["job_id"]
            or job.fields["runner_kind"] != "venv" or job.fields["runner_exec_handle"] != fence["exec_handle"]
            or tuple(job.fields.get("assigned_node_uuids_json") or ()) != (fence["node_uuid"],)):
        raise ValueError("持久取消请求与当前任务或节点绑定不符")
    return job, entry


def _done(data, fence, job, entry, receipt):
    if (receipt is None or job.fields["state"] != "cancelled" or job.fields["actual_gpu_hours"] is None
            or entry.fields["state"] != "done"):
        return False
    active = data.repository("GpuAllocation").list(DataQuery(
        filters=(DataFilter("job_id", "eq", fence["job_id"]), DataFilter("state", "in", ("reserved", "active"))),
        page_size=1, select=("job_id", "state"),
    ))
    return not active.records and not tuple(active_reservations(data, DataFilter("job_id", "eq", fence["job_id"])))


def _enqueue(plugin, row):
    task = {"fence_id": str(row.key.id), "expected_version": row.version}
    plugin.host_enqueue_task("default", RETRY_TASK, task,
        idempotency_key=f"cancel-reconcile:{row.key.id}:{row.version}")


def enqueue_cancel_fence(plugin, job_id):
    """Urgent event path: same CAS/version task as periodic scan."""
    now = system_now()
    data = plugin.ctx.data
    result = data.repository("JobOutboxEvent").list(DataQuery(
        filters=(DataFilter("idempotency_key", "eq", "cancel-cleanup:" + job_id),),
        page_size=2, select=_FIELDS,
    ))
    if len(result.records) != 1:
        raise ValueError("取消请求缺少持久闸门")
    row = result.records[0]
    if _eligible(row, now):
        _enqueue(plugin, row)


def scan_pending_cancellations(plugin, payload):
    if type(payload) is not dict or payload:
        raise ValueError("invalid cancellation scan payload")
    now = system_now()
    repository = plugin.ctx.data.repository("JobOutboxEvent")
    seen = set()
    queued = 0
    # Each query is indexed by existing event/claim fields, bounded independently.
    # Internal fence rows remain published=True; the ordinary publisher ignores them.
    for token in ("", _PENDING):
        for due in (DataFilter("publish_claimed_at", "is_null", True),
                    DataFilter("publish_claimed_at", "lt", now)):
            page = repository.list(DataQuery(
                filters=(DataFilter("event_type", "eq", _FENCE_EVENT), DataFilter("published", "eq", True),
                         DataFilter("publish_claim_token", "eq", token), due),
                page_size=25, ordering=(DataSort("created_at"), DataSort("id")), select=_FIELDS,
            ))
            for row in page.records:
                key = str(row.key.id)
                if key in seen or not _eligible(row, now):
                    continue
                seen.add(key)
                try:
                    _enqueue(plugin, row)
                    queued += 1
                except Exception as exc:
                    Log.warning(f"[training-core] cancellation retry enqueue failed: {type(exc).__name__}")
    return {"queued": queued}


def retry_pending_cancellation(plugin, payload):
    if (type(payload) is not dict or set(payload) != {"fence_id", "expected_version"}
            or type(payload["fence_id"]) is not str or not payload["fence_id"]
            or type(payload["expected_version"]) is not int):
        raise ValueError("invalid cancellation retry payload")
    now = system_now()
    data = plugin.ctx.data
    fence_id = payload["fence_id"]
    with data.transaction() as tx:
        row = _get(tx, fence_id)
        if not _eligible(row, now) or row.version != payload["expected_version"]:
            return {"status": "stale"}
        job_id = str(row.fields["aggregate_id"])
        fence = _payload(row, job_id)
        if pending_fence(tx, job_id) != fence:
            raise ValueError("取消闸门身份变化")
        SchedulerDataRepository(data)._acquire_job_allocation_guard(tx, job_id)
        current = _get(tx, fence_id)
        if not _eligible(current, now) or current.version != row.version:
            return {"status": "stale"}
        attempts = min(int(row.fields.get("failure_count") or 0) + 1, 2**31-1)
        # Persist claim BEFORE any external Node/Runner event. A crash or long
        # action cannot hammer the same generation; expiry is later retried.
        claim = tx.repository("JobOutboxEvent").update(RecordKey(fence_id), UpdateRecord({
            "publish_claim_token": _PENDING, "publish_claimed_at": now + timedelta(seconds=_CLAIM_SECONDS),
            "failure_count": attempts, "last_attempted_at": now,
        }), expected_version=row.version, select=("version",))
    error = ""
    completed = False
    try:
        job, entry = _current(data, fence)
        receipt = cleanup_receipt(data, job_id)
        if _done(data, fence, job, entry, receipt):
            completed = True
        elif receipt is not None:
            # Already-proven cleanup: never touch the Node again. Replay the
            # exact persisted receipt until state/accounting/resource release converge.
            from .terminal_events_v3 import handle_cancel_cleanup_confirmed_v3
            handle_cancel_cleanup_confirmed_v3(plugin, PluginEvent(ACK_EVENT, receipt, "training-core"))
        else:
            if (job.fields["state"] not in {"allocating", "dispatching", "running"}
                    or entry.fields["state"] not in {"allocating", "dispatched"}
                    or entry.fields["last_error"] != MARKER):
                raise ValueError("取消任务当前状态不允许重发节点清理")
            request = wire_fence(fence)
            request["actor_context"] = {"user_id": int(job.fields["submitted_by_user_id"]), "service_caller_plugin_id": "training-scheduler"}
            # Strict host event transport: subscriber failure cannot be silently
            # mistaken for a cleanup acknowledgment.
            plugin.publish_event_strict("training.scheduler.job.cancel_requested", request)
        job, entry = _current(data, fence)
        completed = _done(data, fence, job, entry, cleanup_receipt(data, job_id))
    except Exception as exc:
        error = type(exc).__name__
        Log.warning(f"[training-core] pending cancellation retained: {error}")
    try:
        data.repository("JobOutboxEvent").update(RecordKey(fence_id), UpdateRecord({
            "publish_claim_token": _DONE if completed else _PENDING,
            "publish_claimed_at": None if completed else system_now() + timedelta(seconds=_backoff(attempts)),
            "last_error": "" if completed else error,
        }), expected_version=claim.version, select=("version",))
    except PluginConflictError:
        # A newer reconcile claim owns recovery. Never overwrite it.
        return {"status": "superseded"}
    return {"status": "done" if completed else "retry", "attempts": attempts}
