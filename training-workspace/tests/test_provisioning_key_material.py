from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.plugin_sdk.errors import PluginConflictError, PluginNotFoundError

from test_v3_provisioning import _host, _key_store


def _environment(*, reserve=True):
    """构建密钥材料供给的测试环境，配置工作区和操作数据"""
    from backend.repositories.provisioning import WorkspaceProvisioningRepository

    host = _host()
    workspace_id, operation_id, project_id, repository_id, binding_id = (str(uuid4()) for _ in range(5))
    host.gateway.declared_v3_models['Workspace'].rows.append({'id': workspace_id, 'project_id': project_id,
        'owner_user_id': 7, 'name': 'private-editor', 'version': 2})
    host.gateway.declared_v3_models['WorkspaceOperation'].rows.append({'id': operation_id, 'version': 1,
        'workspace_id': workspace_id, 'kind': 'create', 'state': 'running', 'request_json': {'repository_name': 'repo'},
        'expected_workspace_version': 2})
    host.gateway.declared_v3_models['WorkspaceGitBinding'].rows.append({'id': binding_id, 'workspace_id': workspace_id,
        'project_id': project_id, 'code_repository_id': repository_id, 'repository_version': 1, 'default_branch': 'main',
        'deploy_key_state': 'pending', 'state': 'provisioning'})
    repository = WorkspaceProvisioningRepository(host.context().data)
    facts = repository.get_facts(operation_id=operation_id, workspace_id=workspace_id)
    if reserve:
        repository.reserve_key_material(facts)
        facts = repository.get_facts(operation_id=operation_id, workspace_id=workspace_id)
    return host, repository, facts


def _checkpoint(repository, facts, material):
    """将密钥材料检查点持久化到绑定记录"""
    repository.checkpoint_key_material(facts, interactive_ref=material.interactive.secret_ref,
        interactive_public_key=material.interactive.public_key, interactive_fingerprint=material.interactive.fingerprint,
        snapshot_ref=material.snapshot.secret_ref, snapshot_public_key=material.snapshot.public_key,
        snapshot_fingerprint=material.snapshot.fingerprint, known_hosts_ref=material.known_hosts.secret_ref)


def test_host_claim_replay_and_binding_checkpoint_reuse_the_same_key_material():
    """验证宿主认领重放和绑定检查点复用同一密钥材料"""
    _, repository, facts = _environment()
    store, rows = _key_store()
    material = store.prepare(facts, 'pinned-host-key\n')
    assert store.prepare(facts, 'pinned-host-key\n') == material
    assert len(rows) == 3
    _checkpoint(repository, facts, material)
    current = repository.get_facts(operation_id=facts.operation_id, workspace_id=facts.workspace_id)
    assert current.binding_version == facts.binding_version + 1
    assert current.deploy_key_state == 'pending' and not current.interactive_grant_id
    assert store.load(current, 'pinned-host-key\n') == material
    assert len(rows) == 3


@pytest.mark.parametrize('missing_at', ('describe', 'resolve'))
def test_claim_conflict_preserves_retry_when_material_is_missing(missing_at: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """材料补读缺失时保留冲突，并在重试后复用已保存的认领。"""
    _, _, facts = _environment()
    store, rows = _key_store()
    original_claim = store._claim
    original_resolve = store._resolve
    conflict = PluginConflictError('temporary storage conflict', retry_after=2)
    failed = False
    resolve_failed = False

    def claim(namespace: str, key: str, value: str, token: str, *, metadata: dict[str, object], allow_reclaim: bool = True) -> None:
        """仅首个认领返回一次可重试冲突。"""
        nonlocal failed
        if not failed:
            failed = True
            if missing_at == 'resolve':
                original_claim(namespace, key, value, token, metadata=metadata, allow_reclaim=allow_reclaim)
            raise conflict
        return original_claim(namespace, key, value, token, metadata=metadata, allow_reclaim=allow_reclaim)

    def resolve(namespace: str, key: str) -> SimpleNamespace:
        """仅在指定补读窗口丢失一次材料。"""
        nonlocal resolve_failed
        if failed and missing_at == 'resolve' and not resolve_failed:
            resolve_failed = True
            raise KeyError('missing')
        return original_resolve(namespace, key)

    monkeypatch.setattr(store, '_claim', claim)
    monkeypatch.setattr(store, '_resolve', resolve)
    with pytest.raises(PluginConflictError) as captured:
        store.prepare(facts, 'pinned-host-key\n')
    assert captured.value is conflict
    assert captured.value.retryable and captured.value.retry_after == 2
    assert len(rows) == (1 if missing_at == 'resolve' else 0)
    prior_claim = next(iter(rows.values()))['resolved'].claim_id if rows else None
    material = store.prepare(facts, 'pinned-host-key\n')
    assert len(rows) == 3
    if prior_claim is not None:
        assert material.interactive.claim_id == prior_claim
    assert store.prepare(facts, 'pinned-host-key\n') == material


def test_claim_conflict_reads_and_validates_concurrent_winner(monkeypatch: pytest.MonkeyPatch) -> None:
    """竞争后保留另一组合法密钥及其认领身份。"""
    from backend.services.deploy_key_material import generate_workspace_deploy_key_pair

    _, _, facts = _environment()
    store, rows = _key_store()
    original_claim = store._claim
    winner = generate_workspace_deploy_key_pair(comment='winner')
    failed = False

    def claim(namespace: str, key: str, value: str, token: str, *, metadata: dict[str, object], allow_reclaim: bool = True) -> None:
        """保存竞争赢家并拒绝覆盖其私钥。"""
        nonlocal failed
        if not failed:
            failed = True
            metadata = dict(metadata)
            metadata.update(public_key=winner.public_key, fingerprint=winner.fingerprint)
            original_claim(namespace, key, winner.private_key, token, metadata=metadata,
                allow_reclaim=allow_reclaim)
            raise PluginConflictError('concurrent claim')
        return original_claim(namespace, key, value, token, metadata=metadata, allow_reclaim=allow_reclaim)

    monkeypatch.setattr(store, '_claim', claim)
    material = store.prepare(facts, 'pinned-host-key\n')
    assert len(rows) == 3
    assert material.interactive.public_key == winner.public_key
    assert material.interactive.fingerprint == winner.fingerprint
    assert store.prepare(facts, 'pinned-host-key\n') == material


def test_material_rejects_another_project_owner_or_host_policy():
    """验证材料拒绝其他项目所有者或宿主策略"""
    from backend.exceptions import WorkspaceProtocolError

    _, _, facts = _environment()
    store, _ = _key_store()
    store.prepare(facts, 'pinned-host-key\n')
    for altered in (replace(facts, project_id=str(uuid4())), replace(facts, owner_user_id=8)):
        with pytest.raises(WorkspaceProtocolError):
            store.prepare(altered, 'pinned-host-key\n')
    with pytest.raises(WorkspaceProtocolError):
        store.prepare(facts, 'different-host-key\n')


def test_source_key_private_public_and_fingerprint_must_match():
    """验证源密钥私钥、公钥和指纹必须匹配"""
    from backend.services.deploy_key_material import generate_workspace_deploy_key_pair

    _, _, facts = _environment()
    store, rows = _key_store()
    material = store.prepare(facts, 'pinned-host-key\n')
    key = material.interactive.secret_ref.rsplit('/', 1)[1]
    rows[('workspace-git', key)]['resolved'].value = generate_workspace_deploy_key_pair(comment='other').private_key
    with pytest.raises(ValueError, match='differs'):
        store.prepare(facts, 'pinned-host-key\n')


def test_binding_cas_failure_rolls_back_the_operation_fence():
    """验证绑定 CAS 失败回滚操作围栏"""
    from src.plugin_sdk.data import RecordKey, UpdateRecord

    host, repository, facts = _environment()
    store, _ = _key_store()
    material = store.prepare(facts, 'pinned-host-key\n')
    host.context().data.repository('WorkspaceGitBinding').update(RecordKey(facts.binding_id),
        UpdateRecord({'state': 'provisioning'}), expected_version=facts.binding_version)
    with pytest.raises(PluginConflictError):
        _checkpoint(repository, facts, material)
    operation = host.context().data.repository('WorkspaceOperation').get(key=RecordKey(facts.operation_id))
    assert operation.version == 2
    current = repository.get_facts(operation_id=facts.operation_id, workspace_id=facts.workspace_id)
    assert current.interactive_private_key_secret_ref == facts.interactive_private_key_secret_ref
    assert not current.interactive_public_key


def test_retry_after_one_native_key_succeeds_does_not_generate_new_material():
    """验证一个原生密钥成功后重试不生成新材料"""
    from backend.services.deploy_key_material import generate_workspace_deploy_key_pair
    from backend.services.provisioning import WorkspaceProvisioningService

    host, repository, facts = _environment()
    generated = []

    def generate(**kwargs):
        pair = generate_workspace_deploy_key_pair(**kwargs)
        generated.append(pair)
        return pair

    store, _ = _key_store(generate=generate)
    native, calls = {}, []
    fail_snapshot = [True]
    policy = {'project_id': facts.project_id, 'code_repository_id': facts.repository_id,
        'ssh_clone_url': 'ssh://git@git.example.test/team/repo.git', 'ssh_known_hosts': 'pinned-host-key\n'}

    def status(request):
        if request['purpose'] not in native:
            raise PluginNotFoundError('not created', code='scm.deploy_key_not_found')
        return native[request['purpose']]

    def ensure(request):
        calls.append(request)
        current = repository.get_facts(operation_id=facts.operation_id, workspace_id=facts.workspace_id)
        assert current.interactive_private_key_secret_ref and current.snapshot_private_key_secret_ref
        if request['purpose'] == 'training_snapshot' and fail_snapshot:
            fail_snapshot.pop()
            raise RuntimeError('native connection interrupted')
        pair = next(pair for pair in generated if pair.public_key == request['public_key'])
        native.setdefault(request['purpose'], {'grant_id': str(uuid4()), 'code_repository_id': facts.repository_id,
            'consumer_resource_id': facts.workspace_id, 'purpose': request['purpose'], 'access': request['access'],
            'state': 'active', 'fingerprint': pair.fingerprint, 'ssh_known_hosts': policy['ssh_known_hosts']})
        return native[request['purpose']]

    service = WorkspaceProvisioningService(repository, create_remote_repository=lambda _value: None,
        register_code_repository=lambda _value: None, ensure_deploy_key=ensure,
        revoke_deploy_key=lambda _value: pytest.fail('transient failure must preserve saved material'),
        key_store=store, get_deploy_key_policy=lambda _value: policy, get_deploy_key_status=status,
        begin_operation=lambda **_kwargs: None, complete_create=lambda **_kwargs: {},
        enqueue_membership=lambda *_args: None, require_code_access=lambda *_args: 1)
    with pytest.raises(RuntimeError, match='interrupted'):
        service._provision_deploy_keys(facts, policy['ssh_clone_url'])
    retry = repository.get_facts(operation_id=facts.operation_id, workspace_id=facts.workspace_id)
    service._provision_deploy_keys(retry, policy['ssh_clone_url'])
    assert len(generated) == 2
    interactive_calls = [request for request in calls if request['purpose'] == 'interactive_git']
    assert interactive_calls[0]['public_key'] == interactive_calls[1]['public_key']
    binding = host.gateway.declared_v3_models['WorkspaceGitBinding'].rows[0]
    assert binding['deploy_key_state'] == 'active'


def test_preparation_requires_persisted_locations_before_creating_material():
    """没有位置检查点时不能写入宿主 Secret。"""
    _, _, facts = _environment(reserve=False)
    store, rows = _key_store()
    with pytest.raises(ValueError, match='locations'):
        store.prepare(facts, 'pinned-host-key\n')
    assert rows == {}


def test_first_host_claim_already_has_all_three_persisted_locations():
    """首份外部材料写入时三份位置已经持久化。"""
    _, repository, facts = _environment()
    store, rows = _key_store()
    original = store._claim

    def claim(namespace, key, value, token, **kwargs):
        current = repository.get_facts(operation_id=facts.operation_id, workspace_id=facts.workspace_id)
        assert current == facts
        assert current.interactive_private_key_secret_ref and current.snapshot_private_key_secret_ref and current.ssh_known_hosts_secret_ref
        assert kwargs['allow_reclaim'] is False
        return original(namespace, key, value, token, **kwargs)

    store._claim = claim
    store.prepare(facts, 'pinned-host-key\n')
    assert len(rows) == 3


def test_partial_host_failure_reuses_the_reserved_epoch_and_first_key():
    """中途失败后沿同一位置接续，不轮换已经保存的公钥。"""
    _, _, facts = _environment()
    store, rows = _key_store()
    original = store._claim
    interrupted = [True]

    def claim(namespace, key, value, token, **kwargs):
        if key.endswith('-snapshot') and interrupted:
            interrupted.pop()
            raise RuntimeError('host unavailable')
        return original(namespace, key, value, token, **kwargs)

    store._claim = claim
    with pytest.raises(RuntimeError):
        store.prepare(facts, 'pinned-host-key\n')
    first = next(iter(rows.values()))['resolved'].value
    material = store.prepare(facts, 'pinned-host-key\n')
    assert rows[('workspace-git', material.interactive.secret_ref.rsplit('/', 1)[1])]['resolved'].value == first
    assert len(rows) == 3


def _cleanup_host(store, rows):
    """为真实清理辅助函数提供可比较的宿主认领回执。"""
    from types import SimpleNamespace

    def delete(namespace, key, token, claim_id, generation):
        row = rows[(namespace, key)]
        resolved = row['resolved']
        assert (token, claim_id, generation) == (resolved.claim_token, resolved.claim_id, resolved.claim_generation)
        row['revoked'] = True
        return {'deleted': True, 'replayed': False, 'stale': False}

    return SimpleNamespace(host_claim_secret=store._claim, host_describe_secret=store._describe,
        host_resolve_secret=store._resolve, host_delete_claimed_secret=delete)


@pytest.mark.parametrize('material_exists', [False, True])
def test_cleanup_fences_late_material_and_stale_binding_checkpoint(material_exists):
    """删除先封住绑定和位置，迟到认领或检查点均不能重开资源。"""
    from backend.repositories.runtime_operations import WorkspaceRuntimeOperationRepository
    from backend.services.provisioning_key_material import delete_workspace_git_secret
    from backend.exceptions import WorkspaceProtocolError

    host, repository, facts = _environment()
    store, rows = _key_store()
    material = store.prepare(facts, 'pinned-host-key\n') if material_exists else None
    current = WorkspaceRuntimeOperationRepository(host.context().data).begin_git_key_cleanup(
        {'id': facts.workspace_id, 'project_id': facts.project_id})
    assert current['deploy_key_state'] == 'revoking'
    for reference in (facts.interactive_private_key_secret_ref, facts.snapshot_private_key_secret_ref, facts.ssh_known_hosts_secret_ref):
        assert delete_workspace_git_secret(_cleanup_host(store, rows), 'workspace-git', reference.rsplit('/', 1)[1]) is True
    assert len(rows) == 3 and all(row['revoked'] for row in rows.values())
    with pytest.raises(WorkspaceProtocolError):
        store.prepare(facts, 'pinned-host-key\n')
    if material is not None:
        with pytest.raises(PluginConflictError):
            _checkpoint(repository, facts, material)
    with pytest.raises(PluginConflictError):
        repository.reserve_key_material(facts)
    row = next(iter(rows.values()))
    resolved = row['resolved']
    with pytest.raises(PluginConflictError):
        store._claim('workspace-git', resolved.key, resolved.value, resolved.claim_token,
            metadata=row['metadata'], allow_reclaim=False)


def test_cleanup_before_reservation_persists_the_original_epoch():
    """删除先于准备时仍保存可封住迟到请求的确定位置。"""
    from backend.repositories.runtime_operations import WorkspaceRuntimeOperationRepository

    host, repository, facts = _environment(reserve=False)
    cleanup = WorkspaceRuntimeOperationRepository(host.context().data).begin_git_key_cleanup(
        {'id': facts.workspace_id, 'project_id': facts.project_id})
    assert cleanup['interactive_private_key_secret_ref'].endswith(f'{facts.workspace_id}-1-interactive')
    with pytest.raises(PluginConflictError):
        repository.reserve_key_material(facts)


def test_stale_rotation_cannot_reach_external_retirement_after_new_locations_win():
    """旧轮换在任何原生撤销前因绑定围栏冲突退出。"""
    from src.plugin_sdk.data import RecordKey, UpdateRecord
    from backend.services.provisioning import WorkspaceProvisioningService

    host, repository, facts = _environment()
    store, _ = _key_store()
    material = store.prepare(facts, 'pinned-host-key\n')
    _checkpoint(repository, facts, material)
    current = repository.get_facts(operation_id=facts.operation_id, workspace_id=facts.workspace_id)
    host.context().data.repository('WorkspaceGitBinding').update(RecordKey(facts.binding_id),
        UpdateRecord({'interactive_grant_id': str(uuid4()), 'snapshot_grant_id': str(uuid4())}),
        expected_version=current.binding_version)
    stale = repository.get_facts(operation_id=facts.operation_id, workspace_id=facts.workspace_id)
    repository.begin_key_retirement(stale)
    winner = repository.get_facts(operation_id=facts.operation_id, workspace_id=facts.workspace_id)
    repository.reserve_key_material(winner)
    instance = object.__new__(WorkspaceProvisioningService)
    instance._repository = repository
    instance._require_code_access = lambda *_args: 1
    instance._get_deploy_key_policy = lambda _request: {'project_id': facts.project_id,
        'code_repository_id': facts.repository_id, 'ssh_clone_url': 'ssh://git@git.example.test/team/repo.git',
        'ssh_known_hosts': 'pinned-host-key\n'}
    instance._retire_deploy_key_material = lambda _facts: pytest.fail('stale rotation reached native side effects')
    with pytest.raises(PluginConflictError):
        instance._provision_deploy_keys(stale, 'ssh://git@git.example.test/team/repo.git')
