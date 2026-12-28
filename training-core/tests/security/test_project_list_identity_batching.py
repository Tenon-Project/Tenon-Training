"""真实项目列表的身份授权与批量查询边界。"""
from __future__ import annotations

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext

import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, bootstrap_super_admin, get_with_token, grant_permissions

pytestmark = [pytest.mark.security, pytest.mark.django_db(transaction=True)]


@pytest.fixture(autouse=True)
def declared_plugin(monkeypatch: pytest.MonkeyPatch) -> None:
    """使用完整声明式插件及真实宿主用户端口。"""
    F.bind_declared_worker_plugin(monkeypatch)


def test_subscriber_membership_queries_are_batched_by_project():
    import backend
    from backend.repositories.project_access import ProjectAccessRepository

    project = F.make_project(owner_user_id=7, pool_total="0")
    other = F.make_project(owner_user_id=8, pool_total="0")
    F.add_member(project.id, 150, role="viewer")
    F.add_member(other.id, 151, role="viewer")
    access = ProjectAccessRepository(backend._get_plugin().ctx.data)
    with CaptureQueriesContext(connection) as queries:
        assert access.member_ids(project.id, tuple(range(1, 202))) == {7, 150}
    selects = [q["sql"] for q in queries if q["sql"].startswith("SELECT") and "project_member" in q["sql"].lower()]
    assert 0 < len(selects) <= 6


def test_list_identity_queries_do_not_grow_per_project() -> None:
    """同一所有者的多项目列表不重复读取用户，并保持身份字段一致。"""
    owner, token = bootstrap_super_admin('catalog-batch-owner')
    F.make_project(owner_user_id=owner.id, pool_total='0')
    client = Client()
    path = '/api/plugins/training-core/projects?pageSize=200'
    with CaptureQueriesContext(connection) as first:
        response = get_with_token(client, path, token=token)
    assert response.status_code == 200
    identity = response.json()['data']['list'][0]['created_by']
    for _ in range(20):
        F.make_project(owner_user_id=owner.id, pool_total='0')
    with CaptureQueriesContext(connection) as many:
        response = get_with_token(client, path, token=token)
    assert response.status_code == 200
    rows = response.json()['data']['list']
    assert len(rows) == 21
    assert all(row['created_by'] == identity for row in rows)
    assert identity['id'] == owner.id
    first_users = sum('FROM "users"' in item['sql'] for item in first)
    many_users = sum('FROM "users"' in item['sql'] for item in many)
    assert many_users <= first_users


def test_batch_list_keeps_foreign_projects_and_ungranted_creation_hidden() -> None:
    """批量身份展示不能扩大项目可见性或赋予创建权限。"""
    owner, _ = bootstrap_super_admin('catalog-scope-owner')
    reader, token = bootstrap_plain_user('catalog-scope-reader')
    grant_permissions(reader, ('plugin.training-core.project.read',))
    visible = F.make_project(owner_user_id=owner.id, pool_total='0')
    foreign = F.make_project(owner_user_id=owner.id, pool_total='0')
    F.add_member(visible.id, reader.id, role='viewer')
    response = get_with_token(Client(), '/api/plugins/training-core/projects?pageSize=200', token=token)
    assert response.status_code == 200
    rows = response.json()['data']['list']
    assert {row['id'] for row in rows} == {str(visible.id)}
    assert str(foreign.id) not in {row['id'] for row in rows}
    assert rows[0]['can_manage_project'] is False
