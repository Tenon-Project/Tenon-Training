from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

import ast
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.plugin_sdk.data import (
    CreateRecord,
    DataQuery,
    PageDTO,
    RecordDTO,
    RecordKey,
    UpdateRecord,
)
from src.plugin_sdk.testing import FakeHost
from compute_test_helpers import compute_test_host
from src.plugin_sdk.errors import PluginConflictError


pytestmark = pytest.mark.unit


_NOW = datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc)
_CANDIDATE_STATES = ("waiting", "allocating", "dispatched")


class _TextSubclass(str):
    pass


def _host() -> FakeHost:
    host = compute_test_host()
    host.declare_model(
        "JobAllocationGuard",
        fields={
            "id": "uuid",
            "job_id": "str",
            "version": "int",
            "idempotency_key": "str",
            "created_at": "datetime",
            "updated_at": "datetime",
        },
        operations=("list", "create", "update"),
        readable_fields=("job_id", "version", "idempotency_key", "created_at", "updated_at"),
        writable_fields=("job_id",),
        filters={"job_id": ("eq",)},
        ordering=("job_id", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
    )
    host.declare_model(
        "GpuDevice",
        fields={
            "id": "uuid",
            "node_uuid": "str",
            "accelerator_id": "str",
            "vendor": "str",
            "model": "str",
            "accelerator_backend": "str",
            "architecture": "str",
            "generation": "str",
            "sdk_family": "str",
            "sdk_version": "str",
            "compute_capability": "str",
            "total_memory_bytes": "int",
            "mig_enabled": "bool",
            "mig_parent_id": "str",
            "mig_profile": "str",
            "state": "str",
            "version": "int",
            "idempotency_key": "str",
        },
        operations=("get", "list", "create", "update"),
        readable_fields=(
            "node_uuid",
            "accelerator_id",
            "vendor",
            "model",
            "accelerator_backend",
            "architecture",
            "generation",
            "sdk_family",
            "sdk_version",
            "compute_capability",
            "total_memory_bytes",
            "mig_enabled",
            "mig_parent_id",
            "mig_profile",
            "state",
            "version",
            "idempotency_key",
        ),
        writable_fields=(
            "node_uuid",
            "accelerator_id",
            "vendor",
            "model",
            "accelerator_backend",
            "architecture",
            "generation",
            "sdk_family",
            "sdk_version",
            "compute_capability",
            "total_memory_bytes",
            "mig_enabled",
            "mig_parent_id",
            "mig_profile",
            "state",
        ),
        filters={"node_uuid": ("eq",), "accelerator_id": ("eq",), "state": ("eq",)},
        ordering=("node_uuid", "accelerator_id", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
    )
    host.declare_model(
        "GpuAllocation",
        fields={
            "id": "uuid",
            "gpu_device": "str",
            "job_id": "str",
            "state": "str",
            "mig_slice_id": "str",
            "reserved_at": "datetime",
            "released_at": "datetime",
            "version": "int",
            "idempotency_key": "str",
        },
        operations=("get", "list", "create", "update"),
        readable_fields=(
            "gpu_device",
            "job_id",
            "state",
            "mig_slice_id",
            "reserved_at",
            "released_at",
            "version",
            "idempotency_key",
        ),
        writable_fields=(
            "gpu_device",
            "job_id",
            "state",
            "mig_slice_id",
            "reserved_at",
            "released_at",
        ),
        filters={
            "gpu_device": ("eq", "in"),
            "job_id": ("eq",),
            "state": ("eq", "in"),
            "idempotency_key": ("eq",),
        },
        ordering=("id",),
        scope="plugin",
        idempotency_field="idempotency_key",
    )
    host.declare_model(
        "GangSet",
        fields={
            "id": "uuid",
            "root_job_id": "str",
            "expected_members": "int",
            "members_ready": "int",
            "members_completed": "int",
            "rendezvous_master_addr": "str",
            "rendezvous_master_port": "int",
            "rendezvous_secret_redacted": "str",
            "state": "str",
            "version": "int",
            "idempotency_key": "str",
            "created_at": "datetime",
            "updated_at": "datetime",
        },
        operations=("get", "list", "create", "update"),
        readable_fields=(
            "root_job_id",
            "expected_members",
            "members_ready",
            "members_completed",
            "rendezvous_master_addr",
            "rendezvous_master_port",
            "rendezvous_secret_redacted",
            "state",
            "version",
            "idempotency_key",
            "created_at",
            "updated_at",
        ),
        writable_fields=(
            "root_job_id",
            "expected_members",
            "members_ready",
            "members_completed",
            "rendezvous_master_addr",
            "rendezvous_master_port",
            "rendezvous_secret_redacted",
            "state",
        ),
        filters={"root_job_id": ("eq",), "state": ("eq",)},
        ordering=("id",),
        scope="plugin",
        idempotency_field="idempotency_key",
        auto_now_add_fields=("created_at",),
        auto_now_fields=("updated_at",),
    )
    host.declare_model(
        "GangMemberDispatchPlan",
        fields={
            "id": "uuid", "gang_id": "str", "rank": "int", "node_uuid": "str",
            "allocation_ids": "json", "runner_kind": "str", "runner_plugin_id": "str",
            "dispatch_id": "str", "queue_entry_version": "int", "version": "int", "idempotency_key": "str",
            "created_at": "datetime", "updated_at": "datetime",
        },
        operations=("list", "create"),
        readable_fields=(
            "gang_id", "rank", "node_uuid", "allocation_ids", "runner_kind",
            "runner_plugin_id", "dispatch_id", "queue_entry_version", "version", "idempotency_key",
            "created_at", "updated_at",
        ),
        writable_fields=(
            "gang_id", "rank", "node_uuid", "allocation_ids", "runner_kind",
            "runner_plugin_id", "dispatch_id", "queue_entry_version",
        ),
        filters={
            "gang_id": ("eq",), "rank": ("eq",), "node_uuid": ("eq",),
            "dispatch_id": ("eq",),
        },
        ordering=("gang_id", "rank", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
        auto_now_add_fields=("created_at",),
        auto_now_fields=("updated_at",),
    )
    return host.declare_model(
        "QueueEntry",
        fields={
            "id": "uuid",
            "job_id": "str",
            "priority": "int",
            "submitted_at": "datetime",
            "state": "str",
            "attempts": "int",
            "last_error": "str",
            "state_changed_at": "datetime",
            "gang_id": "str",
            "version": "int",
            "idempotency_key": "str",
        },
        operations=("get", "list", "create", "update"),
        readable_fields=(
            "job_id",
            "priority",
            "submitted_at",
            "state",
            "attempts",
            "last_error",
            "state_changed_at",
            "gang_id",
            "version",
            "idempotency_key",
        ),
        writable_fields=(
            "job_id",
            "priority",
            "submitted_at",
            "state",
            "attempts",
            "last_error",
            "state_changed_at",
            "gang_id",
        ),
        filters={"job_id": ("eq",), "state": ("eq", "in")},
        ordering=("job_id", "id", "priority", "submitted_at"),
        scope="plugin",
        idempotency_field="idempotency_key",
    )


def _device_snapshot(*, node_uuid: str, accelerator_id: str) -> dict[str, object]:
    return {
        "node_uuid": node_uuid,
        "accelerator_id": accelerator_id,
        "vendor": "nvidia",
        "model": "H100",
        "accelerator_backend": "cuda",
        "architecture": "hopper",
        "generation": "h100",
        "sdk_family": "cuda",
        "sdk_version": "12.4",
        "compute_capability": "9.0",
        "total_memory_bytes": 80 * 1024**3,
        "mig_enabled": False,
        "mig_parent_id": None,
        "mig_profile": None,
        "state": "online",
    }


def _repository(host: FakeHost | None = None):
    from backend.scheduler.repositories import SchedulerDataRepository

    current_host = host or _host()
    return current_host, SchedulerDataRepository(current_host.context().data)


def _seed_entry(repository, job_id: str, state: str = "waiting"):
    entry = repository.enqueue_queue_entry(job_id=job_id, priority=0)
    if state == "waiting":
        return entry
    raw_repository = repository._SchedulerDataRepository__data.repository("QueueEntry")
    updated = raw_repository.update(
        RecordKey(entry.id),
        UpdateRecord({"state": state, "state_changed_at": _NOW}),
        expected_version=entry.version,
    )
    from backend.scheduler.repositories import QueueEntryRecord

    return QueueEntryRecord.from_dto(updated)


def _seed_two_allocations(repository, job_id: str) -> None:
    repository.reserve_gpu_allocation(
        job_id=job_id,
        gpu_device_id="device-a",
        mig_slice_id="slice-a",
    )
    repository.reserve_gpu_allocation(
        job_id=job_id,
        gpu_device_id="device-b",
        mig_slice_id="slice-b",
    )


def _seed_job_guard(host: FakeHost, job_id: str = "job-a") -> RecordDTO:
    return host.context().data.repository("JobAllocationGuard").create(
        CreateRecord({"job_id": job_id}),
        idempotency_key=f"job-allocation-guard:{job_id}",
    )


def _call_index(
    host: FakeHost,
    name: str,
    *,
    changes: dict[str, object] | None = None,
) -> int:
    for index, (call_name, args, _kwargs) in enumerate(host.gateway.calls):
        if call_name != name:
            continue
        if changes is None or dict(args[0].payload.changes) == changes:
            return index
    raise AssertionError(f"未找到调用: {name}, changes={changes!r}")


def _raw_page(
    records: tuple[RecordDTO, ...],
    *,
    total: object,
    page: object = 1,
    page_size: object = 500,
) -> PageDTO:
    return tuple.__new__(PageDTO, (records, total, page, page_size))


def _allocation_dto(
    index: int,
    *,
    job_id: str = "job-a",
    state: str = "active",
    created: bool = False,
) -> RecordDTO:
    return RecordDTO(
        key=RecordKey(f"allocation-{index:04d}"),
        fields={
            "gpu_device": f"device-{index:04d}",
            "job_id": job_id,
            "state": state,
            "mig_slice_id": f"slice-{index:04d}",
            "released_at": _NOW if state == "released" else None,
        },
        version=1,
        created=created,
    )


class _PagedAllocationRepository:
    def __init__(self, pages: dict[int, object]) -> None:
        self.pages = pages
        self.queries: list[DataQuery] = []

    def list(self, query: DataQuery):
        self.queries.append(query)
        return self.pages[query.page]


def _candidate(entry_id: str, job_id: str, state: str = "waiting", version: int = 1):
    from backend.scheduler.repositories import QueueOrphanCandidate

    return QueueOrphanCandidate(
        entry_id=entry_id,
        job_id=job_id,
        state=state,
        version=version,
    )


def _recovery(
    entry_id: str,
    job_id: str,
    *,
    previous_state: str = "waiting",
    released_allocations: int = 0,
    status: str = "recovered",
):
    from backend.scheduler.repositories import QueueOrphanRecoveryResult

    final_state = "done" if status == "recovered" else previous_state
    return QueueOrphanRecoveryResult(
        entry_id=entry_id,
        job_id=job_id,
        previous_state=previous_state,
        final_state=final_state,
        released_allocations=released_allocations,
        status=status,
    )


class _ServiceRepository:
    def __init__(self, candidates, outcomes=None) -> None:
        self.candidates = candidates
        self.outcomes = dict(outcomes or {})
        self.list_calls: list[int] = []
        self.recovery_calls: list[tuple[str, str]] = []

    def list_queue_orphan_candidates(self, *, limit: int):
        self.list_calls.append(limit)
        return self.candidates

    def recover_terminal_queue_orphan(self, *, job_id: str, expected_entry_id: str):
        self.recovery_calls.append((job_id, expected_entry_id))
        outcome = self.outcomes[job_id]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def test_v3_queue_orphan_candidates_filter_before_limit_and_exclude_ready_done() -> None:
    host, repository = _repository()
    _seed_entry(repository, "job-z", "waiting")
    _seed_entry(repository, "job-a", "allocating")
    _seed_entry(repository, "job-b", "dispatched")
    _seed_entry(repository, "job-ready", "ready")
    _seed_entry(repository, "job-done", "done")
    _seed_two_allocations(repository, "job-ready")
    repository.reserve_gpu_allocation(
        job_id="job-z",
        gpu_device_id="device-released",
        mig_slice_id="slice-released",
    )
    repository.release_job_gpu_allocations("job-z")
    host.gateway.calls.clear()

    candidates = repository.list_queue_orphan_candidates(limit=500)

    assert tuple(item.job_id for item in candidates) == ("job-a", "job-b", "job-z")
    assert tuple(item.state for item in candidates) == (
        "allocating",
        "dispatched",
        "waiting",
    )
    query = next(
        args[0]
        for name, args, _kwargs in host.gateway.calls
        if name == "data:QueueEntry:list"
    )
    assert type(query) is DataQuery
    assert tuple((item.field, item.operator, item.value) for item in query.filters) == (
        ("state", "in", _CANDIDATE_STATES),
    )
    assert tuple((item.field, item.direction) for item in query.ordering) == (
        ("job_id", "asc"),
        ("id", "asc"),
    )
    assert (query.page, query.page_size) == (1, 500)


def test_v3_queue_orphan_candidates_apply_limit_after_unique_job_rows() -> None:
    _host_value, repository = _repository()
    for job_id in ("job-c", "job-a", "job-b"):
        _seed_entry(repository, job_id)

    assert tuple(
        item.job_id for item in repository.list_queue_orphan_candidates(limit=2)
    ) == ("job-a", "job-b")


@pytest.mark.parametrize("limit", (None, True, False, 0, -1, 1.0, "1", 501))
def test_v3_queue_orphan_candidate_limit_is_exact_int_1_to_500(limit: object) -> None:
    _host_value, repository = _repository()

    with pytest.raises(ValueError, match="limit"):
        repository.list_queue_orphan_candidates(limit=limit)  # type: ignore[arg-type]


def test_v3_queue_orphan_candidate_dto_is_frozen_and_rejects_non_candidate_state() -> None:
    candidate = _candidate("entry-a", "job-a", "allocating", 2)

    with pytest.raises(FrozenInstanceError):
        candidate.job_id = "job-b"  # type: ignore[misc]
    with pytest.raises(ValueError, match="state"):
        _candidate("entry-a", "job-a", "ready", 2)


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("entry_id", 1),
        ("entry_id", " entry-a"),
        ("job_id", True),
        ("job_id", "job a"),
        ("job_id", "\ud800"),
        ("version", True),
        ("version", 1.0),
        ("version", 0),
    ),
)
def test_v3_queue_orphan_candidate_rejects_coercive_or_unsafe_values(
    field: str,
    value: object,
) -> None:
    values: dict[str, object] = {
        "entry_id": "entry-a",
        "job_id": "job-a",
        "state": "waiting",
        "version": 1,
    }
    values[field] = value

    with pytest.raises((TypeError, ValueError)):
        _candidate(**values)  # type: ignore[arg-type]


def test_v3_queue_orphan_candidate_query_rejects_duplicate_job_response(monkeypatch) -> None:
    host, repository = _repository()
    _seed_entry(repository, "job-a")
    original_call_data = host.gateway.call_data

    def duplicate_call_data(repository_name: str, operation: str, request: object):
        result = original_call_data(repository_name, operation, request)
        if repository_name == "QueueEntry" and operation == "list":
            assert type(result) is PageDTO and len(result.records) == 1
            return PageDTO(
                (result.records[0], result.records[0]),
                2,
                result.page,
                result.page_size,
            )
        return result

    monkeypatch.setattr(host.gateway, "call_data", duplicate_call_data)

    with pytest.raises(ValueError, match="重复"):
        repository.list_queue_orphan_candidates(limit=10)


@pytest.mark.parametrize(
    "malformation",
    (
        "page",
        "page_bool",
        "page_float",
        "page_size",
        "page_size_bool",
        "page_size_float",
        "total",
        "total_bool",
        "total_float",
        "cardinality",
    ),
)
def test_v3_queue_orphan_candidate_query_rejects_forged_page_metadata(
    malformation: str,
    monkeypatch,
) -> None:
    host, repository = _repository()
    _seed_entry(repository, "job-a")
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        result = original_call_data(repository_name, operation, request)
        if repository_name != "QueueEntry" or operation != "list":
            return result
        assert type(result) is PageDTO and len(result.records) == 1
        total: object = result.total
        page: object = result.page
        page_size: object = result.page_size
        if malformation == "total":
            total = 0
        elif malformation == "total_bool":
            total = True
        elif malformation == "total_float":
            total = float(result.total)
        elif malformation == "cardinality":
            total = 9
        elif malformation == "page":
            page = 2
        elif malformation == "page_bool":
            page = True
        elif malformation == "page_float":
            page = 1.0
        elif malformation == "page_size":
            page_size = 9
        elif malformation == "page_size_bool":
            page_size = True
        elif malformation == "page_size_float":
            page_size = 10.0
        return _raw_page(
            result.records,
            total=total,
            page=page,
            page_size=page_size,
        )

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)

    with pytest.raises(ValueError, match="批次"):
        repository.list_queue_orphan_candidates(limit=10)


def test_manifest_queue_job_id_uniqueness_makes_row_limit_equal_distinct_job_limit() -> None:
    from backend.scheduler.model_definitions import SCHEDULER_DATABASE_MODELS_BY_NAME

    queue = SCHEDULER_DATABASE_MODELS_BY_NAME["QueueEntry"]

    assert queue["fields"]["job_id"]["unique"] is True
    assert "job_id" in queue["access"]["ordering"]


def test_v3_queue_orphan_job_state_is_frozen_and_exact() -> None:
    from backend.scheduler.services.queue_orphan_reconciliation_v3 import QueueOrphanJobState

    state = QueueOrphanJobState("job-a", "failed")

    with pytest.raises(FrozenInstanceError):
        state.state = "running"  # type: ignore[misc]


@pytest.mark.parametrize(
    ("job_id", "state"),
    (
        (_TextSubclass("job-a"), "failed"),
        ("job-a", _TextSubclass("failed")),
        (" job-a", "failed"),
        ("job a", "failed"),
        ("\ud800", "failed"),
        ("job-a", "FAILED"),
        ("job-a", "unknown"),
    ),
)
def test_v3_queue_orphan_job_state_rejects_coercive_or_invalid_values(
    job_id: object,
    state: object,
) -> None:
    from backend.scheduler.services.queue_orphan_reconciliation_v3 import QueueOrphanJobState

    with pytest.raises(ValueError):
        QueueOrphanJobState(job_id, state)  # type: ignore[arg-type]


@pytest.mark.parametrize("state", ("completed", "failed", "cancelled", "preempted"))
def test_v3_queue_orphan_service_recovers_each_terminal_state(state: str) -> None:
    from backend.scheduler.services.queue_orphan_reconciliation_v3 import (
        QueueOrphanJobState,
        reconcile_queue_orphans,
    )

    candidate = _candidate("entry-a", "job-a")
    repository = _ServiceRepository(
        (candidate,),
        {"job-a": _recovery("entry-a", "job-a", released_allocations=2)},
    )

    result = reconcile_queue_orphans(
        repository,
        resolve_job_state=lambda job_id: QueueOrphanJobState(job_id, state),
    )

    assert (result.scanned, result.orphaned, result.cleaned, result.errors) == (1, 1, 1, 0)
    assert result.recovery_intents[0].reason == f"terminal_job:{state}"
    assert result.recovery_intents[0].released_allocations == 2


def test_v3_queue_orphan_service_recovers_missing_job_and_skips_active_job() -> None:
    from backend.scheduler.services.queue_orphan_reconciliation_v3 import (
        QueueOrphanJobState,
        reconcile_queue_orphans,
    )

    candidates = (
        _candidate("entry-a", "job-a"),
        _candidate("entry-b", "job-b"),
    )
    repository = _ServiceRepository(
        candidates,
        {"job-a": _recovery("entry-a", "job-a")},
    )

    result = reconcile_queue_orphans(
        repository,
        resolve_job_state=lambda job_id: (
            None if job_id == "job-a" else QueueOrphanJobState(job_id, "running")
        ),
    )

    assert (result.scanned, result.orphaned, result.cleaned, result.errors) == (2, 1, 1, 0)
    assert repository.recovery_calls == [("job-a", "entry-a")]
    assert result.recovery_intents[0].reason == "missing_job"


def test_v3_queue_orphan_service_dry_run_detects_without_recovery_or_intent() -> None:
    from backend.scheduler.services.queue_orphan_reconciliation_v3 import (
        QueueOrphanJobState,
        reconcile_queue_orphans,
    )

    repository = _ServiceRepository((_candidate("entry-a", "job-a"),))

    result = reconcile_queue_orphans(
        repository,
        resolve_job_state=lambda job_id: QueueOrphanJobState(job_id, "completed"),
        dry_run=True,
    )

    assert (result.scanned, result.orphaned, result.cleaned, result.errors) == (1, 1, 0, 0)
    assert result.dry_run is True
    assert result.recovery_intents == ()
    assert repository.recovery_calls == []


@pytest.mark.parametrize("bad_result", ("failed", {"job_id": "job-a", "state": "failed"}))
def test_v3_queue_orphan_service_isolates_non_dto_resolver_results(bad_result: object) -> None:
    from backend.scheduler.services.queue_orphan_reconciliation_v3 import reconcile_queue_orphans

    repository = _ServiceRepository(
        (_candidate("entry-a", "job-a"), _candidate("entry-b", "job-b")),
        {"job-b": _recovery("entry-b", "job-b")},
    )

    result = reconcile_queue_orphans(
        repository,
        resolve_job_state=lambda job_id: bad_result if job_id == "job-a" else None,
    )

    assert (result.scanned, result.orphaned, result.cleaned, result.errors) == (2, 1, 1, 1)
    assert repository.recovery_calls == [("job-b", "entry-b")]


def test_v3_queue_orphan_service_isolates_resolver_identity_mismatch_and_exception() -> None:
    from backend.scheduler.services.queue_orphan_reconciliation_v3 import (
        QueueOrphanJobState,
        reconcile_queue_orphans,
    )

    candidates = tuple(
        _candidate(f"entry-{suffix}", f"job-{suffix}") for suffix in ("a", "b", "c")
    )
    repository = _ServiceRepository(
        candidates,
        {"job-c": _recovery("entry-c", "job-c")},
    )

    def resolve(job_id: str):
        if job_id == "job-a":
            return QueueOrphanJobState("wrong-job", "failed")
        if job_id == "job-b":
            raise RuntimeError("resolver unavailable")
        return None

    result = reconcile_queue_orphans(repository, resolve_job_state=resolve)

    assert (result.scanned, result.orphaned, result.cleaned, result.errors) == (3, 1, 1, 2)
    assert repository.recovery_calls == [("job-c", "entry-c")]


def test_v3_queue_orphan_service_revalidates_directly_tampered_job_state() -> None:
    from backend.scheduler.services.queue_orphan_reconciliation_v3 import (
        QueueOrphanJobState,
        reconcile_queue_orphans,
    )

    resolved = QueueOrphanJobState("job-a", "failed")
    object.__setattr__(resolved, "state", "unknown")
    repository = _ServiceRepository(
        (_candidate("entry-a", "job-a"), _candidate("entry-b", "job-b")),
        {"job-b": _recovery("entry-b", "job-b")},
    )

    result = reconcile_queue_orphans(
        repository,
        resolve_job_state=lambda job_id: resolved if job_id == "job-a" else None,
    )

    assert (result.scanned, result.orphaned, result.cleaned, result.errors) == (2, 1, 1, 1)
    assert repository.recovery_calls == [("job-b", "entry-b")]


def test_v3_queue_orphan_service_isolates_recovery_failure_and_wrong_identity() -> None:
    from backend.scheduler.services.queue_orphan_reconciliation_v3 import reconcile_queue_orphans

    candidates = tuple(
        _candidate(f"entry-{suffix}", f"job-{suffix}") for suffix in ("a", "b", "c")
    )
    repository = _ServiceRepository(
        candidates,
        {
            "job-a": RuntimeError("write failed"),
            "job-b": _recovery("entry-b", "wrong-job"),
            "job-c": _recovery("entry-c", "job-c"),
        },
    )

    result = reconcile_queue_orphans(
        repository,
        resolve_job_state=lambda _job_id: None,
    )

    assert (result.scanned, result.orphaned, result.cleaned, result.errors) == (3, 3, 1, 2)
    assert tuple(intent.job_id for intent in result.recovery_intents) == ("job-c",)


def test_v3_queue_orphan_service_treats_concurrent_skipped_result_as_no_cleanup() -> None:
    from backend.scheduler.services.queue_orphan_reconciliation_v3 import reconcile_queue_orphans

    repository = _ServiceRepository(
        (_candidate("entry-a", "job-a"),),
        {"job-a": _recovery("entry-a", "job-a", previous_state="ready", status="skipped")},
    )

    result = reconcile_queue_orphans(repository, resolve_job_state=lambda _job_id: None)

    assert (result.orphaned, result.cleaned, result.errors) == (1, 0, 0)
    assert result.recovery_intents == ()


def test_v3_queue_orphan_service_revalidates_directly_tampered_candidate() -> None:
    from backend.scheduler.services.queue_orphan_reconciliation_v3 import reconcile_queue_orphans

    candidate = _candidate("entry-a", "job-a")
    object.__setattr__(candidate, "state", "ready")
    repository = _ServiceRepository((candidate,))

    with pytest.raises(ValueError, match="候选"):
        reconcile_queue_orphans(repository, resolve_job_state=lambda _job_id: None)


def test_v3_queue_orphan_service_revalidates_directly_tampered_recovery_result() -> None:
    from backend.scheduler.services.queue_orphan_reconciliation_v3 import reconcile_queue_orphans

    recovery = _recovery("entry-a", "job-a")
    object.__setattr__(recovery, "previous_state", "ready")
    repository = _ServiceRepository(
        (_candidate("entry-a", "job-a"),),
        {"job-a": recovery},
    )

    result = reconcile_queue_orphans(repository, resolve_job_state=lambda _job_id: None)

    assert (result.orphaned, result.cleaned, result.errors) == (1, 0, 1)
    assert result.recovery_intents == ()


def test_v3_queue_orphan_service_rejects_tampered_impossible_skipped_result() -> None:
    from backend.scheduler.services.queue_orphan_reconciliation_v3 import reconcile_queue_orphans

    recovery = _recovery("entry-a", "job-a")
    object.__setattr__(recovery, "status", "skipped")
    repository = _ServiceRepository(
        (_candidate("entry-a", "job-a"),),
        {"job-a": recovery},
    )

    result = reconcile_queue_orphans(repository, resolve_job_state=lambda _job_id: None)

    assert (result.orphaned, result.cleaned, result.errors) == (1, 0, 1)
    assert result.recovery_intents == ()


@pytest.mark.parametrize("limit", (None, True, 0, 501, 1.0, "1"))
def test_v3_queue_orphan_service_rejects_invalid_limit_before_query(limit: object) -> None:
    from backend.scheduler.services.queue_orphan_reconciliation_v3 import reconcile_queue_orphans

    repository = _ServiceRepository(())

    with pytest.raises(ValueError, match="limit"):
        reconcile_queue_orphans(  # type: ignore[arg-type]
            repository,
            resolve_job_state=lambda _job_id: None,
            limit=limit,
        )
    assert repository.list_calls == []


@pytest.mark.parametrize("dry_run", (None, 0, 1, "true", []))
def test_v3_queue_orphan_service_rejects_non_bool_dry_run(dry_run: object) -> None:
    from backend.scheduler.services.queue_orphan_reconciliation_v3 import reconcile_queue_orphans

    repository = _ServiceRepository(())

    with pytest.raises(ValueError, match="dry_run"):
        reconcile_queue_orphans(  # type: ignore[arg-type]
            repository,
            resolve_job_state=lambda _job_id: None,
            dry_run=dry_run,
        )


def test_v3_queue_orphan_repository_recovers_queue_and_allocations_atomically() -> None:
    _host_value, repository = _repository()
    _seed_entry(repository, "job-a", "allocating")
    _seed_two_allocations(repository, "job-a")
    entry = _seed_entry(repository, "job-a", "dispatched")

    result = repository.recover_terminal_queue_orphan(
        job_id="job-a",
        expected_entry_id=entry.id,
    )

    current = repository.get_queue_entry_by_job("job-a")
    assert result.entry_id == entry.id
    assert result.job_id == "job-a"
    assert result.previous_state == "dispatched"
    assert result.final_state == "done"
    assert result.released_allocations == 2
    assert result.status == "recovered"
    assert current is not None
    assert (current.state, current.last_error) == ("done", "orphan_queue_entry_recovered")
    assert current.state_changed_at is not None
    assert repository.list_active_gpu_allocations() == ()


def test_dispatched_queue_rejects_new_resource_binding():
    host, repository = _repository()
    _seed_entry(repository, "job-a", "allocating")
    repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id="device-a", mig_slice_id="slice-a")
    _seed_entry(repository, "job-a", "dispatched")
    before = repository.list_active_gpu_allocations()
    with pytest.raises(ValueError, match="已派发队列条目的资源绑定不可新增或恢复"):
        repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id="device-b", mig_slice_id="slice-b")
    assert repository.list_active_gpu_allocations() == before
    assert len(before) == 1


@pytest.mark.parametrize(
    "expected_entry_id",
    (None, True, 1, "", " entry-a", "entry a", "\ud800", "x" * 129),
)
def test_v3_queue_orphan_recovery_rejects_invalid_expected_entry_identity_before_query(
    expected_entry_id: object,
) -> None:
    host, repository = _repository()
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="expected_entry_id"):
        repository.recover_terminal_queue_orphan(  # type: ignore[arg-type]
            job_id="job-a",
            expected_entry_id=expected_entry_id,
        )

    assert not [
        name for name, _args, _kwargs in host.gateway.calls if name.startswith("data:")
    ]


@pytest.mark.parametrize("race_state", ("ready", "done"))
def test_v3_queue_orphan_repository_rechecks_state_before_release(race_state: str) -> None:
    _host_value, repository = _repository()
    entry = _seed_entry(repository, "job-a", "waiting")
    candidate = repository.list_queue_orphan_candidates(limit=10)[0]
    assert candidate.entry_id == entry.id
    _seed_two_allocations(repository, "job-a")
    raced = _seed_entry(repository, "job-a", race_state)

    result = repository.recover_terminal_queue_orphan(
        job_id="job-a",
        expected_entry_id=candidate.entry_id,
    )

    assert result.status == "skipped"
    assert result.previous_state == race_state
    assert result.final_state == race_state
    assert result.released_allocations == 0
    assert repository.get_queue_entry_by_job("job-a").version == raced.version
    assert len(repository.list_active_gpu_allocations()) == 2


def test_v3_queue_orphan_repository_replay_does_not_release_or_create_second_intent() -> None:
    from backend.scheduler.services.queue_orphan_reconciliation_v3 import reconcile_queue_orphans

    _host_value, repository = _repository()
    _seed_entry(repository, "job-a", "waiting")
    first_candidates = repository.list_queue_orphan_candidates(limit=10)
    first = reconcile_queue_orphans(
        _ServiceRepository(
            first_candidates,
            {"job-a": repository.recover_terminal_queue_orphan(
                job_id="job-a",
                expected_entry_id=first_candidates[0].entry_id,
            )},
        ),
        resolve_job_state=lambda _job_id: None,
    )
    replay = repository.recover_terminal_queue_orphan(
        job_id="job-a",
        expected_entry_id=first_candidates[0].entry_id,
    )

    assert first.cleaned == 1
    assert len(first.recovery_intents) == 1
    assert replay.status == "skipped"
    assert replay.released_allocations == 0


def test_v3_queue_orphan_recovery_rejects_replaced_candidate_identity_before_allocation_access(
    monkeypatch,
) -> None:
    host, repository = _repository()
    _seed_entry(repository, "job-a", "waiting")
    candidate = repository.list_queue_orphan_candidates(limit=1)[0]
    _seed_two_allocations(repository, "job-a")
    original_call_data = host.gateway.call_data

    def replaced_current_call_data(repository_name: str, operation: str, request: object):
        result = original_call_data(repository_name, operation, request)
        if repository_name != "QueueEntry" or operation != "list":
            return result
        assert type(result) is PageDTO and len(result.records) == 1
        record = result.records[0]
        replaced = RecordDTO(
            key=RecordKey("replacement-entry"),
            fields=record.fields,
            version=record.version,
        )
        return PageDTO((replaced,), result.total, result.page, result.page_size)

    monkeypatch.setattr(host.gateway, "call_data", replaced_current_call_data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="身份"):
        repository.recover_terminal_queue_orphan(
            job_id="job-a",
            expected_entry_id=candidate.entry_id,
        )

    assert not [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name.startswith("data:GpuAllocation:")
    ]


@pytest.mark.parametrize(
    "malformation",
    (
        "non_page",
        "cross_job",
        "released",
        "created",
        "duplicate",
        "unordered",
        "wrong_page",
        "page_bool",
        "page_float",
        "wrong_page_size",
        "page_size_bool",
        "page_size_float",
        "total_bool",
        "total_float",
        "total_negative",
        "total_over_limit",
        "short_page",
        "empty_page",
    ),
)
def test_v3_shared_active_allocation_reader_rejects_forged_rows_and_pages(
    malformation: str,
) -> None:
    from backend.scheduler.repositories import SchedulerDataRepository

    first = _allocation_dto(0)
    second = _allocation_dto(1)
    records = (first, second)
    total: object = 2
    page: object = 1
    page_size: object = 500
    if malformation in {"cross_job", "released", "created"}:
        fields = dict(first.fields)
        created = False
        if malformation == "cross_job":
            fields["job_id"] = "job-b"
        elif malformation == "released":
            fields["state"] = "released"
            fields["released_at"] = _NOW
        else:
            created = True
        records = (RecordDTO(first.key, fields, first.version, created=created),)
        total = 1
    elif malformation == "duplicate":
        records = (first, first)
    elif malformation == "unordered":
        records = (second, first)
    elif malformation == "wrong_page":
        page = 2
    elif malformation == "page_bool":
        page = True
    elif malformation == "page_float":
        page = 1.0
    elif malformation == "wrong_page_size":
        page_size = 499
    elif malformation == "page_size_bool":
        page_size = True
    elif malformation == "page_size_float":
        page_size = 500.0
    elif malformation == "total_bool":
        total = True
        records = (first,)
    elif malformation == "total_float":
        total = 1.0
        records = (first,)
    elif malformation == "total_negative":
        total = -1
        records = ()
    elif malformation == "total_over_limit":
        total = 5_001
        records = ()
    elif malformation == "short_page":
        total = 2
        records = (first,)
    elif malformation == "empty_page":
        total = 1
        records = ()
    pages = {
        1: (
            object()
            if malformation == "non_page"
            else _raw_page(
                records,
                total=total,
                page=page,
                page_size=page_size,
            )
        )
    }

    with pytest.raises(ValueError, match="GPU 活跃分配"):
        SchedulerDataRepository._list_active_job_gpu_allocations(
            _PagedAllocationRepository(pages),
            "job-a",
        )


def test_v3_shared_active_allocation_reader_rejects_total_drift_between_pages() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository

    first_page = tuple(_allocation_dto(index) for index in range(500))
    second_page = (_allocation_dto(500),)
    repository = _PagedAllocationRepository({
        1: _raw_page(first_page, total=501),
        2: _raw_page(second_page, total=500, page=2),
    })

    with pytest.raises(ValueError, match="GPU 活跃分配"):
        SchedulerDataRepository._list_active_job_gpu_allocations(repository, "job-a")


def test_v3_shared_active_allocation_reader_accepts_exact_multi_page_contract() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository

    first_page = tuple(_allocation_dto(index) for index in range(500))
    second_page = (_allocation_dto(500),)
    repository = _PagedAllocationRepository({
        1: _raw_page(first_page, total=501),
        2: _raw_page(second_page, total=501, page=2),
    })

    result = SchedulerDataRepository._list_active_job_gpu_allocations(repository, "job-a")

    assert len(result) == 501
    assert [query.page for query in repository.queries] == [1, 2]


def test_v3_queue_orphan_rejects_cross_job_allocation_row_before_any_release(
    monkeypatch,
) -> None:
    host, repository = _repository()
    entry = _seed_entry(repository, "job-a", "waiting")
    _seed_two_allocations(repository, "job-a")
    original_call_data = host.gateway.call_data

    def cross_job_call_data(repository_name: str, operation: str, request: object):
        result = original_call_data(repository_name, operation, request)
        if repository_name != "GpuAllocation" or operation != "list":
            return result
        assert type(result) is PageDTO and result.records
        first = result.records[0]
        fields = dict(first.fields)
        fields["job_id"] = "job-b"
        forged = RecordDTO(first.key, fields, first.version)
        return PageDTO(
            (forged, *result.records[1:]),
            result.total,
            result.page,
            result.page_size,
        )

    monkeypatch.setattr(host.gateway, "call_data", cross_job_call_data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="GPU 活跃分配"):
        repository.recover_terminal_queue_orphan(
            job_id="job-a",
            expected_entry_id=entry.id,
        )

    assert not [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name == "data:GpuAllocation:update"
    ]
    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    assert len(repository.list_active_gpu_allocations()) == 2


@pytest.mark.parametrize(
    "malformation",
    (
        "total",
        "total_bool",
        "total_float",
        "page",
        "page_bool",
        "page_float",
        "page_size",
        "page_size_bool",
        "page_size_float",
    ),
)
def test_v3_queue_orphan_recovery_rejects_forged_current_page_metadata_before_release(
    malformation: str,
    monkeypatch,
) -> None:
    host, repository = _repository()
    entry = _seed_entry(repository, "job-a", "waiting")
    _seed_two_allocations(repository, "job-a")
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        result = original_call_data(repository_name, operation, request)
        if repository_name == "QueueEntry" and operation == "list":
            assert type(result) is PageDTO and len(result.records) == 1
            total: object = result.total
            page: object = result.page
            page_size: object = result.page_size
            if malformation == "total":
                total = 2
            elif malformation == "total_bool":
                total = True
            elif malformation == "total_float":
                total = 1.0
            elif malformation == "page":
                page = 2
            elif malformation == "page_bool":
                page = True
            elif malformation == "page_float":
                page = 1.0
            elif malformation == "page_size":
                page_size = 2
            elif malformation == "page_size_bool":
                page_size = True
            elif malformation == "page_size_float":
                page_size = 1.0
            return _raw_page(
                result.records,
                total=total,
                page=page,
                page_size=page_size,
            )
        return result

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="队列"):
        repository.recover_terminal_queue_orphan(
            job_id="job-a",
            expected_entry_id=entry.id,
        )

    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    assert repository.get_queue_entry_by_job("job-a").state == "waiting"
    assert len(repository.list_active_gpu_allocations()) == 2
    assert not [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name == "data:GpuAllocation:update"
    ]


@pytest.mark.parametrize("malformation", ("state", "version"))
def test_v3_queue_orphan_second_allocation_forgery_rolls_back_every_write(
    malformation: str,
    monkeypatch,
) -> None:
    host, repository = _repository()
    entry = _seed_entry(repository, "job-a", "allocating")
    _seed_two_allocations(repository, "job-a")
    current_before_recovery = repository.get_queue_entry_by_job("job-a")
    assert current_before_recovery is not None
    allocations = repository.list_active_gpu_allocations()
    original_call_data = host.gateway.call_data
    update_count = 0

    def forged_call_data(repository_name: str, operation: str, request: object):
        nonlocal update_count
        result = original_call_data(repository_name, operation, request)
        if repository_name != "GpuAllocation" or operation != "update":
            return result
        update_count += 1
        if update_count == 1:
            return result
        fields = dict(result.fields)
        version = result.version
        if malformation == "state":
            fields["state"] = "active"
        else:
            version = allocations[1].version
        return RecordDTO(result.key, fields, version)

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="GPU 分配释放结果"):
        repository.recover_terminal_queue_orphan(
            job_id="job-a",
            expected_entry_id=entry.id,
        )

    current = repository.get_queue_entry_by_job("job-a")
    assert current is not None
    assert (current.state, current.version) == (
        "allocating",
        current_before_recovery.version,
    )
    assert len(repository.list_active_gpu_allocations()) == 2
    transaction_calls = [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name.startswith("data:_transaction:")
    ]
    assert transaction_calls[:2] == ["data:_transaction:begin", "data:_transaction:rollback"]


@pytest.mark.parametrize(
    "malformation",
    (
        "numeric_job_id",
        "priority_bool",
        "version_string",
        "submitted_at_naive",
        "state_changed_at_naive",
        "created_true",
    ),
)
def test_v3_queue_orphan_rejects_malformed_current_queue_before_release(
    malformation: str,
    monkeypatch,
) -> None:
    host, repository = _repository()
    entry = _seed_entry(repository, "7", "allocating")
    _seed_two_allocations(repository, "7")
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        result = original_call_data(repository_name, operation, request)
        if repository_name != "QueueEntry" or operation != "list":
            return result
        assert type(result) is PageDTO and result.records
        record = result.records[0]
        fields = dict(record.fields)
        version: object = record.version
        if malformation == "numeric_job_id":
            fields["job_id"] = 7
        elif malformation == "priority_bool":
            fields["priority"] = True
        elif malformation == "version_string":
            version = str(record.version)
        elif malformation == "submitted_at_naive":
            fields["submitted_at"] = fields["submitted_at"].replace(tzinfo=None)
        elif malformation == "state_changed_at_naive":
            fields["state_changed_at"] = fields["state_changed_at"].replace(tzinfo=None)
        return PageDTO(
            (RecordDTO(
                record.key,
                fields,
                version,  # type: ignore[arg-type]
                created=malformation == "created_true",
            ),),
            result.total,
            result.page,
            result.page_size,
        )

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="队列"):
        repository.recover_terminal_queue_orphan(
            job_id="7",
            expected_entry_id=entry.id,
        )

    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    assert repository.get_queue_entry_by_job("7").state == "allocating"
    assert len(repository.list_active_gpu_allocations()) == 2
    assert not [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name == "data:GpuAllocation:update"
    ]


@pytest.mark.parametrize(
    "malformation",
    (
        "entry_id",
        "job_id",
        "state",
        "last_error",
        "version",
        "submitted_at",
        "state_changed_at_naive",
        "created_true",
    ),
)
def test_v3_queue_orphan_rejects_forged_queue_update_and_rolls_back_allocations(
    malformation: str,
    monkeypatch,
) -> None:
    host, repository = _repository()
    _seed_entry(repository, "job-a", "allocating")
    _seed_two_allocations(repository, "job-a")
    entry = _seed_entry(repository, "job-a", "dispatched")
    current_before_recovery = repository.get_queue_entry_by_job("job-a")
    assert current_before_recovery is not None
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        result = original_call_data(repository_name, operation, request)
        if (
            repository_name != "QueueEntry"
            or operation != "update"
            or dict(request.payload.changes).get("state") != "done"
        ):
            return result
        fields = dict(result.fields)
        key = result.key
        version = result.version
        created = False
        if malformation == "entry_id":
            key = RecordKey("wrong-entry")
        elif malformation == "job_id":
            fields["job_id"] = "wrong-job"
        elif malformation == "state":
            fields["state"] = "waiting"
        elif malformation == "last_error":
            fields["last_error"] = "forged"
        elif malformation == "version":
            version = entry.version
        elif malformation == "submitted_at":
            fields["submitted_at"] = datetime(2000, 1, 1, tzinfo=timezone.utc)
        elif malformation == "state_changed_at_naive":
            fields["state_changed_at"] = fields["state_changed_at"].replace(tzinfo=None)
        else:
            created = True
        return RecordDTO(key, fields, version, created=created)

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="队列"):
        repository.recover_terminal_queue_orphan(
            job_id="job-a",
            expected_entry_id=entry.id,
        )

    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    current = repository.get_queue_entry_by_job("job-a")
    assert (current.state, current.last_error, current.version) == (
        "dispatched",
        "",
        current_before_recovery.version,
    )
    assert len(repository.list_active_gpu_allocations()) == 2


@pytest.mark.parametrize(
    "changes",
    (
        {"previous_state": "ready", "status": "recovered"},
        {"final_state": "waiting", "status": "recovered"},
        {"released_allocations": True},
        {"released_allocations": 5_001},
        {"status": "unknown"},
        {"status": "skipped", "final_state": "done"},
        {"status": "skipped", "released_allocations": 1},
    ),
)
def test_v3_queue_orphan_recovery_result_rejects_impossible_combinations(
    changes: dict[str, object],
) -> None:
    from backend.scheduler.repositories import QueueOrphanRecoveryResult

    values: dict[str, object] = {
        "entry_id": "entry-a",
        "job_id": "job-a",
        "previous_state": "waiting",
        "final_state": "done",
        "released_allocations": 0,
        "status": "recovered",
    }
    values.update(changes)

    with pytest.raises(ValueError):
        QueueOrphanRecoveryResult(**values)  # type: ignore[arg-type]


def test_v3_queue_orphan_result_and_intent_are_frozen_and_bounded() -> None:
    from backend.scheduler.services.queue_orphan_reconciliation_v3 import (
        QueueOrphanReconciliationResult,
        QueueOrphanRecoveryIntent,
    )

    intent = QueueOrphanRecoveryIntent(
        entry_id="entry-a",
        job_id="job-a",
        previous_state="waiting",
        reason="missing_job",
        released_allocations=0,
    )
    result = QueueOrphanReconciliationResult(
        scanned=1,
        orphaned=1,
        cleaned=1,
        errors=0,
        dry_run=False,
        recovery_intents=(intent,),
    )

    with pytest.raises(FrozenInstanceError):
        intent.job_id = "job-b"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        result.cleaned = 0  # type: ignore[misc]


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("entry_id", "entry a"),
        ("job_id", "\ud800"),
        ("previous_state", "ready"),
        ("reason", "unknown"),
        ("released_allocations", True),
        ("released_allocations", 5_001),
    ),
)
def test_v3_queue_orphan_result_revalidates_pre_tampered_intent(
    field: str,
    value: object,
) -> None:
    from backend.scheduler.services.queue_orphan_reconciliation_v3 import (
        QueueOrphanReconciliationResult,
        QueueOrphanRecoveryIntent,
    )

    intent = QueueOrphanRecoveryIntent(
        entry_id="entry-a",
        job_id="job-a",
        previous_state="waiting",
        reason="missing_job",
        released_allocations=0,
    )
    object.__setattr__(intent, field, value)

    with pytest.raises(ValueError, match="意图"):
        QueueOrphanReconciliationResult(
            scanned=1,
            orphaned=1,
            cleaned=1,
            errors=0,
            dry_run=False,
            recovery_intents=(intent,),
        )


@pytest.mark.parametrize(
    "changes",
    (
        {"scanned": True},
        {"orphaned": 2},
        {"cleaned": 2},
        {"errors": 2},
        {"cleaned": 1, "errors": 1},
        {"dry_run": 1},
        {"dry_run": True, "cleaned": 1},
        {"dry_run": True, "recovery_intents": ("invalid-intent",)},
        {"recovery_intents": []},
    ),
)
def test_v3_queue_orphan_result_rejects_invalid_counts_and_collections(
    changes: dict[str, object],
) -> None:
    from backend.scheduler.services.queue_orphan_reconciliation_v3 import (
        QueueOrphanReconciliationResult,
        QueueOrphanRecoveryIntent,
    )

    intent = QueueOrphanRecoveryIntent(
        entry_id="entry-a",
        job_id="job-a",
        previous_state="waiting",
        reason="missing_job",
        released_allocations=0,
    )
    values: dict[str, object] = {
        "scanned": 1,
        "orphaned": 1,
        "cleaned": 1,
        "errors": 0,
        "dry_run": False,
        "recovery_intents": (intent,),
    }
    values.update(changes)

    with pytest.raises(ValueError):
        QueueOrphanReconciliationResult(**values)  # type: ignore[arg-type]


def test_v3_queue_orphan_result_rejects_duplicate_intent_identity() -> None:
    from backend.scheduler.services.queue_orphan_reconciliation_v3 import (
        QueueOrphanReconciliationResult,
        QueueOrphanRecoveryIntent,
    )

    intent = QueueOrphanRecoveryIntent(
        entry_id="entry-a",
        job_id="job-a",
        previous_state="waiting",
        reason="terminal_job:failed",
        released_allocations=1,
    )

    with pytest.raises(ValueError, match="意图"):
        QueueOrphanReconciliationResult(
            scanned=2,
            orphaned=2,
            cleaned=2,
            errors=0,
            dry_run=False,
            recovery_intents=(intent, intent),
        )


def test_v3_queue_orphan_service_source_has_no_host_or_side_effect_escape() -> None:
    source_path = (
        plugin_paths_for(__file__).root
        / "backend"
        / "scheduler"
        / "services"
        / "queue_orphan_reconciliation_v3.py"
    )
    source = source_path.read_text(encoding="utf-8")
    forbidden = (
        "src.plugin_sdk.database",
        "django",
        ".objects",
        "get_context",
        "publish_event",
        "call_training_core",
        "transaction",
    )

    assert not [item for item in forbidden if item in source]
    tree = ast.parse(source)
    assert not [
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"getattr", "setattr", "hasattr"}
    ]


def test_v3_generic_reserve_guards_existing_queue_before_gpu_access() -> None:
    host, repository = _repository()
    entry = _seed_entry(repository, "job-a", "waiting")
    host.gateway.calls.clear()

    repository.reserve_gpu_allocation(
        job_id="job-a",
        gpu_device_id="device-a",
        mig_slice_id="slice-a",
    )

    queue_list = _call_index(host, "data:QueueEntry:list")
    queue_guard = _call_index(
        host,
        "data:QueueEntry:update",
        changes={"state": "waiting"},
    )
    allocation_list = _call_index(host, "data:GpuAllocation:list")
    allocation_create = _call_index(host, "data:GpuAllocation:create")
    assert queue_list < queue_guard < allocation_list < allocation_create
    current = repository.get_queue_entry_by_job("job-a")
    assert current is not None
    assert (current.state, current.version) == ("waiting", entry.version + 1)


def test_v3_generic_reserve_without_queue_entry_remains_legal() -> None:
    host, repository = _repository()
    host.gateway.calls.clear()

    allocation = repository.reserve_gpu_allocation(
        job_id="allocation-only-job",
        gpu_device_id="device-a",
        mig_slice_id="slice-a",
    )

    assert allocation.job_id == "allocation-only-job"
    assert "data:QueueEntry:list" in [name for name, _args, _kwargs in host.gateway.calls]
    assert "data:QueueEntry:update" not in [
        name for name, _args, _kwargs in host.gateway.calls
    ]
    assert _call_index(host, "data:QueueEntry:list") < _call_index(
        host,
        "data:GpuAllocation:list",
    )


def test_v3_generic_reserve_rejects_done_queue_before_gpu_access() -> None:
    host, repository = _repository()
    _seed_entry(repository, "job-a", "done")
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="GPU 分配"):
        repository.reserve_gpu_allocation(
            job_id="job-a",
            gpu_device_id="device-a",
            mig_slice_id="slice-a",
        )

    assert not [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name.startswith("data:GpuAllocation:")
    ]


def test_v3_generic_reserve_guard_conflict_blocks_gpu_access(monkeypatch) -> None:
    from src.plugin_sdk.errors import PluginConflictError

    host, repository = _repository()
    entry = _seed_entry(repository, "job-a", "waiting")
    original_call_data = host.gateway.call_data

    def conflict_call_data(repository_name: str, operation: str, request: object):
        if (
            repository_name == "QueueEntry"
            and operation == "update"
            and dict(request.payload.changes) == {"state": "waiting"}
        ):
            raise PluginConflictError("simulated queue CAS conflict")
        return original_call_data(repository_name, operation, request)

    monkeypatch.setattr(host.gateway, "call_data", conflict_call_data)
    host.gateway.calls.clear()

    with pytest.raises(PluginConflictError, match="CAS conflict"):
        repository.reserve_gpu_allocation(
            job_id="job-a",
            gpu_device_id="device-a",
            mig_slice_id="slice-a",
        )

    assert not [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name.startswith("data:GpuAllocation:")
    ]
    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    current = repository.get_queue_entry_by_job("job-a")
    assert current is not None
    assert (current.state, current.version) == ("waiting", entry.version)


@pytest.mark.parametrize(
    "malformation",
    (
        "id",
        "job_id",
        "priority",
        "submitted_at",
        "state",
        "attempts",
        "last_error",
        "state_changed_at",
        "gang_id",
        "version",
        "created",
    ),
)
def test_v3_generic_reserve_rejects_forged_queue_guard_and_rolls_back(
    malformation: str,
    monkeypatch,
) -> None:
    host, repository = _repository()
    entry = _seed_entry(repository, "job-a", "waiting")
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        result = original_call_data(repository_name, operation, request)
        if (
            repository_name != "QueueEntry"
            or operation != "update"
            or dict(request.payload.changes) != {"state": "waiting"}
        ):
            return result
        fields = dict(result.fields)
        key = result.key
        version = result.version
        created = result.created
        if malformation == "id":
            key = RecordKey("replacement-entry")
        elif malformation == "job_id":
            fields["job_id"] = "job-b"
        elif malformation == "priority":
            fields["priority"] = 99
        elif malformation == "submitted_at":
            fields["submitted_at"] = _NOW
        elif malformation == "state":
            fields["state"] = "allocating"
        elif malformation == "attempts":
            fields["attempts"] = 99
        elif malformation == "last_error":
            fields["last_error"] = "forged"
        elif malformation == "state_changed_at":
            fields["state_changed_at"] = _NOW
        elif malformation == "gang_id":
            fields["gang_id"] = "gang-forged"
        elif malformation == "version":
            version = result.version + 1
        else:
            created = True
        return RecordDTO(key, fields, version, created=created)

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="guard"):
        repository.reserve_gpu_allocation(
            job_id="job-a",
            gpu_device_id="device-a",
            mig_slice_id="slice-a",
        )

    assert not [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name.startswith("data:GpuAllocation:")
    ]
    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    current = repository.get_queue_entry_by_job("job-a")
    assert current is not None
    assert (current.state, current.version) == ("waiting", entry.version)


def test_v3_queue_orphan_recovery_guards_queue_before_allocation_release() -> None:
    host, repository = _repository()
    entry = _seed_entry(repository, "job-a", "allocating")
    _seed_two_allocations(repository, "job-a")
    current = repository.get_queue_entry_by_job("job-a")
    assert current is not None
    host.gateway.calls.clear()

    result = repository.recover_terminal_queue_orphan(
        job_id="job-a",
        expected_entry_id=entry.id,
    )

    queue_list = _call_index(host, "data:QueueEntry:list")
    queue_guard = _call_index(
        host,
        "data:QueueEntry:update",
        changes={"state": "allocating"},
    )
    allocation_list = _call_index(host, "data:GpuAllocation:list")
    allocation_update = _call_index(host, "data:GpuAllocation:update")
    final_queue_update = next(
        index
        for index, (name, args, _kwargs) in enumerate(host.gateway.calls)
        if name == "data:QueueEntry:update"
        and dict(args[0].payload.changes).get("state") == "done"
        and dict(args[0].payload.changes).get("last_error")
        == "orphan_queue_entry_recovered"
    )
    assert queue_list < queue_guard < allocation_list < allocation_update < final_queue_update
    assert result.status == "recovered"
    committed = repository.get_queue_entry_by_job("job-a")
    assert committed is not None
    assert committed.version == current.version + 2


def test_v3_queue_orphan_guard_conflict_blocks_allocation_access(monkeypatch) -> None:
    from src.plugin_sdk.errors import PluginConflictError

    host, repository = _repository()
    entry = _seed_entry(repository, "job-a", "waiting")
    _seed_two_allocations(repository, "job-a")
    current = repository.get_queue_entry_by_job("job-a")
    assert current is not None
    original_call_data = host.gateway.call_data

    def conflict_call_data(repository_name: str, operation: str, request: object):
        if (
            repository_name == "QueueEntry"
            and operation == "update"
            and dict(request.payload.changes) == {"state": "waiting"}
        ):
            raise PluginConflictError("simulated recovery CAS conflict")
        return original_call_data(repository_name, operation, request)

    monkeypatch.setattr(host.gateway, "call_data", conflict_call_data)
    host.gateway.calls.clear()

    with pytest.raises(PluginConflictError, match="CAS conflict"):
        repository.recover_terminal_queue_orphan(
            job_id="job-a",
            expected_entry_id=entry.id,
        )

    assert not [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name.startswith("data:GpuAllocation:")
    ]
    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    unchanged = repository.get_queue_entry_by_job("job-a")
    assert unchanged is not None
    assert (unchanged.state, unchanged.version) == ("waiting", current.version)
    assert len(repository.list_active_gpu_allocations()) == 2


def test_v3_queue_claim_replay_guards_queue_before_gpu_access() -> None:
    from backend.scheduler.repositories import GpuAllocationSelection

    host, repository = _repository()
    entry = repository.enqueue_queue_entry(job_id="job-a", priority=0)
    device = repository.save_gpu_device(
        _device_snapshot(node_uuid="node-a", accelerator_id="gpu-a")
    )
    selection = GpuAllocationSelection(device.id, "", device.version)
    first = repository.claim_queue_entry_and_reserve_gpu_allocations(
        entry_id=entry.id,
        job_id="job-a",
        selections=(selection,),
    )
    host.gateway.calls.clear()

    replay = repository.claim_queue_entry_and_reserve_gpu_allocations(
        entry_id=entry.id,
        job_id="job-a",
        selections=(selection,),
    )

    queue_get = _call_index(host, "data:QueueEntry:get")
    device_get = _call_index(host, "data:GpuDevice:get")
    allocation_list = _call_index(host, "data:GpuAllocation:list")
    assert queue_get < device_get < allocation_list
    assert not [
        call
        for call in host.gateway.calls
        if call[0] == "data:QueueEntry:update"
    ]
    assert replay.already_claimed is True
    assert replay.entry.version == first.entry.version


def test_v3_gang_replay_guards_queue_before_gpu_access() -> None:
    from backend.scheduler.repositories import GangMemberPlanSpec, GpuAllocationSelection

    host, repository = _repository()
    entry = repository.enqueue_queue_entry(job_id="job-a", priority=0)
    first_device = repository.save_gpu_device(
        _device_snapshot(node_uuid="node-a", accelerator_id="gpu-a")
    )
    second_device = repository.save_gpu_device(
        _device_snapshot(node_uuid="node-b", accelerator_id="gpu-b")
    )
    selections = (
        GpuAllocationSelection(first_device.id, "", first_device.version),
        GpuAllocationSelection(second_device.id, "", second_device.version),
    )
    member_specs = tuple(
        GangMemberPlanSpec(
            rank,
            node_uuid,
            (selection,),
            "docker",
            "training-runner-docker",
        )
        for rank, (node_uuid, selection) in enumerate(
            zip(("node-a", "node-b"), selections),
        )
    )
    first = repository.prepare_gang_dispatch_and_reserve_gpu_allocations(
        entry_id=entry.id,
        job_id="job-a",
        expected_members=2,
        rendezvous_master_port=29500,
        member_specs=member_specs,
    )
    host.gateway.calls.clear()

    replay = repository.prepare_gang_dispatch_and_reserve_gpu_allocations(
        entry_id=entry.id,
        job_id="job-a",
        expected_members=2,
        rendezvous_master_port=29500,
        member_specs=member_specs,
    )

    queue_get = _call_index(host, "data:QueueEntry:get")
    queue_guard = _call_index(
        host,
        "data:QueueEntry:update",
        changes={"state": "allocating"},
    )
    device_get = _call_index(host, "data:GpuDevice:get")
    allocation_list = _call_index(host, "data:GpuAllocation:list")
    assert queue_get < queue_guard < device_get < allocation_list
    assert replay.already_prepared is True
    assert replay.entry.version == first.entry.version + 1
    assert len(host.gateway.declared_v3_models["GangMemberDispatchPlan"].rows) == 2
    assert tuple(plan.dispatch_id for plan in replay.member_plans) == tuple(
        plan.dispatch_id for plan in first.member_plans
    )
    assert all(plan.version == 1 for plan in first.member_plans)
    with pytest.raises(FrozenInstanceError):
        first.member_plans[0].rank = 99


def test_v3_gang_member_plan_preserves_requested_allocation_order() -> None:
    from backend.scheduler.repositories import GangMemberPlanSpec, GpuAllocationSelection

    _host_value, repository = _repository()
    entry = repository.enqueue_queue_entry(job_id="job-plan-order", priority=0)
    devices = tuple(
        repository.save_gpu_device(
            _device_snapshot(node_uuid=node_uuid, accelerator_id=accelerator_id)
        )
        for node_uuid, accelerator_id in (
            ("node-a", "gpu-a0"),
            ("node-a", "gpu-a1"),
            ("node-b", "gpu-b0"),
            ("node-b", "gpu-b1"),
        )
    )
    specs = (
        GangMemberPlanSpec(
            0,
            "node-a",
            (
                GpuAllocationSelection(devices[1].id, "", devices[1].version),
                GpuAllocationSelection(devices[0].id, "", devices[0].version),
            ),
            "docker",
            "training-runner-docker",
        ),
        GangMemberPlanSpec(
            1,
            "node-b",
            (
                GpuAllocationSelection(devices[2].id, "", devices[2].version),
                GpuAllocationSelection(devices[3].id, "", devices[3].version),
            ),
            "docker",
            "training-runner-docker",
        ),
    )

    prepared = repository.prepare_gang_dispatch_and_reserve_gpu_allocations(
        entry_id=entry.id,
        job_id="job-plan-order",
        expected_members=2,
        rendezvous_master_port=29500,
        member_specs=specs,
    )

    allocation_id_by_device = {
        allocation.gpu_device_id: allocation.id for allocation in prepared.allocations
    }
    assert prepared.member_plans[0].allocation_ids == (
        allocation_id_by_device[devices[1].id],
        allocation_id_by_device[devices[0].id],
    )
    assert prepared.member_plans[1].allocation_ids == (
        allocation_id_by_device[devices[2].id],
        allocation_id_by_device[devices[3].id],
    )


def test_v3_gang_member_plan_failure_rolls_back_every_preparation_write(monkeypatch) -> None:
    from backend.scheduler.repositories import GangMemberPlanSpec, GpuAllocationSelection

    host, repository = _repository()
    entry = repository.enqueue_queue_entry(job_id="job-plan-rollback", priority=0)
    first = repository.save_gpu_device(
        _device_snapshot(node_uuid="node-a", accelerator_id="gpu-a")
    )
    second = repository.save_gpu_device(
        _device_snapshot(node_uuid="node-b", accelerator_id="gpu-b")
    )
    member_specs = (
        GangMemberPlanSpec(
            0, "node-a", (GpuAllocationSelection(first.id, "", first.version),),
            "docker", "training-runner-docker",
        ),
        GangMemberPlanSpec(
            1, "node-b", (GpuAllocationSelection(second.id, "", second.version),),
            "docker", "training-runner-docker",
        ),
    )
    original_call_data = host.gateway.call_data
    creates = 0

    def fail_second_plan(repository_name: str, operation: str, request: object):
        nonlocal creates
        if (repository_name, operation) == ("GangMemberDispatchPlan", "create"):
            creates += 1
            if creates == 2:
                raise RuntimeError("injected second member plan failure")
        return original_call_data(repository_name, operation, request)

    monkeypatch.setattr(host.gateway, "call_data", fail_second_plan)

    with pytest.raises(RuntimeError, match="second member plan failure"):
        repository.prepare_gang_dispatch_and_reserve_gpu_allocations(
            entry_id=entry.id,
            job_id="job-plan-rollback",
            expected_members=2,
            rendezvous_master_port=29500,
            member_specs=member_specs,
        )

    current = repository.get_queue_entry_by_job("job-plan-rollback")
    assert current is not None
    assert (current.state, current.gang_id, current.attempts) == ("waiting", None, 0)
    assert host.gateway.declared_v3_models["GangSet"].rows == []
    assert host.gateway.declared_v3_models["GpuAllocation"].rows == []
    assert host.gateway.declared_v3_models["GangMemberDispatchPlan"].rows == []


def test_v3_job_allocation_guard_record_is_frozen_and_exact() -> None:
    from backend.scheduler.repositories import JobAllocationGuardRecord

    created_at = datetime(2026, 7, 15, 7, 59, tzinfo=timezone.utc)
    updated_at = datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc)
    guard = JobAllocationGuardRecord.from_dto(RecordDTO(
        key=RecordKey("guard-a"),
        fields={
            "job_id": "job-a",
            "version": 1,
            "idempotency_key": "job-allocation-guard:job-a",
            "created_at": created_at,
            "updated_at": updated_at,
        },
        version=1,
        created=False,
    ))

    assert (
        guard.id,
        guard.job_id,
        guard.version,
        guard.idempotency_key,
        guard.created_at,
        guard.updated_at,
        guard.created,
    ) == (
        "guard-a",
        "job-a",
        1,
        "job-allocation-guard:job-a",
        created_at,
        updated_at,
        False,
    )
    with pytest.raises(FrozenInstanceError):
        guard.version = 2  # type: ignore[misc]
    with pytest.raises(ValueError, match="JobAllocationGuard"):
        JobAllocationGuardRecord.from_dto(RecordDTO(
            key=RecordKey("guard-a"),
            fields={
                "job_id": "job-a",
                "version": True,
                "idempotency_key": "job-allocation-guard:job-a",
                "created_at": created_at,
                "updated_at": updated_at,
            },
            version=True,
        ))


def _strict_job_guard_dto(**overrides: object) -> RecordDTO:
    fields: object = {
        "job_id": "job-a",
        "version": 3,
        "idempotency_key": "job-allocation-guard:job-a",
        "created_at": datetime(2026, 7, 15, 7, 59, tzinfo=timezone.utc),
        "updated_at": datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc),
    }
    values = {
        "key": RecordKey("guard-a"),
        "fields": fields,
        "version": 3,
        "created": False,
    }
    values.update(overrides)
    return RecordDTO(**values)


@pytest.mark.parametrize(
    "malformation",
    (
        "missing_field",
        "extra_field",
        "field_version_bool",
        "field_version_float",
        "field_version_string",
        "record_version_bool",
        "record_version_float",
        "record_version_string",
        "version_mismatch",
        "wrong_idempotency_key",
        "idempotency_key_subclass",
        "created_at_naive",
        "updated_at_naive",
        "updated_before_created",
        "invalid_timestamp",
        "created_not_bool",
    ),
)
def test_v3_job_allocation_guard_rejects_incomplete_or_coerced_raw_dto(
    malformation: str,
) -> None:
    from backend.scheduler.repositories import JobAllocationGuardRecord

    record = _strict_job_guard_dto()
    fields = dict(record.fields)
    values: dict[str, object] = {
        "key": record.key,
        "fields": fields,
        "version": record.version,
        "created": record.created,
    }
    if malformation == "missing_field":
        fields.pop("updated_at")
    elif malformation == "extra_field":
        fields["extra"] = "forged"
    elif malformation.startswith("field_version_"):
        fields["version"] = {
            "field_version_bool": True,
            "field_version_float": 3.0,
            "field_version_string": "3",
        }[malformation]
    elif malformation.startswith("record_version_"):
        values["version"] = {
            "record_version_bool": True,
            "record_version_float": 3.0,
            "record_version_string": "3",
        }[malformation]
    elif malformation == "version_mismatch":
        fields["version"] = 2
    elif malformation == "wrong_idempotency_key":
        fields["idempotency_key"] = "job-allocation-guard:job-b"
    elif malformation == "idempotency_key_subclass":
        fields["idempotency_key"] = _TextSubclass("job-allocation-guard:job-a")
    elif malformation == "created_at_naive":
        fields["created_at"] = datetime(2026, 7, 15, 7, 59)
    elif malformation == "updated_at_naive":
        fields["updated_at"] = datetime(2026, 7, 15, 8, 0)
    elif malformation == "updated_before_created":
        fields["updated_at"] = datetime(2026, 7, 15, 7, 58, tzinfo=timezone.utc)
    elif malformation == "invalid_timestamp":
        fields["updated_at"] = "not-a-timestamp"
    else:
        raw_record = tuple.__new__(RecordDTO, (
            values["key"],
            values["fields"],
            values["version"],
            {},
            0,
        ))
        with pytest.raises(ValueError, match="JobAllocationGuard"):
            JobAllocationGuardRecord.from_dto(raw_record)
        return

    with pytest.raises(ValueError, match="JobAllocationGuard"):
        JobAllocationGuardRecord.from_dto(RecordDTO(**values))


def test_v3_generic_reserve_acquires_job_guard_before_missing_queue_and_gpu() -> None:
    host, repository = _repository()
    host.gateway.calls.clear()

    repository.reserve_gpu_allocation(
        job_id="allocation-only-job",
        gpu_device_id="device-a",
        mig_slice_id="slice-a",
    )

    guard_list = _call_index(host, "data:JobAllocationGuard:list")
    guard_create = _call_index(host, "data:JobAllocationGuard:create")
    guard_update = _call_index(
        host,
        "data:JobAllocationGuard:update",
        changes={"job_id": "allocation-only-job"},
    )
    queue_list = _call_index(host, "data:QueueEntry:list")
    allocation_list = _call_index(host, "data:GpuAllocation:list")
    allocation_create = _call_index(host, "data:GpuAllocation:create")
    assert guard_list < guard_create < guard_update < queue_list
    assert queue_list < allocation_list < allocation_create
    assert [
        name for name, _args, _kwargs in host.gateway.calls
        if name == "data:QueueEntry:list"
    ] == ["data:QueueEntry:list"]


@pytest.mark.parametrize(
    "operation",
    ("enqueue", "submitted_upsert"),
)
def test_v3_queue_create_acquires_job_guard_before_single_queue_query(
    operation: str,
) -> None:
    host, repository = _repository()
    host.gateway.calls.clear()

    if operation == "enqueue":
        repository.enqueue_queue_entry(job_id="job-a", priority=1)
    else:
        repository.upsert_submitted_queue_entry(job_id="job-a", priority=1)

    guard_list = _call_index(host, "data:JobAllocationGuard:list")
    guard_create = _call_index(host, "data:JobAllocationGuard:create")
    guard_update = _call_index(
        host,
        "data:JobAllocationGuard:update",
        changes={"job_id": "job-a"},
    )
    queue_list = _call_index(host, "data:QueueEntry:list")
    queue_create = _call_index(host, "data:QueueEntry:create")
    assert guard_list < guard_create < guard_update < queue_list < queue_create
    assert [
        name for name, _args, _kwargs in host.gateway.calls
        if name == "data:QueueEntry:list"
    ] == ["data:QueueEntry:list"]


@pytest.mark.parametrize(
    "malformation",
    (
        "page_type",
        "page_bool",
        "page_size_float",
        "total_bool",
        "cardinality",
        "current_job",
        "current_created",
        "create_id",
        "create_job",
        "create_version",
        "update_id",
        "update_job",
        "update_version",
        "update_created",
    ),
)
def test_v3_job_allocation_guard_rejects_forged_raw_contract_before_gpu(
    malformation: str,
    monkeypatch,
) -> None:
    host, repository = _repository()
    if malformation.startswith("current_"):
        _seed_job_guard(host)
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        result = original_call_data(repository_name, operation, request)
        if repository_name != "JobAllocationGuard":
            return result
        if operation == "list":
            if malformation == "page_type":
                return object()
            if type(result) is not PageDTO:
                return result
            if malformation == "page_bool":
                return _raw_page(result.records, total=result.total, page=True, page_size=1)
            if malformation == "page_size_float":
                return _raw_page(result.records, total=result.total, page_size=1.0)
            if malformation == "total_bool":
                return _raw_page(result.records, total=bool(result.total), page_size=1)
            if malformation == "cardinality":
                return _raw_page(result.records, total=2, page_size=1)
            if malformation in {"current_job", "current_created"} and result.records:
                record = result.records[0]
                fields = dict(record.fields)
                if malformation == "current_job":
                    fields["job_id"] = "job-b"
                return PageDTO(
                    (RecordDTO(
                        record.key,
                        fields,
                        record.version,
                        created=malformation == "current_created",
                    ),),
                    1,
                    1,
                    1,
                )
        if operation == "create" and malformation.startswith("create_"):
            fields = dict(result.fields)
            key = result.key
            version = result.version
            if malformation == "create_id":
                key = RecordKey(" invalid-guard ")
            elif malformation == "create_job":
                fields["job_id"] = "job-b"
            else:
                version = 2
            return RecordDTO(key, fields, version, created=True)
        if operation == "update" and malformation.startswith("update_"):
            fields = dict(result.fields)
            key = result.key
            version = result.version
            created = False
            if malformation == "update_id":
                key = RecordKey("guard-forged")
            elif malformation == "update_job":
                fields["job_id"] = "job-b"
            elif malformation == "update_version":
                version = result.version + 1
            else:
                created = True
            return RecordDTO(key, fields, version, created=created)
        return result

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="JobAllocationGuard"):
        repository.reserve_gpu_allocation(
            job_id="job-a",
            gpu_device_id="device-a",
            mig_slice_id="slice-a",
        )

    assert not [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name.startswith("data:GpuAllocation:")
    ]


def test_v3_claim_and_gang_reserve_use_job_then_queue_guard_order() -> None:
    from backend.scheduler.repositories import GangMemberPlanSpec, GpuAllocationSelection

    host, repository = _repository()
    single_entry = repository.enqueue_queue_entry(job_id="job-single", priority=0)
    single_device = repository.save_gpu_device(
        _device_snapshot(node_uuid="node-a", accelerator_id="gpu-a")
    )
    host.gateway.calls.clear()

    repository.claim_queue_entry_and_reserve_gpu_allocations(
        entry_id=single_entry.id,
        job_id="job-single",
        selections=(GpuAllocationSelection(single_device.id, "", single_device.version),),
    )

    assert _call_index(host, "data:JobAllocationGuard:update") < _call_index(
        host,
        "data:QueueEntry:get",
    )
    assert _call_index(host, "data:QueueEntry:update") < _call_index(
        host,
        "data:GpuDevice:get",
    )

    gang_entry = repository.enqueue_queue_entry(job_id="job-gang", priority=0)
    first = repository.save_gpu_device(
        _device_snapshot(node_uuid="node-b", accelerator_id="gpu-b")
    )
    second = repository.save_gpu_device(
        _device_snapshot(node_uuid="node-c", accelerator_id="gpu-c")
    )
    host.gateway.calls.clear()

    repository.prepare_gang_dispatch_and_reserve_gpu_allocations(
        entry_id=gang_entry.id,
        job_id="job-gang",
        expected_members=2,
        rendezvous_master_port=29500,
        member_specs=(
            GangMemberPlanSpec(
                0,
                "node-b",
                (GpuAllocationSelection(first.id, "", first.version),),
                "docker",
                "training-runner-docker",
            ),
            GangMemberPlanSpec(
                1,
                "node-c",
                (GpuAllocationSelection(second.id, "", second.version),),
                "docker",
                "training-runner-docker",
            ),
        ),
    )

    assert _call_index(host, "data:JobAllocationGuard:update") < _call_index(
        host,
        "data:QueueEntry:get",
    )
    assert _call_index(host, "data:QueueEntry:update") < _call_index(
        host,
        "data:GpuDevice:get",
    )


def test_v3_queue_and_allocation_create_entrypoints_share_job_guard_first() -> None:
    source_path = plugin_paths_for(__file__).root / "backend" / "scheduler" / "repositories.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    repository_class = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "SchedulerDataRepository"
    )
    methods = {
        node.name: node
        for node in repository_class.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }

    queue_create_methods: set[str] = set()
    allocation_create_methods: set[str] = set()
    for method_name, method in methods.items():
        text_fragments = {
            value.value
            for value in ast.walk(method)
            if isinstance(value, ast.Constant) and isinstance(value.value, str)
        }
        if any("queue-entry:" in value for value in text_fragments):
            queue_create_methods.add(method_name)
        if any("gpu-allocation:" in value for value in text_fragments):
            allocation_create_methods.add(method_name)

    assert queue_create_methods == {
        "enqueue_queue_entry",
        "upsert_submitted_queue_entry",
    }
    assert allocation_create_methods == {
        "claim_queue_entry_and_reserve_gpu_allocations",
        "reserve_gpu_allocations",
        "prepare_gang_dispatch_and_reserve_gpu_allocations",
    }

    for method_name in queue_create_methods | allocation_create_methods:
        method = methods[method_name]
        acquire_lines = [
            node.lineno
            for node in ast.walk(method)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "_acquire_job_allocation_guard"
        ]
        queue_or_allocation_lines = [
            node.lineno
            for node in ast.walk(method)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "_repository"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value in {"QueueEntry", "GpuAllocation"}
        ]
        assert len(acquire_lines) == 1, method_name
        assert queue_or_allocation_lines, method_name
        assert acquire_lines[0] < min(queue_or_allocation_lines), method_name


def _reject_job_guard_update(host: FakeHost, monkeypatch) -> None:
    original_call_data = host.gateway.call_data

    def conflicting_call_data(repository_name: str, operation: str, request: object):
        if repository_name == "JobAllocationGuard" and operation == "update":
            host.gateway.calls.append((
                "data:JobAllocationGuard:update",
                (request,),
                {},
            ))
            raise PluginConflictError("forced job guard conflict")
        return original_call_data(repository_name, operation, request)

    monkeypatch.setattr(host.gateway, "call_data", conflicting_call_data)


@pytest.mark.parametrize(
    "operation",
    (
        "requeue",
        "complete",
        "recover_queue_orphan",
        "cancel",
        "release",
        "recover_allocation_leak",
        "activate",
    ),
)
def test_v3_known_job_queue_allocation_writes_guard_before_any_queue_or_gpu_access(
    operation: str,
    monkeypatch,
) -> None:
    host, repository = _repository()
    _reject_job_guard_update(host, monkeypatch)
    host.gateway.calls.clear()

    with pytest.raises(PluginConflictError, match="JobAllocationGuard CAS"):
        if operation == "requeue":
            repository.requeue_queue_entry(job_id="job-a")
        elif operation == "complete":
            repository.complete_terminal_queue_entry(job_id="job-a")
        elif operation == "recover_queue_orphan":
            repository.recover_terminal_queue_orphan(
                job_id="job-a",
                expected_entry_id="entry-a",
            )
        elif operation == "cancel":
            repository.cancel_queue_entry(job_id="job-a")
        elif operation == "release":
            repository.release_job_gpu_allocations("job-a")
        elif operation == "recover_allocation_leak":
            repository.recover_terminal_job_allocation_leak(job_id="job-a")
        else:
            repository.activate_job_gpu_allocations("job-a")

    guard_update = _call_index(host, "data:JobAllocationGuard:update")
    guard_updates = [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name == "data:JobAllocationGuard:update"
    ]
    queue_or_gpu_calls = [
        index
        for index, (name, _args, _kwargs) in enumerate(host.gateway.calls)
        if name.startswith("data:QueueEntry:") or name.startswith("data:GpuAllocation:")
    ]
    assert not queue_or_gpu_calls or guard_update < min(queue_or_gpu_calls)
    assert len(guard_updates) == 3
    assert not [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name.startswith("data:GpuAllocation:")
    ]


def test_v3_job_guard_conflict_reread_remains_strict_and_blocks_gpu(
    monkeypatch,
) -> None:
    host, repository = _repository()
    _seed_job_guard(host)
    original_call_data = host.gateway.call_data
    conflict_raised = False

    def forged_reread(repository_name: str, operation: str, request: object):
        nonlocal conflict_raised
        if repository_name == "JobAllocationGuard" and operation == "update" and not conflict_raised:
            conflict_raised = True
            host.gateway.calls.append(("data:JobAllocationGuard:update", (request,), {}))
            raise PluginConflictError("forced first conflict")
        result = original_call_data(repository_name, operation, request)
        if (
            repository_name == "JobAllocationGuard"
            and operation == "list"
            and conflict_raised
            and type(result) is PageDTO
            and result.records
        ):
            record = result.records[0]
            fields = dict(record.fields)
            fields["idempotency_key"] = "job-allocation-guard:job-forged"
            return PageDTO(
                (RecordDTO(
                    record.key,
                    fields,
                    record.version,
                    created=False,
                ),),
                result.total,
                result.page,
                result.page_size,
            )
        return result

    monkeypatch.setattr(host.gateway, "call_data", forged_reread)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="JobAllocationGuard"):
        repository.reserve_gpu_allocation(
            job_id="job-a",
            gpu_device_id="device-a",
            mig_slice_id="slice-a",
        )

    assert conflict_raised is True
    assert len([
        name for name, _args, _kwargs in host.gateway.calls
        if name == "data:JobAllocationGuard:update"
    ]) == 1
    assert not [
        name for name, _args, _kwargs in host.gateway.calls
        if name.startswith("data:GpuAllocation:")
    ]


def test_v3_record_failure_snapshots_job_then_guards_before_reread_and_gpu(
    monkeypatch,
) -> None:
    host, repository = _repository()
    entry = repository.enqueue_queue_entry(job_id="job-a", priority=0)
    _reject_job_guard_update(host, monkeypatch)
    host.gateway.calls.clear()

    with pytest.raises(PluginConflictError, match="JobAllocationGuard CAS"):
        repository.record_queue_entry_failure(entry.id, error_message="runner failed")

    queue_gets = [
        index
        for index, (name, _args, _kwargs) in enumerate(host.gateway.calls)
        if name == "data:QueueEntry:get"
    ]
    guard_update = _call_index(host, "data:JobAllocationGuard:update")
    assert len(queue_gets) == 1
    assert queue_gets[0] < guard_update
    assert not [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name.startswith("data:GpuAllocation:")
    ]


def test_v3_gang_abort_snapshots_members_then_acquires_sorted_job_guards_before_writes(
    monkeypatch,
) -> None:
    host, repository = _repository()
    host.declare_relation(
        "GangSet",
        name="queue_entries",
        target="QueueEntry",
        direction="reverse",
        local_field="id",
        remote_field="gang_id",
        cardinality="many",
        max_page_size=500,
    )
    entry = repository.enqueue_queue_entry(job_id="job-b", priority=0)
    prepared = repository.prepare_gang_dispatch(
        entry_id=entry.id,
        expected_members=2,
        rendezvous_master_port=29400,
    )
    second = repository.enqueue_queue_entry(job_id="job-a", priority=0)
    raw_queues = host.context().data.repository("QueueEntry")
    raw_queues.update(
        RecordKey(second.id),
        UpdateRecord({"gang_id": prepared.gang.id, "state": "allocating"}),
        expected_version=second.version,
    )
    _reject_job_guard_update(host, monkeypatch)
    host.gateway.calls.clear()

    with pytest.raises(PluginConflictError, match="JobAllocationGuard CAS"):
        repository.abort_gang_and_release_members(prepared.gang.id)

    gang_get = _call_index(host, "data:GangSet:get")
    members_snapshot = _call_index(host, "data:GangSet:related")
    guard_update = _call_index(host, "data:JobAllocationGuard:update")
    assert gang_get < members_snapshot < guard_update
    assert not [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name.startswith("data:GpuAllocation:") or name.startswith("data:QueueEntry:update")
    ]


def test_v3_record_failure_guarded_success_rereads_same_snapshot_before_gpu() -> None:
    host, repository = _repository()
    entry = repository.enqueue_queue_entry(job_id="job-a", priority=0)
    allocating = repository.claim_queue_entry(entry.id)
    repository.reserve_gpu_allocation(
        job_id="job-a",
        gpu_device_id="device-a",
        mig_slice_id="slice-a",
    )
    host.gateway.calls.clear()

    result = repository.record_queue_entry_failure(
        allocating.id,
        error_message="runner failed",
    )

    queue_gets = [
        index
        for index, (name, _args, _kwargs) in enumerate(host.gateway.calls)
        if name == "data:QueueEntry:get"
    ]
    guard_update = _call_index(host, "data:JobAllocationGuard:update")
    allocation_list = _call_index(host, "data:GpuAllocation:list")
    assert len(queue_gets) == 2
    assert queue_gets[0] < guard_update < queue_gets[1] < allocation_list
    assert result.entry.state == "waiting"
    assert result.released_allocations == 1


def test_v3_gang_abort_acquires_all_member_guards_in_job_order_then_rereads() -> None:
    host, repository = _repository()
    host.declare_relation(
        "GangSet",
        name="queue_entries",
        target="QueueEntry",
        direction="reverse",
        local_field="id",
        remote_field="gang_id",
        cardinality="many",
        max_page_size=500,
    )
    entry_b = repository.enqueue_queue_entry(job_id="job-b", priority=0)
    prepared = repository.prepare_gang_dispatch(
        entry_id=entry_b.id,
        expected_members=2,
        rendezvous_master_port=29400,
    )
    entry_a = repository.enqueue_queue_entry(job_id="job-a", priority=0)
    host.context().data.repository("QueueEntry").update(
        RecordKey(entry_a.id),
        UpdateRecord({"gang_id": prepared.gang.id, "state": "allocating"}),
        expected_version=entry_a.version,
    )
    repository.reserve_gpu_allocation(
        job_id="job-a",
        gpu_device_id="device-a",
        mig_slice_id="slice-a",
    )
    repository.reserve_gpu_allocation(
        job_id="job-b",
        gpu_device_id="device-b",
        mig_slice_id="slice-b",
    )
    host.gateway.calls.clear()

    result = repository.abort_gang_and_release_members(prepared.gang.id)

    gang_gets = [
        index
        for index, (name, _args, _kwargs) in enumerate(host.gateway.calls)
        if name == "data:GangSet:get"
    ]
    member_reads = [
        index
        for index, (name, _args, _kwargs) in enumerate(host.gateway.calls)
        if name == "data:GangSet:related"
    ]
    guard_updates = [
        (index, dict(args[0].payload.changes)["job_id"])
        for index, (name, args, _kwargs) in enumerate(host.gateway.calls)
        if name == "data:JobAllocationGuard:update"
    ]
    first_gpu = min(
        index
        for index, (name, _args, _kwargs) in enumerate(host.gateway.calls)
        if name.startswith("data:GpuAllocation:")
    )
    assert len(gang_gets) == 2
    assert len(member_reads) == 2
    assert [job_id for _index, job_id in guard_updates] == ["job-a", "job-b"]
    assert member_reads[0] < guard_updates[0][0] < guard_updates[1][0]
    assert guard_updates[1][0] < gang_gets[1] < member_reads[1] < first_gpu
    assert tuple(sorted(member.job_id for member in result.members)) == ("job-a", "job-b")
    assert result.released_allocations == 2
