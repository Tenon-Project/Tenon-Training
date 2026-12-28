"""V3 检查点可见性仓储测试。

验证 require_visible 同时校验产出物所属项目、调用者项目成员身份，
且产出物被软删除后按 NotFound 处理（fail-closed）。
"""
from __future__ import annotations

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit


def _host() -> FakeHost:
    """构造声明检查点可见性相关 v3 模型的 FakeHost。

    Returns:
        已声明 Checkpoint、TrainingArtifact、Project 与 ProjectMember 的 FakeHost。
    """
    return FakeHost(plugin_id="training-core").declare_model(
        "Checkpoint",
        fields={"id": "uuid", "artifact_id": "uuid", "project_id": "uuid"},
        operations=("list", "create"),
        readable_fields=("artifact_id", "project_id"),
        writable_fields=("artifact_id", "project_id"),
        filters={"id": ("eq",)},
        version_field="",
    ).declare_model(
        "TrainingArtifact",
        fields={"id": "uuid", "project_id": "uuid", "deleted": "bool"},
        operations=("list", "create"),
        readable_fields=("project_id", "deleted"),
        writable_fields=("project_id", "deleted"),
        filters={"id": ("eq",), "deleted": ("eq",)},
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


def test_v3_checkpoint_visibility_checks_artifact_project_and_membership() -> None:
    """验证检查点可见性校验项目匹配与成员身份，产出物删除后返回 NotFound。"""
    from backend.dtos import ActorContext
    from backend.exceptions import IDORError, NotFound
    from backend.repositories.checkpoint_visibility import CheckpointVisibilityRepository

    host = _host()
    data = host.context().data
    artifact = data.repository("TrainingArtifact").create(
        CreateRecord({"project_id": "project-a", "deleted": False}),
        idempotency_key="artifact-a",
    )
    checkpoint = data.repository("Checkpoint").create(CreateRecord({
        "artifact_id": str(artifact.key.id), "project_id": "project-a",
    }), idempotency_key="checkpoint-a")
    data.repository("ProjectMember").create(CreateRecord({
        "project_id": "project-a", "user_id": 7,
    }), idempotency_key="member-a")
    repository = CheckpointVisibilityRepository(data)

    repository.require_visible(
        ActorContext(user_id=7), checkpoint.key.id, project_id="project-a",
    )
    with pytest.raises(IDORError, match="目标项目"):
        repository.require_visible(
            ActorContext(user_id=7), checkpoint.key.id, project_id="project-b",
        )
    with pytest.raises(IDORError, match="不是项目成员"):
        repository.require_visible(ActorContext(user_id=8), checkpoint.key.id)

    row = host.gateway.declared_v3_models["TrainingArtifact"].rows[0]
    row["deleted"] = True
    with pytest.raises(NotFound, match="产出物"):
        repository.require_visible(ActorContext(user_id=7), checkpoint.key.id)
