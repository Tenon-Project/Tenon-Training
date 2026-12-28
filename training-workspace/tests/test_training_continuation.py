from types import SimpleNamespace
from uuid import uuid4

import pytest
from src.plugin_sdk.errors import PluginPermissionError, PluginUnavailableError

from test_v3_training_submission import _host, _seed


def environment():
    """构建训练续作服务的测试环境"""
    from backend.services.training_continuation import WorkspaceTrainingContinuation

    host = _host()
    workspace_id, operation_id, project_id, repository_id = _seed(host)
    operation = host.gateway.declared_v3_models['WorkspaceOperation'].rows[0]
    operation['state'] = 'running'
    issued, called = [], []

    def issue(**kwargs):
        issued.append(kwargs)
        return SimpleNamespace(reference='unit-invocation-reference')

    plugin = SimpleNamespace(ctx=SimpleNamespace(data=host.context().data), host_issue_invocation_delegation=issue,
        call_plugin_api_delegated=lambda *args, **kwargs: called.append((args, kwargs)) or {'ok': True})
    continuation = WorkspaceTrainingContinuation(plugin, operation_id=operation_id, workspace_id=workspace_id)
    request = {'repository_id': repository_id, 'ref': 'a' * 40, 'credential_delegation': 'unit-secret-delegation',
        'credential_delegation_key': f'workspace-snapshot-{operation_id}'}
    return host, plugin, continuation, request, issued, called, workspace_id, operation_id, project_id


def actor(**changes):
    """构建操作者上下文的测试数据"""
    return {'user_id': 7, 'username': 'user-7', 'is_superuser': False, **changes}


def test_snapshot_continuation_uses_fixed_api_actor_project_and_persisted_operation_purpose():
    """验证快照续作使用固定 API、操作者、项目和持久化操作目的"""
    _, _, continuation, request, issued, called, _, operation_id, project_id = environment()
    assert continuation.create_snapshot(actor(), **request) == {'ok': True}
    assert issued[0]['caller_plugin_id'] == 'training-workspace'
    assert issued[0]['target_plugin_id'] == 'training-core'
    assert issued[0]['api_name'] == 'training.code_snapshot.create'
    assert issued[0]['final_user_id'] == 7 and issued[0]['project_ids'] == (project_id,)
    assert operation_id in issued[0]['purpose']
    assert called[0][0][4] == actor()
    assert called[0][1] == request


@pytest.mark.parametrize('change', [{'user_id': 8}, {'is_superuser': True}, {'user_id': True}, {'service_caller_plugin_id': 'training-scheduler'}])
def test_actor_substitution_is_rejected_before_delegation(change):
    """验证操作者替换在委托前被拒绝"""
    _, _, continuation, request, issued, called, *_ = environment()
    with pytest.raises(PluginPermissionError):
        continuation.create_snapshot(actor(**change), **request)
    assert issued == called == []


def test_snapshot_and_workspace_scope_cannot_be_replaced():
    """验证快照和工作区范围不能被替换"""
    host, _, continuation, request, issued, called, *_ = environment()
    with pytest.raises(PluginPermissionError):
        continuation.create_snapshot(actor(), **{**request, 'repository_id': str(uuid4())})
    with pytest.raises(PluginPermissionError):
        continuation.get_snapshot(actor(), str(uuid4()))
    host.gateway.declared_v3_models['Workspace'].rows[0]['owner_user_id'] = 8
    with pytest.raises(PluginPermissionError):
        continuation.create_snapshot(actor(), **request)
    assert issued == called == []


def test_cancellation_after_issuing_lease_prevents_the_core_call():
    """验证签发租约后取消阻止核心调用"""
    host, plugin, continuation, request, _, called, *_ = environment()

    def cancel(**_kwargs):
        host.gateway.declared_v3_models['WorkspaceOperation'].rows[0]['state'] = 'cancelled'
        return SimpleNamespace(reference='unit-invocation-reference')

    plugin.host_issue_invocation_delegation = cancel
    with pytest.raises(PluginPermissionError):
        continuation.create_snapshot(actor(), **request)
    assert called == []


def test_ready_submission_cannot_replace_configuration_or_snapshot():
    """验证就绪提交不能替换配置或快照"""
    host, _, continuation, _, issued, called, workspace_id, _, project_id = environment()
    snapshot_id = str(uuid4())
    operation = host.gateway.declared_v3_models['WorkspaceOperation'].rows[0]
    operation['result_json']['snapshot_id'] = snapshot_id
    options = operation['request_json']['options']
    config = {**options['config'], 'code_snapshot_id': snapshot_id, 'idempotency_key': 'workspace-training-submit:' + 'a' * 64}
    value = {'project_id': project_id, 'workspace_id': workspace_id, 'experiment_id': options['experiment_id'],
        'name': options['name'], 'priority': options['priority'], 'submitted_via': 'human', 'config': config}
    with pytest.raises(PluginPermissionError):
        continuation.submit_job(actor(), {**value, 'config': {**config, 'entrypoint': 'other.py'}})
    assert issued == called == []
    continuation.submit_job(actor(), value)
    assert issued[0]['api_name'] == 'training.job.submit'


@pytest.mark.parametrize('failure', [PluginPermissionError(), PluginUnavailableError()])
def test_nonretryable_snapshot_rejection_finishes_but_transient_outage_preserves_operation(failure):
    """验证不可重试快照拒绝完成但瞬时故障保留操作"""
    from backend.repositories import WorkspaceTrainingSubmissionRepository
    from backend.services.training_submission import WorkspaceTrainingSubmissionService

    host = _host()
    workspace_id, operation_id, _, _ = _seed(host)

    def rejected(*_args):
        raise failure

    service = WorkspaceTrainingSubmissionService(WorkspaceTrainingSubmissionRepository(host.context().data),
        create_snapshot=rejected, get_snapshot=lambda *_args: None, submit_job=lambda *_args: pytest.fail('must not submit'))
    task = {'operation_id': operation_id, 'workspace_id': workspace_id, 'attempt': 0}
    if failure.retryable:
        with pytest.raises(PluginUnavailableError):
            service.process(task)
        assert host.gateway.declared_v3_models['WorkspaceOperation'].rows[0]['state'] == 'running'
    else:
        assert service.process(task)['state'] == 'failed'
