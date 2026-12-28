"""V3 项目授权仓储测试。

验证项目管理员判定区分所有者/admin 成员与普通成员、
跨项目 owner 角色不误放行，以及 require_admin 对非管理员拒绝。
"""
from __future__ import annotations

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost


def _project_host() -> FakeHost:
    """构造声明 Project 与 ProjectMember 的 FakeHost。

    Returns:
        已声明两个模型（成员支持角色 in 过滤）的 FakeHost。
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
        filters={"project_id": ("eq",), "user_id": ("eq",), "role": ("in",)},
        ordering=("id",),
    )


def test_v3_project_authorization_distinguishes_member_from_project_admin():
    """验证管理员判定仅放行所有者与 admin 成员，普通成员与跨项目 owner 拒绝。"""
    from backend.repositories.project_authorization import ProjectAuthorizationRepository

    host = _project_host()
    projects = host.context().data.repository("Project")
    members = host.context().data.repository("ProjectMember")
    project = projects.create(
        CreateRecord({"owner_user_id": 7, "name": "project"}),
        idempotency_key="project-a",
    )
    other_project = projects.create(
        CreateRecord({"owner_user_id": 11, "name": "other-project"}),
        idempotency_key="project-b",
    )
    members.create(
        CreateRecord({"project_id": str(project.key.id), "user_id": 8, "role": "admin"}),
        idempotency_key="member-a-8",
    )
    members.create(
        CreateRecord({"project_id": str(project.key.id), "user_id": 9, "role": "developer"}),
        idempotency_key="member-a-9",
    )
    members.create(
        CreateRecord({"project_id": str(other_project.key.id), "user_id": 10, "role": "owner"}),
        idempotency_key="member-b-10",
    )

    access = ProjectAuthorizationRepository(host.context().data)

    assert access.is_admin(str(project.key.id), user_id=7) is True
    assert access.is_admin(str(project.key.id), user_id=8) is True
    assert access.is_admin(str(project.key.id), user_id=9) is False
    assert access.is_admin(str(project.key.id), user_id=10) is False


def test_v3_project_authorization_rejects_non_admin_members():
    """验证普通成员调用 require_admin 时被拒绝并提示所需权限。"""
    from backend.repositories.project_authorization import ProjectAuthorizationRepository

    host = _project_host()
    projects = host.context().data.repository("Project")
    members = host.context().data.repository("ProjectMember")
    project = projects.create(
        CreateRecord({"owner_user_id": 7, "name": "project"}),
        idempotency_key="project-a",
    )
    members.create(
        CreateRecord({"project_id": str(project.key.id), "user_id": 9, "role": "developer"}),
        idempotency_key="member-a-9",
    )
    access = ProjectAuthorizationRepository(host.context().data)

    with pytest.raises(PermissionError, match="需要项目管理员权限"):
        access.require_admin(str(project.key.id), user_id=9)
