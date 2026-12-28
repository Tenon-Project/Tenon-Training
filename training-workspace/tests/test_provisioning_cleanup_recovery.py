from types import SimpleNamespace
from uuid import uuid4

import pytest


def _environment(revoke):
    """构建部署密钥清理的测试环境，配置撤销回调"""
    from backend.services.runtime_operations import WorkspaceRuntimeOperationService
    workspace_id, project_id, repository_id, operation_id = (str(uuid4()) for _ in range(4))
    git = {'code_repository_id': repository_id, 'deploy_key_state': 'pending', 'repository_version': 1,
        'interactive_public_key': 'ssh-ed25519 interactive', 'snapshot_public_key': 'ssh-ed25519 snapshot'}
    deleted, requests = [], []

    def call(value):
        requests.append(value)
        return revoke(value)

    instance = SimpleNamespace(_repository=SimpleNamespace(begin_git_key_cleanup=lambda _workspace: git),
        _revoke_deploy_key=call, _delete_secret=lambda namespace, key: deleted.append((namespace, key)) or True)
    workspace = {'id': workspace_id, 'project_id': project_id}
    operation = {'id': operation_id, 'actor_user_id': 7}
    return lambda: WorkspaceRuntimeOperationService._delete_deploy_keys(instance, workspace, operation), git, deleted, requests


def _receipt(request, state='revoked'):
    """构建撤销回执的测试数据"""
    return {'grant_id': str(uuid4()), 'code_repository_id': request['code_repository_id'],
        'consumer_resource_id': request['consumer_resource_id'], 'purpose': request['purpose'],
        'access': request['access'], 'fingerprint': 'SHA256:public', 'state': state, 'ssh_known_hosts': 'pinned-host-key'}


def test_pending_partial_creation_sends_saved_public_identity_and_deletes_all_material():
    """验证待处理部分创建发送已保存公钥身份并删除全部材料"""
    run, git, deleted, requests = _environment(_receipt)
    run()
    assert len(deleted) == 3
    assert [request['public_key'] for request in requests] == [git['interactive_public_key'], git['snapshot_public_key']]
    assert [request['access'] for request in requests] == ['write', 'read']


def test_local_not_found_is_not_a_native_absence_proof():
    """验证本地未找到不作为原生缺席证明"""
    from src.plugin_sdk.errors import PluginNotFoundError

    def missing(_request):
        raise PluginNotFoundError('no local row', code='scm.deploy_key_not_found')

    run, _, deleted, requests = _environment(missing)
    with pytest.raises(PluginNotFoundError):
        run()
    assert len(requests) == 2 and len(deleted) == 3


def test_native_recovery_pending_is_not_reported_as_completed():
    """验证原生恢复待处理状态不报告为已完成"""
    from src.plugin_sdk.errors import PluginConflictError, PluginError

    run, _, deleted, requests = _environment(lambda request: _receipt(request, 'revoking'))
    with pytest.raises(PluginConflictError) as excinfo:
        run()
    # 吊销 pending 是瞬态 in-progress：不能静默报完成，也不应是终态冲突，
    # 而是可重试错误，让 worker 退避重试直至吊销落地。
    error = excinfo.value
    assert isinstance(error, PluginError)
    assert error.retryable is True
    assert error.retry_after == 2
    assert "revocation is pending" in str(error)
    assert len(requests) == 2 and len(deleted) == 3
