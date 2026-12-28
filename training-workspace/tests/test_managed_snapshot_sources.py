from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.plugin_sdk.errors import PluginPermissionError
from src.plugin_sdk.secret_delegation import SecretDelegationLease


def environment(monkeypatch):
    """构建托管快照源的测试环境，配置插件桩和服务依赖"""
    from backend.services import managed_snapshot_sources as service

    snapshot_id, project_id, repository_id, grant_id = (str(uuid4()) for _ in range(4))
    expiry = int(datetime.now(timezone.utc).timestamp()) + 300
    spec = {'snapshot_id': snapshot_id, 'snapshot_version': 1, 'cleanup': False, 'project_id': project_id,
        'repository_id': repository_id, 'actor_user_id': 7, 'expires_at': expiry,
        'namespace': f'project-{project_id}', 'key': f'managed-snapshot-{snapshot_id}',
        'repository_url': 'ssh://git@localhost:443/team/classifier.git'}
    calls, secrets = [], {}
    state = {'value': 'active'}

    def core(_target, api, payload):
        calls.append(('core', api, payload))
        return dict(spec)

    def describe(namespace, key):
        return dict(secrets[(namespace, key)]['description'])

    def claim(namespace, key, value, token, **kwargs):
        description = {'plugin_id': 'training-workspace', 'namespace': namespace, 'key': key,
            'metadata': kwargs['metadata'], 'expires_at': kwargs['expires_at'].isoformat(), 'revoked': False}
        secrets[(namespace, key)] = {'description': description, 'resolved': SimpleNamespace(
            plugin_id='training-workspace', namespace=namespace, key=key, claim_token=token,
            claim_id=str(uuid4()), claim_generation=1, value=value)}

    def provider(operation, payload):
        calls.append(('provider', operation, payload))
        if operation == 'credential.deploy_key.policy':
            return {'project_id': project_id, 'code_repository_id': repository_id,
                'ssh_clone_url': spec['repository_url'], 'ssh_known_hosts': 'pinned-host-key\n'}
        if operation == 'credential.deploy_key.ensure':
            material = next(iter(secrets.values()))['description']['metadata']
            return {'grant_id': grant_id, 'code_repository_id': repository_id, 'consumer_resource_id': snapshot_id,
                'purpose': 'code_snapshot', 'access': 'read', 'state': 'active', 'fingerprint': material['fingerprint'],
                'ssh_known_hosts': 'pinned-host-key\n'}
        if operation == 'credential.deploy_key.status':
            return {'grant_id': grant_id, 'code_repository_id': repository_id, 'consumer_resource_id': snapshot_id,
                'purpose': 'code_snapshot', 'access': 'read', 'state': state['value'], 'fingerprint': 'SHA256:public',
                'ssh_known_hosts': 'pinned-host-key\n'}
        if operation == 'credential.deploy_key.revoke':
            state['value'] = 'revoking'
            return {'grant_id': grant_id, 'code_repository_id': repository_id, 'consumer_resource_id': snapshot_id,
                'purpose': 'code_snapshot', 'access': 'read', 'state': state['value'], 'fingerprint': 'SHA256:public',
                'ssh_known_hosts': 'pinned-host-key\n'}
        raise AssertionError(operation)

    def delegate(**kwargs):
        calls.append(('delegation', kwargs))
        return SecretDelegationLease('opaque-token', 'training-workspace', 'training-core',
            kwargs['target_namespace'], kwargs['target_key'], kwargs['purpose'], kwargs['expires_at'])

    def delete(namespace, key, *_args):
        secrets.pop((namespace, key), None)
        return {'deleted': True, 'replayed': False, 'stale': False}

    plugin = SimpleNamespace(call_plugin_api=core, host_call_scm_provider=provider,
        host_describe_secret=describe, host_claim_secret=claim,
        host_resolve_secret=lambda namespace, key: secrets[(namespace, key)]['resolved'],
        host_issue_secret_delegation=delegate, host_delete_claimed_secret=delete)
    monkeypatch.setattr(service, 'get_plugin', lambda _name: plugin)
    monkeypatch.setattr(service, 'get_caller_plugin_id', lambda: 'training-core')
    monkeypatch.setattr(service, 'get_actor_user_id', lambda default=None: 7)
    monkeypatch.setattr(service, 'get_invocation_delegation_id', lambda: 'host-verified-id')
    monkeypatch.setattr(service, 'get_invocation_project_ids', lambda: (project_id,))
    payload = {'snapshot_id': snapshot_id, 'snapshot_version': 1, 'cleanup': False}
    return service, spec, payload, calls, secrets, state, plugin


def test_prepare_uses_existing_provider_and_replays_without_a_workspace(monkeypatch):
    """验证准备使用现有提供方且重放时无工作区"""
    service, spec, payload, calls, secrets, _, _ = environment(monkeypatch)
    first = service.public_call(payload, cleanup_source=False)
    source_value = next(iter(secrets.values()))['resolved'].value
    second = service.public_call(payload, cleanup_source=False)
    assert first == second
    assert first['expires_at'] == spec['expires_at']
    assert source_value == next(iter(secrets.values()))['resolved'].value
    assert first['delegation'] == 'opaque-token'
    assert 'private_key' not in first and 'known_hosts' not in first
    key_calls = [call[2] for call in calls if call[0] == 'provider' and call[1] == 'credential.deploy_key.ensure']
    assert len(key_calls) == 2
    assert key_calls[0]['access'] == 'read' and key_calls[0]['expires_at'] == spec['expires_at']
    assert key_calls[0]['consumer_resource_id'] == spec['snapshot_id']
    assert all('workspace_id' not in call for call in key_calls)
    assert [call[1]['retain_source'] for call in calls if call[0] == 'delegation'] == [True, True]


@pytest.mark.parametrize('changed', ['caller', 'actor', 'scope', 'delegation'])
def test_prepare_rejects_untrusted_caller_identity_before_provider_io(monkeypatch, changed):
    """验证准备在提供方 IO 前拒绝不可信调用方身份"""
    service, _, payload, calls, secrets, _, _ = environment(monkeypatch)
    if changed == 'caller':
        monkeypatch.setattr(service, 'get_caller_plugin_id', lambda: 'other-plugin')
    elif changed == 'actor':
        monkeypatch.setattr(service, 'get_actor_user_id', lambda default=None: 8)
    elif changed == 'scope':
        monkeypatch.setattr(service, 'get_invocation_project_ids', lambda: ())
    else:
        monkeypatch.setattr(service, 'get_invocation_delegation_id', lambda: '')
    with pytest.raises(PluginPermissionError):
        service.public_call(payload, cleanup_source=False)
    assert not [call for call in calls if call[0] == 'provider']
    assert secrets == {}


def test_cleanup_waits_for_native_revocation_and_does_not_need_a_live_user(monkeypatch):
    """验证清理等待原生撤销且不需要活动用户"""
    service, spec, payload, _, secrets, state, _ = environment(monkeypatch)
    service.public_call(payload, cleanup_source=False)
    spec.update(cleanup=True, snapshot_version=0)
    payload.update(cleanup=True, snapshot_version=0)
    monkeypatch.setattr(service, 'get_actor_user_id', lambda default=None: None)
    monkeypatch.setattr(service, 'get_invocation_delegation_id', lambda: '')
    assert service.public_call(payload, cleanup_source=True)['revoked'] is False
    assert secrets == {} and state['value'] == 'revoking'
    state['value'] = 'revoked'
    assert service.public_call(payload, cleanup_source=True)['revoked'] is True


@pytest.mark.parametrize('receipt', [
    {'deleted': False, 'replayed': False, 'stale': False},
    {'deleted': 1, 'replayed': False, 'stale': False},
    {'deleted': True, 'replayed': True, 'stale': False},
    {'deleted': False, 'replayed': False, 'stale': True},
])
def test_source_delete_failure_does_not_skip_native_key_revocation(monkeypatch, receipt):
    """验证源删除失败不跳过原生密钥撤销"""
    from src.plugin_sdk.errors import PluginValidationError

    service, spec, payload, calls, _, state, plugin = environment(monkeypatch)
    service.public_call(payload, cleanup_source=False)
    spec.update(cleanup=True, snapshot_version=0)
    payload.update(cleanup=True, snapshot_version=0)
    plugin.host_delete_claimed_secret = lambda *_args: receipt
    with pytest.raises(PluginValidationError):
        service.public_call(payload, cleanup_source=True)
    assert state['value'] == 'revoking'
    assert [call for call in calls if call[0] == 'provider' and call[1] == 'credential.deploy_key.revoke']


def test_native_cleanup_failure_does_not_leave_the_source_secret_active(monkeypatch):
    """验证原生清理失败不使源密钥保持活动"""
    service, spec, payload, _, secrets, _, plugin = environment(monkeypatch)
    service.public_call(payload, cleanup_source=False)
    spec.update(cleanup=True, snapshot_version=0)
    payload.update(cleanup=True, snapshot_version=0)

    def unavailable(*_args):
        raise RuntimeError('provider unavailable')

    plugin.host_call_scm_provider = unavailable
    with pytest.raises(RuntimeError, match='provider unavailable'):
        service.public_call(payload, cleanup_source=True)
    assert secrets == {}


def test_cleanup_rejects_an_invalid_native_grant_identity(monkeypatch):
    """验证清理拒绝无效的原生授权身份"""
    from src.plugin_sdk.errors import PluginValidationError

    service, spec, payload, calls, _, _, plugin = environment(monkeypatch)
    service.public_call(payload, cleanup_source=False)
    spec.update(cleanup=True, snapshot_version=0)
    payload.update(cleanup=True, snapshot_version=0)
    provider = plugin.host_call_scm_provider

    def invalid_grant(operation, request):
        response = provider(operation, request)
        if operation == 'credential.deploy_key.status':
            response['grant_id'] = '../foreign'
        return response

    plugin.host_call_scm_provider = invalid_grant
    with pytest.raises(PluginValidationError):
        service.public_call(payload, cleanup_source=True)
    assert not [call for call in calls if call[0] == 'provider' and call[1] == 'credential.deploy_key.revoke']
