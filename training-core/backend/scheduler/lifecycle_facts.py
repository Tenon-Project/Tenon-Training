"""Durable scheduler milestones tied to one committed queue claim generation."""
from __future__ import annotations

from datetime import datetime
from hashlib import sha256

from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, RecordKey, UpdateRecord
from src.plugin_sdk.errors import PluginPermissionError
from src.plugin_sdk.time import parse_datetime_value

SOURCE = "scheduler-lifecycle"
STAGES = {"queued": "进入队列", "scheduling": "开始调度", "initializing": "开始初始化"}


def fact_key(job_id: str, queue_entry_id: str, stage: str) -> str:
    if stage not in STAGES:
        raise ValueError("invalid queue lifecycle identity")
    digest = sha256(f"{job_id}\0{queue_entry_id}\0{stage}".encode()).hexdigest()
    return "scheduler-lifecycle:" + digest


def _version(fields) -> int | None:
    actor = str(fields.get("actor") or "")
    prefix = "scheduler:queue-version:"
    number = actor[len(prefix):] if actor.startswith(prefix) else ""
    return int(number) if number.isdecimal() and len(number) <= 19 else None


def persist_queue_lifecycle(transaction, before, entry, initialized_at: datetime) -> None:
    """Update current execution milestone pointers in the allocation transaction.

    QueueEntry.attempts may reset on manual requeue; only monotone CAS version
    identifies the generation. Replay does not call this function. The previous
    waiting row also provides the exact current queue entry time.
    """
    if (before.state != "waiting" or entry.state != "allocating" or entry.state_changed_at is None
            or entry.id != before.id or entry.job_id != before.job_id or entry.version != before.version + 1):
        raise ValueError("queue lifecycle requires an actual allocation claim")
    queued_at = before.state_changed_at or before.submitted_at
    scheduled_at = entry.state_changed_at
    if not queued_at <= scheduled_at <= initialized_at:
        raise ValueError("queue lifecycle timestamps are out of order")
    try:
        job = transaction.repository("TrainingJob").get(
            key=RecordKey(str(entry.job_id)), select=("project_id", "experiment_id"),
        )
    except PluginPermissionError:
        # A legacy scheduler-only caller cannot bind a Core project. This
        # does not invent a milestone or grant cross-plugin access.
        return
    if job is None:
        return
    if str(job.key.id) != str(entry.job_id) or not job.fields.get("project_id"):
        raise ValueError("queue lifecycle job identity mismatch")
    repository = transaction.repository("TrainingJobTimelineEvent")
    for stage, at in (("queued", queued_at), ("scheduling", scheduled_at), ("initializing", initialized_at)):
        key = fact_key(str(entry.job_id), str(entry.id), stage)
        values = {
            "job_id": str(entry.job_id), "project_id": str(job.fields["project_id"]),
            "experiment_id": (str(job.fields["experiment_id"]) if job.fields.get("experiment_id") else None),
            "phase": stage, "label": STAGES[stage], "status": "completed",
            "started_at": at, "ended_at": at, "duration_seconds": 0,
            "actor": f"scheduler:queue-version:{entry.version}", "error_code": "", "error_summary": "",
            "audit_event_id": None, "event_type": "training.job.lifecycle." + stage,
            "source": SOURCE,
        }
        page = repository.list(DataQuery(
            filters=(DataFilter("source_key", "eq", key),), page_size=2,
            select=("source_key", "job_id", "project_id", "phase", "source", "actor", "started_at"),
        ))
        if not page.records:
            repository.create(CreateRecord(values), idempotency_key=key, select=("source_key",))
            continue
        if len(page.records) != 1:
            raise ValueError("ambiguous queue lifecycle marker")
        current = page.records[0]
        fields = current.fields
        generation = _version(fields)
        if (fields.get("source_key") != key or str(fields.get("job_id")) != str(entry.job_id)
                or str(fields.get("project_id")) != str(job.fields["project_id"])
                or fields.get("phase") != stage or fields.get("source") != SOURCE
                or generation is None or generation > entry.version):
            raise ValueError("queue lifecycle marker identity mismatch")
        if generation == entry.version:
            if parse_datetime_value(fields["started_at"]) != at:
                raise ValueError("queue lifecycle replay timestamp mismatch")
            continue
        repository.update(RecordKey(current.key.id), UpdateRecord(values),
                          expected_version=current.version, select=("source_key",))


def read_queue_lifecycle(data, job, entry) -> dict[str, datetime]:
    """Only current queue generation, exact task/project, no unrelated events."""
    if entry is None or str(entry.job_id) != str(job.id) or entry.state == "waiting":
        return {}
    result = {}
    generations = set()
    repository = data.repository("TrainingJobTimelineEvent")
    for stage in STAGES:
        key = fact_key(str(job.id), str(entry.id), stage)
        page = repository.list(DataQuery(
            filters=(DataFilter("source_key", "eq", key),), page_size=2,
            select=("source_key", "job_id", "project_id", "phase", "source", "actor", "started_at"),
        ))
        if len(page.records) != 1:
            return {}
        fields = page.records[0].fields
        generation = _version(fields)
        if (fields.get("source_key") != key or str(fields.get("job_id")) != str(job.id)
                or str(fields.get("project_id")) != str(job.project_id)
                or fields.get("phase") != stage or fields.get("source") != SOURCE
                or generation is None or not 1 <= generation <= entry.version):
            return {}
        generations.add(generation)
        result[stage] = parse_datetime_value(fields["started_at"])
    # All three stages are written in one atomic generation. A still-allocating
    # entry can prove that it owns that generation using its current claim time.
    if not all(result.values()) or len(generations) != 1 or (entry.state == "allocating" and result["scheduling"] != entry.state_changed_at):
        return {}
    return result
