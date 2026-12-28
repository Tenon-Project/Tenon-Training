"""CVAT 连接的资源边界与令牌脱敏测试。

覆盖跨项目连接标识不泄露、DTO 与错误信息不回显令牌，以及 HTTP 层的未知字段拒绝。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import training_cvat_test_factories as F


def test_cross_project_connection_id_is_not_disclosed():
    """验证用他项目身份读取连接时返回未找到，不泄露该连接存在。"""
    from backend.exceptions import CvatNotFound
    from backend.services.connections import create_connection, get_connection

    plugin = F.FakePluginService(member_user_ids=(61,))
    project_a = '00000000-0000-0000-0000-000000000061'
    project_b = '00000000-0000-0000-0000-000000000062'
    created = create_connection(
        F.actor(61), project_id=project_a, command=F.connection_command(), plugin_service=plugin,
    )

    with pytest.raises(CvatNotFound):
        get_connection(
            F.actor(61), project_id=project_b, connection_id=created.id, plugin_service=plugin,
        )


def test_connection_dto_and_errors_never_echo_token():
    """验证连接 DTO 的表示与校验错误信息都不回显令牌明文。"""
    from backend.exceptions import CvatValidationError
    from backend.services.connections import create_connection

    plugin = F.FakePluginService(member_user_ids=(63,))
    token = 'sensitive-token-value'
    created = create_connection(
        F.actor(63),
        project_id='00000000-0000-0000-0000-000000000063',
        command=F.connection_command(token=token),
        plugin_service=plugin,
    )
    assert token not in repr(created)

    with pytest.raises(CvatValidationError) as exc_info:
        create_connection(
            F.actor(63),
            project_id='00000000-0000-0000-0000-000000000063',
            command=F.connection_command(name=''),
            plugin_service=plugin,
        )
    assert token not in str(exc_info.value)


@pytest.mark.django_db
def test_connection_http_rejects_unknown_fields_before_secret_write(monkeypatch):
    """验证 HTTP 层含未知字段时先拒绝，令牌不落库也不回显。"""
    from django.test import RequestFactory
    from backend.api import _helpers as H
    from backend.api.connections import create_connection

    plugin = F.FakePluginService(member_user_ids=(64,))
    monkeypatch.setattr(H, 'plugin_service', lambda: plugin)
    request = RequestFactory().post(
        '/connections',
        data=json.dumps({
            'name': 'CVAT',
            'base_url': 'http://cvat.internal',
            'token': 'never-store-this-token',
            'unexpected': True,
        }),
        content_type='application/json',
    )
    request.jwt_payload = SimpleNamespace(user_id=64, username='member64', is_superuser=False)

    response = create_connection(
        request,
        '00000000-0000-0000-0000-000000000064',
    )
    payload = json.loads(response.content)

    assert response.status_code == 400
    assert payload['code'] == 'training_cvat.validation_error'
    assert plugin.secrets == {}
    assert 'never-store-this-token' not in response.content.decode('utf-8')


@pytest.mark.django_db
def test_connection_http_response_and_audit_are_token_free(monkeypatch):
    """验证连接创建成功时响应与审计记录都不含令牌明文。"""
    from django.test import RequestFactory
    from backend.api import _helpers as H
    from backend.api.connections import create_connection

    plugin = F.FakePluginService(member_user_ids=(65,))
    monkeypatch.setattr(H, 'plugin_service', lambda: plugin)
    token = 'http-sensitive-token'
    request = RequestFactory().post(
        '/connections',
        data=json.dumps({
            'name': 'CVAT',
            'base_url': 'http://cvat.internal',
            'token': token,
        }),
        content_type='application/json',
    )
    request.jwt_payload = SimpleNamespace(user_id=65, username='member65', is_superuser=False)

    response = create_connection(
        request,
        '00000000-0000-0000-0000-000000000065',
    )
    rendered = response.content.decode('utf-8')

    assert response.status_code == 201
    assert token not in rendered
    assert token not in repr(plugin.audits)
    assert json.loads(rendered)['data']['token_configured'] is True
