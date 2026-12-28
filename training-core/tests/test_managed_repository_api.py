"""托管代码仓库 HTTP API 测试，覆盖读取、查询校验与跨项目隔离。"""
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.test import RequestFactory

from test_managed_repository_access import plugin as actor_plugin
from test_managed_repository_requests import environment, request


def setup(monkeypatch):
    """搭建托管仓库 API 环境，打桩身份解析与 SCM 提供方。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。

    Returns:
        tuple: 依次为 API 模块、宿主替身、仓库替身、项目 ID、任务记录列表与绑定插件。
    """
    from backend.api import managed_repositories as api
    from backend.dtos import ActorContext
    from backend.services import managed_repositories as service

    host, repository, project_id = environment()
    bound = actor_plugin(host, 7)
    bound.plugin_id = 'training-core'
    tasks = []
    bound.host_enqueue_task = lambda *args, **kwargs: tasks.append((args, kwargs))
    def provider(operation, payload):
        """校验能力探测的参数并返回可用标记。

        Args:
            operation:  SCM 提供方操作名。
            payload: 调用载荷。

        Returns:
            dict: 含项目 ID 与 available 标记的结果。
        """
        assert operation == 'repository.capabilities' and payload == {'project_id': project_id}
        return {'project_id': project_id, 'available': True}
    bound.host_call_scm_provider = provider
    monkeypatch.setattr(service, '_require_plugin', lambda: bound)
    monkeypatch.setattr(api.H, 'require_actor', lambda _request: ActorContext(7, '', False))
    monkeypatch.setattr('backend.services.managed_repository_access.get_actor_user_id', lambda default=None: 7)
    monkeypatch.setattr('backend.services.managed_repository_access.get_invocation_project_ids', lambda: (project_id,))
    return api, host, repository, project_id, tasks, bound


def test_automatic_operation_can_be_read_through_the_api(monkeypatch):
    """自动操作可经能力/详情/列表接口读取，且不泄漏内部字段或触发任务。"""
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
    """能力接口拒绝未知查询参数，且不产生任何写库或入队副作用。"""
    api, host, _, project_id, tasks, _ = setup(monkeypatch)
    result = api.capabilities(RequestFactory().get('/?name=classifier'), project_id)
    assert result.status_code == 400
    assert json.loads(result.content)['status'] == 0
    assert not host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows
    assert tasks == []


@pytest.mark.parametrize('query', ['?page=0', '?page=true', '?page=1&page=1', '?page=10001', '?page=01', '?page=1&actor_user_id=1'])
def test_request_list_rejects_unknown_duplicate_or_invalid_queries(monkeypatch, query):
    """列表接口拒绝未知、重复、非法与越界及夹带身份字段的查询参数。"""
    api, _, _, project_id, _, _ = setup(monkeypatch)
    assert api.operations(RequestFactory().get('/' + query), project_id).status_code == 400


def test_viewer_cannot_retry_even_with_global_project_admin_permission(monkeypatch):
    """只读成员即便持全局管理权限也不能重试操作，但列表仍可读。"""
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
    """其他项目的操作既读不到也重试不了，统一返回 404 且无副作用。"""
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
