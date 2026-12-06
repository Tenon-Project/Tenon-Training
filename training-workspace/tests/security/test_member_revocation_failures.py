from dataclasses import replace
from types import SimpleNamespace

import pytest

from src.plugin_sdk.errors import PluginUnavailableError

from test_code_access_repository import PROJECT, REPOSITORY, environment


def key_receipt(operation, value):
    return {
        'grant_id': REPOSITORY, 'code_repository_id': REPOSITORY,
        'consumer_resource_id': value['consumer_resource_id'], 'purpose': value['purpose'],
        'access': 'write' if value['purpose'] == 'interactive_git' else 'read',
        'fingerprint': 'SHA256:public-key', 'ssh_known_hosts': 'host public-key',
        'state': 'active' if operation.endswith('status') else 'revoking',
    }


@pytest.mark.parametrize('failed_step', ['capability', 'stop', 'interactive-status', 'interactive-revoke', 'snapshot-status'])
def test_revocation_attempts_every_boundary_and_preserves_pending_policy_for_retry(failed_step):
    from backend.services.code_access_enforcement import WorkspaceCodeAccessEnforcer

    _, repository, workspace_id = environment()
    calls = []

    def local(step, *_args):
        calls.append(step)
        if step == failed_step:
            raise PluginUnavailableError('unavailable')

    def scm(operation, value):
        prefix = 'interactive' if value['purpose'] == 'interactive_git' else 'snapshot'
        step = prefix + '-' + operation.rsplit('.', 1)[-1]
        calls.append(step)
        if step == failed_step:
            raise PluginUnavailableError('unavailable')
        return key_receipt(operation, value)

    service = WorkspaceCodeAccessEnforcer(repository, revoke_capabilities=lambda *args: local('capability', *args),
        stop_workspace=lambda *args: local('stop', *args), scm=scm)
    with pytest.raises(PluginUnavailableError):
        service.apply(project_id=PROJECT, user_id=42, actor_user_id=7, role='read', version=2)
    assert calls[:2] == ['capability', 'stop']
    assert 'interactive-status' in calls and 'snapshot-status' in calls
    if failed_step != 'snapshot-status':
        assert 'snapshot-revoke' in calls
    pending = repository.workspaces(PROJECT, user_id=42)[0]
    assert pending.access_role == 'read' and pending.access_version == 2 and pending.applied_version == 0
    assert repository.pending_users(PROJECT, 2) == {42}

    recovered = WorkspaceCodeAccessEnforcer(repository, revoke_capabilities=lambda *_: None,
        stop_workspace=lambda *_: None, scm=key_receipt)
    assert recovered.apply(project_id=PROJECT, user_id=42, actor_user_id=7, role='read', version=2) == 1
    assert repository.workspaces(PROJECT)[0].applied_version == 2
    assert repository.binding(workspace_id, PROJECT).fields['deploy_key_state'] == 'revoking'


def test_one_workspace_failure_does_not_skip_later_workspaces():
    from backend.services.code_access_enforcement import WorkspaceCodeAccessEnforcer

    _, source, _ = environment()
    first = source.workspaces(PROJECT)[0]
    second = replace(first, workspace_id=REPOSITORY)
    visited = []
    repository = SimpleNamespace(
        workspaces=lambda *_args, **_kwargs: (first, second),
        begin=lambda original, **_kwargs: original,
        binding=lambda *_args: SimpleNamespace(fields={'code_repository_id': REPOSITORY, 'deploy_key_state': 'active'}),
        complete=lambda *_args, **_kwargs: None,
    )

    def revoke(workspace_id, _version):
        visited.append(('capability', workspace_id))
        if workspace_id == first.workspace_id:
            raise PluginUnavailableError('unavailable')

    service = WorkspaceCodeAccessEnforcer(repository, revoke_capabilities=revoke,
        stop_workspace=lambda workspace, _version: visited.append(('stop', workspace.workspace_id)), scm=key_receipt)
    with pytest.raises(PluginUnavailableError):
        service.apply(project_id=PROJECT, user_id=42, actor_user_id=7, role='removed', version=2)
    assert visited == [('capability', first.workspace_id), ('stop', first.workspace_id),
                       ('capability', second.workspace_id), ('stop', second.workspace_id)]


@pytest.mark.parametrize('provider_failure', ['offline', 'invalid-receipt', 'unbound'])
def test_failed_scm_sync_reloads_current_policy_before_local_enforcement(monkeypatch, provider_failure):
    from backend.services import scm_membership as module

    snapshots = iter((('read', 2), ('write', 3)))
    enforced = []

    def snapshot(*_args):
        role, version = next(snapshots)
        return {'project_id': PROJECT, 'user_id': 42, 'desired_role': role, 'membership_version': version}

    def provider(*_args):
        if provider_failure == 'offline':
            raise PluginUnavailableError('unavailable')
        if provider_failure == 'unbound':
            raise LookupError('unbound')
        return {'project_id': PROJECT}

    monkeypatch.setattr(module, 'enforce_member_workspace_access', lambda _plugin, _task, **kwargs: enforced.append(kwargs))
    plugin = SimpleNamespace(call_plugin_api=snapshot, host_call_scm_provider=provider)
    payload = {'project_id': PROJECT, 'user_id': 42, 'actor_user_id': 7}
    if provider_failure == 'unbound':
        assert module.scm_membership_worker(plugin, payload) == {'status': 'unbound'}
    else:
        with pytest.raises((PluginUnavailableError, ValueError)):
            module.scm_membership_worker(plugin, payload)
    assert enforced == [{'role': 'write', 'version': 3}]


def test_newer_native_policy_does_not_apply_a_stale_local_revocation(monkeypatch):
    from backend.services import scm_membership as module

    monkeypatch.setattr(module, 'enforce_member_workspace_access', lambda *_args, **_kwargs: pytest.fail('stale policy'))
    plugin = SimpleNamespace(
        call_plugin_api=lambda *_args: {'project_id': PROJECT, 'user_id': 42, 'desired_role': 'read', 'membership_version': 2},
        host_call_scm_provider=lambda *_args: {'project_id': PROJECT, 'user_id': 42, 'membership_version': 3, 'ignored': True},
    )
    assert module.scm_membership_worker(plugin, {'project_id': PROJECT, 'user_id': 42, 'actor_user_id': 7}) == {'status': 'ignored'}
