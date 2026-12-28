from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost
from training_core_manifest_utils import declare_fake_guard
from src.plugin_sdk.testing.fake_host import FakeHostGateway


pytestmark = pytest.mark.unit
NOW = datetime(2026, 7, 17, 12, 0, tzinfo=timezone.utc)


class _FailingOutboxGateway(FakeHostGateway):
    fail_outbox = False

    def call_data(self, repository: str, operation: str, request: object):
        if self.fail_outbox and repository == "JobOutboxEvent" and operation == "create":
            raise RuntimeError("injected outbox failure")
        return super().call_data(repository, operation, request)


def _host(gateway: FakeHostGateway | None = None) -> FakeHost:
    return declare_fake_guard(FakeHost(plugin_id="training-core", gateway=gateway), "JobAllocationGuard").declare_model(
        "TrainingJob",
        fields={
            "id": "uuid", "project_id": "uuid", "submitted_by_user_id": "int",
            "state": "str", "reserved_gpu_hours": "decimal", "version": "int",
            "runner_kind": "str", "runner_exec_handle": "str", "finished_at": "datetime",
            "actual_gpu_hours": "decimal", "idempotency_key": "str",
        },
        operations=("get", "create", "update"),
        readable_fields=(
            "project_id", "submitted_by_user_id", "state", "reserved_gpu_hours", "version",
            "runner_kind", "runner_exec_handle", "finished_at", "actual_gpu_hours",
        ),
        writable_fields=(
            "project_id", "submitted_by_user_id", "state", "reserved_gpu_hours",
            "runner_kind", "runner_exec_handle", "finished_at", "actual_gpu_hours",
        ),
        filters={}, version_field="version", idempotency_field="idempotency_key",
    ).declare_model(
        "Project",
        fields={
            "id": "uuid", "owner_user_id": "int", "budget_source_user_id": "int",
            "pool_reserved_gpu_hours": "decimal", "version": "int", "idempotency_key": "str",
        },
        operations=("list", "create", "update"),
        readable_fields=(
            "owner_user_id", "budget_source_user_id", "pool_reserved_gpu_hours", "version",
        ),
        writable_fields=(
            "owner_user_id", "budget_source_user_id", "pool_reserved_gpu_hours",
        ),
        filters={"id": ("eq",), "owner_user_id": ("eq",)},
        version_field="version", idempotency_field="idempotency_key",
    ).declare_model(
        "ProjectMember",
        fields={"id": "uuid", "project_id": "uuid", "user_id": "int", "role": "str"},
        operations=("list", "create"), readable_fields=("project_id", "user_id", "role"),
        writable_fields=("project_id", "user_id", "role"),
        filters={"project_id": ("eq",), "user_id": ("eq",), "role": ("in",)},
        version_field="",
    ).declare_model(
        "UserResourcePool",
        fields={
            "id": "uuid", "user_id": "int", "reserved_this_cycle": "decimal",
            "version": "int", "idempotency_key": "str",
        },
        operations=("list", "create", "update"),
        readable_fields=("user_id", "reserved_this_cycle", "version"),
        writable_fields=("user_id", "reserved_this_cycle"),
        filters={"user_id": ("eq",)},
        version_field="version", idempotency_field="idempotency_key",
    ).declare_model(
        "JobOutboxEvent",
        fields={
            "id": "uuid", "aggregate_id": "uuid", "project_id": "uuid",
            "event_type": "str", "payload_json": "json", "published": "bool",
            "version": "int", "idempotency_key": "str", "publish_claimed_at": "datetime",
            "publish_claim_token": "str", "failure_count": "int",
        },
        operations=("list", "create"), readable_fields=("id", "aggregate_id", "project_id", "event_type", "payload_json", "published", "idempotency_key", "publish_claimed_at", "publish_claim_token", "failure_count"),
        writable_fields=("aggregate_id", "project_id", "event_type", "payload_json", "published"),
        filters={"aggregate_id": ("eq",), "event_type": ("eq",)}, version_field="version", idempotency_field="idempotency_key",
        defaults={"publish_claimed_at": None, "publish_claim_token": "", "failure_count": 0},
    )


def _facts(host: FakeHost, *, state: str = "queued", submitter: int = 7):
    data = host.context().data
    project = data.repository("Project").create(CreateRecord({
        "owner_user_id": 7, "budget_source_user_id": 7, "pool_reserved_gpu_hours": "2",
    }), idempotency_key="project")
    project_id = str(project.key.id)
    data.repository("UserResourcePool").create(CreateRecord({
        "user_id": 7, "reserved_this_cycle": "2",
    }), idempotency_key="pool")
    job = data.repository("TrainingJob").create(CreateRecord({
        "project_id": project_id, "submitted_by_user_id": submitter, "state": state,
        "reserved_gpu_hours": "2", "runner_kind": "docker",
        "runner_exec_handle": "exec-1", "finished_at": None, "actual_gpu_hours": None,
    }), idempotency_key="job")
    return project_id, str(job.key.id)


def test_v3_cancel_queued_refunds_both_budgets_and_publishes_once() -> None:
    from backend.dtos import ActorContext
    from backend.repositories.cancellation import CancellationV3Service

    host = _host()
    _project_id, job_id = _facts(host)
    published = []
    service = CancellationV3Service(host.context().data, published.append)

    first = service.cancel(ActorContext(user_id=7), job_id, now=NOW)
    replay = service.cancel(ActorContext(user_id=7), job_id, now=NOW)

    assert first.state == "cancelled"
    assert replay.replayed is True
    assert published == [first.event_id]
    assert Decimal(str(host.gateway.declared_v3_models["Project"].rows[0]["pool_reserved_gpu_hours"])) == 0
    assert Decimal(str(host.gateway.declared_v3_models["UserResourcePool"].rows[0]["reserved_this_cycle"])) == 0
    assert len(host.gateway.declared_v3_models["JobOutboxEvent"].rows) == 1


def test_v3_cancel_active_only_requests_cancel_and_is_idempotent() -> None:
    from backend.dtos import ActorContext
    from backend.repositories.cancellation import CancellationV3Service

    host = _host()
    _project_id, job_id = _facts(host, state="running")
    published = []
    service = CancellationV3Service(host.context().data, published.append)

    first = service.cancel(ActorContext(user_id=7), job_id, now=NOW)
    replay = service.cancel(ActorContext(user_id=7), job_id, now=NOW)

    assert first.event_type == "training.job.cancel_requested"
    assert replay.replayed is True
    assert host.gateway.declared_v3_models["TrainingJob"].rows[0]["state"] == "running"
    assert host.gateway.declared_v3_models["Project"].rows[0]["pool_reserved_gpu_hours"] == "2"
    assert published == [first.event_id]


def test_v3_cancel_rejects_non_submitter_non_admin_before_writes() -> None:
    from backend.dtos import ActorContext
    from backend.exceptions import IDORError
    from backend.repositories.cancellation import CancellationV3Service

    host = _host()
    _project_id, job_id = _facts(host, submitter=9)
    service = CancellationV3Service(host.context().data, lambda _event_id: None)

    with pytest.raises(IDORError, match="无权取消"):
        service.cancel(ActorContext(user_id=8), job_id, now=NOW)
    assert host.gateway.declared_v3_models["TrainingJob"].rows[0]["state"] == "queued"
    assert host.gateway.declared_v3_models["JobOutboxEvent"].rows == []


def test_v3_cancel_outbox_failure_rolls_back_budgets_and_job() -> None:
    from backend.dtos import ActorContext
    from backend.repositories.cancellation import CancellationV3Service

    gateway = _FailingOutboxGateway(plugin_id="training-core")
    host = _host(gateway)
    _project_id, job_id = _facts(host)
    gateway.fail_outbox = True

    with pytest.raises(RuntimeError, match="injected outbox"):
        CancellationV3Service(host.context().data, lambda _event_id: None).cancel(
            ActorContext(user_id=7), job_id, now=NOW,
        )

    assert host.gateway.declared_v3_models["TrainingJob"].rows[0]["state"] == "queued"
    assert host.gateway.declared_v3_models["Project"].rows[0]["pool_reserved_gpu_hours"] == "2"
    assert host.gateway.declared_v3_models["UserResourcePool"].rows[0]["reserved_this_cycle"] == "2"
    assert host.gateway.declared_v3_models["JobOutboxEvent"].rows == []
