from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from uuid import uuid5, NAMESPACE_URL

import pytest

from src.plugin_sdk.data import CreateRecord, RecordKey
from src.plugin_sdk.testing import FakeHost
from training_core_manifest_utils import declare_fake_guard
from src.plugin_sdk.testing.fake_host import FakeHostGateway
from src.plugin_sdk.errors import PluginConflictError


pytestmark = pytest.mark.unit


class _FailingOutboxGateway(FakeHostGateway):
    fail_outbox = False

    def call_data(self, repository: str, operation: str, request: object):
        if self.fail_outbox and repository == "JobOutboxEvent" and operation == "create":
            raise RuntimeError("injected outbox failure")
        return super().call_data(repository, operation, request)


def _host(gateway: FakeHostGateway | None = None) -> FakeHost:
    return declare_fake_guard(FakeHost(plugin_id="training-core", gateway=gateway), "ProjectDeletionIntent").declare_model(
        "Project",
        fields={
            "id": "uuid", "budget_source_user_id": "int", "membership_version": "int",
            "pool_total_gpu_hours": "decimal", "pool_used_gpu_hours": "decimal",
            "pool_reserved_gpu_hours": "decimal", "archived": "bool",
            "over_committed": "bool", "version": "int", "idempotency_key": "str",
        },
        operations=("get", "list", "create", "update"),
        readable_fields=(
            "membership_version", "budget_source_user_id", "pool_total_gpu_hours", "pool_used_gpu_hours",
            "pool_reserved_gpu_hours", "archived", "over_committed", "version",
        ),
        writable_fields=(
            "membership_version", "budget_source_user_id", "pool_total_gpu_hours", "pool_used_gpu_hours",
            "pool_reserved_gpu_hours", "archived", "over_committed",
        ),
        filters={"id": ("eq",)},
        version_field="version",
        idempotency_field="idempotency_key", defaults={"membership_version": 0},
    ).declare_model(
        "Experiment", fields={"id": "uuid", "project_id": "uuid"},
        operations=("get", "create"), readable_fields=("project_id",),
        writable_fields=("project_id",), version_field="",
    ).declare_model(
        "UserResourcePool",
        fields={
            "id": "uuid", "user_id": "int", "total_gpu_hours_per_month": "decimal",
            "cpu_cores_limit": "int", "cpu_model": "str", "memory_gb_limit": "decimal",
            "storage_gb_limit": "decimal", "runner_kind_limit": "str",
            "used_this_cycle": "decimal", "reserved_this_cycle": "decimal",
            "version": "int", "idempotency_key": "str",
        },
        operations=("list", "create", "update"),
        readable_fields=(
            "user_id", "total_gpu_hours_per_month", "cpu_cores_limit", "cpu_model",
            "memory_gb_limit", "storage_gb_limit", "runner_kind_limit",
            "used_this_cycle", "reserved_this_cycle", "version",
        ),
        writable_fields=(
            "user_id", "total_gpu_hours_per_month", "cpu_cores_limit", "cpu_model",
            "memory_gb_limit", "storage_gb_limit", "runner_kind_limit",
            "used_this_cycle", "reserved_this_cycle",
        ),
        filters={"user_id": ("eq",)},
        version_field="version",
        idempotency_field="idempotency_key",
    ).declare_model(
        "TrainingJob",
        fields={
            "id": "uuid", "project_id": "uuid", "experiment_id": "uuid", "submitted_by_user_id": "int",
            "state": "str", "estimated_gpu_hours": "decimal",
            "reserved_gpu_hours": "decimal", "repro_bundle_json": "json",
            "submitted_at": "datetime", "idempotency_key": "str", "version": "int",
        },
        operations=("list", "create"),
        readable_fields=(
            "project_id", "experiment_id", "submitted_by_user_id", "state", "estimated_gpu_hours",
            "reserved_gpu_hours", "repro_bundle_json", "submitted_at", "idempotency_key",
        ),
        writable_fields=(
            "project_id", "experiment_id", "submitted_by_user_id", "state", "estimated_gpu_hours",
            "reserved_gpu_hours", "repro_bundle_json",
        ),
        filters={"idempotency_key": ("eq",)},
        version_field="version",
        idempotency_field="idempotency_key",
        auto_now_add_fields=("submitted_at",),
    ).declare_model(
        "JobOutboxEvent",
        fields={
            "id": "uuid", "aggregate_id": "uuid", "project_id": "uuid",
            "event_type": "str", "payload_json": "json", "published": "bool",
            "idempotency_key": "str", "version": "int",
        },
        operations=("create",),
        readable_fields=("event_type",),
        writable_fields=("aggregate_id", "project_id", "event_type", "payload_json", "published"),
        version_field="version",
        idempotency_field="idempotency_key",
    )


def _facts(host: FakeHost, *, project_total: str = "100", user_total: str | None = "100") -> tuple[str, str]:
    project = host.context().data.repository("Project").create(CreateRecord({
        "budget_source_user_id": 7,
        "pool_total_gpu_hours": project_total,
        "pool_used_gpu_hours": "1",
        "pool_reserved_gpu_hours": "2",
        "archived": False,
        "over_committed": False,
    }), idempotency_key="project-7")
    host.context().data.repository("Experiment").create(
        CreateRecord({"project_id": str(project.key.id)}), idempotency_key="experiment-7",
        key=RecordKey(_experiment_id(str(project.key.id))),
    )
    pool = host.context().data.repository("UserResourcePool").create(CreateRecord({
        "user_id": 7,
        "total_gpu_hours_per_month": user_total,
        "cpu_cores_limit": 8,
        "cpu_model": "x86",
        "memory_gb_limit": "64",
        "storage_gb_limit": "500",
        "runner_kind_limit": "docker",
        "used_this_cycle": "1",
        "reserved_this_cycle": "2",
    }), idempotency_key="pool-7")
    return str(project.key.id), str(pool.key.id)


def _experiment_id(project_id: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"training-core-test-experiment:{project_id}"))


def _write(project_id: str, *, key: str = "submit-1", actor: int = 7, amount: str = "4"):
    from backend.repositories.submission import SubmissionWrite

    estimated = Decimal(amount)
    return SubmissionWrite(
        project_id=project_id,
        submitted_by_user_id=actor,
        estimated_gpu_hours=estimated,
        runner_kind="docker",
        node_constraint={"cpu_cores": 4, "memory_gb": 32, "cpu_model": "x86"},
        job_values={
            "project_id": project_id,
            "experiment_id": _experiment_id(project_id),
            "submitted_by_user_id": actor,
            "state": "queued",
            "estimated_gpu_hours": estimated,
            "reserved_gpu_hours": estimated,
            "repro_bundle_json": {"seed": 1},
        },
        outbox_payload={"project_id": project_id, "estimated_gpu_hours": str(estimated)},
        idempotency_key=key,
    )


def test_v3_submission_uow_reserves_both_pools_once_and_replays() -> None:
    from backend.repositories.submission import SubmissionUnitOfWork

    host = _host()
    project_id, _pool_id = _facts(host)
    uow = SubmissionUnitOfWork(host.context().data)

    first = uow.submit(_write(project_id))
    second = uow.submit(_write(project_id))

    assert first.id == second.id
    assert first.replayed is False
    assert second.replayed is True
    project = host.gateway.declared_v3_models["Project"].rows[0]
    pool = host.gateway.declared_v3_models["UserResourcePool"].rows[0]
    assert Decimal(str(project["pool_reserved_gpu_hours"])) == Decimal("6")
    assert Decimal(str(pool["reserved_this_cycle"])) == Decimal("6")
    assert len(host.gateway.declared_v3_models["TrainingJob"].rows) == 1
    assert len(host.gateway.declared_v3_models["JobOutboxEvent"].rows) == 1
    outbox = host.gateway.declared_v3_models["JobOutboxEvent"].rows[0]
    assert outbox["payload_json"]["job_id"] == first.id


def test_replay_after_terminal_settlement_preserves_original_submission_and_budget():
    from backend.repositories.submission import SubmissionUnitOfWork

    host = _host()
    project_id, _pool_id = _facts(host)
    uow = SubmissionUnitOfWork(host.context().data)
    first = uow.submit(_write(project_id))
    job = host.gateway.declared_v3_models['TrainingJob'].rows[0]
    job['state'] = 'completed'
    job['reserved_gpu_hours'] = Decimal('0')
    replay = uow.submit(_write(project_id))
    assert replay.id == first.id and replay.replayed
    assert replay.state == 'completed' and replay.reserved_gpu_hours == 0
    assert replay.repro_bundle == {'seed': 1}
    assert len(host.gateway.declared_v3_models['TrainingJob'].rows) == 1
    assert len(host.gateway.declared_v3_models['JobOutboxEvent'].rows) == 1
    assert Decimal(str(host.gateway.declared_v3_models['Project'].rows[0]['pool_reserved_gpu_hours'])) == 6


def test_replay_rejects_changed_intent_after_runtime_fields_change():
    from backend.exceptions import Conflict
    from backend.repositories.submission import SubmissionUnitOfWork

    host = _host()
    project_id, _pool_id = _facts(host)
    uow = SubmissionUnitOfWork(host.context().data)
    original = _write(project_id)
    uow.submit(original)
    host.gateway.declared_v3_models['TrainingJob'].rows[0]['state'] = 'completed'
    changed = replace(original, job_values={**original.job_values, 'repro_bundle_json': {'seed': 2}})
    with pytest.raises(Conflict, match='不同提交'):
        uow.submit(changed)
    assert len(host.gateway.declared_v3_models['TrainingJob'].rows) == 1


def test_historical_replay_without_fingerprint_ignores_only_runtime_fields():
    from backend.repositories.submission import SubmissionUnitOfWork

    host = _host()
    project_id, _pool_id = _facts(host)
    uow = SubmissionUnitOfWork(host.context().data)
    first = uow.submit(_write(project_id))
    row = host.gateway.declared_v3_models['TrainingJob'].rows[0]
    row['repro_bundle_json'].pop('_submission_intent_sha256')
    row['state'] = 'completed'
    row['reserved_gpu_hours'] = 0
    replay = uow.submit(_write(project_id))
    assert replay.id == first.id and replay.state == 'completed' and replay.replayed
    assert len(host.gateway.declared_v3_models['JobOutboxEvent'].rows) == 1


def test_v3_submission_uow_rolls_back_budgets_and_job_when_outbox_fails() -> None:
    from backend.repositories.submission import SubmissionUnitOfWork

    gateway = _FailingOutboxGateway(plugin_id="training-core")
    host = _host(gateway)
    project_id, _pool_id = _facts(host)
    gateway.fail_outbox = True

    with pytest.raises(RuntimeError, match="injected"):
        SubmissionUnitOfWork(host.context().data).submit(_write(project_id))

    assert host.gateway.declared_v3_models["Project"].rows[0]["pool_reserved_gpu_hours"] == "2"
    assert host.gateway.declared_v3_models["UserResourcePool"].rows[0]["reserved_this_cycle"] == "2"
    assert host.gateway.declared_v3_models["TrainingJob"].rows == []
    assert host.gateway.declared_v3_models["JobOutboxEvent"].rows == []


@pytest.mark.parametrize(
    ("project_total", "user_total", "expected"),
    (("3", "100", "InsufficientProjectQuota"), ("100", "3", "InsufficientUserQuota")),
)
def test_v3_submission_uow_rejects_two_tier_quota_without_writes(
    project_total: str, user_total: str, expected: str,
) -> None:
    from backend import exceptions
    from backend.repositories.submission import SubmissionUnitOfWork

    host = _host()
    project_id, _pool_id = _facts(host, project_total=project_total, user_total=user_total)

    with pytest.raises(getattr(exceptions, expected)):
        SubmissionUnitOfWork(host.context().data).submit(_write(project_id))

    assert host.gateway.declared_v3_models["TrainingJob"].rows == []
    assert host.gateway.declared_v3_models["Project"].rows[0]["pool_reserved_gpu_hours"] == "2"


def test_v3_submission_uow_rejects_resource_limit_and_idempotency_actor_mismatch() -> None:
    from backend.exceptions import Conflict, IDORError, ValidationError
    from backend.repositories.submission import SubmissionUnitOfWork

    host = _host()
    project_id, _pool_id = _facts(host)
    uow = SubmissionUnitOfWork(host.context().data)
    limited = _write(project_id)
    limited = replace(limited, node_constraint={"cpu_cores": 9, "cpu_model": "x86"})
    with pytest.raises(ValidationError, match="CPU"):
        uow.submit(limited)

    uow.submit(_write(project_id, key="shared"))
    with pytest.raises(IDORError, match="不属于当前提交者"):
        uow.submit(_write(project_id, key="shared", actor=8))
    with pytest.raises(Conflict, match="不同提交请求"):
        uow.submit(_write(project_id, key="shared", amount="5"))
