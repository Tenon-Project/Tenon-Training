from __future__ import annotations

from dataclasses import replace

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit


def _declare_simple(
    host: FakeHost,
    name: str,
    fields: dict[str, str],
    *,
    filters: dict[str, tuple[str, ...]],
    auto_now_add_fields: tuple[str, ...] = (),
) -> FakeHost:
    writable = tuple(field for field in fields if field not in {"id", *auto_now_add_fields})
    readable = tuple(field for field in fields if field != "id")
    return host.declare_model(
        name,
        fields=fields,
        operations=("list", "create"),
        readable_fields=readable,
        writable_fields=writable,
        filters=filters,
        version_field="",
        auto_now_add_fields=auto_now_add_fields,
    )


def _host() -> FakeHost:
    host = FakeHost(plugin_id="training-core")
    host.declare_model(
        "Project",
        fields={
            "id": "uuid", "owner_user_id": "int", "budget_source_user_id": "int",
            "pool_total_gpu_hours": "decimal", "pool_used_gpu_hours": "decimal",
            "pool_reserved_gpu_hours": "decimal", "archived": "bool",
            "over_committed": "bool", "version": "int", "idempotency_key": "str",
        },
        operations=("list", "create", "update"),
        readable_fields=(
            "owner_user_id", "budget_source_user_id", "pool_total_gpu_hours",
            "pool_used_gpu_hours", "pool_reserved_gpu_hours", "archived",
            "over_committed", "version",
        ),
        writable_fields=(
            "owner_user_id", "budget_source_user_id", "pool_total_gpu_hours",
            "pool_used_gpu_hours", "pool_reserved_gpu_hours", "archived", "over_committed",
        ),
        filters={"id": ("eq",), "owner_user_id": ("eq",)},
        version_field="version",
        idempotency_field="idempotency_key",
    ).declare_model(
        "ProjectMember",
        fields={"id": "uuid", "project_id": "uuid", "user_id": "int"},
        operations=("list", "create"),
        readable_fields=("project_id", "user_id"),
        writable_fields=("project_id", "user_id"),
        filters={"project_id": ("eq",), "user_id": ("eq",)},
        version_field="",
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
    )
    _declare_simple(host, "EnvPresetVersion", {
        "id": "uuid", "preset_id": "uuid", "project_id": "uuid", "version": "int",
        "kind": "str", "spec_json": "json", "created_by_id": "int",
        "created_at": "datetime",
    }, filters={"id": ("eq",), "project_id": ("eq",), "preset_id": ("eq",)},
        auto_now_add_fields=("created_at",))
    _declare_simple(host, "DatasetVersion", {
        "id": "uuid", "dataset_id": "uuid", "project_id": "uuid", "version": "str",
        "content_hash": "str", "manifest_object_key": "str", "total_size_bytes": "int",
        "source_uri": "str", "branch_id": "str", "parent_version_id": "str",
        "created_by_id": "int", "created_at": "datetime",
    }, filters={"id": ("eq", "in"), "project_id": ("eq",)},
        auto_now_add_fields=("created_at",))
    _declare_simple(host, "Experiment", {
        "id": "uuid", "project_id": "uuid", "name": "str", "description": "str",
        "created_by_id": "int", "git_repo": "str", "git_commit_sha": "str",
        "created_at": "datetime", "updated_at": "datetime",
    }, filters={"id": ("eq",), "project_id": ("eq",)},
        auto_now_add_fields=("created_at", "updated_at"))
    _declare_simple(host, "CodeSnapshot", {
        "id": "uuid", "project_id": "uuid", "repository_id": "uuid",
        "upload_package_id": "uuid", "source_kind": "str", "commit_sha": "str",
        "content_hash": "str", "object_key": "str", "size_bytes": "int",
        "branch": "str", "ref": "str", "archive_format": "str", "status": "str",
        "created_by_id": "int", "created_at": "datetime", "updated_at": "datetime",
    }, filters={"id": ("eq",), "project_id": ("eq",), "status": ("eq",)},
        auto_now_add_fields=("created_at", "updated_at"))

    job_values = {
        "experiment_id": "uuid", "project_id": "uuid", "submitted_by_user_id": "int",
        "name": "str", "name_source": "str",
        "submitted_via": "str", "agent_session_id": "str", "parent_job_id": "uuid",
        "derived_from_job_id": "uuid", "clone_source_job_id": "uuid", "retry_attempt": "int",
        "lineage_kind": "str", "auto_retry_enabled": "bool",
        "auto_retry_max_attempts": "int", "auto_retry_backoff_seconds": "int",
        "auto_retry_failure_types_json": "json", "auto_retry_exhausted_at": "datetime",
        "auto_retry_handled_at": "datetime", "failure_type": "str", "failure_reason": "str",
        "resume_checkpoint_id": "uuid", "state": "str", "priority": "int",
        "gpu_request_json": "json", "node_constraint_json": "json",
        "estimated_gpu_hours": "decimal", "reserved_gpu_hours": "decimal",
        "actual_gpu_hours": "decimal", "max_runtime_seconds": "int",
        "env_preset_version_id": "uuid", "code_snapshot_id": "uuid",
        "source_workspace_id": "uuid", "dataset_version_ids_json": "json",
        "entrypoint": "str", "args_json": "json", "env_vars_json": "json",
        "secret_refs_json": "json", "secret_bindings_json": "json",
        "service_endpoints_json": "json", "working_dir": "str", "timeout_seconds": "int",
        "repro_bundle_json": "json", "assigned_node_uuids_json": "json",
        "assigned_gpu_alloc_ids_json": "json", "runner_exec_handle": "str",
        "runner_kind": "str",
    }
    host.declare_model(
        "TrainingJob",
        fields={
            "id": "uuid", **job_values, "submitted_at": "datetime",
            "idempotency_key": "str", "version": "int",
        },
        operations=("list", "create"),
        readable_fields=tuple((*job_values, "submitted_at", "idempotency_key")),
        writable_fields=tuple(job_values),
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
    return host


def _facts(host: FakeHost) -> tuple[str, str, str, str]:
    data = host.context().data
    project = data.repository("Project").create(CreateRecord({
        "owner_user_id": 7, "budget_source_user_id": 7,
        "pool_total_gpu_hours": "100", "pool_used_gpu_hours": "0",
        "pool_reserved_gpu_hours": "0", "archived": False, "over_committed": False,
    }), idempotency_key="project")
    project_id = str(project.key.id)
    data.repository("UserResourcePool").create(CreateRecord({
        "user_id": 7, "total_gpu_hours_per_month": "100", "cpu_cores_limit": 8,
        "cpu_model": "x86", "memory_gb_limit": "64", "storage_gb_limit": "500",
        "runner_kind_limit": "docker", "used_this_cycle": "0", "reserved_this_cycle": "0",
    }), idempotency_key="pool")
    env = data.repository("EnvPresetVersion").create(CreateRecord({
        "preset_id": project_id, "project_id": project_id, "version": 1, "kind": "docker",
        "spec_json": {"kind": "docker", "image_digest": "sha256:image", "packages": ["torch==2"]},
        "created_by_id": 7,
    }), idempotency_key="env")
    experiment = data.repository("Experiment").create(CreateRecord({
        "project_id": project_id, "name": "exp", "description": "", "created_by_id": 7,
        "git_repo": "", "git_commit_sha": "",
    }), idempotency_key="experiment")
    dataset = data.repository("DatasetVersion").create(CreateRecord({
        "dataset_id": project_id, "project_id": project_id, "version": "v1",
        "content_hash": "a" * 64, "manifest_object_key": "datasets/v1.json",
        "total_size_bytes": 1, "source_uri": "", "branch_id": "main",
        "parent_version_id": "", "created_by_id": 7,
    }), idempotency_key="dataset")
    return project_id, str(env.key.id), str(experiment.key.id), str(dataset.key.id)


def _spec(project_id: str, env_id: str, experiment_id: str, dataset_id: str):
    from backend.services.submission_contracts import JobSpec

    return JobSpec(
        project_id=project_id, experiment_id=experiment_id, env_preset_version_id=env_id,
        dataset_version_ids=(dataset_id,), entrypoint="train.py", args=("epochs=2",),
        env_vars={}, secret_refs=(), working_dir="/workspace",
        gpu_request={"count": 2}, node_constraint={"cpu_cores": 4, "cpu_model": "x86"},
        priority=1, timeout_seconds=60, max_runtime_seconds=3600,
        repro_bundle_input={"git_commit_sha": "abc", "seed": 3},
        idempotency_key="submit-service-1", submitted_via="human", agent_session_id=None,
    )


def _service(host: FakeHost, published: list[dict[str, object]]):
    from backend.services.submission_v3 import SubmissionDependencies, SubmissionV3Service

    return SubmissionV3Service(host.context().data, SubmissionDependencies(
        reject_sensitive_env_vars=lambda _env: None,
        validate_secret_refs=lambda _actor, _project, refs: tuple(refs),
        validate_secret_bindings=lambda _actor, _project, values: tuple(dict(value) for value in values),
        publish=lambda payload: published.append(payload),
    ))


def test_v3_submission_service_composes_declared_reads_and_atomic_write() -> None:
    from backend.dtos import ActorContext

    host = _host()
    project_id, env_id, experiment_id, dataset_id = _facts(host)
    published: list[dict[str, object]] = []
    service = _service(host, published)
    spec = _spec(project_id, env_id, experiment_id, dataset_id)

    first = service.submit(ActorContext(user_id=7), spec)
    replay = service.submit(ActorContext(user_id=7), spec)

    assert first.idempotency_replay is False
    assert replay.idempotency_replay is True
    assert replay.job_id == first.job_id
    assert first.estimated_gpu_hours == 2
    assert first.repro_bundle["dataset_hashes"] == ["a" * 64]
    assert published == [{
        **host.gateway.declared_v3_models["JobOutboxEvent"].rows[0]["payload_json"],
        "job_id": first.job_id,
    }]
    assert len(host.gateway.declared_v3_models["TrainingJob"].rows) == 1
    assert host.gateway.declared_v3_models["Project"].rows[0]["pool_reserved_gpu_hours"] == 2


def test_v3_submission_service_fails_closed_for_membership_and_missing_key() -> None:
    from backend.dtos import ActorContext
    from backend.exceptions import IDORError, ValidationError

    host = _host()
    project_id, env_id, experiment_id, dataset_id = _facts(host)
    service = _service(host, [])
    spec = _spec(project_id, env_id, experiment_id, dataset_id)

    with pytest.raises(IDORError, match="不是该项目成员"):
        service.submit(ActorContext(user_id=8), spec)
    with pytest.raises(ValidationError, match="idempotency_key"):
        service.submit(ActorContext(user_id=7), replace(spec, idempotency_key=None))
    assert host.gateway.declared_v3_models["TrainingJob"].rows == []
