"""导入接口查询参数与类型契约测试。

覆盖非法查询参数在服务与审计之前的拒绝、source_id 的正整数类型校验，
以及匿名请求仍先走鉴权。
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


PROJECT = '90fd3c0f-a3cb-41da-b07c-25e0e06629bb'
RUN = '94802e79-a693-4351-9603-b4a8975eaca1'


def request(method: str, query: str = '', *, user_id: int = 91, body=None):
    """构造带可选 JWT 身份与查询串的请求对象。"""
    from django.test import RequestFactory
    factory = RequestFactory()
    path = '/import-contract' + query
    result = factory.get(path) if method == 'GET' else factory.post(path, data=json.dumps(body or {}), content_type='application/json')
    if user_id:
        result.jwt_payload = SimpleNamespace(user_id=user_id, username='operator', is_superuser=False)
    return result


@pytest.mark.parametrize('name,method,with_id', [
    ('list_imports', 'GET', False), ('get_import', 'GET', True),
    ('create_import', 'POST', False), ('cancel_import', 'POST', True), ('retry_import', 'POST', True),
])
@pytest.mark.parametrize('query', ['?page=2', '?token=do-not-show&token=second', '?unknown='])
def test_import_query_rejected_before_service_or_audit(monkeypatch, name, method, with_id, query):
    """验证非法查询参数在触达服务与审计前即被拒，且响应不回显其值。"""
    from backend.api import import_runs as api
    functions = {'list_imports': api.list_imports, 'get_import': api.get_import, 'create_import': api.create_import,
                 'cancel_import': api.cancel_import, 'retry_import': api.retry_import}
    service = Mock()
    audit = Mock()
    monkeypatch.setattr(api, 'import_service', service)
    monkeypatch.setattr(api, 'emit_import_audit', audit)
    args = (PROJECT, RUN) if with_id else (PROJECT,)
    response = functions[name](request(method, query), *args)
    payload = json.loads(response.content)
    assert response.status_code == 400
    assert payload['status'] == 0
    assert payload['code'] == 'training_cvat.validation_error'
    assert '查询参数' in payload['message']
    assert 'do-not-show' not in response.content.decode()
    assert service.mock_calls == []
    assert audit.mock_calls == []


@pytest.mark.parametrize('value', [True, 1.5, 1.0, '19', '1.5', None, 0, -1, {}, []])
def test_source_id_requires_json_positive_integer_before_service(monkeypatch, value):
    """验证 source_id 只接受 JSON 正整数，布尔、浮点、字符串等一律拒绝。"""
    from backend.api import import_runs as api
    service = Mock()
    monkeypatch.setattr(api, 'import_service', service)
    response = api.create_import(request('POST', body={'connection_id': RUN, 'source_kind': 'task',
        'source_id': value, 'template_id': 'ultralytics-yolo-detect', 'dataset_name': '道路数据', 'version': 'v1'}), PROJECT)
    payload = json.loads(response.content)
    assert response.status_code == 400
    assert payload['code'] == 'training_cvat.validation_error'
    assert service.mock_calls == []


def test_anonymous_query_still_requires_authentication_first():
    """验证匿名请求即使带非法查询参数也先被鉴权拒绝。"""
    from backend.api.import_runs import list_imports
    response = list_imports(request('GET', '?token=do-not-show', user_id=0), PROJECT)
    assert response.status_code == 403
    assert json.loads(response.content)['code'] == 'training_cvat.forbidden'


def test_empty_query_and_integer_remain_valid():
    """验证空查询串通过校验且正整数原样返回。"""
    from backend.api import _helpers as helper
    from backend.api.import_runs import _positive_int
    helper.require_empty_query(request('GET'))
    assert _positive_int(19, 'source_id') == 19
