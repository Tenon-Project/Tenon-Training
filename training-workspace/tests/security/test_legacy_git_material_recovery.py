"""校验遗留 Git 密钥物料在替换前先完整撤权旧密钥的失败关闭策略。

覆盖：交互式与快照两类用途的旧密钥必须全部撤权成功才允许生成新密钥；
撤权不可用或停在中间态时不生成新密钥、不改动密钥引用；恢复后一次性替换
两对密钥，且两次撤权请求使用不同幂等键。
"""

from uuid import uuid4

import pytest

from src.plugin_sdk.errors import PluginNotFoundError

from test_provisioning_key_material import _environment
from test_v3_provisioning import _key_store


@pytest.mark.parametrize('failed_purpose', ['interactive_git', 'training_snapshot'])
@pytest.mark.parametrize('failure_kind', ['unavailable', 'pending'])
def test_legacy_references_retire_both_native_keys_before_replacing_material(failed_purpose, failure_kind):
    """验证任一用途的旧密钥撤权失败时不生成新密钥也不改引用，恢复后才成对替换。"""
    from backend.exceptions import WorkspaceConflictError
    from backend.services.deploy_key_material import generate_workspace_deploy_key_pair
    from backend.services.provisioning import WorkspaceProvisioningService

    host, repository, initial = _environment(reserve=False)
    binding = host.gateway.declared_v3_models['WorkspaceGitBinding'].rows[0]
    old_interactive = generate_workspace_deploy_key_pair(comment='legacy-interactive')
    old_snapshot = generate_workspace_deploy_key_pair(comment='legacy-snapshot')
    prefix = f'plugin-secret://training-workspace/workspace-git/{initial.workspace_id}'
    binding.update({
        'interactive_private_key_secret_ref': prefix + '-interactive',
        'interactive_public_key': old_interactive.public_key,
        'interactive_key_fingerprint': old_interactive.fingerprint,
        'snapshot_private_key_secret_ref': prefix + '-snapshot',
        'snapshot_public_key': old_snapshot.public_key,
        'snapshot_key_fingerprint': old_snapshot.fingerprint,
        'ssh_known_hosts_secret_ref': prefix + '-known-hosts',
    })
    facts = repository.get_facts(operation_id=initial.operation_id, workspace_id=initial.workspace_id)
    generated = []

    def generate(**kwargs):
        """生成真实密钥对并记录，供断言失败路径下未被调用。"""
        pair = generate_workspace_deploy_key_pair(**kwargs)
        generated.append(pair)
        return pair

    key_store, secrets = _key_store(generate=generate)
    legacy_keys = tuple((reference.rsplit('/', 2)[-2], reference.rsplit('/', 1)[-1]) for reference in (
        facts.interactive_private_key_secret_ref, facts.snapshot_private_key_secret_ref, facts.ssh_known_hosts_secret_ref))
    for identity in legacy_keys:
        secrets[identity] = {'revoked': False}
    blocked = [True]
    requests = []
    policy = {'project_id': facts.project_id, 'code_repository_id': facts.repository_id,
              'ssh_clone_url': 'ssh://git@git.example.test/project/repo.git', 'ssh_known_hosts': 'pinned-host-key\n'}

    def receipt(request, state, fingerprint):
        """构造一条指定状态与指纹的部署密钥回执。"""
        return {'grant_id': str(uuid4()), 'code_repository_id': facts.repository_id,
            'consumer_resource_id': facts.workspace_id, 'purpose': request['purpose'], 'access': request['access'],
            'fingerprint': fingerprint, 'state': state, 'ssh_known_hosts': policy['ssh_known_hosts']}

    def revoke(request):
        """记录撤权请求；断言此前未生成新密钥，并按开关模拟不可用或中间态。"""
        requests.append(request)
        assert generated == []
        if blocked[0] and request['purpose'] == failed_purpose:
            if failure_kind == 'unavailable':
                raise RuntimeError('unavailable')
            return receipt(request, 'revoking', old_interactive.fingerprint)
        return receipt(request, 'revoked', old_interactive.fingerprint)

    def status(_request):
        """模拟远端已无该部署密钥的状态查询结果。"""
        raise PluginNotFoundError('not found', code='scm.deploy_key_not_found')

    def ensure(request):
        """断言所有旧密钥均已撤权且新公钥不重复旧值，再返回激活回执。"""
        assert all(secrets[identity]['revoked'] for identity in legacy_keys)
        assert request['public_key'] not in {old_interactive.public_key, old_snapshot.public_key}
        pair = next(pair for pair in generated if pair.public_key == request['public_key'])
        return receipt(request, 'active', pair.fingerprint)

    service = WorkspaceProvisioningService(repository, create_remote_repository=lambda _: None,
        register_code_repository=lambda _: None, ensure_deploy_key=ensure, revoke_deploy_key=revoke,
        key_store=key_store, get_deploy_key_policy=lambda _: policy, get_deploy_key_status=status,
        begin_operation=lambda **_: None, complete_create=lambda **_: {},
        enqueue_membership=lambda *_: None, require_code_access=lambda *_: 1)
    with pytest.raises((RuntimeError, WorkspaceConflictError)):
        service._provision_deploy_keys(facts, policy['ssh_clone_url'])
    assert [request['purpose'] for request in requests] == ['interactive_git', 'training_snapshot']
    assert generated == [] and all(not secrets[identity]['revoked'] for identity in legacy_keys)
    current = repository.get_facts(operation_id=facts.operation_id, workspace_id=facts.workspace_id)
    assert current.interactive_private_key_secret_ref == facts.interactive_private_key_secret_ref
    assert current.snapshot_private_key_secret_ref == facts.snapshot_private_key_secret_ref
    blocked[0] = False
    service._provision_deploy_keys(current, policy['ssh_clone_url'])
    assert len(generated) == 2
    updated = repository.get_facts(operation_id=facts.operation_id, workspace_id=facts.workspace_id)
    assert updated.deploy_key_state == 'active'
    assert updated.interactive_private_key_secret_ref != facts.interactive_private_key_secret_ref
    assert updated.snapshot_private_key_secret_ref != facts.snapshot_private_key_secret_ref
    assert len({request['idempotency_key'] for request in requests}) == 2
