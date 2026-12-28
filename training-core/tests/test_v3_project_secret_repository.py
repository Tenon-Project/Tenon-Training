"""V3 项目 Secret 仓储测试。

验证 active_by_names 过滤已吊销与已过期行、list_for_project 排序、
update 的 CAS 乐观版本防陈旧写入，以及创建的幂等与同键不同请求冲突。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.plugin_sdk.errors import PluginConflictError
from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit
NOW = datetime(2026, 7, 17, 12, 0, tzinfo=timezone.utc)


def _host() -> FakeHost:
    """构造声明 TrainingProjectSecret 模型的 FakeHost。

    Returns:
        已声明带宿主 claim 令牌/代次与版本字段的 Secret 模型的 FakeHost。
    """
    fields = {
        "id": "uuid", "project_id": "uuid", "name": "str", "description": "str",
        "host_secret_ref": "str", "masked_value": "str", "metadata_json": "json",
        "host_claim_token": "str", "host_claim_id": "uuid", "host_claim_generation": "bigint",
        "expires_at": "datetime", "revoked_at": "datetime", "last_used_at": "datetime",
        "created_by_id": "int", "updated_by_id": "int", "version": "int",
        "idempotency_key": "str", "created_at": "datetime", "updated_at": "datetime",
    }
    return FakeHost(plugin_id="training-core").declare_model(
        "TrainingProjectSecret",
        fields=fields,
        operations=("list", "create", "update"),
        readable_fields=tuple(
            field for field in fields if field not in {"id", "idempotency_key"}
        ),
        writable_fields=(
            "project_id", "name", "description", "host_secret_ref", "masked_value",
            "host_claim_token", "host_claim_id", "host_claim_generation",
            "metadata_json", "expires_at", "revoked_at", "last_used_at",
            "created_by_id", "updated_by_id",
        ),
        filters={
            "id": ("eq",), "project_id": ("eq",), "name": ("eq", "in"),
            "revoked_at": ("is_null",), "expires_at": ("is_null", "gt"),
        },
        ordering=("name", "id"),
        version_field="version",
        idempotency_field="idempotency_key",
        auto_now_add_fields=("created_at",),
        auto_now_fields=("updated_at",),
    )


def _draft(name: str, *, key: str, expires_at=None):
    """构造项目 Secret 草稿。

    Args:
        name: Secret 名称。
        key: 幂等键（同时作为 claim token）。
        expires_at: 可选过期时间。

    Returns:
        含宿主引用、掩码值与元数据的 ProjectSecretDraft。
    """
    from backend.repositories.project_secrets import ProjectSecretDraft

    return ProjectSecretDraft(
        project_id="project-a", name=name, description="desc",
        host_secret_ref=f"plugin-secret://training-core/project-a/{name}",
        host_claim_token=key, host_claim_id="00000000-0000-0000-0000-000000000001",
        host_claim_generation=1,
        masked_value="***1234", metadata={"scope": "test"}, expires_at=expires_at,
        created_by_id=7, idempotency_key=key,
    )


def test_v3_project_secret_repository_filters_active_rows_and_updates_with_cas() -> None:
    """验证 active 过滤排除吊销与过期行，更新带 CAS 版本且拒绝陈旧写入。"""
    from backend.repositories.project_secrets import ProjectSecretRepository

    repository = ProjectSecretRepository(_host().context().data)
    active = repository.create(_draft("active", key="secret-active"))
    repository.create(_draft("future", key="secret-future", expires_at=NOW + timedelta(hours=1)))
    repository.create(_draft("expired", key="secret-expired", expires_at=NOW - timedelta(seconds=1)))
    revoked = repository.create(_draft("revoked", key="secret-revoked"))
    repository.update(revoked, {"revoked_at": NOW, "updated_by_id": 7})

    rows = repository.active_by_names(
        "project-a", ("active", "future", "expired", "revoked"), now=NOW,
    )
    assert [row.name for row in rows] == ["active", "future"]
    assert [row.name for row in repository.list_for_project("project-a")] == [
        "active", "expired", "future",
    ]
    updated = repository.update(active, {"description": "next", "updated_by_id": 8})
    assert updated.description == "next"
    assert updated.version == active.version + 1
    with pytest.raises(PluginConflictError):
        repository.update(active, {"description": "stale", "updated_by_id": 9})


def test_v3_project_secret_repository_is_idempotent_and_rejects_changed_replay() -> None:
    """验证创建幂等复用同一行，同键不同请求冲突拒绝。"""
    from backend.repositories.project_secrets import ProjectSecretRepository

    repository = ProjectSecretRepository(_host().context().data)
    first = repository.create(_draft("shared", key="secret-shared"))
    replay = repository.create(_draft("shared", key="secret-shared"))
    assert first.id == replay.id
    assert replay.created is False
    with pytest.raises(PluginConflictError, match="不同请求"):
        repository.create(_draft("changed", key="secret-shared"))
