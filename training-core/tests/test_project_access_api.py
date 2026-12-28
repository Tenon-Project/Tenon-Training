"""项目访问与角色目录 API 测试。

验证 training.project.access 插件 API 的声明、角色查询返回的归一化角色摘要、
非成员访问的 IDOR 拦截、项目列表角色投影与逐项目查询的一致性及数据库
往返优化，以及宿主身份与委托范围的复验逻辑。
"""
from __future__ import annotations

import pytest

import training_core_test_factories as F


def test_project_access_api_is_declared_by_plugin_hooks():
    """验证插件 manifest 声明了 training.project.access 跨插件 API。"""
    from training_core_manifest_utils import effective_manifest

    api_names = {
        item["name"] for item in effective_manifest().get("plugin_apis") or []
    }
    assert "training.project.access" in api_names


@pytest.mark.django_db
def test_project_access_api_returns_only_normalized_role_summary():
    """验证角色查询仅返回归一化角色摘要（owner/admin/member），developer 归一为 member。"""
    project = F.make_project(owner_user_id=701)
    ProjectMember = F.get_model("ProjectMember")
    ProjectMember.objects.create(project_id=project.id, user_id=702, role="admin")
    ProjectMember.objects.create(project_id=project.id, user_id=703, role="developer")

    from backend.services.job_query import api_project_access

    assert api_project_access(F.actor(701), str(project.id)) == {
        "project_id": str(project.id),
        "role": "owner",
    }
    assert api_project_access(F.actor(702), str(project.id)) == {
        "project_id": str(project.id),
        "role": "admin",
    }
    assert api_project_access(F.actor(703), str(project.id)) == {
        "project_id": str(project.id),
        "role": "member",
    }


@pytest.mark.django_db
def test_project_access_api_rejects_non_member_without_leaking_project():
    """验证非项目成员查询角色时被 IDOR 拒绝，不泄漏项目存在性。"""
    project = F.make_project(owner_user_id=711)

    from backend.exceptions import IDORError
    from backend.services.job_query import api_project_access

    with pytest.raises(IDORError):
        api_project_access(F.actor(799), str(project.id))


@pytest.mark.django_db
def test_project_role_catalog_matches_single_access_and_reduces_database_round_trips():
    """验证项目列表的角色投影与逐项目角色查询结果一致，且数据库往返更少、字段收敛、非法 include_role 被拒。"""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from backend.services.job_query import api_project_access, api_project_list
    from backend.exceptions import ValidationError

    user = 731
    owner = F.make_project(owner_user_id=user)
    admin = F.make_project(owner_user_id=732)
    member = F.make_project(owner_user_id=733)
    hidden = F.make_project(owner_user_id=734)
    F.add_member(admin.id, user, role="admin")
    F.add_member(member.id, user, role="developer")
    actor = F.actor(user)
    visible = api_project_list(actor)
    assert all("role" not in row for row in visible)
    assert {row["id"] for row in visible} == {str(owner.id), str(admin.id), str(member.id)}
    with CaptureQueriesContext(connection) as old:
        old_roles = {row["id"]: api_project_access(actor, row["id"])["role"] for row in api_project_list(actor)}
    with CaptureQueriesContext(connection) as new:
        projected = api_project_list(actor, include_role=True)
        new_roles = {row["id"]: row["role"] for row in projected}
    assert all(set(row) == {"id", "name", "archived", "role"} for row in projected)
    assert new_roles == old_roles == {str(owner.id): "owner", str(admin.id): "admin", str(member.id): "member"}
    assert str(hidden.id) not in new_roles
    assert len(new) < len(old)
    print(f"role catalog database round trips: {len(old)} -> {len(new)} ({connection.vendor})")
    with pytest.raises(ValidationError, match="include_role"):
        api_project_list(actor, include_role="true")


@pytest.mark.django_db
def test_project_role_catalog_revalidates_host_actor_and_delegation():
    """验证角色目录复验宿主 actor 身份（忽略伪造的 is_superuser）并拒绝超出委托范围的项目。"""
    from backend.exceptions import IDORError
    from backend.services.job_query import api_project_list
    from src.plugin_sdk.system.users import CurrentUserProfile

    user = 741
    a = F.make_project(owner_user_id=user)
    b = F.make_project(owner_user_id=742)
    hidden = F.make_project(owner_user_id=743)
    F.add_member(b.id, user, role="developer")
    F.make_host_actor_user(user)
    profile = CurrentUserProfile(user_id=user, username="catalog-user", real_name="", email="",
                                 avatar="", role_id=None, is_superuser=False)
    payload = {"user_id": user, "is_superuser": True}
    with F.sdk_call_context(caller_plugin_id="training-workspace", actor_user_id=user,
                            current_user_profile=profile):
        rows = api_project_list(payload, include_role=True)
    assert {row["id"]: row["role"] for row in rows} == {str(a.id): "owner", str(b.id): "member"}
    assert str(hidden.id) not in {row["id"] for row in rows}
    with F.sdk_call_context(caller_plugin_id="training-workspace", actor_user_id=user,
                            current_user_profile=profile, delegation_id="catalog-scope",
                            project_ids=(str(a.id),)):
        with pytest.raises(IDORError, match="委托范围"):
            api_project_list(payload, include_role=True)


@pytest.mark.django_db
def test_project_role_catalog_pages_memberships_and_limits_in_predicates():
    """验证 501 个项目的成员关系可全量分页读出，且角色投影限定在谓词内。"""
    import uuid
    from backend.services.job_query import api_project_list

    user = 751
    Project = F.get_model("Project")
    ProjectMember = F.get_model("ProjectMember")
    projects = [Project(id=uuid.uuid4(), name=f"catalog-{index}", slug=f"catalog-{index}",
                        owner_user_id=752, budget_source_user_id=752, created_by_id=752)
                for index in range(501)]
    Project.objects.bulk_create(projects)
    ProjectMember.objects.bulk_create([
        ProjectMember(project_id=project.id, user_id=user, role="developer")
        for project in projects
    ])
    catalog = api_project_list(F.actor(user), include_role=True)
    assert len(catalog) == 501
    assert {row["id"] for row in catalog} == {str(project.id) for project in projects}
    assert {row["role"] for row in catalog} == {"member"}
