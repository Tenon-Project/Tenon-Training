"""作业提交服务 V3 的校验与配额测试。

覆盖代码/环境/数据集绑定、venv 环境变量允许列表、命令与算力约束校验、
幂等重放、成员鉴权、并发冲突下的原子预留与配额不泄漏。
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit


@pytest.mark.parametrize("status", ["pending", "running", "failed"])
def test_unavailable_project_code_does_not_start_a_job_without_code(status: str) -> None:
    """验证项目代码快照未就绪时提交被拒绝且不创建作业。"""
    from uuid import uuid4
    from backend.dtos import ActorContext
    from backend.exceptions import ValidationError

    host = _host()
    facts = _facts(host)
    host.context().data.repository("CodeSnapshot").create(CreateRecord({
        "project_id": facts[0], "source_kind": "git", "status": status, "created_by_id": 7,
    }), idempotency_key=str(uuid4()))
    with pytest.raises(ValidationError, match="项目代码"):
        _service(host, []).submit(ActorContext(user_id=7), _spec(*facts))
    assert not host.gateway.declared_v3_models["TrainingJob"].rows


def test_project_code_is_bound_internally_and_replay_keeps_original_copy() -> None:
    """验证代码快照在内部绑定首个可用副本，幂等重放沿用同一副本。"""
    from uuid import uuid4
    from backend.dtos import ActorContext

    host = _host()
    facts = _facts(host)
    spec = _spec(*facts)
    service = _service(host, [])
    actor = ActorContext(user_id=7)
    copies = host.context().data.repository("CodeSnapshot")

    def add_copy(project_id, source, digest):
        """追加一条 ready 状态的代码快照副本。"""
        return copies.create(CreateRecord({
            "project_id": project_id, "source_kind": source, "status": "ready",
            "commit_sha": digest * 40, "content_hash": digest * 64,
            "object_key": "internal/" + digest, "archive_format": "tar.gz",
            "created_by_id": 7, "size_bytes": 1,
        }), idempotency_key=str(uuid4()))

    original = add_copy(facts[0], "git", "a")
    add_copy(str(uuid4()), "git", "b")
    add_copy(facts[0], "upload", "c")
    first = service.submit(actor, spec)
    assert first.repro_bundle["code_snapshot"]["snapshot_id"] == str(original.key.id)
    add_copy(facts[0], "git", "d")
    replay = service.submit(actor, spec)
    assert replay.job_id == first.job_id
    assert replay.repro_bundle["code_snapshot"] == first.repro_bundle["code_snapshot"]
    assert host.gateway.declared_v3_models["TrainingJob"].rows[0]["code_snapshot_id"] == str(original.key.id)


def _declare_simple(
    host: FakeHost,
    name: str,
    fields: dict[str, str],
    *,
    filters: dict[str, tuple[str, ...]],
    auto_now_add_fields: tuple[str, ...] = (),
) -> FakeHost:
    """按给定字段表声明一个只读/可写规则简化的辅助模型。"""
    writable = tuple(field for field in fields if field not in {"id", *auto_now_add_fields})
    readable = tuple(field for field in fields if field != "id")
    return host.declare_model(
        name,
        fields=fields,
        operations=("list", "create", "get") if name == "Experiment" else ("list", "create"),
        readable_fields=readable,
        writable_fields=writable,
        filters=filters,
        ordering=("created_at", "id") if name == "CodeSnapshot" else (),
        version_field="",
        auto_now_add_fields=auto_now_add_fields,
    )


def _host() -> FakeHost:
    """按提交服务实际依赖声明全部门禁模型并返回宿主。"""
    host = FakeHost(plugin_id="training-core")
    from backend.model_definitions import DATABASE_MODELS_BY_NAME
    model = DATABASE_MODELS_BY_NAME["ProjectDeletionIntent"]
    access = model["access"]
    host.declare_model(
        "ProjectDeletionIntent", fields={key: value["type"] for key, value in model["fields"].items()},
        operations=tuple(access["operations"]), readable_fields=tuple(access["readable_fields"]),
        writable_fields=tuple(access["writable_fields"]),
        filters={key: tuple(value) for key, value in access["filters"].items()},
        ordering=tuple(access["ordering"]), version_field=access["concurrency"]["version_field"],
        idempotency_field=access["concurrency"]["idempotency_field"],
    )
    host.declare_model(
        "Project",
        fields={
            "id": "uuid", "owner_user_id": "int", "budget_source_user_id": "int",
            "pool_total_gpu_hours": "decimal", "pool_used_gpu_hours": "decimal",
            "pool_reserved_gpu_hours": "decimal", "archived": "bool",
            "over_committed": "bool", "version": "int", "idempotency_key": "str",
        },
        operations=("get", "list", "create", "update"),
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
            "gpu_cards_limit": "int", "runtime_instances_limit": "int", "training_concurrency_limit": "int",
            "workspace_concurrency_limit": "int", "gpu_quotas_json": "json", "runtime_instance_quotas_json": "json",
            "storage_quotas_json": "json", "last_reset_at": "datetime", "created_at": "datetime", "updated_at": "datetime",
            "used_this_cycle": "decimal", "reserved_this_cycle": "decimal",
            "version": "int", "idempotency_key": "str",
        },
        operations=("list", "create", "update"),
        readable_fields=(
            "user_id", "total_gpu_hours_per_month", "cpu_cores_limit", "cpu_model",
            "memory_gb_limit", "storage_gb_limit", "runner_kind_limit",
            "gpu_cards_limit", "runtime_instances_limit", "training_concurrency_limit", "workspace_concurrency_limit",
            "gpu_quotas_json", "runtime_instance_quotas_json", "storage_quotas_json", "last_reset_at",
            "used_this_cycle", "reserved_this_cycle", "created_at", "updated_at", "version", "idempotency_key",
        ),
        writable_fields=(
            "user_id", "total_gpu_hours_per_month", "cpu_cores_limit", "cpu_model",
            "memory_gb_limit", "storage_gb_limit", "runner_kind_limit",
            "used_this_cycle", "reserved_this_cycle",
        ),
        filters={"user_id": ("eq",)},
        version_field="version",
        idempotency_field="idempotency_key",
        defaults={
            "gpu_cards_limit": None, "runtime_instances_limit": None, "training_concurrency_limit": None,
            "workspace_concurrency_limit": None, "gpu_quotas_json": [], "runtime_instance_quotas_json": [],
            "storage_quotas_json": [], "last_reset_at": None, "idempotency_key": None,
        },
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
    }, filters={"id": ("eq",), "project_id": ("eq",), "status": ("eq",), "source_kind": ("eq",)},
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


def _facts(host: FakeHost, *, env_spec=None, runner_kind_limit="docker") -> tuple[str, str, str, str]:
    """铺设项目、资源池、环境预设、实验与数据集版本，返回各标识。"""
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
        "runner_kind_limit": runner_kind_limit, "used_this_cycle": "0", "reserved_this_cycle": "0",
    }), idempotency_key="pool")
    env = data.repository("EnvPresetVersion").create(CreateRecord({
        "preset_id": project_id, "project_id": project_id, "version": 1, "kind": "docker",
        "spec_json": env_spec or {"kind": "docker", "image_digest": "sha256:image", "packages": ["torch==2"]},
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
    """构造一份字段完整的作业提交规格。"""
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
    """用放行的密钥校验与事件收集回调构造提交服务。"""
    from backend.services.submission_v3 import SubmissionDependencies, SubmissionV3Service

    return SubmissionV3Service(host.context().data, SubmissionDependencies(
        reject_sensitive_env_vars=lambda _env: None,
        validate_secret_refs=lambda _actor, _project, refs: tuple(refs),
        validate_secret_bindings=lambda _actor, _project, values: tuple(dict(value) for value in values),
        publish=lambda payload: published.append(payload),
    ))


def test_venv_unlisted_variable_rejected_before_reservation() -> None:
    """验证 venv 预设下未列入允许列表的环境变量被拒，且错误信息不泄露变量值。"""
    from backend.dtos import ActorContext
    from backend.exceptions import ValidationError

    host = _host()
    facts = _facts(host, env_spec={"kind": "venv", "isolation": {"env_allowlist": ["DATA_DIR"]}})
    spec = replace(_spec(*facts), env_vars={"DATA_DIR": "allowed", "ASSETS_DIR": "private-value"})
    with pytest.raises(ValidationError, match="ASSETS_DIR") as error:
        _service(host, []).submit(ActorContext(user_id=7), spec)
    assert "private-value" not in str(error.value)
    assert "DATA_DIR" not in str(error.value)
    assert not host.gateway.declared_v3_models["TrainingJob"].rows


@pytest.mark.parametrize("entrypoint", ["python\ntrain.py", "python\x7ftrain.py", " train.py", "x" * 501])
def test_invalid_command_rejected_before_job_creation(entrypoint: str) -> None:
    """验证含控制字符、前导空格或超长的 entrypoint 在创建作业前被拒绝。"""
    from backend.dtos import ActorContext
    from backend.exceptions import ValidationError

    host = _host()
    spec = replace(_spec(*_facts(host)), entrypoint=entrypoint)
    with pytest.raises(ValidationError, match="entrypoint"):
        _service(host, []).submit(ActorContext(user_id=7), spec)
    assert not host.gateway.declared_v3_models["TrainingJob"].rows


def test_v3_submission_service_composes_declared_reads_and_atomic_write() -> None:
    """验证提交组合声明式读取与原子写入，重放返回同一作业且只预留一次配额。"""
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


@pytest.mark.parametrize("kind", ["docker", "venv"])
def test_model_only_compute_constraints_preserve_automatic_limits_and_validate_user_pool(kind) -> None:
    """验证仅声明处理器型号的约束保留自动限额，并与用户池限额不一致时拒绝。"""
    from backend.dtos import ActorContext
    from backend.exceptions import ValidationError

    host = _host()
    facts = _facts(host, env_spec={"kind": kind, **({"venv_archive_object_key": "venv/archive.tar.gz"} if kind == "venv" else {})}, runner_kind_limit=kind)
    spec = replace(_spec(*facts), node_constraint={"compute": {"cpu_model": "x86"}})
    _service(host, []).submit(ActorContext(user_id=7), spec)
    assert host.gateway.declared_v3_models["TrainingJob"].rows[0]["node_constraint_json"]["compute"] == {"cpu_model": "x86"}

    host = _host()
    facts = _facts(host, env_spec={"kind": kind, **({"venv_archive_object_key": "venv/archive.tar.gz"} if kind == "venv" else {})}, runner_kind_limit=kind)
    spec = replace(_spec(*facts), node_constraint={"compute": {"cpu_model": "different-model"}})
    with pytest.raises(ValidationError, match="处理器型号"):
        _service(host, []).submit(ActorContext(user_id=7), spec)
    assert not host.gateway.declared_v3_models["TrainingJob"].rows


def test_cpu_architecture_and_model_are_distinct_constraint_fields():
    """验证 CPU 架构与处理器型号是彼此独立的约束字段且互不混淆。"""
    from backend.serializers import parse_compute_request
    from backend.cpu_identity import cpu_pool_constraints_match

    assert parse_compute_request({"cpu_architecture": "amd64"}) == {"cpu_architecture": "x86_64"}
    assert parse_compute_request({"cpu_architecture": "arm64", "cpu_model": "Cortex-A72"}) == {
        "cpu_architecture": "aarch64", "cpu_model": "Cortex-A72",
    }
    assert cpu_pool_constraints_match("x86_64", "AMD EPYC", "amd64")
    assert not cpu_pool_constraints_match("x86_64", "Cortex-A72", "aarch64")
    assert not cpu_pool_constraints_match("AMD EPYC", "Intel Xeon", "x86_64")
    from backend.exceptions import ValidationError
    with pytest.raises(ValidationError, match="架构约束"):
        parse_compute_request({"cpu_architecture": "aarch64", "cpu_model": "x86_64"})


@pytest.mark.parametrize("compute", [{}, {"cpu_cores": 4}, {"memory_gib": 8}, {"cpu_cores": 0, "memory_gib": 8}, {"cpu_model": ""}, {"cpu_model": "x86", "memory_gib": None}])
def test_compute_constraints_do_not_accept_incomplete_or_invalid_numeric_pairs(compute) -> None:
    """验证算力约束拒绝空对象、零值、空串与 None 等不完整或非法组合。"""
    from backend.exceptions import ValidationError
    from backend.serializers import parse_compute_request

    with pytest.raises(ValidationError):
        parse_compute_request(compute)


def test_v3_submission_service_fails_closed_for_membership_and_missing_key() -> None:
    """验证非项目成员与缺失幂等键都被 fail-closed 拒绝且不产生作业。"""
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


@pytest.mark.parametrize("status", ["pending", "ready"])
def test_default_branch_pins_current_project_commit(monkeypatch, status):
    """验证默认分支解析固定当前提交，快照未就绪时提示正在准备。"""
    from backend.dtos import ActorContext
    from backend.exceptions import ValidationError
    from backend.services import code_delivery, code_refs

    actor = ActorContext(user_id=7)
    monkeypatch.setattr(code_delivery, "list_repositories", lambda user, project_id: [
        {"id": "repo", "managed": True, "can_browse_refs": True, "default_branch": "main"},
    ])

    def commits(user, **values):
        """断言以默认分支为 ref 查询单条提交，并回传固定 sha。"""
        assert user is actor
        assert values == dict(project_id="project", repository_id="repo", ref="main", page=1, limit=1)
        return {"list": [{"sha": "b" * 40}]}

    def snapshot(user, **values):
        """断言按仓库与分支物化快照，并回传给定状态。"""
        assert user is actor
        assert values == dict(repository_id="repo", branch_name="main", commit_sha="b" * 40)
        return {"status": status, "id": "current"}

    monkeypatch.setattr(code_refs, "list_commits", commits)
    monkeypatch.setattr(code_delivery, "ensure_snapshot_for_commit", snapshot)
    if status == "ready":
        assert code_delivery.default_training_snapshot(actor, "project") == "current"
    else:
        with pytest.raises(ValidationError, match="正在准备"):
            code_delivery.default_training_snapshot(actor, "project")


def test_selected_git_commit_verified_and_materialized_internally(monkeypatch):
    """验证选定 commit 经校验后内部物化，跨项目、未就绪与 sha 漂移均被拒绝。"""
    from types import SimpleNamespace
    from backend.dtos import ActorContext
    from backend.exceptions import NotFound, ValidationError
    from backend.services import code_delivery, code_refs

    actor = ActorContext(user_id=7)
    sha = "a" * 40
    source = {"repository_id": "repo", "commit_sha": sha}
    repo = SimpleNamespace(project_id="project", status="active")
    monkeypatch.setattr(code_delivery, "_repository", lambda: SimpleNamespace(repository=lambda rid: repo))
    monkeypatch.setattr(code_delivery, "_require_member", lambda a, p: None)
    monkeypatch.setattr(code_delivery, "_require_snapshot_membership", lambda a, p: None)

    def commits(user, **values):
        """断言以指定 commit sha 为 ref 查询单条提交。"""
        assert user is actor
        assert values == dict(project_id="project", repository_id="repo", ref=sha, page=1, limit=1)
        return {"list": [{"sha": sha}]}

    status = "ready"
    def snapshot(user, **values):
        """断言按仓库与 commit sha 物化快照，并回传可变状态。"""
        assert user is actor
        assert values == dict(repository_id="repo", commit_sha=sha)
        return {"status": status, "id": "current"}

    monkeypatch.setattr(code_refs, "list_commits", commits)
    monkeypatch.setattr(code_delivery, "ensure_snapshot_for_commit", snapshot)
    assert code_delivery.selected_training_snapshot(actor, "project", source) == "current"
    status = "pending"
    with pytest.raises(ValidationError) as caught:
        code_delivery.selected_training_snapshot(actor, "project", source)
    assert caught.value.code == "training.code.preparing"
    assert caught.value.http_status == 409
    repo.project_id = "other"
    with pytest.raises(NotFound):
        code_delivery.selected_training_snapshot(actor, "project", source)
    repo.project_id = "project"
    monkeypatch.setattr(code_refs, "list_commits", lambda *a, **kw: {"list": [{"sha": "b" * 40}]})
    with pytest.raises(ValidationError, match="重新选择"):
        code_delivery.selected_training_snapshot(actor, "project", source)


def test_unready_venv_rejects_submission_before_writes(monkeypatch) -> None:
    """验证 venv 依赖缓存未就绪时提交被拒绝且不产生任何写入。"""
    from backend.dtos import ActorContext
    from backend.exceptions import ValidationError
    from backend.services import wheelhouse
    from src.plugin_sdk.errors import PluginValidationError

    def unavailable(*args):
        """始终抛出依赖缓存未就绪的校验错误。"""
        raise PluginValidationError("venv 依赖缓存尚未就绪")

    monkeypatch.setattr(wheelhouse, "require_ready_dependencies", unavailable)
    host = _host()
    facts = _facts(host, env_spec={"kind": "venv"})
    with pytest.raises(ValidationError, match="依赖缓存尚未就绪") as caught:
        _service(host, []).submit(ActorContext(user_id=7), _spec(*facts))
    assert caught.value.http_status == 400
    assert not host.gateway.declared_v3_models["TrainingJob"].rows


def test_hpo_params_bypass_venv_allowlist_check(monkeypatch) -> None:
    """调参试验的超参数不经预设允许列表即可提交，其余未声明变量仍被拦下。"""
    from backend.dtos import ActorContext
    from backend.exceptions import ValidationError
    from backend.services import wheelhouse

    class DependenciesReached(Exception):
        """用于标记已越过依赖校验阶段的哨兵异常。"""

        pass

    def reach_dependencies(*_args: object, **_kwargs: object) -> None:
        """模拟依赖校验通过，直接抛哨兵以观察后续流程。"""
        raise DependenciesReached

    monkeypatch.setattr(wheelhouse, "require_ready_dependencies", reach_dependencies)
    host = _host()
    facts = _facts(host, env_spec={"kind": "venv", "isolation": {"env_allowlist": ["DATA_DIR"]}})

    trial = replace(_spec(*facts), env_vars={"DATA_DIR": "allowed", "SM_HPO_PARAM_LR": "0.01"})
    with pytest.raises(DependenciesReached):
        _service(host, []).submit(ActorContext(user_id=7), trial)

    plain = replace(_spec(*facts), env_vars={"SM_HPO_PARAM_LR": "0.01", "UNLISTED": "x"})
    with pytest.raises(ValidationError, match="UNLISTED"):
        _service(host, []).submit(ActorContext(user_id=7), plain)


def test_reserved_env_prefix_is_rejected_on_first_submission_only() -> None:
    """系统保留前缀的环境变量在首次提交时被明确拒绝；重试与克隆沿用原任务配置不受限。"""
    from backend.dtos import ActorContext
    from backend.exceptions import ValidationError

    host = _host()
    service = _service(host, [])
    first = replace(
        _spec(*_facts(host)), env_vars={"SM_WORKSPACE_ROOT": "/elsewhere", "SM_LEGACY": "1"},
    )

    with pytest.raises(ValidationError, match="SM_LEGACY、SM_WORKSPACE_ROOT") as error:
        service.submit(ActorContext(user_id=7), first)
    assert "/elsewhere" not in str(error.value)

    for lineage in ("retry", "clone"):
        service.submit(ActorContext(user_id=7), replace(
            first, idempotency_key=f"{lineage}-1", lineage_kind=lineage,
        ))
    legacy_values = [
        row["env_vars_json"]["SM_LEGACY"]
        for row in host.gateway.declared_v3_models["TrainingJob"].rows
    ]
    assert legacy_values == ["1", "1"]


def test_distinct_submission_retries_atomic_reservation_after_version_conflict(monkeypatch) -> None:
    """第二个并发意图必须只预留一次配额，既不失败也不泄漏。"""
    from backend.dtos import ActorContext
    from src.plugin_sdk.errors import PluginConflictError

    host = _host()
    facts = _facts(host)
    published = []
    service = _service(host, published)
    actor = ActorContext(user_id=7)
    first = service.submit(actor, _spec(*facts))
    original_call = host.gateway.call_data
    conflicts = 0

    def contend(repository, operation, request):
        nonlocal conflicts
        # 并发的用户池更新可能在项目预留已写入之后失败，
        # 宿主会回滚该事务的全部内容。
        if repository == "UserResourcePool" and operation == "update" and conflicts == 0:
            conflicts += 1
            raise PluginConflictError("记录版本已变化")
        return original_call(repository, operation, request)

    monkeypatch.setattr(host.gateway, "call_data", contend)
    second = service.submit(actor, replace(_spec(*facts), idempotency_key="concurrent-intent-2"))

    assert conflicts == 1
    assert first.job_id != second.job_id
    assert first.state == second.state == "queued"
    assert not second.idempotency_replay
    assert host.gateway.declared_v3_models["Project"].rows[0]["pool_reserved_gpu_hours"] == 4
    assert host.gateway.declared_v3_models["UserResourcePool"].rows[0]["reserved_this_cycle"] == 4
    assert len(host.gateway.declared_v3_models["TrainingJob"].rows) == 2
    assert len(host.gateway.declared_v3_models["JobOutboxEvent"].rows) == len(published) == 2


def test_persistent_submission_conflict_is_bounded_and_does_not_leak_quota(monkeypatch) -> None:
    """验证持续冲突在有限次重试后报错，且配额、作业与事件均无残留。"""
    from backend.dtos import ActorContext
    from backend.exceptions import Conflict
    from src.plugin_sdk.errors import PluginConflictError

    host = _host()
    facts = _facts(host)
    published = []
    service = _service(host, published)
    original_call = host.gateway.call_data
    attempts = 0

    def contend(repository, operation, request):
        """对用户池更新始终注入版本冲突，用于验证重试上限。"""
        nonlocal attempts
        if repository == 'UserResourcePool' and operation == 'update':
            attempts += 1
            raise PluginConflictError('记录版本已变化')
        return original_call(repository, operation, request)

    monkeypatch.setattr(host.gateway, 'call_data', contend)
    with pytest.raises(Conflict, match='并发更新'):
        service.submit(ActorContext(user_id=7), _spec(*facts))
    assert attempts == 5
    assert Decimal(str(host.gateway.declared_v3_models['Project'].rows[0]['pool_reserved_gpu_hours'])) == 0
    assert Decimal(str(host.gateway.declared_v3_models['UserResourcePool'].rows[0]['reserved_this_cycle'])) == 0
    assert not host.gateway.declared_v3_models['TrainingJob'].rows
    assert not host.gateway.declared_v3_models['JobOutboxEvent'].rows
    assert not published
