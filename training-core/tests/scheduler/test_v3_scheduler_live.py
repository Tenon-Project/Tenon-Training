from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from test_v3_scheduler_delivery import _receipt_payload
from test_v3_scheduler_host_adapter import _job_payload


pytestmark = pytest.mark.unit


def test_idle_cycle_still_reconciles_dispatches(monkeypatch):
    from backend.scheduler.services import scheduler_live_v3 as live, dispatch_reconcile
    from src.plugin_sdk.data import PageDTO

    reads, reconciles = [], []
    def read(query):
        reads.append(query)
        return PageDTO((), 0, 1, query.page_size)

    def reconcile(*args, **kwargs):
        reconciles.append(True)
        return 0

    monkeypatch.setattr(dispatch_reconcile, "run_due_dispatch_reconciles", reconcile)
    data = SimpleNamespace(repository=lambda model: SimpleNamespace(list=read))
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=data))
    stats = live.run_scheduler_tick_v3(plugin, {}, call_training_core=lambda *args, **kwargs: None)
    assert reconciles == [True] and len(reads) == 1
    assert stats["scanned"] == stats["dispatched"] == stats["gang"]["scanned"] == 0


@pytest.mark.parametrize("total", [0, 499, 500, 501, 1001])
def test_queue_projection_reads_all_pages(total):
    from backend.scheduler.repositories import SchedulerDataRepository
    from src.plugin_sdk.data import PageDTO, RecordDTO, RecordKey

    pages = []
    def read(query):
        pages.append(query.page)
        start = (query.page - 1) * query.page_size
        rows = tuple(RecordDTO(RecordKey(i), {
            "job_id": str(i), "state": "waiting", "priority": 1, "attempts": 0, "last_error": "",
        }) for i in range(start, min(start + query.page_size, total)))
        return PageDTO(rows, total, query.page, query.page_size)

    data = SimpleNamespace(repository=lambda model: SimpleNamespace(list=read))
    assert len(SchedulerDataRepository(data).queue_display_snapshot()) == total
    assert pages == list(range(1, max(1, (total + 499) // 500) + 1))


@pytest.mark.parametrize("notification_fails", (False, True))
@pytest.mark.parametrize("archive_pending", (False, True))
def test_v3_live_tick_runs_real_host_and_data_adapter_cycle(monkeypatch, notification_fails: bool, archive_pending: bool) -> None:
    from backend.scheduler.services.scheduler_live_v3 import run_scheduler_tick_v3

    from backend.repositories.dispatch_ledger import EVENT
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.services.v3_scheduler_job_api import _request, _response
    from backend.services.v3_scheduler_job_state import SchedulerJobStateV3Service
    from src.plugin_sdk.data import DataFilter, DataQuery, RecordKey, UpdateRecord
    from test_v3_terminal_reconciliation import _device, _host_with_allocation_relation
    from test_v3_training_job_state_repository import _create_job, _job_host

    host = _host_with_allocation_relation()
    # Both the scheduler and Core state machine use the same transactional test store.
    models = host.gateway.declared_v3_models
    core_models = _job_host().gateway.declared_v3_models
    models["TrainingJob"] = core_models["TrainingJob"]
    models["TrainingJob"].operations.add("get")
    models["TrainingJobAttempt"] = core_models["TrainingJobAttempt"]
    outbox = models["JobOutboxEvent"]
    core_outbox = core_models["JobOutboxEvent"]
    outbox.fields.update(core_outbox.fields)
    outbox.readable_fields.update(core_outbox.readable_fields)
    outbox.writable_fields.update(core_outbox.writable_fields)
    timeline_fields = {
        "job_id": "str", "project_id": "str", "experiment_id": "str",
        "phase": "str", "label": "str", "status": "str", "started_at": "datetime",
        "ended_at": "datetime", "duration_seconds": "int", "actor": "str",
        "error_code": "str", "error_summary": "str", "audit_event_id": "str",
        "event_type": "str", "source": "str", "source_key": "str", "version": "int",
    }
    host.declare_model("TrainingJobTimelineEvent",
        fields={"id": "uuid", **timeline_fields},
        operations=("list", "create", "update"),
        readable_fields=tuple(timeline_fields),
        writable_fields=tuple(k for k in timeline_fields if k not in ("version", "source_key")),
        filters={"source_key": ("eq",)}, idempotency_field="source_key",
    )
    job = _create_job(host)
    job_id = str(job.key.id)
    data = host.context().data
    repository = SchedulerDataRepository(data)
    repository.enqueue_queue_entry(job_id=job_id, priority=10)
    repository.save_gpu_device({**_device(), "accelerator_id": "gpu-0"})
    core = SchedulerJobStateV3Service(data, caller_plugin_id="training-scheduler")
    plugin_calls: list[tuple[str, str]] = []
    core_calls: list[str] = []
    queue_notifications = []

    def queue_changed(job_ids):
        assert tuple(job_ids) == (job_id,)
        current_entry = repository.get_queue_entry_by_job(job_id)
        persisted = data.repository("TrainingJob").get(key=RecordKey(job_id))
        # This observes the transactionally committed projection, not a
        # speculative scheduling or running phase.
        queue_notifications.append((current_entry.state, persisted.fields["state"]))
        if notification_fails and len(queue_notifications) == 1:
            raise RuntimeError("simulated SSE transport failure")

    monkeypatch.setattr(
        "backend.services.queue_realtime_stream.publish_queue_job_updates",
        queue_changed,
    )

    def call_plugin_api(plugin_id: str, api_name: str, payload: dict[str, object]):
        plugin_calls.append((plugin_id, api_name))
        assert (plugin_id, api_name) == ("training-runner-docker", "training.runner.dispatch.v3")
        # Actual runner can take minutes to prepare. The user must already be
        # notified of the resource reservation before the blocking RPC starts.
        assert queue_notifications == [("allocating", "allocating")]
        return _receipt_payload(payload)

    plugin = SimpleNamespace(
        ctx=host.context(),
        get_inventory_nodes=lambda: (
            SimpleNamespace(node_id="node-a", status="online", cpu_model="Example CPU", cpu_count=16, memory_bytes=64 * 1024**3, storage_total_bytes=100 * 1024**3, storage_free_bytes=70 * 1024**3),
        ),
        host_resolve_runner=lambda kind: (
            "training-runner-docker" if kind == "docker" else None
        ),
        call_plugin_api=call_plugin_api,
        call_plugin_api_delegated=(
            lambda plugin_id, api_name, _reference, _purpose, payload:
            call_plugin_api(plugin_id, api_name, payload)
        ),
    )

    update_calls: list[dict[str, object]] = []

    def call_training_core(api_name: str, payload=None, **kwargs):
        if api_name == "training.job.get":
            persisted = data.repository("TrainingJob").get(key=RecordKey(job_id))
            return {
                **_job_payload(), "id": job_id,
                **({"dataset_archive_pending": True} if archive_pending and kwargs.get("require_ready_archives") else {}),
                "submitted_by_user_id": persisted.fields["submitted_by_user_id"],
                "state": persisted.fields["state"], "version": persisted.version,
            }
        if api_name == "training.env.resolve":
            return {"kind": "docker", "spec_json": {"docker_image": "python:3.13"}}
        if api_name == "training.job.dispatch.ensure.v3":
            core_calls.append(api_name)
            return _response(core.ensure_dispatch(_request(payload)), delegation_reference="delegation-ref")
        if api_name == "training.job.dispatch.commit.v3":
            core_calls.append(api_name)
            return _response(core.commit_dispatch(_request(payload)))
        if api_name == "training.job.update_state":
            core_calls.append(api_name)
            update_calls.append(dict(kwargs))
            persisted = data.repository("TrainingJob").get(key=RecordKey(job_id))
            assert persisted.fields["state"] == "dispatching"
            data.repository("TrainingJob").update(
                RecordKey(job_id), UpdateRecord({"state": kwargs["new_state"]}),
                expected_version=persisted.version,
            )
            return {"id": kwargs["job_id"], "state": kwargs["new_state"]}
        raise AssertionError(api_name)

    stats = run_scheduler_tick_v3(
        plugin,
        {
            "scheduling_strategy": {
                "aging": {"enabled": False},
                "fair_share": {"enabled": False},
                "dispatch_limit": 10,
                "waiting_scan_limit": 10,
            },
        },
        now=datetime(2030, 1, 1, tzinfo=timezone.utc),
        call_training_core=call_training_core,
    )

    if archive_pending:
        assert stats["scanned"] == 1 and stats["prepared"] == stats["dispatched"] == 0
        assert stats["retryable"] == 1
        entry = repository.get_queue_entry_by_job(job_id)
        assert entry.state == "waiting" and entry.attempts == 0
        assert entry.last_error == "preparation:正在准备数据集归档"
        assert data.repository("TrainingJob").get(key=RecordKey(job_id)).fields["state"] == "queued"
        assert not plugin_calls and not core_calls
        assert not data.repository("GpuAllocation").list(DataQuery(page_size=1)).records
        return
    assert stats["scanned"] == stats["prepared"] == stats["dispatched"] == 1
    assert stats["no_capacity"] == stats["no_runner"] == 0
    # ensure / commit / running 推进走进程内直调（call_training_core），Runner 派发仍经宿主网关。
    assert plugin_calls == [
        ("training-runner-docker", "training.runner.dispatch.v3"),
    ]
    assert core_calls == [
        "training.job.dispatch.ensure.v3",
        "training.job.dispatch.commit.v3",
        "training.job.update_state",
    ]
    assert len(update_calls) == 1
    assert update_calls[0]["job_id"] == job_id
    assert update_calls[0]["new_state"] == "running"
    assert update_calls[0]["runner_kind"] == "docker"
    assert str(update_calls[0]["runner_exec_handle"]).startswith("dispatch-")
    entry = repository.get_queue_entry_by_job(job_id)
    assert entry is not None and entry.state == "dispatched"
    persisted = data.repository("TrainingJob").get(key=RecordKey(job_id))
    assert persisted.fields["state"] == "running"
    assert queue_notifications == [("allocating", "allocating"), ("dispatched", "running")]
    events = data.repository("JobOutboxEvent").list(DataQuery(
        filters=(DataFilter("event_type", "eq", EVENT),), page_size=2,
    ))
    assert events.total == 1
    ledger = events.records[0].fields["payload_json"]
    assert ledger["phase"] == "done"
    assert ledger["request"]["job_id"] == job_id
    assert ledger["request"]["exec_handle_id"] == persisted.fields["runner_exec_handle"]
    assert ledger["actor_user_id"] == persisted.fields["submitted_by_user_id"]
    milestones = data.repository("TrainingJobTimelineEvent").list(DataQuery(page_size=4))
    assert milestones.total == 3
    assert {item.fields["phase"] for item in milestones.records} == {"queued", "scheduling", "initializing"}
    assert all(item.fields["job_id"] == job_id for item in milestones.records)
    committed = data.repository("JobOutboxEvent").list(DataQuery(
        filters=(DataFilter("event_type", "eq", "training.job.dispatch_committed.v3"),), page_size=2,
    ))
    assert committed.total == 1
    assert committed.records[0].fields["aggregate_id"] == job_id


def test_v3_live_tick_rejects_unknown_payload_before_host_or_data_access() -> None:
    from backend.scheduler.services.scheduler_live_v3 import run_scheduler_tick_v3

    with pytest.raises(ValueError, match="未知字段"):
        run_scheduler_tick_v3(object(), {"unexpected": True})


@pytest.mark.parametrize(
    "strategy",
    (
        {"aging": {"enabled": 1}},
        {"fair_share": {"weight": True}},
        {"dispatch_limit": True},
        {"waiting_scan_limit": 151},
    ),
)
def test_v3_live_tick_rejects_coercive_configuration(strategy: dict[str, object]) -> None:
    from backend.scheduler.services.scheduler_live_v3 import run_scheduler_tick_v3

    with pytest.raises((TypeError, ValueError)):
        run_scheduler_tick_v3(object(), {"scheduling_strategy": strategy})


def test_promote_dispatched_job_running_uses_attempt_started_at() -> None:
    from backend.scheduler.services.scheduler_live_v3 import promote_dispatched_job_running

    attempt_started = datetime(2030, 1, 1, 0, 5, 0, tzinfo=timezone.utc)
    record = SimpleNamespace(
        fields={
            "job_id": "job-a",
            "runner_exec_handle": "dispatch-" + "a" * 64,
            "started_at": attempt_started,
        },
    )
    repo = SimpleNamespace(list=lambda _query: SimpleNamespace(records=[record]))
    plugin = SimpleNamespace(
        ctx=SimpleNamespace(data=SimpleNamespace(repository=lambda _name: repo)),
    )
    calls: list[tuple[str, dict[str, object]]] = []

    ok = promote_dispatched_job_running(
        plugin,
        lambda api_name, payload: calls.append((api_name, dict(payload))),
        job_id="job-a",
        exec_handle_id="dispatch-" + "a" * 64,
        runner_kind="venv",
    )

    assert ok is True
    assert calls == [
        (
            "training.job.update_state",
            {
                "actor_context": {
                    "user_id": 0,
                    "service_caller_plugin_id": "training-scheduler",
                },
                "job_id": "job-a",
                "new_state": "running",
                "runner_exec_handle": "dispatch-" + "a" * 64,
                "runner_kind": "venv",
                "started_at_ts": int(attempt_started.timestamp()),
            },
        )
    ]


def test_promote_dispatched_job_running_swallows_update_error() -> None:
    from backend.scheduler.services.scheduler_live_v3 import promote_dispatched_job_running

    repo = SimpleNamespace(list=lambda _query: SimpleNamespace(records=[]))
    plugin = SimpleNamespace(
        ctx=SimpleNamespace(data=SimpleNamespace(repository=lambda _name: repo)),
    )

    def _boom(_api_name, _payload):
        raise RuntimeError("already terminal")

    ok = promote_dispatched_job_running(
        plugin,
        _boom,
        job_id="job-a",
        exec_handle_id="dispatch-" + "a" * 64,
        runner_kind="docker",
    )

    assert ok is False


def test_promote_dispatched_job_running_skips_already_running_job(monkeypatch) -> None:
    from backend.repositories import job_queries
    from backend.scheduler.services.scheduler_live_v3 import promote_dispatched_job_running

    monkeypatch.setattr(
        job_queries.JobQueryRepository,
        "get",
        lambda self, job_id: SimpleNamespace(id=job_id, state="running"),
    )
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=SimpleNamespace(repository=lambda _n: None)))
    calls: list[tuple[str, dict[str, object]]] = []

    ok = promote_dispatched_job_running(
        plugin,
        lambda api_name, payload: calls.append((api_name, dict(payload))),
        job_id="job-a",
        exec_handle_id="dispatch-" + "a" * 64,
        runner_kind="docker",
    )

    assert ok is True
    assert calls == []


