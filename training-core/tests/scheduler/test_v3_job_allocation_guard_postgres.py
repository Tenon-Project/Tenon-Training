from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from threading import Barrier, Event, Thread
from uuid import uuid4

import pytest
from django.db import close_old_connections, connection

from src.apps.core.plugin_services.contracts import PluginInvocationIdentity
from src.apps.plugin.core.data_repository import PluginDataRepository
from src.apps.plugin.core.database import PluginModelRegistry
from src.apps.plugin.core.manifest_v2 import normalize_api_v2_data_contract
from src.apps.plugin.core.plugin_data import PluginDataGateway
from src.plugin_sdk.data import CreateRecord, DataClient, RecordKey, _RecordOperation
from src.plugin_sdk.errors import PluginConflictError


pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True), pytest.mark.postgresql]


def _plugin_model_grants():
    from backend.scheduler.model_definitions import SCHEDULER_DATABASE_MODELS

    from training_core_manifest_utils import effective_manifest
    # The current scheduler release/complete path checks durable Core dispatch
    # and cancellation facts. Use precisely its real declared repository.
    core = normalize_api_v2_data_contract(effective_manifest()).plugin_models
    ledger = tuple(grant for grant in core if grant.name in {"JobOutboxEvent", "TrainingJob"})
    assert len(ledger) == 2
    raw = {"api_version": 2, "database_models": SCHEDULER_DATABASE_MODELS}
    return (*normalize_api_v2_data_contract(raw).plugin_models, *ledger)


class _ThreadGateway:
    def __init__(
        self,
        *,
        calls: list[tuple[str, str]],
        locked: Event | None = None,
        release: Event | None = None,
        create_attempted: Event | None = None,
        update_attempted: Event | None = None,
        gang_update_barrier: Barrier | None = None,
        port_create_barrier: Barrier | None = None,
    ) -> None:
        identity = PluginInvocationIdentity(
            caller_plugin_id="training-core",
            final_user_id=1,
            project_ids=(),
            invocation_id=str(uuid4()),
            source="worker",
        )
        self._gateway = PluginDataGateway(
            plugin_id="training-core",
            identity=identity,
            grants=_plugin_model_grants(),
        )
        self._calls = calls
        self._locked = locked
        self._release = release
        self._create_attempted = create_attempted
        self._update_attempted = update_attempted
        self._gang_update_barrier = gang_update_barrier
        self._gang_update_synchronized = False
        self._port_create_barrier = port_create_barrier
        self._port_create_synchronized = False

    def call_data(self, repository: str, operation: str, request: object) -> object:
        self._calls.append((repository, operation))
        if (
            repository == "GangSet"
            and operation == "update"
            and self._gang_update_barrier is not None
            and not self._gang_update_synchronized
        ):
            self._gang_update_synchronized = True
            self._gang_update_barrier.wait(5)
        if (
            repository == "GangRendezvousPortLease"
            and operation == "create"
            and self._port_create_barrier is not None
            and not self._port_create_synchronized
        ):
            self._port_create_synchronized = True
            self._port_create_barrier.wait(5)
        if (
            repository == "JobAllocationGuard"
            and operation == "create"
            and self._create_attempted is not None
        ):
            self._create_attempted.set()
        if (
            repository == "JobAllocationGuard"
            and operation == "update"
            and self._update_attempted is not None
        ):
            self._update_attempted.set()
        result = self._gateway.call(repository, operation, request)
        if (
            repository == "JobAllocationGuard"
            and operation == "update"
            and self._locked is not None
            and self._release is not None
        ):
            self._locked.set()
            if not self._release.wait(10):
                raise AssertionError("等待释放 PostgreSQL guard 行锁超时")
        return result


def _repository(**gateway_kwargs):
    from backend.scheduler.repositories import SchedulerDataRepository

    return SchedulerDataRepository(DataClient(_ThreadGateway(**gateway_kwargs)))


def _identity() -> PluginInvocationIdentity:
    return PluginInvocationIdentity(
        caller_plugin_id="training-core",
        final_user_id=1,
        project_ids=(),
        invocation_id=str(uuid4()),
        source="worker",
    )


def _gpu_values(*, accelerator_id: str) -> dict[str, object]:
    return {
        "node_uuid": "node-pg-upsert",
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


def _upsert_grants():
    return tuple(
        replace(grant, operations=grant.operations | {"upsert"})
        if grant.name == "GpuDevice"
        else grant
        for grant in _plugin_model_grants()
    )


class _BarrierPluginDataRepository(PluginDataRepository):
    def __init__(
        self,
        *,
        precheck_barrier: Barrier,
        wait_before_insert: Event | None = None,
    ) -> None:
        super().__init__(
            plugin_id="training-core",
            identity=_identity(),
            grants=_upsert_grants(),
        )
        self._precheck_barrier = precheck_barrier
        self._precheck_complete = False
        self._wait_before_insert = wait_before_insert

    def _existing_idempotent_record(self, grant, key, *, for_update=False):
        existing = super()._existing_idempotent_record(
            grant,
            key,
            for_update=for_update,
        )
        if grant.name == "GpuDevice" and not self._precheck_complete:
            self._precheck_complete = True
            assert existing is None
            self._precheck_barrier.wait(5)
        return existing

    def _creation_values(self, grant, values):
        if grant.name == "GpuDevice" and self._wait_before_insert is not None:
            if not self._wait_before_insert.wait(5):
                raise AssertionError("等待 winner upsert 提交超时")
        return super()._creation_values(grant, values)


def test_postgresql_missing_queue_reserve_serializes_future_queue_create() -> None:
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL row-lock semantics")

    setup_calls: list[tuple[str, str]] = []
    setup_repository = _repository(calls=setup_calls)
    device = setup_repository.save_gpu_device({
        "node_uuid": "node-pg",
        "accelerator_id": f"gpu-{uuid4()}",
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
    })
    job_id = str(uuid4())
    locked = Event()
    release = Event()
    second_create_attempted = Event()
    first_done = Event()
    second_done = Event()
    first_calls: list[tuple[str, str]] = []
    second_calls: list[tuple[str, str]] = []
    errors: list[BaseException] = []

    def reserve_without_queue() -> None:
        close_old_connections()
        try:
            repository = _repository(
                calls=first_calls,
                locked=locked,
                release=release,
            )
            repository.reserve_gpu_allocation(
                job_id=job_id,
                gpu_device_id=device.id,
                mig_slice_id="",
            )
        except BaseException as exc:  # pragma: no cover - asserted in parent thread
            errors.append(exc)
        finally:
            first_done.set()
            close_old_connections()

    def create_queue_projection() -> None:
        close_old_connections()
        try:
            repository = _repository(
                calls=second_calls,
                create_attempted=second_create_attempted,
            )
            repository.enqueue_queue_entry(job_id=job_id, priority=0)
        except BaseException as exc:  # pragma: no cover - asserted in parent thread
            errors.append(exc)
        finally:
            second_done.set()
            close_old_connections()

    first_thread = Thread(target=reserve_without_queue, daemon=True)
    second_thread = Thread(target=create_queue_projection, daemon=True)
    first_thread.start()
    assert locked.wait(5), "first transaction did not acquire JobAllocationGuard"
    second_thread.start()
    assert second_create_attempted.wait(5), "second transaction did not reach guard create"
    assert second_done.wait(0.25) is False

    release.set()
    first_thread.join(10)
    second_thread.join(10)

    assert first_thread.is_alive() is False
    assert second_thread.is_alive() is False
    assert first_done.is_set() and second_done.is_set()
    assert errors == []
    verification_repository = _repository(calls=[])
    queue = verification_repository.get_queue_entry_by_job(job_id)
    allocations = verification_repository.list_job_gpu_allocations(job_id)
    assert queue is not None and queue.state == "waiting"
    assert len(allocations) == 1 and allocations[0].state == "reserved"
    assert second_calls.index(("JobAllocationGuard", "create")) < second_calls.index(
        ("JobAllocationGuard", "update")
    )
    assert second_calls.index(("JobAllocationGuard", "update")) < second_calls.index(
        ("QueueEntry", "list")
    )


def test_postgresql_concurrent_upsert_recovers_savepoint_and_keeps_conflicts_strict() -> None:
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL unique-conflict transaction semantics")

    accelerator_id = f"gpu-upsert-{uuid4()}"
    idempotency_key = f"gpu-upsert-key-{uuid4()}"
    request = _RecordOperation(
        key=RecordKey("new"),
        payload=CreateRecord(_gpu_values(accelerator_id=accelerator_id)),
        idempotency_key=idempotency_key,
    )
    barrier = Barrier(2)
    results: list[object] = []
    errors: list[BaseException] = []

    def concurrent_upsert() -> None:
        close_old_connections()
        try:
            repository = _BarrierPluginDataRepository(precheck_barrier=barrier)
            results.append(repository.dispatch("GpuDevice", "upsert", request))
        except BaseException as exc:  # pragma: no cover - asserted in parent thread
            errors.append(exc)
        finally:
            close_old_connections()

    threads = [Thread(target=concurrent_upsert, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    assert all(thread.is_alive() is False for thread in threads)
    assert errors == []
    assert len(results) == 2
    assert {result.key.id for result in results} == {results[0].key.id}
    assert sorted(result.created for result in results) == [False, True]

    repository = PluginDataRepository(
        plugin_id="training-core",
        identity=_identity(),
        grants=_upsert_grants(),
    )
    with pytest.raises(PluginConflictError):
        repository.dispatch(
            "GpuDevice",
            "upsert",
            _RecordOperation(
                key=RecordKey("new"),
                payload=CreateRecord(_gpu_values(accelerator_id=accelerator_id)),
                idempotency_key=f"other-key-{uuid4()}",
            ),
        )


def test_postgresql_concurrent_upsert_loser_applies_its_different_payload() -> None:
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL unique-conflict transaction semantics")

    accelerator_id = f"gpu-upsert-different-{uuid4()}"
    idempotency_key = f"gpu-upsert-different-key-{uuid4()}"
    winner_values = _gpu_values(accelerator_id=accelerator_id)
    loser_values = {**winner_values, "state": "drain"}
    barrier = Barrier(2)
    winner_committed = Event()
    responses: dict[str, object] = {}
    errors: list[BaseException] = []

    def run_winner() -> None:
        close_old_connections()
        try:
            repository = _BarrierPluginDataRepository(precheck_barrier=barrier)
            responses["winner"] = repository.dispatch(
                "GpuDevice",
                "upsert",
                _RecordOperation(
                    key=RecordKey("new"),
                    payload=CreateRecord(winner_values),
                    idempotency_key=idempotency_key,
                ),
            )
        except BaseException as exc:  # pragma: no cover - asserted in parent thread
            errors.append(exc)
        finally:
            winner_committed.set()
            close_old_connections()

    def run_loser() -> None:
        close_old_connections()
        try:
            repository = _BarrierPluginDataRepository(
                precheck_barrier=barrier,
                wait_before_insert=winner_committed,
            )
            responses["loser"] = repository.dispatch(
                "GpuDevice",
                "upsert",
                _RecordOperation(
                    key=RecordKey("new"),
                    payload=CreateRecord(loser_values),
                    idempotency_key=idempotency_key,
                ),
            )
        except BaseException as exc:  # pragma: no cover - asserted in parent thread
            errors.append(exc)
        finally:
            close_old_connections()

    threads = [
        Thread(target=run_winner, daemon=True),
        Thread(target=run_loser, daemon=True),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    assert all(thread.is_alive() is False for thread in threads)
    assert errors == []
    winner = responses["winner"]
    loser = responses["loser"]
    assert winner.created is True and winner.fields["state"] == "online"
    assert loser.created is False and loser.fields["state"] == "drain"
    assert winner.key == loser.key
    model = PluginModelRegistry.get("training-core", "GpuDevice")
    assert model is not None
    assert model._default_manager.get(pk=winner.key.id).state == "drain"


def test_postgresql_concurrent_distinct_gang_members_retry_cas_and_both_commit() -> None:
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL row-lock semantics")

    setup = _repository(calls=[])
    gang = setup.create_gang_set(
        root_job_id=str(uuid4()),
        expected_members=2,
        rendezvous_master_port=29510,
    )
    dispatched = setup.mark_gang_dispatched(
        gang.id,
        rendezvous_master_addr="10.0.0.30",
    )
    start = Barrier(2)
    update_barrier = Barrier(2)
    results: list[object] = []
    errors: list[BaseException] = []

    def record_member(member_id: str) -> None:
        close_old_connections()
        try:
            repository = _repository(calls=[], gang_update_barrier=update_barrier)
            start.wait(5)
            results.append(repository.mark_gang_member_ready(dispatched.id, member_id))
        except BaseException as exc:  # pragma: no cover - asserted in parent thread
            errors.append(exc)
        finally:
            close_old_connections()

    threads = [
        Thread(target=record_member, args=("member-a",), daemon=True),
        Thread(target=record_member, args=("member-b",), daemon=True),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    assert all(thread.is_alive() is False for thread in threads)
    assert errors == []
    assert len(results) == 2
    assert all(result.applied is True and result.replayed is False for result in results)
    gang_model = PluginModelRegistry.get("training-core", "GangSet")
    fact_model = PluginModelRegistry.get("training-core", "GangMemberStateFact")
    assert gang_model is not None and fact_model is not None
    persisted = gang_model._default_manager.get(pk=dispatched.id)
    assert persisted.members_ready == 2
    assert persisted.state == "ready"
    assert fact_model._default_manager.filter(gang_id=dispatched.id, phase="ready").count() == 2


def test_postgresql_concurrent_same_gang_member_returns_fresh_replay() -> None:
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL unique-conflict semantics")

    setup = _repository(calls=[])
    gang = setup.create_gang_set(
        root_job_id=str(uuid4()),
        expected_members=2,
        rendezvous_master_port=29511,
    )
    dispatched = setup.mark_gang_dispatched(
        gang.id,
        rendezvous_master_addr="10.0.0.31",
    )
    start = Barrier(2)
    results: list[object] = []
    errors: list[BaseException] = []

    def record_member() -> None:
        close_old_connections()
        try:
            repository = _repository(calls=[])
            start.wait(5)
            results.append(repository.mark_gang_member_ready(dispatched.id, "member-a"))
        except BaseException as exc:  # pragma: no cover - asserted in parent thread
            errors.append(exc)
        finally:
            close_old_connections()

    threads = [Thread(target=record_member, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    assert all(thread.is_alive() is False for thread in threads)
    assert errors == []
    assert len(results) == 2
    assert sorted((result.applied, result.replayed) for result in results) == [
        (False, True),
        (True, False),
    ]
    assert all(result.gang.members_ready == 1 for result in results)
    gang_model = PluginModelRegistry.get("training-core", "GangSet")
    fact_model = PluginModelRegistry.get("training-core", "GangMemberStateFact")
    assert gang_model is not None and fact_model is not None
    assert gang_model._default_manager.get(pk=dispatched.id).members_ready == 1
    assert fact_model._default_manager.filter(gang_id=dispatched.id, phase="ready").count() == 1


def test_postgresql_concurrent_same_rendezvous_owner_converges_on_one_lease() -> None:
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL unique-conflict semantics")

    owner = str(uuid4())
    now = datetime.now(timezone.utc)
    start = Barrier(2)
    create_barrier = Barrier(2)
    results: list[object] = []
    errors: list[BaseException] = []

    def claim() -> None:
        close_old_connections()
        try:
            repository = _repository(calls=[], port_create_barrier=create_barrier)
            start.wait(5)
            results.append(repository.claim_gang_rendezvous_port(
                owner_job_id=owner,
                now=now,
                expires_at=now + timedelta(hours=2),
            ))
        except BaseException as exc:  # pragma: no cover - asserted in parent thread
            errors.append(exc)
        finally:
            close_old_connections()

    threads = [Thread(target=claim, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    assert all(thread.is_alive() is False for thread in threads)
    assert errors == []
    assert len(results) == 2
    assert sorted(result.replayed for result in results) == [False, True]
    assert {result.lease.id for result in results} == {results[0].lease.id}
    assert {result.lease.lease_id for result in results} == {results[0].lease.lease_id}
    model = PluginModelRegistry.get("training-core", "GangRendezvousPortLease")
    assert model is not None
    assert model._default_manager.filter(active_owner_job_id=owner, state="active").count() == 1


def test_postgresql_concurrent_rendezvous_owners_survive_same_port_race() -> None:
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL unique-conflict semantics")

    first_owner = str(uuid4())
    offset = int(sha256(first_owner.encode("utf-8")).hexdigest()[:8], 16) % 100
    second_owner = str(uuid4())
    while int(sha256(second_owner.encode("utf-8")).hexdigest()[:8], 16) % 100 != offset:
        second_owner = str(uuid4())
    now = datetime.now(timezone.utc)
    start = Barrier(2)
    create_barrier = Barrier(2)
    results: list[object] = []
    errors: list[BaseException] = []

    def claim(owner: str) -> None:
        close_old_connections()
        try:
            repository = _repository(calls=[], port_create_barrier=create_barrier)
            start.wait(5)
            results.append(repository.claim_gang_rendezvous_port(
                owner_job_id=owner,
                now=now,
                expires_at=now + timedelta(hours=2),
            ))
        except BaseException as exc:  # pragma: no cover - asserted in parent thread
            errors.append(exc)
        finally:
            close_old_connections()

    threads = [
        Thread(target=claim, args=(first_owner,), daemon=True),
        Thread(target=claim, args=(second_owner,), daemon=True),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    assert all(thread.is_alive() is False for thread in threads)
    assert errors == []
    assert len(results) == 2
    assert {result.lease.owner_job_id for result in results} == {
        first_owner,
        second_owner,
    }
    assert len({result.lease.port for result in results}) == 2
    model = PluginModelRegistry.get("training-core", "GangRendezvousPortLease")
    assert model is not None
    active = model._default_manager.filter(state="active")
    assert active.count() == 2
    assert active.values("port").distinct().count() == 2
    assert active.values("active_owner_job_id").distinct().count() == 2


@pytest.mark.parametrize("first_operation", ("completion", "release"))
def test_postgresql_terminal_or_release_serializes_reserve_on_job_guard(
    first_operation: str,
) -> None:
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL row-lock semantics")

    setup_repository = _repository(calls=[])
    first_device = setup_repository.save_gpu_device(
        _gpu_values(accelerator_id=f"gpu-first-{uuid4()}")
    )
    second_device = setup_repository.save_gpu_device(
        _gpu_values(accelerator_id=f"gpu-second-{uuid4()}")
    )
    job_id = str(uuid4())
    setup_repository.enqueue_queue_entry(job_id=job_id, priority=0)
    setup_repository.reserve_gpu_allocation(
        job_id=job_id,
        gpu_device_id=first_device.id,
        mig_slice_id="",
    )
    first_locked = Event()
    release_first = Event()
    second_update_attempted = Event()
    first_done = Event()
    second_done = Event()
    errors: dict[str, BaseException] = {}

    def run_first() -> None:
        close_old_connections()
        try:
            repository = _repository(
                calls=[],
                locked=first_locked,
                release=release_first,
            )
            if first_operation == "completion":
                repository.complete_terminal_queue_entry(job_id=job_id)
            else:
                repository.release_job_gpu_allocations(job_id)
        except BaseException as exc:  # pragma: no cover - asserted in parent thread
            errors["first"] = exc
        finally:
            first_done.set()
            close_old_connections()

    def run_second() -> None:
        close_old_connections()
        try:
            repository = _repository(
                calls=[],
                update_attempted=second_update_attempted,
            )
            repository.reserve_gpu_allocation(
                job_id=job_id,
                gpu_device_id=second_device.id,
                mig_slice_id="",
            )
        except BaseException as exc:  # pragma: no cover - asserted in parent thread
            errors["second"] = exc
        finally:
            second_done.set()
            close_old_connections()

    first_thread = Thread(target=run_first, daemon=True)
    second_thread = Thread(target=run_second, daemon=True)
    first_thread.start()
    assert first_locked.wait(5), "first transaction did not acquire job guard"
    second_thread.start()
    assert second_update_attempted.wait(5), "reserve did not reach job guard update"
    assert second_done.wait(0.25) is False

    release_first.set()
    first_thread.join(10)
    second_thread.join(10)

    assert first_thread.is_alive() is False
    assert second_thread.is_alive() is False
    assert first_done.is_set() and second_done.is_set()
    assert "first" not in errors
    verification_repository = _repository(calls=[])
    queue = verification_repository.get_queue_entry_by_job(job_id)
    allocations = verification_repository.list_job_gpu_allocations(job_id)
    if first_operation == "completion":
        assert isinstance(errors.get("second"), ValueError)
        assert queue is not None and queue.state == "done"
        assert tuple(allocation.state for allocation in allocations) == ("released",)
    else:
        assert "second" not in errors
        assert queue is not None and queue.state == "waiting"
        assert sorted(allocation.state for allocation in allocations) == [
            "released",
            "reserved",
        ]
