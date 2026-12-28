"""校验创建被拒后的部署密钥清理可恢复性，以及维护任务对清理候选的派发边界。

覆盖：最终访问校验拒绝时清理意图持久化、恢复后成对撤权并回收密钥引用、维护
任务只派发未完成创建的清理而不被正常 active 绑定遮挡、删除窗口内跳过 create
重跑，以及密钥退役区分物料缺失与非法引用位置。
"""

from uuid import uuid4

import pytest

from test_provisioning_key_material import _environment, _checkpoint
from test_v3_provisioning import _key_store


def test_final_access_denial_persists_cleanup_and_resumes_after_operation_failure():
    """验证最终访问校验拒绝时清理意图先持久化，恢复后成对撤权并回收全部密钥引用。"""
    from backend.exceptions import WorkspaceForbidden
    from backend.services.provisioning import WorkspaceProvisioningService

    host, repository, initial = _environment()
    key_store, secrets = _key_store()
    known_hosts = 'pinned-host-key\n'
    material = key_store.prepare(initial, known_hosts)
    _checkpoint(repository, initial, material)
    saved = repository.get_facts(operation_id=initial.operation_id, workspace_id=initial.workspace_id)
    grants = {'interactive_git': str(uuid4()), 'training_snapshot': str(uuid4())}
    repository.checkpoint_deploy_keys(saved,
        interactive_private_key_secret_ref=material.interactive.secret_ref,
        interactive_public_key=material.interactive.public_key, interactive_key_fingerprint=material.interactive.fingerprint,
        interactive_grant_id=grants['interactive_git'], snapshot_private_key_secret_ref=material.snapshot.secret_ref,
        snapshot_public_key=material.snapshot.public_key, snapshot_key_fingerprint=material.snapshot.fingerprint,
        snapshot_grant_id=grants['training_snapshot'], ssh_known_hosts_secret_ref=material.known_hosts.secret_ref)
    facts = repository.get_facts(operation_id=initial.operation_id, workspace_id=initial.workspace_id)
    requests = []
    recovering = [False]
    access_checks = []

    def check_access(*_args):
        if recovering[0]:
            pytest.fail('persisted cleanup must run without restored edit permission')
        access_checks.append(True)
        if len(access_checks) > 1:
            raise WorkspaceForbidden('editing denied')
        return 1

    def receipt(request, state):
        key = material.interactive if request['purpose'] == 'interactive_git' else material.snapshot
        return {'grant_id': grants[request['purpose']], 'code_repository_id': facts.repository_id,
            'consumer_resource_id': facts.workspace_id, 'purpose': request['purpose'],
            'access': 'write' if request['purpose'] == 'interactive_git' else 'read',
            'fingerprint': key.fingerprint, 'state': state, 'ssh_known_hosts': known_hosts}

    def revoke(request):
        requests.append(request)
        current = repository.get_facts(operation_id=facts.operation_id, workspace_id=facts.workspace_id)
        assert current.deploy_key_state == 'revoking'
        if not recovering[0] and request['purpose'] == 'interactive_git':
            raise RuntimeError('native service unavailable')
        return receipt(request, 'revoked' if recovering[0] else 'revoking')

    def remote(_request):
        if recovering[0]:
            pytest.fail('cleanup must not recreate a repository')
        return {'owner_plugin_id': 'training-workspace', 'project_id': facts.project_id,
            'code_repository_id': facts.repository_id, 'organization_name': 'team', 'repository_name': 'repo',
            'default_branch': 'main', 'https_clone_url': 'https://git.example.test/team/repo.git',
            'ssh_clone_url': 'ssh://git@git.example.test/team/repo.git', 'state': 'active',
            'last_commit': 'a' * 40, 'webhook_ready': True}

    def service():
        return WorkspaceProvisioningService(repository, create_remote_repository=remote,
            register_code_repository=lambda _: pytest.fail('denied creation must not register a repository'),
            ensure_deploy_key=lambda _: pytest.fail('cleanup must not create a key'), revoke_deploy_key=revoke,
            key_store=key_store, get_deploy_key_policy=lambda _: pytest.fail('cleanup must not load creation policy'),
            get_deploy_key_status=lambda request: receipt(request, 'active'), begin_operation=lambda **_: None,
            complete_create=lambda **_: pytest.fail('denied operation must not succeed'),
            enqueue_membership=lambda *_: None, require_code_access=check_access)

    payload = {'operation_id': facts.operation_id, 'workspace_id': facts.workspace_id,
               'kind': 'create', 'workspace_version': facts.workspace_version}
    with pytest.raises(RuntimeError, match='unavailable'):
        service().process(payload)
    assert [request['purpose'] for request in requests] == ['interactive_git', 'training_snapshot']
    pending = repository.get_facts(operation_id=facts.operation_id, workspace_id=facts.workspace_id)
    assert pending.deploy_key_state == 'revoking'
    assert pending.interactive_private_key_secret_ref == material.interactive.secret_ref
    assert all(not row.get('revoked', False) for row in secrets.values())
    host.gateway.declared_v3_models['WorkspaceOperation'].rows[0]['state'] = 'failed'
    recovering[0] = True
    result = service().process(payload)
    assert result['deploy_key_cleanup'] is True and result['operation']['state'] == 'failed'
    assert all(row['revoked'] for row in secrets.values())
    final = repository.get_facts(operation_id=facts.operation_id, workspace_id=facts.workspace_id)
    assert final.deploy_key_state == 'pending'
    assert not final.interactive_private_key_secret_ref and not final.snapshot_private_key_secret_ref
    assert not final.interactive_grant_id and not final.snapshot_grant_id
    assert len({request['idempotency_key'] for request in requests}) == 2
    with pytest.raises(ValueError):
        repository.complete_key_cleanup(pending)


@pytest.mark.parametrize('operation_state', ['running', 'failed', 'cancelled'])
def test_maintenance_dispatches_durable_key_cleanup_for_unfinished_or_failed_creation(operation_state):
    """验证维护任务为未完成或失败的创建派发持久化清理，载荷带齐操作与工作区版本。"""
    from backend.repositories.maintenance import WorkspaceMaintenanceRepository
    from test_v3_lifecycle import _host

    host = _host()
    workspace_id, operation_id, project_id = (str(uuid4()) for _ in range(3))
    rows = host.gateway.declared_v3_models
    rows['Workspace'].rows.append({'id': workspace_id, 'project_id': project_id, 'owner_user_id': 7,
        'name': 'private-editor', 'state': 'provisioning', 'desired_state': 'deleted', 'deleted_at': None, 'version': 2})
    rows['WorkspaceOperation'].rows.append({'id': operation_id, 'workspace_id': workspace_id,
        'kind': 'create', 'state': operation_state, 'version': 1})
    rows['WorkspaceGitBinding'].rows.append({'id': str(uuid4()), 'workspace_id': workspace_id,
        'deploy_key_state': 'revoking', 'ssh_clone_url': 'ssh://git@git.example.test/team/repo.git', 'repository_version': 5})
    assert WorkspaceMaintenanceRepository(host.context().data).deploy_key_migration_tasks(limit=10) == ({
        'operation_id': operation_id, 'workspace_id': workspace_id, 'kind': 'create',
        'workspace_version': 2, 'binding_version': 5},)


def test_normal_active_bindings_do_not_hide_later_cleanup_candidates():
    """验证排序靠前的正常 active 绑定不会遮挡靠后的清理候选，limit 内只返回待清理任务。"""
    from backend.repositories.maintenance import WorkspaceMaintenanceRepository
    from test_v3_lifecycle import _host

    host = _host()
    rows = host.gateway.declared_v3_models
    for number in (1, 2):
        rows['WorkspaceGitBinding'].rows.append({'id': f'00000000-0000-4000-8000-{number:012d}',
            'workspace_id': str(uuid4()), 'deploy_key_state': 'active',
            'ssh_clone_url': 'ssh://git@git.example.test/team/repo.git', 'repository_version': 1})
    workspace_id, operation_id = str(uuid4()), str(uuid4())
    rows['Workspace'].rows.append({'id': workspace_id, 'project_id': str(uuid4()), 'owner_user_id': 7,
        'name': 'private-editor', 'state': 'failed', 'deleted_at': None, 'version': 2})
    rows['WorkspaceOperation'].rows.append({'id': operation_id, 'workspace_id': workspace_id,
        'kind': 'create', 'state': 'failed', 'version': 1})
    rows['WorkspaceGitBinding'].rows.append({'id': 'ffffffff-ffff-4fff-8fff-ffffffffffff',
        'workspace_id': workspace_id, 'deploy_key_state': 'revoking', 'repository_version': 5})
    tasks = WorkspaceMaintenanceRepository(host.context().data).deploy_key_migration_tasks(limit=2)
    assert len(tasks) == 1 and tasks[0]['workspace_id'] == workspace_id


def test_maintenance_skips_create_rerun_for_workspace_being_deleted():
    """删除窗口内（非 revoking 排空期）不得派发 create 收敛重跑。

    回归场景：delete 任务死信后，create 重跑会对已吊销密钥重新 ensure，
    复活绑定行并重新签发密钥，形成清理死锁；revoking 排空期的持久化清理
    派发不受影响（见上一用例）。
    """
    from backend.repositories.maintenance import WorkspaceMaintenanceRepository
    from test_v3_lifecycle import _host

    host = _host()
    rows = host.gateway.declared_v3_models
    for number, deploy_key_state in ((1, 'pending'), (2, 'active')):
        workspace_id, operation_id = str(uuid4()), str(uuid4())
        rows['Workspace'].rows.append({'id': workspace_id, 'project_id': str(uuid4()), 'owner_user_id': 7,
            'name': f'private-editor-{number}', 'state': 'failed', 'desired_state': 'deleted',
            'deleted_at': None, 'version': 2})
        rows['WorkspaceOperation'].rows.append({'id': operation_id, 'workspace_id': workspace_id,
            'kind': 'create', 'state': 'succeeded', 'version': 1})
        rows['WorkspaceGitBinding'].rows.append({'id': f'00000000-0000-4000-8000-{number:012d}',
            'workspace_id': workspace_id, 'deploy_key_state': deploy_key_state,
            'ssh_clone_url': '', 'repository_version': 1})
    assert WorkspaceMaintenanceRepository(host.context().data).deploy_key_migration_tasks(limit=10) == ()


@pytest.mark.parametrize('material_state', ['empty', 'partial', 'invalid'])
def test_key_retirement_distinguishes_missing_material_from_invalid_locations(material_state):
    """验证密钥退役区分物料缺失与非法引用：缺失可安全退役，跨插件引用抛协议错误。"""
    from dataclasses import replace
    from backend.exceptions import WorkspaceProtocolError

    _, _, facts = _environment(reserve=False)
    key_store, secrets = _key_store()
    if material_state == 'partial':
        key = facts.workspace_id + '-interactive'
        secrets[('workspace-git', key)] = {'revoked': False}
        facts = replace(facts, interactive_private_key_secret_ref='plugin-secret://training-workspace/workspace-git/' + key)
    elif material_state == 'invalid':
        facts = replace(facts, interactive_private_key_secret_ref='plugin-secret://another-plugin/workspace-git/foreign')
    if material_state == 'invalid':
        with pytest.raises(WorkspaceProtocolError):
            key_store.retire(facts)
    else:
        key_store.retire(facts)
        assert all(row['revoked'] for row in secrets.values())
