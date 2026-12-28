"""CVAT HTTP 接口层的输入契约与权限绑定测试。

覆盖未知字段前置拒绝、匿名访问拒绝、分页参数命名约束，以及清单中敏感操作的权限绑定。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import training_cvat_test_factories as F
from import_fakes import FakeImportPlugin


def _request(method: str, data=None, *, user_id: int = 0):
    """构造带可选 JWT 身份的 Django 请求对象。"""
    from django.test import RequestFactory

    factory = RequestFactory()
    if method.upper() == 'GET':
        request = factory.get('/training-cvat', data=data or {})
    else:
        request = getattr(factory, method.lower())(
            '/training-cvat',
            data=json.dumps(data or {}),
            content_type='application/json',
        )
    if user_id:
        request.jwt_payload = SimpleNamespace(user_id=user_id, username=f'user{user_id}', is_superuser=False)
    return request


@pytest.mark.django_db
def test_import_http_rejects_unknown_fields_before_enqueue(monkeypatch):
    """验证导入接口含未知字段时先拒绝，不入队且响应不含令牌。"""
    from backend.api import _helpers as H
    from backend.api.import_runs import create_import

    plugin = FakeImportPlugin(member_user_ids=(101,))
    monkeypatch.setattr(H, 'plugin_service', lambda: plugin)
    response = create_import(
        _request('POST', {
            'connection_id': '00000000-0000-0000-0000-000000000101',
            'source_kind': 'task',
            'source_id': 1,
            'template_id': 'raw-cvat',
            'dataset_name': 'dataset',
            'version': 'v1',
            'result_url': 'https://cvat/export.zip?token=secret',
        }, user_id=101),
        '00000000-0000-0000-0000-000000000101',
    )

    assert response.status_code == 400
    assert plugin.enqueued == []
    assert 'token=secret' not in response.content.decode('utf-8')


@pytest.mark.django_db
def test_import_http_rejects_anonymous_user(monkeypatch):
    """验证无身份请求访问导入列表被拒绝为 403。"""
    from backend.api import _helpers as H
    from backend.api.import_runs import list_imports

    plugin = FakeImportPlugin(member_user_ids=())
    monkeypatch.setattr(H, 'plugin_service', lambda: plugin)
    response = list_imports(
        _request('GET'),
        '00000000-0000-0000-0000-000000000102',
    )
    assert response.status_code == 403


def test_catalog_pagination_accepts_page_size_camel_case_and_rejects_legacy_query_name():
    """验证分页只接受驼峰 pageSize，旧下划线命名作为未知参数被拒。"""
    from backend.api import _helpers as H
    from backend.exceptions import CvatValidationError

    assert H.parse_pagination(SimpleNamespace(GET={'page': '2', 'pageSize': '100'})) == (2, 100)
    with pytest.raises(CvatValidationError, match='未知查询参数'):
        H.parse_pagination(SimpleNamespace(GET={'page_size': '100'}))


def test_manifest_routes_bind_sensitive_operations_to_narrow_permissions():
    """验证清单把令牌轮换、删除、导入与取消绑定到各自的最小权限。"""
    from training_cvat_manifest_utils import effective_manifest

    routes = {
        (item['path'], tuple(item['methods'])): item['required_permission']
        for item in effective_manifest().get('api_routes') or []
    }
    base = 'projects/<uuid:project_id>/connections/<uuid:connection_id>'
    assert routes[(f'{base}/rotate-token', ('POST',))] == 'plugin.training-cvat.connection.admin'
    assert routes[(f'{base}/delete', ('POST',))] == 'plugin.training-cvat.connection.admin'
    assert routes[('projects/<uuid:project_id>/cvat-imports', ('POST',))] == 'plugin.training-cvat.import.write'
    assert routes[('projects/<uuid:project_id>/cvat-imports/<uuid:import_run_id>/cancel', ('POST',))] == 'plugin.training-cvat.import.cancel'
