from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit


def _host() -> FakeHost:
    job_fields = {
        "id": "uuid", "project_id": "uuid", "experiment_id": "uuid", "state": "str",
        "actual_gpu_hours": "decimal", "parent_job_id": "uuid", "retry_attempt": "int",
        "env_preset_version_id": "uuid", "code_snapshot_id": "uuid",
        "source_workspace_id": "uuid", "dataset_version_ids_json": "json",
        "entrypoint": "str", "args_json": "json", "env_vars_json": "json",
        "secret_refs_json": "json", "secret_bindings_json": "json",
        "service_endpoints_json": "json", "working_dir": "str", "gpu_request_json": "json",
        "node_constraint_json": "json", "priority": "int", "timeout_seconds": "int",
        "max_runtime_seconds": "int", "repro_bundle_json": "json",
        "auto_retry_enabled": "bool", "auto_retry_max_attempts": "int",
        "auto_retry_backoff_seconds": "int", "auto_retry_failure_types_json": "json",
    }
    return FakeHost(plugin_id="training-core").declare_model(
        "TrainingJob",
        fields=job_fields,
        operations=("get", "create"),
        readable_fields=tuple(field for field in job_fields if field != "id"),
        writable_fields=tuple(field for field in job_fields if field != "id"),
        filters={},
        version_field="",
    ).declare_model(
        "Project",
        fields={"id": "uuid", "owner_user_id": "int"},
        operations=("list", "create"),
        readable_fields=("owner_user_id",),
        writable_fields=("owner_user_id",),
        filters={"id": ("eq",), "owner_user_id": ("eq",)},
        version_field="",
    ).declare_model(
        "ProjectMember",
        fields={"id": "uuid", "project_id": "uuid", "user_id": "int"},
        operations=("list", "create"),
        readable_fields=("project_id", "user_id"),
        writable_fields=("project_id", "user_id"),
        filters={"project_id": ("eq",), "user_id": ("eq",)},
        version_field="",
    )


def _job(host: FakeHost, *, state="failed", actual="1", parent=None):
    return host.context().data.repository("TrainingJob").create(CreateRecord({
        "project_id": "project-a", "experiment_id": "experiment-a", "state": state,
        "actual_gpu_hours": actual, "parent_job_id": parent, "retry_attempt": 2,
        "env_preset_version_id": "env-a", "code_snapshot_id": None,
        "source_workspace_id": "workspace-a", "dataset_version_ids_json": ["dataset-a"],
        "entrypoint": "train.py", "args_json": ["epochs=1"], "env_vars_json": {"MODE": "test"},
        "secret_refs_json": ["TOKEN"],
        "secret_bindings_json": [{"env_name": "PASSWORD", "secret_ref": "PASSWORD_REF"}],
        "service_endpoints_json": [{
            "name": "dashboard", "protocol": "http", "container_port": 6006, "base_path": "/",
        }],
        "working_dir": "/workspace", "gpu_request_json": {"count": 1},
        "node_constraint_json": {}, "priority": 3, "timeout_seconds": 60,
        "max_runtime_seconds": 3600,
        "repro_bundle_json": {
            "git_commit_sha": "abc", "image_digest_at_submit": "sha256:image", "seed": 7,
        },
        "auto_retry_enabled": True, "auto_retry_max_attempts": 4,
        "auto_retry_backoff_seconds": 30,
        "auto_retry_failure_types_json": ["infrastructure"],
    }), idempotency_key="source-job")


def _result():
    from backend.dtos import SubmissionResult

    return SubmissionResult(
        job_id="new-job", state="queued", reserved_gpu_hours=Decimal("1"),
        estimated_gpu_hours=Decimal("1"), repro_bundle={},
        submitted_at=datetime(2026, 7, 17, tzinfo=timezone.utc),
    )


def test_v3_retry_and_clone_build_lineage_specs_without_orm() -> None:
    from backend.dtos import ActorContext
    from backend.services.resubmission_v3 import ResubmissionV3Service

    host = _host()
    source = _job(host)
    host.context().data.repository("ProjectMember").create(CreateRecord({
        "project_id": "project-a", "user_id": 7,
    }), idempotency_key="member-a")
    calls = []
    service = ResubmissionV3Service(
        host.context().data,
        lambda actor, spec: calls.append((actor, spec)) or _result(),
    )

    service.retry(ActorContext(user_id=7), str(source.key.id), idempotency_key="retry-1")
    retry_spec = calls[-1][1]
    assert retry_spec.parent_job_id == str(source.key.id)
    assert retry_spec.derived_from_job_id == str(source.key.id)
    assert retry_spec.clone_source_job_id is None
    assert retry_spec.retry_attempt == 3
    assert retry_spec.secret_bindings == ({"env_name": "PASSWORD", "secret_ref": "PASSWORD_REF"},)
    assert retry_spec.source_workspace_id == "workspace-a"

    service.clone(
        ActorContext(user_id=7), str(source.key.id), idempotency_key="clone-1",
        entrypoint="finetune.py", args=("epochs=3",), gpu_request={"count": 2},
    )
    clone_spec = calls[-1][1]
    assert clone_spec.clone_source_job_id == str(source.key.id)
    assert clone_spec.retry_attempt == 0
    assert clone_spec.entrypoint == "finetune.py"
    assert clone_spec.gpu_request == {"count": 2}


def test_v3_retry_requires_membership_retryable_state_and_settlement() -> None:
    from backend.dtos import ActorContext
    from backend.exceptions import IDORError, InvalidStateTransition
    from backend.services.resubmission_v3 import ResubmissionV3Service

    host = _host()
    source = _job(host, state="running", actual=None)
    service = ResubmissionV3Service(host.context().data, lambda _actor, _spec: _result())
    with pytest.raises(IDORError):
        service.retry(ActorContext(user_id=8), str(source.key.id), idempotency_key="retry-1")

    host.context().data.repository("ProjectMember").create(CreateRecord({
        "project_id": "project-a", "user_id": 8,
    }), idempotency_key="member-b")
    with pytest.raises(InvalidStateTransition, match="running"):
        service.retry(ActorContext(user_id=8), str(source.key.id), idempotency_key="retry-1")

    row = host.gateway.declared_v3_models["TrainingJob"].rows[0]
    row["state"] = "failed"
    with pytest.raises(InvalidStateTransition, match="retry_wait_settlement"):
        service.retry(ActorContext(user_id=8), str(source.key.id), idempotency_key="retry-1")
