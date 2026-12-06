"""Gang member state facts must be enforced by the real plugin table."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import yaml
from django.db import IntegrityError, transaction

from src.apps.core.plugin_services.contracts import PluginInvocationIdentity
from src.apps.plugin.core.manifest_v2 import normalize_api_v2_data_contract
from src.apps.plugin.core.plugin_data import PluginDataGateway
from src.apps.plugin.core.database import PluginModelRegistry
from src.apps.plugin.core.manager import plugin_manager
from src.plugin_sdk.data import DataClient, RecordDTO, RecordKey


pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


_PLUGIN_DIR = Path(__file__).resolve().parents[1]


class _Gateway:
    def __init__(self) -> None:
        raw = yaml.safe_load((_PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
        raw["api_version"] = 2
        raw["sdk_version"] = "^3.0"
        raw.pop("cache_keys", None)
        identity = PluginInvocationIdentity(
            caller_plugin_id="training-scheduler",
            final_user_id=1,
            project_ids=(),
            invocation_id=str(uuid4()),
            source="worker",
        )
        self.inner = PluginDataGateway(
            plugin_id="training-scheduler",
            identity=identity,
            grants=normalize_api_v2_data_contract(raw).plugin_models,
        )
        self.fail_next_gang_update = False
        self.fail_next_binding_update = False
        self.fail_second_member_plan_create = False
        self.member_plan_creates = 0

    def call_data(self, model: str, operation: str, request: object) -> object:
        if self.fail_next_gang_update and (model, operation) == ("GangSet", "update"):
            self.fail_next_gang_update = False
            raise RuntimeError("injected gang update failure")
        if self.fail_next_binding_update and (
            model,
            operation,
        ) == ("GangRendezvousSecretBinding", "update"):
            self.fail_next_binding_update = False
            raise RuntimeError("injected Secret binding update failure")
        if (model, operation) == ("GangMemberDispatchPlan", "create"):
            self.member_plan_creates += 1
            if self.fail_second_member_plan_create and self.member_plan_creates == 2:
                raise RuntimeError("injected second member plan failure")
        return self.inner.call(model, operation, request)


def _assert_real_plugin_loaded() -> None:
    plugin = plugin_manager.registry.get_plugin("training-scheduler")
    assert plugin is not None, "training-scheduler loader failed and test fallback hid it"


def test_gang_member_state_fact_enforces_member_phase_identity_in_database() -> None:
    _assert_real_plugin_loaded()
    model = PluginModelRegistry.get("training-scheduler", "GangMemberStateFact")
    assert model is not None

    gang_id = uuid4()
    first = model.objects.create(
        gang_id=gang_id,
        member_id="member-a",
        phase="ready",
        idempotency_key=f"gang-member-ready-{uuid4()}",
    )

    with pytest.raises(IntegrityError):
        with transaction.atomic():
            model.objects.create(
                gang_id=gang_id,
                member_id="member-a",
                phase="ready",
                idempotency_key=f"gang-member-ready-conflict-{uuid4()}",
            )

    completed = model.objects.create(
        gang_id=gang_id,
        member_id="member-a",
        phase="completed",
        idempotency_key=f"gang-member-completed-{uuid4()}",
    )

    assert first.pk != completed.pk
    assert list(
        model.objects.filter(gang_id=gang_id)
        .order_by("phase")
        .values_list("phase", flat=True)
    ) == ["completed", "ready"]


def test_gang_member_fact_uses_real_data_gateway_and_replays_without_incrementing() -> None:
    from backend.repositories import SchedulerDataRepository

    _assert_real_plugin_loaded()
    gateway = _Gateway()
    repository = SchedulerDataRepository(DataClient(gateway))
    gang = repository.create_gang_set(
        root_job_id=str(uuid4()),
        expected_members=2,
        rendezvous_master_port=29500,
    )
    dispatched = repository.mark_gang_dispatched(
        gang.id,
        rendezvous_master_addr="10.0.0.20",
    )

    first = repository.mark_gang_member_ready(dispatched.id, "member-a")
    replayed = repository.mark_gang_member_ready(dispatched.id, "member-a")

    fact_model = PluginModelRegistry.get("training-scheduler", "GangMemberStateFact")
    gang_model = PluginModelRegistry.get("training-scheduler", "GangSet")
    assert fact_model is not None and gang_model is not None
    assert first.applied is True and first.gang.members_ready == 1
    assert replayed.replayed is True and replayed.gang.members_ready == 1
    assert fact_model.objects.filter(gang_id=gang.id).count() == 1
    assert gang_model.objects.get(pk=gang.id).members_ready == 1


def test_gang_member_fact_real_gateway_rolls_back_fact_when_counter_write_fails() -> None:
    from backend.repositories import SchedulerDataRepository

    _assert_real_plugin_loaded()
    gateway = _Gateway()
    repository = SchedulerDataRepository(DataClient(gateway))
    gang = repository.create_gang_set(
        root_job_id=str(uuid4()),
        expected_members=2,
        rendezvous_master_port=29501,
    )
    dispatched = repository.mark_gang_dispatched(
        gang.id,
        rendezvous_master_addr="10.0.0.21",
    )
    gateway.fail_next_gang_update = True

    with pytest.raises(RuntimeError, match="injected gang update failure"):
        repository.mark_gang_member_ready(dispatched.id, "member-a")

    fact_model = PluginModelRegistry.get("training-scheduler", "GangMemberStateFact")
    gang_model = PluginModelRegistry.get("training-scheduler", "GangSet")
    assert fact_model is not None and gang_model is not None
    assert fact_model.objects.filter(gang_id=gang.id).count() == 0
    persisted = gang_model.objects.get(pk=gang.id)
    assert persisted.members_ready == 0
    assert persisted.state == "dispatched"


def _prepare_real_gang_member_plan(*, gateway: _Gateway | None = None):
    from backend.repositories import (
        GangMemberPlanSpec,
        GpuAllocationSelection,
        SchedulerDataRepository,
    )

    current_gateway = gateway or _Gateway()
    repository = SchedulerDataRepository(DataClient(current_gateway))
    job_id = str(uuid4())
    entry = repository.enqueue_queue_entry(job_id=job_id, priority=10)
    first = repository.save_gpu_device({
        "node_uuid": f"node-{uuid4()}",
        "accelerator_id": "gpu-0",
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
    second = repository.save_gpu_device({
        "node_uuid": f"node-{uuid4()}",
        "accelerator_id": "gpu-0",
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
    specs = (
        GangMemberPlanSpec(
            0,
            first.node_uuid,
            (GpuAllocationSelection(first.id, "", first.version),),
            "docker",
            "training-runner-docker",
        ),
        GangMemberPlanSpec(
            1,
            second.node_uuid,
            (GpuAllocationSelection(second.id, "", second.version),),
            "docker",
            "training-runner-docker",
        ),
    )
    return current_gateway, repository, entry, specs


def test_gang_member_dispatch_plan_real_gateway_replays_without_duplicates() -> None:
    gateway, repository, entry, specs = _prepare_real_gang_member_plan()

    first = repository.prepare_gang_dispatch_and_reserve_gpu_allocations(
        entry_id=entry.id,
        job_id=entry.job_id,
        expected_members=2,
        rendezvous_master_port=29530,
        member_specs=specs,
    )
    replayed = repository.prepare_gang_dispatch_and_reserve_gpu_allocations(
        entry_id=entry.id,
        job_id=entry.job_id,
        expected_members=2,
        rendezvous_master_port=29530,
        member_specs=specs,
    )

    plan_model = PluginModelRegistry.get("training-scheduler", "GangMemberDispatchPlan")
    assert plan_model is not None
    rows = list(plan_model.objects.filter(gang_id=first.gang.id).order_by("rank"))
    assert len(rows) == 2
    assert tuple(row.rank for row in rows) == (0, 1)
    assert tuple(row.node_uuid for row in rows) == tuple(spec.node_uuid for spec in specs)
    assert tuple(tuple(row.allocation_ids) for row in rows) == tuple(
        plan.allocation_ids for plan in first.member_plans
    )
    assert tuple(row.dispatch_id for row in rows) == tuple(
        plan.dispatch_id for plan in first.member_plans
    )
    assert tuple(plan.dispatch_id for plan in replayed.member_plans) == tuple(
        plan.dispatch_id for plan in first.member_plans
    )
    assert all(len(plan.dispatch_id) == 64 for plan in first.member_plans)
    assert gateway.member_plan_creates == 4


@pytest.mark.parametrize(
    (
        "entry_id_value",
        "job_id_value",
        "expected_members",
        "rendezvous_master_port",
    ),
    (
        (lambda entry_id: entry_id, lambda job_id: f" {job_id} ", 2, 29530),
        (lambda entry_id: entry_id, lambda job_id: job_id, "2", 29530),
        (lambda entry_id: entry_id, lambda job_id: job_id, 2, True),
        (lambda entry_id: UUID(entry_id), lambda job_id: job_id, 2, 29530),
    ),
)
def test_gang_member_dispatch_plan_rejects_coerced_preparation_inputs_before_write(
    entry_id_value,
    job_id_value,
    expected_members,
    rendezvous_master_port,
) -> None:
    _gateway, repository, entry, specs = _prepare_real_gang_member_plan()

    with pytest.raises((TypeError, ValueError)):
        repository.prepare_gang_dispatch_and_reserve_gpu_allocations(
            entry_id=entry_id_value(entry.id),
            job_id=job_id_value(entry.job_id),
            expected_members=expected_members,
            rendezvous_master_port=rendezvous_master_port,
            member_specs=specs,
        )

    queue_model = PluginModelRegistry.get("training-scheduler", "QueueEntry")
    gang_model = PluginModelRegistry.get("training-scheduler", "GangSet")
    allocation_model = PluginModelRegistry.get("training-scheduler", "GpuAllocation")
    plan_model = PluginModelRegistry.get("training-scheduler", "GangMemberDispatchPlan")
    assert all(model is not None for model in (queue_model, gang_model, allocation_model, plan_model))
    queue = queue_model.objects.get(pk=entry.id)
    assert (queue.state, queue.gang_id, queue.attempts) == ("waiting", None, 0)
    assert gang_model.objects.filter(root_job_id=entry.job_id).count() == 0
    assert allocation_model.objects.filter(job_id=entry.job_id).count() == 0
    assert plan_model.objects.count() == 0


@pytest.mark.parametrize(
    "field_changes",
    (
        {"version": True},
        {"updated_at": datetime(2026, 7, 17, 7, 59, tzinfo=timezone.utc)},
        {"dispatch_id": "f" * 64},
        {"idempotency_key": "forged-member-plan-key"},
    ),
)
def test_gang_member_dispatch_plan_record_rejects_unbound_recovery_facts(
    field_changes: dict[str, object],
) -> None:
    from backend.repositories import (
        GangMemberDispatchPlanRecord,
        _gang_member_dispatch_id,
    )

    gang_id = str(uuid4())
    allocation_ids = (str(uuid4()), str(uuid4()))
    node_uuid = "node-a"
    rank = 0
    runner_kind = "docker"
    runner_plugin_id = "training-runner-docker"
    created_at = datetime(2026, 7, 17, 8, 0, tzinfo=timezone.utc)
    fields = {
        "gang_id": gang_id,
        "rank": rank,
        "node_uuid": node_uuid,
        "allocation_ids": list(allocation_ids),
        "runner_kind": runner_kind,
        "runner_plugin_id": runner_plugin_id,
        "dispatch_id": _gang_member_dispatch_id(
            gang_id=gang_id,
            rank=rank,
            node_uuid=node_uuid,
            allocation_ids=allocation_ids,
            runner_kind=runner_kind,
            runner_plugin_id=runner_plugin_id,
        ),
        "version": 1,
        "idempotency_key": f"gang-member-plan:{gang_id}:{rank}",
        "created_at": created_at,
        "updated_at": created_at,
    }
    fields.update(field_changes)

    with pytest.raises(ValueError, match="GangMemberDispatchPlan"):
        GangMemberDispatchPlanRecord.from_dto(RecordDTO(
            key=RecordKey(str(uuid4())),
            fields=fields,
            version=1,
            created=False,
        ))


def test_gang_member_dispatch_plan_database_enforces_rank_and_node_identity() -> None:
    _gateway, repository, entry, specs = _prepare_real_gang_member_plan()
    prepared = repository.prepare_gang_dispatch_and_reserve_gpu_allocations(
        entry_id=entry.id,
        job_id=entry.job_id,
        expected_members=2,
        rendezvous_master_port=29531,
        member_specs=specs,
    )
    model = PluginModelRegistry.get("training-scheduler", "GangMemberDispatchPlan")
    assert model is not None
    allocation_ids = list(prepared.member_plans[0].allocation_ids)

    with pytest.raises(IntegrityError):
        with transaction.atomic():
            model.objects.create(
                gang_id=prepared.gang.id,
                rank=0,
                node_uuid=f"node-{uuid4()}",
                allocation_ids=allocation_ids,
                runner_kind="docker",
                runner_plugin_id="training-runner-docker",
                dispatch_id="a" * 64,
                idempotency_key=f"rank-conflict-{uuid4()}",
            )

    with pytest.raises(IntegrityError):
        with transaction.atomic():
            model.objects.create(
                gang_id=prepared.gang.id,
                rank=2,
                node_uuid=specs[0].node_uuid,
                allocation_ids=allocation_ids,
                runner_kind="docker",
                runner_plugin_id="training-runner-docker",
                dispatch_id="b" * 64,
                idempotency_key=f"node-conflict-{uuid4()}",
            )


def test_gang_member_dispatch_plan_real_gateway_failure_rolls_back_every_write() -> None:
    gateway = _Gateway()
    gateway.fail_second_member_plan_create = True
    _gateway, repository, entry, specs = _prepare_real_gang_member_plan(gateway=gateway)
    guard_model = PluginModelRegistry.get("training-scheduler", "JobAllocationGuard")
    assert guard_model is not None
    guard_before = guard_model.objects.get(job_id=entry.job_id)
    guard_snapshot = (
        guard_before.pk,
        guard_before.version,
        guard_before.idempotency_key,
        guard_before.updated_at,
    )

    with pytest.raises(RuntimeError, match="second member plan failure"):
        repository.prepare_gang_dispatch_and_reserve_gpu_allocations(
            entry_id=entry.id,
            job_id=entry.job_id,
            expected_members=2,
            rendezvous_master_port=29532,
            member_specs=specs,
        )

    queue_model = PluginModelRegistry.get("training-scheduler", "QueueEntry")
    gang_model = PluginModelRegistry.get("training-scheduler", "GangSet")
    allocation_model = PluginModelRegistry.get("training-scheduler", "GpuAllocation")
    plan_model = PluginModelRegistry.get("training-scheduler", "GangMemberDispatchPlan")
    assert all(model is not None for model in (queue_model, gang_model, allocation_model, plan_model))
    guard_after = guard_model.objects.get(job_id=entry.job_id)
    assert (
        guard_after.pk,
        guard_after.version,
        guard_after.idempotency_key,
        guard_after.updated_at,
    ) == guard_snapshot
    queue = queue_model.objects.get(pk=entry.id)
    assert (queue.state, queue.gang_id, queue.attempts) == ("waiting", None, 0)
    assert gang_model.objects.filter(root_job_id=entry.job_id).count() == 0
    assert allocation_model.objects.filter(job_id=entry.job_id).count() == 0
    assert plan_model.objects.count() == 0


def test_rendezvous_port_lease_database_enforces_slot_owner_and_lease_uniqueness() -> None:
    _assert_real_plugin_loaded()
    model = PluginModelRegistry.get("training-scheduler", "GangRendezvousPortLease")
    assert model is not None
    now = datetime.now(timezone.utc)
    owner = uuid4()
    first_lease_id = uuid4()
    model.objects.create(
        port=29520,
        owner_job_id=owner,
        active_owner_job_id=owner,
        gang_id=None,
        lease_id=first_lease_id,
        generation=1,
        state="active",
        expires_at=now + timedelta(hours=1),
        released_at=None,
        idempotency_key=f"rendezvous-slot-{uuid4()}",
    )

    conflicts = (
        {
            "port": 29520,
            "owner_job_id": uuid4(),
            "active_owner_job_id": uuid4(),
            "lease_id": uuid4(),
        },
        {
            "port": 29521,
            "owner_job_id": owner,
            "active_owner_job_id": owner,
            "lease_id": uuid4(),
        },
        {
            "port": 29522,
            "owner_job_id": uuid4(),
            "active_owner_job_id": uuid4(),
            "lease_id": first_lease_id,
        },
    )
    for values in conflicts:
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                model.objects.create(
                    **values,
                    gang_id=None,
                    generation=1,
                    state="active",
                    expires_at=now + timedelta(hours=1),
                    released_at=None,
                    idempotency_key=f"rendezvous-slot-conflict-{uuid4()}",
                )

    for port in (29523, 29524):
        model.objects.create(
            port=port,
            owner_job_id=uuid4(),
            active_owner_job_id=None,
            gang_id=None,
            lease_id=uuid4(),
            generation=1,
            state="released",
            expires_at=now,
            released_at=now,
            idempotency_key=f"rendezvous-slot-released-{uuid4()}",
        )

    assert model.objects.filter(active_owner_job_id__isnull=True).count() == 2


def test_rendezvous_secret_binding_database_enforces_gang_claim_and_idempotency_uniqueness() -> None:
    _assert_real_plugin_loaded()
    model = PluginModelRegistry.get(
        "training-scheduler",
        "GangRendezvousSecretBinding",
    )
    assert model is not None
    gang_id = uuid4()
    claim_id = uuid4()
    root_job_id = uuid4()
    idempotency_key = f"gang-secret-binding:{gang_id}"
    model.objects.create(
        gang_id=gang_id,
        root_job_id=root_job_id,
        secret_ref=(
            "plugin-secret://training-scheduler/gang-rendezvous/"
            f"{gang_id}"
        ),
        claim_id=claim_id,
        claim_generation=1,
        state="active",
        released_at=None,
        idempotency_key=idempotency_key,
    )

    conflicts = (
        {
            "gang_id": gang_id,
            "claim_id": uuid4(),
            "idempotency_key": f"gang-secret-binding:{uuid4()}",
        },
        {
            "gang_id": uuid4(),
            "claim_id": claim_id,
            "idempotency_key": f"gang-secret-binding:{uuid4()}",
        },
        {
            "gang_id": uuid4(),
            "claim_id": uuid4(),
            "idempotency_key": idempotency_key,
        },
    )
    for values in conflicts:
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                conflicting_gang_id = values["gang_id"]
                model.objects.create(
                    **values,
                    root_job_id=uuid4(),
                    secret_ref=(
                        "plugin-secret://training-scheduler/gang-rendezvous/"
                        f"{conflicting_gang_id}"
                    ),
                    claim_generation=1,
                    state="active",
                    released_at=None,
                )

    assert model.objects.filter(gang_id=gang_id).count() == 1


def test_rendezvous_secret_binding_real_gateway_recovers_and_rolls_back_release() -> None:
    from backend.repositories import SchedulerDataRepository

    _assert_real_plugin_loaded()
    gateway = _Gateway()
    repository = SchedulerDataRepository(DataClient(gateway))
    root_job_id = str(uuid4())
    gang = repository.create_gang_set(
        root_job_id=root_job_id,
        expected_members=2,
        rendezvous_master_port=29530,
    )
    claim_id = str(uuid4())
    secret_ref = (
        "plugin-secret://training-scheduler/gang-rendezvous/"
        f"{gang.id}"
    )
    first = repository.bind_gang_rendezvous_secret_claim(
        gang_id=gang.id,
        root_job_id=root_job_id,
        secret_ref=secret_ref,
        claim_id=claim_id,
        claim_generation=1,
    )
    recovered = SchedulerDataRepository(DataClient(_Gateway())).get_gang_rendezvous_secret_binding(
        gang.id,
    )
    assert recovered is not None
    assert recovered.id == first.id
    assert recovered.claim_id == claim_id

    now = datetime.now(timezone.utc)
    gateway.fail_next_binding_update = True
    with pytest.raises(RuntimeError, match="binding update failure"):
        repository.release_gang_rendezvous_secret_binding(
            gang_id=gang.id,
            claim_id=claim_id,
            claim_generation=1,
            released_at=now,
        )

    model = PluginModelRegistry.get(
        "training-scheduler",
        "GangRendezvousSecretBinding",
    )
    assert model is not None
    persisted = model.objects.get(gang_id=gang.id)
    assert persisted.state == "active"
    assert persisted.released_at is None
    released = repository.release_gang_rendezvous_secret_binding(
        gang_id=gang.id,
        claim_id=claim_id,
        claim_generation=1,
        released_at=now + timedelta(seconds=1),
    )
    assert released.released is True
    persisted.refresh_from_db()
    assert persisted.state == "released"
    assert str(persisted.claim_id) == claim_id


def test_rendezvous_secret_binding_real_gateway_invalidates_with_cas_and_replay() -> None:
    from backend.repositories import SchedulerDataRepository

    _assert_real_plugin_loaded()
    gateway = _Gateway()
    repository = SchedulerDataRepository(DataClient(gateway))
    root_job_id = str(uuid4())
    gang = repository.create_gang_set(
        root_job_id=root_job_id,
        expected_members=2,
        rendezvous_master_port=29531,
    )
    claim_id = str(uuid4())
    binding = repository.bind_gang_rendezvous_secret_claim(
        gang_id=gang.id,
        root_job_id=root_job_id,
        secret_ref=(
            "plugin-secret://training-scheduler/gang-rendezvous/"
            f"{gang.id}"
        ),
        claim_id=claim_id,
        claim_generation=1,
    )
    now = datetime.now(timezone.utc)
    gateway.fail_next_binding_update = True

    with pytest.raises(RuntimeError, match="binding update failure"):
        repository.invalidate_gang_rendezvous_secret_binding(
            gang_id=gang.id,
            claim_id=claim_id,
            claim_generation=1,
            invalidated_at=now,
            reason="expired",
        )

    model = PluginModelRegistry.get(
        "training-scheduler",
        "GangRendezvousSecretBinding",
    )
    assert model is not None
    persisted = model.objects.get(gang_id=gang.id)
    assert persisted.state == "active"
    assert persisted.invalidated_at is None
    assert persisted.invalid_reason is None

    invalidated = repository.invalidate_gang_rendezvous_secret_binding(
        gang_id=gang.id,
        claim_id=claim_id,
        claim_generation=1,
        invalidated_at=now + timedelta(seconds=1),
        reason="expired",
    )
    replayed = repository.invalidate_gang_rendezvous_secret_binding(
        gang_id=gang.id,
        claim_id=claim_id,
        claim_generation=1,
        invalidated_at=now + timedelta(seconds=2),
        reason="missing",
    )

    assert invalidated.invalidated is True
    assert invalidated.binding is not None
    assert invalidated.binding.version == binding.version + 1
    assert replayed.replayed is True
    assert replayed.binding is not None
    assert replayed.binding.invalid_reason == "expired"
    persisted.refresh_from_db()
    assert persisted.state == "invalid"
    assert persisted.invalid_reason == "expired"
    assert persisted.invalidated_at == now + timedelta(seconds=1)


def test_rendezvous_port_lease_real_gateway_survives_replay_and_late_release() -> None:
    from backend.repositories import SchedulerDataRepository

    _assert_real_plugin_loaded()
    gateway = _Gateway()
    repository = SchedulerDataRepository(DataClient(gateway))
    now = datetime.now(timezone.utc)
    owner = str(uuid4())
    first = repository.claim_gang_rendezvous_port(
        owner_job_id=owner,
        now=now,
        expires_at=now + timedelta(hours=2),
    )
    replayed = repository.claim_gang_rendezvous_port(
        owner_job_id=owner,
        now=now + timedelta(minutes=1),
        expires_at=now + timedelta(hours=3),
    )
    released = repository.release_gang_rendezvous_port(
        owner_job_id=owner,
        lease_id=first.lease.lease_id,
        generation=first.lease.generation,
        released_at=now + timedelta(minutes=2),
    )
    reclaimed = repository.claim_gang_rendezvous_port(
        owner_job_id=owner,
        now=now + timedelta(minutes=3),
        expires_at=now + timedelta(hours=3),
    )
    late = repository.release_gang_rendezvous_port(
        owner_job_id=owner,
        lease_id=first.lease.lease_id,
        generation=first.lease.generation,
        released_at=now + timedelta(minutes=4),
    )

    model = PluginModelRegistry.get("training-scheduler", "GangRendezvousPortLease")
    assert model is not None
    persisted = model.objects.get(port=first.lease.port)
    assert replayed.replayed is True
    assert released.released is True
    assert reclaimed.reclaimed is True
    assert reclaimed.lease.id == first.lease.id
    assert reclaimed.lease.generation == first.lease.generation + 1
    assert reclaimed.lease.lease_id != first.lease.lease_id
    assert late.stale is True and late.released is False
    assert str(persisted.lease_id) == reclaimed.lease.lease_id
    assert persisted.state == "active"
