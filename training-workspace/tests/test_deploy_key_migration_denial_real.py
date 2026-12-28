from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.plugin_sdk.data import DataClient
from test_v3_lifecycle import _create_payload
from test_v3_lifecycle_real_host import _Gateway
from test_v3_provisioning import _key_store

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


@pytest.fixture
def migration(workspace_database):
    """构建迁移测试夹具，提供配置好的 WorkspaceProvisioningService 实例"""
    from backend.repositories import WorkspaceLifecycleRepository, WorkspaceProvisioningRepository
    from backend.services.lifecycle import WorkspaceLifecycleService
    from backend.services.provisioning import WorkspaceProvisioningService
    from backend.services.code_access import require_code_access

    data = DataClient(_Gateway())
    lifecycle = WorkspaceLifecycleService(WorkspaceLifecycleRepository(data))
    created = lifecycle.create(_create_payload(datetime.now(timezone.utc)))
    wid, oid = created['workspace']['id'], created['operation']['id']
    completed = lifecycle.complete_create(operation_id=oid, workspace_id=wid,
        expected_version=created['workspace']['version'], result={'provisioned': True})
    workspace = completed['workspace']
    payload = {'operation_id': oid, 'workspace_id': wid, 'kind': 'create',
               'workspace_version': workspace['version']}
    repository = WorkspaceProvisioningRepository(data)
    facts = repository.get_facts(operation_id=oid, workspace_id=wid)
    key_store, _ = _key_store()
    calls, mode = [], {'denied': True, 'version': 2**63-1, 'revoke_state': 'revoked'}

    def core(plugin, api, request):
        assert plugin == 'training-core' and api == 'training.project.code_access'
        assert request == {'project_id': facts.project_id, 'user_id': facts.owner_user_id}
        if mode.get('error'):
            raise mode['error']
        return {'project_id': facts.project_id, 'user_id': mode.get('other_user', facts.owner_user_id),
                'can_edit': not mode['denied'], 'membership_version': mode['version']}

    def revoke(request):
        calls.append(request)
        if mode.get('provider_error'):
            raise mode['provider_error']
        return {'grant_id': str(uuid4()), 'code_repository_id': facts.repository_id,
                'consumer_resource_id': wid, 'purpose': request['purpose'], 'access': request['access'],
                'fingerprint': '', 'state': mode['revoke_state'], 'ssh_known_hosts': ''}

    service = WorkspaceProvisioningService(repository,
        create_remote_repository=lambda *_: pytest.fail('migration must not create repository'),
        register_code_repository=lambda *_: pytest.fail('migration must not register repository'),
        ensure_deploy_key=lambda *_: pytest.fail('migration must not create key'),
        revoke_deploy_key=revoke, key_store=key_store,
        get_deploy_key_policy=lambda *_: pytest.fail('migration must not read policy'),
        get_deploy_key_status=lambda *_: pytest.fail('migration must not issue key'),
        begin_operation=lambda **_: pytest.fail('migration must not restart create'),
        complete_create=lambda **_: pytest.fail('migration must not complete create'),
        enqueue_membership=lambda *_: pytest.fail('migration must not grant membership'),
        require_code_access=lambda project, user: require_code_access(SimpleNamespace(call_plugin_api=core), project, user))
    return SimpleNamespace(service=service, data=data, repository=repository, facts=facts,
                           payload=payload, workspace=workspace, mode=mode, calls=calls)


@pytest.mark.parametrize('membership_version', [4, 2**63-1])
@pytest.mark.parametrize('state', ['pending', 'active', 'revoking'])
def test_verified_denial_revokes_only_scope_and_converges(migration, workspace_database, membership_version, state):
    """验证已确认的拒绝场景仅撤销指定范围的部署密钥并收敛到最终状态"""
    from backend.repositories import WorkspaceMaintenanceRepository
    f = migration
    f.mode['version'] = membership_version
    workspace_database['WorkspaceGitBinding'].objects.filter(pk=f.facts.binding_id).update(deploy_key_state=state)
    before = workspace_database['Workspace'].objects.get(pk=f.facts.workspace_id)
    result = f.service.process(f.payload, deploy_key_migration=True)
    assert result['deploy_key_cleanup'] is True
    assert len(f.calls) == 2
    assert all(value['membership_version'] == membership_version and
               value['membership_user_id'] == f.facts.owner_user_id and
               value['project_id'] == f.facts.project_id and value['consumer_resource_id'] == f.facts.workspace_id and
               value['code_repository_id'] == f.facts.repository_id for value in f.calls)
    after = workspace_database['Workspace'].objects.get(pk=f.facts.workspace_id)
    assert (before.state, before.desired_state, before.version) == (after.state, after.desired_state, after.version)
    binding = workspace_database['WorkspaceGitBinding'].objects.get(pk=f.facts.binding_id)
    assert binding.deploy_key_state == 'revoked'
    assert not WorkspaceMaintenanceRepository(f.data).deploy_key_migration_tasks(limit=100)
    assert f.service.process(f.payload, deploy_key_migration=True)['deploy_key_cleanup']
    assert len(f.calls) == 2


def test_pending_revoke_and_provider_error_are_retryable(migration, workspace_database):
    """验证待撤销状态和提供方错误可重试且状态保持不变"""
    from backend.exceptions import WorkspaceConflictError
    f = migration
    f.mode['revoke_state'] = 'revoking'
    with pytest.raises(WorkspaceConflictError, match='revocation is pending'):
        f.service.process(f.payload, deploy_key_migration=True)
    assert workspace_database['WorkspaceGitBinding'].objects.get(pk=f.facts.binding_id).deploy_key_state == 'revoking'
    f.mode['provider_error'] = TimeoutError('temporary SCM')
    with pytest.raises(TimeoutError):
        f.service.process(f.payload, deploy_key_migration=True)
    assert workspace_database['WorkspaceGitBinding'].objects.get(pk=f.facts.binding_id).deploy_key_state == 'revoking'
    del f.mode['provider_error']
    f.mode['revoke_state'] = 'revoked'
    assert f.service.process(f.payload, deploy_key_migration=True)['deploy_key_cleanup']
    assert workspace_database['WorkspaceGitBinding'].objects.get(pk=f.facts.binding_id).deploy_key_state == 'revoked'


@pytest.mark.parametrize('kind', ['generic_denial', 'temporary', 'other_user', 'normal_new_create', 'other_project'])
def test_unverified_denial_never_revokes(migration, workspace_database, kind):
    """验证未确认的拒绝场景不触发撤销操作且保持待处理状态"""
    from backend.exceptions import WorkspaceForbidden, WorkspaceProtocolError
    f = migration
    kwargs = {'deploy_key_migration': True}
    if kind == 'generic_denial':
        f.mode['error'] = WorkspaceForbidden('other 403')
        error = WorkspaceForbidden
    elif kind == 'temporary':
        f.mode['error'] = TimeoutError('Core temporarily down')
        error = TimeoutError
    elif kind == 'other_user':
        f.mode['other_user'] = f.facts.owner_user_id + 1
        error = WorkspaceProtocolError
    elif kind == 'other_project':
        workspace_database['WorkspaceGitBinding'].objects.filter(pk=f.facts.binding_id).update(project_id=str(uuid4()))
        error = ValueError
    else:
        kwargs = {}
        error = WorkspaceForbidden
    with pytest.raises(error):
        f.service.process(f.payload, **kwargs)
    assert not f.calls
    assert workspace_database['WorkspaceGitBinding'].objects.get(pk=f.facts.binding_id).deploy_key_state == 'pending'
