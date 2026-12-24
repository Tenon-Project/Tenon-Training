import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.test import RequestFactory

from test_managed_repository_access import plugin as actor_plugin
from test_managed_repository_requests import environment, request


def setup(monkeypatch):
    from backend.api import managed_repositories as api
    from backend.dtos import ActorContext
    from backend.services import managed_repositories as service

    host, repository, project_id = environment()
    bound = actor_plugin(host, 7)
    bound.plugin_id = 'training-core'
    tasks = []
    bound.host_enqueue_task = lambda *args, **kwargs: tasks.append((args, kwargs))
    def provider(operation, payload):
        assert operation == 'repository.capabilities' and payload == {'project_id': project_id}
        return {'project_id': project_id, 'available': True}
    bound.host_call_scm_provider = provider
    monkeypatch.setattr(service, '_require_plugin', lambda: bound)
    monkeypatch.setattr(api.H, 'require_actor', lambda _request: ActorContext(7, '', False))
    monkeypatch.setattr('backend.services.managed_repository_access.get_actor_user_id', lambda default=None: 7)
    monkeypatch.setattr('backend.services.managed_repository_access.get_invocation_project_ids', lambda: (project_id,))
    return api, host, repository, project_id, tasks, bound


def test_automatic_operation_can_be_read_through_the_api(monkeypatch):
    api, _, repository, project_id, tasks, _ = setup(monkeypatch)
    operation, _ = repository.request(request(project_id))
    value = operation.public()
    assert api.capabilities(RequestFactory().get('/'), project_id).status_code == 200
    detail = api.detail(RequestFactory().get('/'), project_id, operation.id)
    assert detail.status_code == 200 and json.loads(detail.content)['data'] == value
    listing = api.operations(RequestFactory().get('/?page=1'), project_id)
    assert listing.status_code == 200 and json.loads(listing.content)['data']['list'] == [value]
    assert api.detail(RequestFactory().get('/'), project_id, str(uuid4())).status_code == 404
    assert repository.get(value['id']).state == 'queued'
    assert 'requested_by_user_id' not in value and 'remote_json' not in value
    assert tasks == []


def test_capabilities_rejects_unknown_query_without_writes(monkeypatch):
    api, host, _, project_id, tasks, _ = setup(monkeypatch)
    result = api.capabilities(RequestFactory().get('/?name=classifier'), project_id)
    assert result.status_code == 400
    assert json.loads(result.content)['status'] == 0
    assert not host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows
    assert tasks == []


@pytest.mark.parametrize('query', ['?page=0', '?page=true', '?page=1&page=1', '?page=10001', '?page=01', '?page=1&actor_user_id=1'])
def test_request_list_rejects_unknown_duplicate_or_invalid_queries(monkeypatch, query):
    api, _, _, project_id, _, _ = setup(monkeypatch)
    assert api.operations(RequestFactory().get('/' + query), project_id).status_code == 400


def test_viewer_cannot_retry_even_with_global_project_admin_permission(monkeypatch):
    from backend.dtos import ActorContext
    from src.plugin_sdk.data import CreateRecord

    api, host, repository, project_id, tasks, bound = setup(monkeypatch)
    operation, _ = repository.request(request(project_id))
    host.context().data.repository('ProjectMember').create(CreateRecord({'project_id': project_id,
        'user_id': 8, 'role': 'viewer'}), idempotency_key='viewer')
    bound.ctx.users = actor_plugin(host, 8).ctx.users
    monkeypatch.setattr(api.H, 'require_actor', lambda _request: ActorContext(8, '', True))
    monkeypatch.setattr('backend.services.managed_repository_access.get_actor_user_id', lambda default=None: 8)
    body = {'expected_version': operation.version}
    retry = RequestFactory().post('/', data=json.dumps(body), content_type='application/json')
    retry.data = body
    assert api.retry(retry, project_id, operation.id).status_code == 403
    assert api.operations(RequestFactory().get('/'), project_id).status_code == 200
    assert tasks == []


def test_foreign_project_operation_is_not_readable_or_retryable(monkeypatch):
    from src.plugin_sdk.data import CreateRecord
    api, host, repository, project_id, tasks, _ = setup(monkeypatch)
    other = host.context().data.repository('Project').create(CreateRecord({'name': 'Other',
        'owner_user_id': 7, 'budget_source_user_id': 7, 'created_by_id': 7}), idempotency_key='other')
    operation, _ = repository.request(request(other.key.id))
    assert api.detail(RequestFactory().get('/'), project_id, operation.id).status_code == 404
    retry = RequestFactory().post('/', data=json.dumps({'expected_version': operation.version}), content_type='application/json')
    retry.data = {'expected_version': operation.version}
    assert api.retry(retry, project_id, operation.id).status_code == 404
    assert repository.get(operation.id) == operation and tasks == []
