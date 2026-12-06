"""完整集合与连接测试迟到回执的安全边界。"""

from __future__ import annotations

import json
from uuid import uuid4

import pytest
from src.plugin_sdk.data import PageDTO, RepositoryClient
from src.plugin_sdk.runtime import bind_context

import training_cvat_test_factories as F
from v3_fixtures import declared_data_host


@pytest.mark.parametrize('collection', ['connections', 'imports'])
def test_project_collection_includes_records_after_the_first_five_hundred(collection: str) -> None:
    """稳定翻页完整返回501条当前项目记录，不混入其他项目。"""
    from backend.repositories import CvatDataRepository

    project, other, connection = str(uuid4()), str(uuid4()), str(uuid4())
    with bind_context(declared_data_host().context()):
        repository = CvatDataRepository()
        identifiers: set[str] = set()
        for index in range(502):
            selected_project = project if index < 501 else other
            if collection == 'connections':
                record = repository.create_connection(project_id=selected_project, name=f'connection-{index:04}',
                    base_url='https://cvat.example.invalid', token_secret_ref='opaque-reference',
                    organization_slug='', enabled=True, created_by_user_id=1, idempotency_key=f'connection-{index}')
            else:
                record = repository.create_import_run({'project_id': selected_project, 'connection_id': connection,
                    'status': 'cancelled', 'source_id': index + 1, 'source_kind': 'task'}, idempotency_key=f'import-{index}')
            if selected_project == project:
                identifiers.add(record.id)
        values = repository.list_connections(project) if collection == 'connections' else repository.list_import_runs(project)
        assert len(values) == 501 and {value.id for value in values} == identifiers
        assert all(value.project_id == project for value in values)


def test_oversized_collection_returns_failure_instead_of_a_partial_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """超过有界读取上限时显式失败，不把第一页包装为完整集合。"""
    from backend.exceptions import CvatUpstreamUnavailable
    from backend.repositories import CvatDataRepository

    monkeypatch.setattr(RepositoryClient, 'list', lambda _repository, _query: PageDTO((), 10_001, 1, 500))
    with bind_context(declared_data_host().context()), pytest.raises(CvatUpstreamUnavailable):
        CvatDataRepository().list_connections(str(uuid4()))


@pytest.mark.parametrize('operation', ['list_connections', 'create_connection', 'test_connection', 'rotate_token', 'delete_connection'])
def test_connection_query_rejects_unknown_fields_before_domain_calls(operation: str) -> None:
    """没有声明查询参数的连接操作拒绝未知字段。"""
    from django.test import RequestFactory
    from types import SimpleNamespace
    from backend.api import connections as api

    endpoints = {'list_connections': api.list_connections, 'create_connection': api.create_connection,
        'test_connection': api.test_connection, 'rotate_token': api.rotate_token, 'delete_connection': api.delete_connection}
    request = RequestFactory().post('/connection?token=private-test-marker', data='{}', content_type='application/json')
    request.jwt_payload = SimpleNamespace(user_id=84, username='operator', is_superuser=False)
    identifiers = (str(uuid4()),) if operation in {'list_connections', 'create_connection'} else (str(uuid4()), str(uuid4()))
    response = endpoints[operation](request, *identifiers)
    assert response.status_code == 400
    assert 'private-test-marker' not in response.content.decode()


@pytest.mark.parametrize('mutation', ['rotate', 'delete'])
@pytest.mark.parametrize('upstream_failure', [False, True])
def test_late_connection_test_cannot_report_old_health_or_escape_error_handling(
    monkeypatch: pytest.MonkeyPatch, mutation: str, upstream_failure: bool,
) -> None:
    """真实轮换或删除发生后，上游回执不能成功覆盖或使失败补偿抛500。"""
    from django.test import RequestFactory
    from types import SimpleNamespace
    from backend.api import _helpers, connections as api
    from backend.dtos import CvatConnectionHealth
    from backend.exceptions import CvatProtocolError
    from backend.services import connections as service

    project = str(uuid4())
    plugin = F.FakePluginService(member_user_ids=(84,))
    monkeypatch.setattr(_helpers, 'plugin_service', lambda: plugin)
    with bind_context(declared_data_host(user_id=84).context()):
        connection = service.create_connection(F.actor(84), project_id=project, command=F.connection_command(), plugin_service=plugin)

        class RacingClient:
            """在实际外部IO边界完成受控本地资源竞争。"""

            def test_connection(self) -> CvatConnectionHealth:
                """替换当前配置后返回旧配置的成功或失败事实。"""
                if mutation == 'rotate':
                    service.rotate_connection_token(F.actor(84), project_id=project, connection_id=connection.id,
                        token='new-test-reference', plugin_service=plugin)
                else:
                    service.delete_connection(F.actor(84), project_id=project, connection_id=connection.id, plugin_service=plugin)
                if upstream_failure:
                    raise CvatProtocolError(code='training_cvat.upstream_status')
                return CvatConnectionHealth(ok=True, name='CVAT', version='old-version')

            def list_formats(self) -> tuple[()]:
                """无模板不影响配置版本竞争的验证。"""
                return ()

        monkeypatch.setattr(service, 'build_client', lambda _config, _plugin: RacingClient())
        request = RequestFactory().post('/connection/test', data='{}', content_type='application/json')
        request.jwt_payload = SimpleNamespace(user_id=84, username='operator', is_superuser=False)
        response = api.test_connection(request, project, connection.id)
        payload = json.loads(response.content)
        assert response.status_code == (502 if upstream_failure else 409)
        assert payload['status'] == 0 and 'health' not in payload.get('data', {})
        remaining = service.list_connections(F.actor(84), project_id=project, plugin_service=plugin)
        assert len(remaining) == (1 if mutation == 'rotate' else 0)
        if remaining:
            assert remaining[0].last_test_status == 'never'
