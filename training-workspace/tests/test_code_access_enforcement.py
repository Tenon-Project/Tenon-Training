from dataclasses import replace
from types import SimpleNamespace

import pytest



PROJECT = '123e4567-e89b-12d3-a456-426614174000'
WORKSPACE = '11111111-1111-4111-8111-111111111111'
REPOSITORY = '22222222-2222-4222-8222-222222222222'


def fact(role='write', version=1):
    from backend.repositories.code_access import WorkspaceCodeAccess
    return WorkspaceCodeAccess(WORKSPACE, PROJECT, 42, 'running', 8, version, role, version)


def test_read_only_access_revokes_keys_and_stops_without_deleting_data():
    from backend.services.code_access_enforcement import WorkspaceCodeAccessEnforcer
    calls = []
    repo = SimpleNamespace(workspaces=lambda *_args, **_kwargs: (fact(),), begin=lambda original, **kwargs: replace(original, access_role=kwargs['role'], access_version=kwargs['version']),
        binding=lambda *_args: SimpleNamespace(fields={'code_repository_id': REPOSITORY, 'deploy_key_state': 'active'}),
        complete=lambda *args, **kwargs: calls.append(('complete', kwargs)))
    def scm(operation, value):
        calls.append((operation, value))
        return {'grant_id': WORKSPACE, 'code_repository_id': REPOSITORY, 'consumer_resource_id': WORKSPACE,
                'purpose': value['purpose'], 'access': 'write' if value['purpose'] == 'interactive_git' else 'read',
                'fingerprint': 'SHA256:public-key', 'ssh_known_hosts': 'host public-key', 'state': 'active' if operation.endswith('status') else 'revoking'}
    service = WorkspaceCodeAccessEnforcer(repo, revoke_capabilities=lambda *args: calls.append(('capability', args)),
        stop_workspace=lambda *args: calls.append(('stop', args)), scm=scm)
    assert service.apply(project_id=PROJECT, user_id=42, actor_user_id=7, role='read', version=2) == 1
    revocations = [value for operation, value in calls if operation == 'credential.deploy_key.revoke']
    assert len(revocations) == 2
    assert all(value['membership_user_id'] == 42 and value['membership_version'] == 2 and value['membership_action'] == 'revoke' for value in revocations)
    assert any(operation == 'stop' for operation, _ in calls)
    assert calls[-1] == ('complete', {'role': 'read', 'version': 2, 'key_state': 'revoking'})


def test_restoring_write_access_rotates_keys_without_automatically_starting():
    from backend.services.code_access_enforcement import WorkspaceCodeAccessEnforcer
    actions = []
    repo = SimpleNamespace(workspaces=lambda *_args, **_kwargs: (fact('read'),), begin=lambda original, **kwargs: replace(original, access_role=kwargs['role'], access_version=kwargs['version']),
        binding=lambda *_args: SimpleNamespace(fields={'code_repository_id': REPOSITORY, 'deploy_key_state': 'revoking'}), complete=lambda *args, **kwargs: actions.append(('complete', kwargs)))
    def scm(operation, value):
        actions.append((operation, value))
        return {'grant_id': WORKSPACE, 'code_repository_id': REPOSITORY, 'consumer_resource_id': WORKSPACE, 'purpose': value['purpose'],
                'access': 'write' if value['purpose'] == 'interactive_git' else 'read', 'fingerprint': 'SHA256:key', 'ssh_known_hosts': 'host key', 'state': 'revoking'}
    service = WorkspaceCodeAccessEnforcer(repo, revoke_capabilities=lambda *_args: actions.append(('capability', {})), stop_workspace=lambda *_args: actions.append(('stop', {})), scm=scm)
    service.apply(project_id=PROJECT, user_id=42, actor_user_id=7, role='write', version=2)
    assert actions[-1][1]['key_state'] == 'pending'
    assert all(value['membership_action'] == 'rotate' for operation, value in actions if operation == 'credential.deploy_key.revoke')
    assert not any(operation == 'start' for operation, _ in actions)


def test_old_permission_task_has_no_side_effects_after_a_newer_policy():
    from backend.services.code_access_enforcement import WorkspaceCodeAccessEnforcer
    repo = SimpleNamespace(workspaces=lambda *_args, **_kwargs: (fact('write', 3),), begin=lambda *_args, **_kwargs: None)
    def unexpected(*_args):
        pytest.fail('a superseded policy must not revoke or stop')
    service = WorkspaceCodeAccessEnforcer(repo, revoke_capabilities=unexpected, stop_workspace=unexpected, scm=unexpected)
    assert service.apply(project_id=PROJECT, user_id=42, actor_user_id=7, role='read', version=2) == 0


def test_unavailable_provider_is_not_treated_as_a_missing_key():
    from backend.services.code_access_enforcement import WorkspaceCodeAccessEnforcer
    from src.plugin_sdk.errors import PluginUnavailableError
    repo = SimpleNamespace(workspaces=lambda *_args, **_kwargs: (fact(),), begin=lambda original, **_kwargs: original,
                           binding=lambda *_args: SimpleNamespace(fields={'code_repository_id': REPOSITORY, 'deploy_key_state': 'active'}))
    def unavailable(*_args):
        raise PluginUnavailableError('provider offline')
    with pytest.raises(PluginUnavailableError):
        WorkspaceCodeAccessEnforcer(repo, revoke_capabilities=lambda *_args: None, stop_workspace=lambda *_args: None, scm=unavailable).apply(
            project_id=PROJECT, user_id=42, actor_user_id=7, role='read', version=2)
