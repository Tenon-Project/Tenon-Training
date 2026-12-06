from __future__ import annotations

import json
from types import SimpleNamespace

from django.test import RequestFactory
from src.plugin_sdk.runtime import bind_context

import training_cvat_test_factories as F
from v3_fixtures import declared_data_host


class _SuccessfulClient:
    def test_connection(self):
        from backend.dtos import CvatConnectionHealth

        return CvatConnectionHealth(ok=True, name='CVAT', version='2.15')

    def list_formats(self):
        return ()


class _FailedClient:
    def test_connection(self):
        from backend.exceptions import CvatProtocolError

        raise CvatProtocolError('CVAT 返回非预期状态', code='training_cvat.upstream_status')


def _request(user_id: int):
    request = RequestFactory().post('/connections/test', data='{}', content_type='application/json')
    request.jwt_payload = SimpleNamespace(user_id=user_id, username=f'user{user_id}', is_superuser=False)
    return request


def test_connection_test_api_returns_and_persists_success(monkeypatch):
    from backend.api import _helpers as helpers
    from backend.api.connections import test_connection
    from backend.services import connections as connection_service

    project_id = '00000000-0000-0000-0000-000000000084'
    plugin = F.FakePluginService(member_user_ids=(84,))
    monkeypatch.setattr(helpers, 'plugin_service', lambda: plugin)
    monkeypatch.setattr(connection_service, 'build_client', lambda _config, _service: _SuccessfulClient())

    with bind_context(declared_data_host(user_id=84).context()):
        connection = connection_service.create_connection(
            F.actor(84), project_id=project_id, command=F.connection_command(), plugin_service=plugin,
        )
        response = test_connection(_request(84), project_id, connection.id)
        payload = json.loads(response.content)

        assert response.status_code == 200
        assert payload['data']['connection']['last_test_status'] == 'connected'
        assert payload['data']['connection']['last_test_version'] == '2.15'
        assert payload['data']['connection']['last_test_template_count'] == 0
        assert 'top-secret-token' not in response.content.decode('utf-8')


def test_connection_test_api_persists_sanitized_failure_and_audits_it(monkeypatch):
    from backend.api import _helpers as helpers
    from backend.api.connections import test_connection
    from backend.services import connections as connection_service

    project_id = '00000000-0000-0000-0000-000000000085'
    plugin = F.FakePluginService(member_user_ids=(85,))
    monkeypatch.setattr(helpers, 'plugin_service', lambda: plugin)
    monkeypatch.setattr(connection_service, 'build_client', lambda _config, _service: _FailedClient())

    with bind_context(declared_data_host(user_id=85).context()):
        connection = connection_service.create_connection(
            F.actor(85), project_id=project_id, command=F.connection_command(), plugin_service=plugin,
        )
        response = test_connection(_request(85), project_id, connection.id)
        payload = json.loads(response.content)
        current = connection_service.list_connections(
            F.actor(85), project_id=project_id, plugin_service=plugin,
        )[0]

        assert response.status_code == 502
        assert payload['code'] == 'training_cvat.upstream_status'
        assert current.last_test_status == 'failed'
        assert current.last_test_error_code == 'training_cvat.upstream_status'
        assert plugin.audits[-1][1] == 'training.cvat.connection.tested'
        assert '"ok":false' in plugin.audits[-1][3]
        assert 'top-secret-token' not in repr(plugin.audits)
