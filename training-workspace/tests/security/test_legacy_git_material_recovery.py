from uuid import uuid4

import pytest

from src.plugin_sdk.errors import PluginNotFoundError

from test_provisioning_key_material import _environment
from test_v3_provisioning import _key_store


@pytest.mark.parametrize('failed_purpose', ['interactive_git', 'training_snapshot'])
@pytest.mark.parametrize('failure_kind', ['unavailable', 'pending'])
def test_legacy_references_retire_both_native_keys_before_replacing_material(failed_purpose, failure_kind):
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
        return {'grant_id': str(uuid4()), 'code_repository_id': facts.repository_id,
            'consumer_resource_id': facts.workspace_id, 'purpose': request['purpose'], 'access': request['access'],
            'fingerprint': fingerprint, 'state': state, 'ssh_known_hosts': policy['ssh_known_hosts']}

    def revoke(request):
        requests.append(request)
        assert generated == []
        if blocked[0] and request['purpose'] == failed_purpose:
            if failure_kind == 'unavailable':
                raise RuntimeError('unavailable')
            return receipt(request, 'revoking', old_interactive.fingerprint)
        return receipt(request, 'revoked', old_interactive.fingerprint)

    def status(_request):
        raise PluginNotFoundError('not found', code='scm.deploy_key_not_found')

    def ensure(request):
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
