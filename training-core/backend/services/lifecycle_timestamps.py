"""Read-only execution milestone times; absent evidence remains null."""
from __future__ import annotations

from src.plugin_sdk.optional_member import read_optional_member
from datetime import datetime
from src.plugin_sdk.data import DataFilter, DataQuery, DataSort, RecordKey
from ..repositories.job_observability import JobObservabilityRepository
from .execution_phase import TERMINAL, confirmed_run_start

_KEYS = ("queued", "scheduling", "initializing", "running", "completed")


def _time(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return value if isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None else None


def _within(value, lower=None, upper=None):
    value = _time(value)
    return value if value and (lower is None or value >= lower) and (upper is None or value <= upper) else None


def _selected_attempt(job, data):
    handle = str(read_optional_member(job, lambda member: member.runner_exec_handle, '') or "")
    if not handle:
        return None
    page = data.repository("TrainingJobAttempt").list(DataQuery(
        filters=(DataFilter("job_id", "eq", str(job.id)),
                 DataFilter("project_id", "eq", str(job.project_id)),
                 DataFilter("runner_exec_handle", "eq", handle)),
        ordering=(DataSort("attempt_no", "desc"),), page_size=2,
        select=("job_id", "project_id", "runner_exec_handle", "attempt_no", "created_at",
                "started_at", "finished_at", "assigned_gpu_alloc_ids_json"),
    ))
    if len(page.records) != 1:
        return None
    record = page.records[0]
    fields = record.fields
    if (str(fields.get("job_id")) != str(job.id) or str(fields.get("project_id")) != str(job.project_id)
            or fields.get("runner_exec_handle") != handle):
        return None
    return record


def _events(job, data, event_type):
    facts = []
    for event in JobObservabilityRepository(data).events(str(job.id), event_type=event_type):
        payload = event.payload_json
        if (str(payload.get("job_id")) != str(job.id) or str(payload.get("project_id")) != str(job.project_id)):
            continue
        at = _time(payload.get("transitioned_at")) or _time(event.created_at)
        if at:
            facts.append((at, payload))
    return sorted(facts, key=lambda item: item[0])


def lifecycle_timestamps(job, *, data, phase=None):
    """Phase times scoped to the current task and selected attempt/reservations.

    A later requeue invalidates earlier schedule/initialization evidence. GPU
    initialization begins when the last of the exact selected resources was
    reserved. CPU reservations have no created timestamp: a committed dispatch
    is the first durable initialization milestone, not an invented reservation.
    """
    result = dict.fromkeys(_KEYS)
    submitted = _time(read_optional_member(job, lambda member: member.submitted_at, None))
    state = str(job.state)
    terminal = state in TERMINAL
    finished = _within(read_optional_member(job, lambda member: member.finished_at, None), submitted) if terminal else None
    result["completed"] = finished
    attempt = None
    try:
        attempt = _selected_attempt(job, data)
    except Exception:
        pass
    fields = attempt.fields if attempt else {}
    attempt_no = fields.get("attempt_no")
    older_binding = False
    if attempt is None:
        try:
            latest = data.repository("TrainingJobAttempt").list(DataQuery(
                filters=(DataFilter("job_id", "eq", str(job.id)),
                         DataFilter("project_id", "eq", str(job.project_id))),
                ordering=(DataSort("attempt_no", "desc"),), page_size=1,
                select=("job_id", "project_id", "attempt_no", "runner_exec_handle"),
            ))
            if latest.records:
                identity = latest.records[0].fields
                if str(identity.get("job_id")) == str(job.id) and str(identity.get("project_id")) == str(job.project_id):
                    attempt_no = identity.get("attempt_no")
                    latest_handle = str(identity.get("runner_exec_handle") or "")
                    older_binding = bool(latest_handle and latest_handle != str(read_optional_member(job, lambda member: member.runner_exec_handle, '') or ""))
        except Exception:
            pass
    transitions = []
    try:
        transitions = [(at, item) for at, item in _events(job, data, "training.job.state_changed")
                       if _within(at, submitted, finished)]
    except Exception:
        pass
    requeues = [at for at, item in transitions if item.get("new_state") == "queued" and item.get("old_state") != "queued"]
    current_queue = max(requeues) if requeues else (submitted if not older_binding and (not isinstance(attempt_no, int) or attempt_no <= 1) else None)
    result["queued"] = current_queue
    public = str(phase or state)
    if public == "queued":
        try:
            from ..scheduler.repositories import SchedulerDataRepository
            current = SchedulerDataRepository(data).get_queue_entry_by_job(str(job.id))
            if current is not None and str(current.job_id) == str(job.id) and current.state == "waiting":
                waiting_at = _within(current.state_changed_at or current.submitted_at, current_queue or submitted)
                if waiting_at:
                    result["queued"] = waiting_at
        except Exception:
            pass
        return {key: value.isoformat() if value else None for key, value in result.items()}
    # Unbound transition events cannot prove current scheduling if the latest
    # attempt has no independently retained requeue boundary.
    if current_queue is not None:
        scheduling = [at for at, item in transitions if at >= current_queue
                      and item.get("old_state") == "queued" and item.get("new_state") == "allocating"]
        result["scheduling"] = max(scheduling) if scheduling else None
    queue_entry = None
    durable = {}
    try:
        from ..scheduler.repositories import SchedulerDataRepository
        from ..scheduler.lifecycle_facts import read_queue_lifecycle
        queue_entry = SchedulerDataRepository(data).get_queue_entry_by_job(str(job.id))
        if queue_entry is not None and str(queue_entry.job_id) != str(job.id):
            queue_entry = None
        if queue_entry is not None and queue_entry.state != "waiting":
            durable = read_queue_lifecycle(data, job, queue_entry)
    except Exception:
        durable = {}
    proven_queue = _within(durable.get("queued"), current_queue or submitted, finished)
    if proven_queue is not None:
        current_queue = proven_queue
        result["queued"] = proven_queue
    proven_schedule = _within(durable.get("scheduling"), current_queue or submitted, finished)
    if proven_schedule is not None:
        result["scheduling"] = proven_schedule
    elif (not terminal and current_queue is not None and result["scheduling"] is None
            and queue_entry is not None and queue_entry.state == "allocating"):
        result["scheduling"] = _within(queue_entry.state_changed_at, current_queue)
    lower = result["scheduling"] or current_queue
    handle = str(read_optional_member(job, lambda member: member.runner_exec_handle, '') or "")
    # Exact selected IDs only; no scan of every job allocation or node-wide facts.
    assigned = set(map(str, read_optional_member(job, lambda member: member.assigned_gpu_alloc_ids, ()) or ()))
    attempt_ids = set(map(str, fields.get("assigned_gpu_alloc_ids_json") or ()))
    ids = assigned or attempt_ids
    binding_mismatch = bool(assigned and attempt_ids and assigned != attempt_ids)
    if binding_mismatch:
        ids = set()
    gpu_times = []
    if ids and len(ids) <= 128 and (not isinstance(attempt_no, int) or attempt_no <= 1 or current_queue is not None):
        try:
            for allocation_id in ids:
                row = data.repository("GpuAllocation").get(
                    RecordKey(allocation_id), select=("job_id", "reserved_at"),
                )
                if row is None or str(row.key.id) != allocation_id or str(row.fields.get("job_id")) != str(job.id):
                    gpu_times = []
                    break
                at = _within(row.fields.get("reserved_at"), lower or submitted, finished)
                if at is None:
                    gpu_times = []
                    break
                gpu_times.append(at)
        except Exception:
            gpu_times = []
    proven_init = _within(durable.get("initializing"), proven_schedule or lower or submitted, finished)
    if proven_schedule is not None and proven_init is not None and not binding_mismatch:
        # Reactivated GPU rows keep the old auto_now_add reserved_at; the
        # current generation's transaction marker is authoritative instead.
        result["initializing"] = proven_init
    elif gpu_times and len(gpu_times) == len(ids):
        result["initializing"] = max(gpu_times)
    elif (queue_entry is not None and queue_entry.state == "ready" and public == "initializing"
          and not ids and not binding_mismatch):
        # CPU-only current ready entry records exact resource selection; no
        # reservation creation timestamp exists on NodeComputeReservation.
        result["initializing"] = _within(queue_entry.state_changed_at, lower or submitted)
    elif handle and attempt and not binding_mismatch:
        try:
            facts = _events(job, data, "training.job.dispatch_committed.v3")
            committed = [
                at for at, item in facts if item.get("exec_handle_id") == handle
                and str(item.get("attempt_id")) == str(attempt.key.id)
                and item.get("attempt_no") == attempt_no
                and item.get("new_state") == "dispatching"
                and isinstance(item.get("allocation_ids"), (list, tuple))
                and set(map(str, item["allocation_ids"])) == ids
                and _within(at, lower or submitted, finished)
            ]
            if committed:
                result["initializing"] = min(committed)
        except Exception:
            pass
    if public == "scheduling":
        result["initializing"] = None
    if attempt:
        running = _within(fields.get("started_at"), lower or submitted, finished)
        if running is None and state == "running" and current_queue is not None:
            running = _within(read_optional_member(job, lambda member: member.started_at, None), lower or submitted, finished)
        # Legacy exact attempts can have synthetic start == finish or no start.
        if running and finished and running == finished and state != "completed":
            running = None
    elif not older_binding and not requeues and (not isinstance(attempt_no, int) or attempt_no <= 1):
        running = _within(confirmed_run_start(job), lower or submitted, finished)
    else:
        running = None
    if public in {"queued", "scheduling", "initializing"}:
        running = None
    result["running"] = running
    if running and result["initializing"] and result["initializing"] > running:
        result["initializing"] = None
    return {key: value.isoformat() if value else None for key, value in result.items()}
