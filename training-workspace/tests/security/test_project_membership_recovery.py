"""校验项目成员关系对账与删除恢复：分页收敛、畸形结果拒绝与不可用时的撤权收敛。

覆盖：对账包含原生项目而无私有会话且保持幂等键稳定、跨页续跑、目录结果畸形
时在派发前拒绝、SCM provider 不可用时按本轮收敛不派发补偿任务、项目删除事件
只入队重载权威成员关系，以及原生目录不可用时仍撤销本地访问并保留待应用版本。
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost
from src.plugin_sdk.events import PluginEvent
from src.plugin_sdk.errors import PluginUnavailableError


def environment():
    """搭建仅声明 WorkspaceGitBinding 模型的假宿主，返回其数据上下文。"""
    host = FakeHost(plugin_id='training-workspace')
    host.declare_model('WorkspaceGitBinding', fields={'id': 'uuid', 'project_id': 'uuid'},
        operations=('list', 'create'), readable_fields=('id', 'project_id'), writable_fields=('project_id',),
        filters={}, ordering=('id',))
    return host.context().data


def test_reconciliation_includes_native_projects_without_private_sessions_and_keeps_stable_keys(monkeypatch):
    """验证对账覆盖全部原生项目且不依赖私有会话，重复执行产生完全相同的入队参数。"""
    from backend.services import scm_membership as module
    from src.plugin_sdk import time as sdk_time

    monkeypatch.setattr(sdk_time, 'system_now', lambda: datetime(2026, 10, 25, tzinfo=timezone.utc))
    projects = [str(uuid4()), str(uuid4())]
    calls = []
    data = environment()
    data.repository('WorkspaceGitBinding').create(CreateRecord({'project_id': projects[0]}), idempotency_key='binding')

    def provider(operation, payload):
        assert operation == 'project.directory' and payload == {'page': 1}
        return {'page': 1, 'total': 2, 'project_ids': projects}

    plugin = SimpleNamespace(ctx=SimpleNamespace(data=data), host_get_system_audit_user_id=lambda: 7,
        host_call_scm_provider=provider, host_enqueue_task=lambda *args, **kwargs: calls.append((args, kwargs)))
    assert module.scm_membership_reconcile_worker(plugin, {'page': 1}) == {'projects': 2}
    first = list(calls)
    assert [call[0][2]['project_id'] for call in calls] == projects
    calls.clear()
    module.scm_membership_reconcile_worker(plugin, {'page': 1})
    assert calls == first


def test_reconciliation_paginates_native_projects_even_without_local_bindings():
    """验证本地无绑定时仍逐页跑完原生项目目录，并为下一页入队续跑任务。"""
    from backend.services import scm_membership as module

    projects = [str(uuid4()) for _ in range(50)]
    calls = []
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=environment()), host_get_system_audit_user_id=lambda: 7,
        host_call_scm_provider=lambda *_: {'page': 1, 'total': 51, 'project_ids': projects},
        host_enqueue_task=lambda *args, **kwargs: calls.append((args, kwargs)))
    assert module.scm_membership_reconcile_worker(plugin, {'page': 1}) == {'projects': 50}
    assert calls[-1][0] == ('default', module.RECONCILE_TASK_TYPE, {'page': 2})
    assert len(calls) == 51


@pytest.mark.parametrize('response', [
    {'page': 1, 'total': 1, 'project_ids': []},
    {'page': True, 'total': 0, 'project_ids': []},
    {'page': 1, 'total': False, 'project_ids': []},
    {'page': 1, 'total': 1, 'project_ids': ['not-a-project']},
    {'page': 2, 'total': 0, 'project_ids': []},
    {'page': 1, 'total': 0, 'project_ids': [], 'token': 'unexpected'},
])
def test_reconciliation_rejects_malformed_provider_results_before_dispatch(response):
    """验证空页、布尔页码、非 UUID 项目、越界页与意外附加字段的目录结果在派发前被拒。"""
    from backend.services import scm_membership as module

    plugin = SimpleNamespace(ctx=SimpleNamespace(data=environment()), host_get_system_audit_user_id=lambda: 7,
        host_call_scm_provider=lambda *_: response,
        host_enqueue_task=lambda *_args, **_kwargs: pytest.fail('malformed directory must not dispatch'))
    with pytest.raises(ValueError):
        module.scm_membership_reconcile_worker(plugin, {'page': 1})


def test_reconciliation_converges_without_dispatch_when_scm_provider_is_unavailable():
    """默认 SCM provider 缺失时按本轮不可用收敛，不派发任何补偿任务。

    验证返回 unavailable 状态且入队列表为空，避免对未配置环境反复重试。
    """
    from backend.services import scm_membership as module

    data = environment()
    data.repository('WorkspaceGitBinding').create(CreateRecord({'project_id': str(uuid4())}), idempotency_key='binding')
    calls = []

    def provider(_operation, _payload):
        raise PluginUnavailableError('default SCM provider is not configured')

    plugin = SimpleNamespace(ctx=SimpleNamespace(data=data), host_get_system_audit_user_id=lambda: 7,
        host_call_scm_provider=provider, host_enqueue_task=lambda *args, **kwargs: calls.append((args, kwargs)))
    assert module.scm_membership_reconcile_worker(plugin, {'page': 1}) == {'status': 'unavailable'}
    assert calls == []


def test_project_deletion_event_only_enqueues_reloading_of_authoritative_membership(monkeypatch):
    """验证项目删除事件重复投递产生相同入队参数，且载荷不含期望角色。"""
    from backend.services import scm_membership as module

    queued = []
    plugin = SimpleNamespace(host_enqueue_task=lambda *args, **kwargs: queued.append((args, kwargs)))
    monkeypatch.setattr(module, 'get_plugin', lambda _: plugin)
    project_id = str(uuid4())
    event = PluginEvent(name='training.project.deleted', source_plugin='training-core', timestamp=1792886400,
        data={'project_id': project_id, 'name': 'Deleted project', 'approval_id': 'approval-1', 'actor_user_id': 7})
    module.handle_membership_event(event)
    module.handle_membership_event(event)
    assert queued[0] == queued[1]
    assert queued[0][0] == ('default', module.PROJECT_TASK_TYPE, {'project_id': project_id, 'actor_user_id': 7})
    assert 'desired_role' not in queued[0][0][2]


@pytest.mark.parametrize('source,changes', [('another-plugin', {}), ('training-core', {'actor_user_id': True}),
    ('training-core', {'name': None}), ('training-core', {'desired_role': 'removed'})])
def test_project_deletion_event_rejects_spoofing_and_malformed_payloads(monkeypatch, source, changes):
    """验证伪造来源插件、非整数操作者、空名称与自带期望角色的事件均被拒绝且不派发。"""
    from backend.services import scm_membership as module

    monkeypatch.setattr(module, 'get_plugin', lambda _: pytest.fail('invalid event must not dispatch'))
    event = PluginEvent(name='training.project.deleted', source_plugin=source,
        data={'project_id': str(uuid4()), 'name': 'Deleted project', 'approval_id': 'approval-1', 'actor_user_id': 7, **changes})
    with pytest.raises((PermissionError, ValueError)):
        module.handle_membership_event(event)


@pytest.mark.parametrize('failure_kind', ['offline', 'unbound', 'malformed-member'])
def test_deleted_project_revokes_local_access_when_native_directory_is_unavailable(monkeypatch, failure_kind):
    """验证原生目录离线、未绑定或成员畸形时仍撤销本地访问，并保留待应用版本供重试。"""
    from backend.services import scm_membership as module
    from backend.services.code_access_enforcement import WorkspaceCodeAccessEnforcer
    from test_code_access_repository import PROJECT, environment as access_environment

    data, repository, workspace_id = access_environment()
    queued, local = [], []
    terminal = 2**63 - 1

    def api(_plugin, operation, _payload):
        """按操作名返回成员目录或成员期望角色，版本一律为整数上界。"""
        if operation == 'training.project.scm_members':
            return {'project_id': PROJECT, 'membership_version': terminal, 'user_ids': []}
        return {'project_id': PROJECT, 'user_id': 42, 'desired_role': 'removed', 'membership_version': terminal}

    def provider(operation, _payload):
        """按失败类型返回畸形成员、未绑定异常或离线异常。"""
        if operation == 'membership.directory' and failure_kind == 'malformed-member':
            return {'project_id': PROJECT, 'members': [{'user_id': True, 'membership_version': 1}]}
        if failure_kind == 'unbound':
            raise LookupError('unbound')
        raise PluginUnavailableError('offline')

    plugin = SimpleNamespace(ctx=SimpleNamespace(data=data), call_plugin_api=api, host_call_scm_provider=provider,
        host_enqueue_task=lambda *args, **kwargs: queued.append((args, kwargs)))

    def enforce(_plugin, task, *, role, version):
        """用真实执行器施加本地访问控制，并记录能力撤权与工作区停止调用。"""
        WorkspaceCodeAccessEnforcer(repository,
            revoke_capabilities=lambda resource, _version: local.append(('capability', resource)),
            stop_workspace=lambda workspace, _version: local.append(('stop', workspace.workspace_id)),
            scm=provider).apply(project_id=task.project_id, user_id=task.user_id, actor_user_id=task.actor_user_id,
                               role=role, version=version)

    monkeypatch.setattr(module, 'enforce_member_workspace_access', enforce)
    payload = {'project_id': PROJECT, 'actor_user_id': 7}
    if failure_kind == 'unbound':
        assert module.scm_project_membership_worker(plugin, payload) == {'status': 'unbound'}
    else:
        with pytest.raises((PluginUnavailableError, ValueError)):
            module.scm_project_membership_worker(plugin, payload)
    assert len(queued) == 1 and queued[0][0][1] == module.TASK_TYPE
    assert queued[0][0][2]['user_id'] == 42
    with pytest.raises((PluginUnavailableError, LookupError)):
        module.scm_membership_worker(plugin, queued[0][0][2])
    assert local == [('capability', workspace_id), ('stop', workspace_id)]
    fact = repository.workspaces(PROJECT)[0]
    assert fact.access_role == 'removed' and fact.access_version == terminal and fact.applied_version == 0
