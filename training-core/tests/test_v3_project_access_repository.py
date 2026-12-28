"""V3 项目访问仓储测试。

验证成员判定仅承认项目所有者或显式声明的成员，
非成员 require_member 抛 PermissionError。
"""
from __future__ import annotations

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost


def _project_host() -> FakeHost:
    """构造声明 Project 与 ProjectMember 的 FakeHost。

    Returns:
        已声明两个模型（成员支持项目/用户过滤）的 FakeHost。
    """
    return FakeHost(plugin_id="training-core").declare_model(
        "Project",
        fields={"id": "uuid", "owner_user_id": "int", "name": "str"},
        operations=("list", "create"),
        readable_fields=("owner_user_id", "name"),
        writable_fields=("owner_user_id", "name"),
        filters={"id": ("eq",), "owner_user_id": ("eq",)},
        ordering=("id",),
    ).declare_model(
        "ProjectMember",
        fields={"id": "uuid", "project_id": "str", "user_id": "int", "role": "str"},
        operations=("list", "create"),
        readable_fields=("project_id", "user_id", "role"),
        writable_fields=("project_id", "user_id", "role"),
        filters={"project_id": ("eq",), "user_id": ("eq", "in")},
        ordering=("id",),
    )


def test_v3_project_access_repository_allows_only_owner_or_declared_member():
    """验证成员判定仅放行所有者与已声明成员，非成员被拒绝。"""
    from backend.repositories.project_access import ProjectAccessRepository

    host = _project_host()
    projects = host.context().data.repository("Project")
    members = host.context().data.repository("ProjectMember")
    project = projects.create(CreateRecord({"owner_user_id": 7, "name": "project"}), idempotency_key="project-a")
    members.create(
        CreateRecord({"project_id": str(project.key.id), "user_id": 8, "role": "developer"}),
        idempotency_key="member-a-8",
    )
    access = ProjectAccessRepository(host.context().data)

    assert access.is_member(str(project.key.id), user_id=7) is True
    assert access.is_member(str(project.key.id), user_id=8) is True
    assert access.is_member(str(project.key.id), user_id=9) is False
    with pytest.raises(PermissionError):
        access.require_member(str(project.key.id), user_id=9)
    members.create(
        CreateRecord({"project_id": "other", "user_id": 9, "role": "developer"}),
        idempotency_key="member-b-9",
    )
    host.gateway.calls.clear()
    assert access.member_ids(project.key.id, tuple(range(1, 202))) == {7, 8}
    assert len(host.gateway.calls) == 4
