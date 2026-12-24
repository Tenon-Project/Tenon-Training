from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.plugin_sdk.data import CreateRecord, RecordKey, UpdateRecord
from src.plugin_sdk.errors import PluginPermissionError, PluginConflictError
from src.plugin_sdk.testing import FakeHost


def environment(monkeypatch, *, actor_user_id=7, role=None):
    from backend.model_definitions import DATABASE_MODELS_BY_NAME
    from backend.repositories.code_delivery import CodeDeliveryRepository
    from backend.repositories.managed_snapshot_sources import ManagedSnapshotSources
    from backend.services import managed_snapshot_sources as service
    from test_managed_repository_access import plugin as actor_plugin

    host = FakeHost(plugin_id='training-core')
    for name in ('Project', 'ProjectMember', 'CodeRepository', 'CodeSnapshot', 'ManagedSnapshotSource', 'JobOutboxEvent'):
        model = DATABASE_MODELS_BY_NAME[name]
        access = model['access']
        host.declare_model(name, fields={k: v['type'] for k, v in model['fields'].items()},
            operations=tuple(access['operations']), readable_fields=tuple(access['readable_fields']),
            writable_fields=tuple(access['writable_fields']), filters={k: tuple(v) for k, v in access['filters'].items()},
            ordering=tuple(access['ordering']), version_field=access['concurrency']['version_field'],
            idempotency_field=access['concurrency']['idempotency_field'],
            defaults={**{k: None for k, v in model['fields'].items() if v.get('null') and 'default' not in v},
                **{k: {} if v['default'] == '{}' else v['default'] for k, v in model['fields'].items() if 'default' in v}},
            auto_now_fields=tuple(k for k, v in model['fields'].items() if v.get('auto_now')),
            auto_now_add_fields=tuple(k for k, v in model['fields'].items() if v.get('auto_now_add')))
    data = host.context().data
    project = data.repository('Project').create(CreateRecord({'name': 'Classifier', 'owner_user_id': 7,
        'budget_source_user_id': 7, 'created_by_id': 7}), idempotency_key='project')
    if actor_user_id != 7 and role is not None:
        data.repository('ProjectMember').create(CreateRecord({'project_id': project.key.id,
            'user_id': actor_user_id, 'role': role}), idempotency_key='member')
    remote = data.repository('CodeRepository').create(CreateRecord({'external_id': str(uuid4()), 'project_id': project.key.id,
        'url': 'ssh://git@localhost:443/team/classifier.git', 'web_url': 'https://git.example.test/team/classifier',
        'created_by_id': 7}), idempotency_key='repository')
    snapshot = data.repository('CodeSnapshot').create(CreateRecord({'project_id': project.key.id,
        'repository_id': remote.key.id, 'upload_package_id': None, 'created_by_id': actor_user_id, 'ref': 'main', 'status': 'running'}), idempotency_key='snapshot')
    snapshot = data.repository('CodeSnapshot').update(snapshot.key, UpdateRecord({'status': 'running'}), expected_version=snapshot.version)
    delivery = CodeDeliveryRepository(data)
    snapshot, remote = delivery.snapshot(snapshot.key.id), delivery.repository_by_internal(remote.key.id)
    store = ManagedSnapshotSources(data)
    source = store.prepare(snapshot, remote, now=datetime.now(timezone.utc))
    plugin = actor_plugin(host, actor_user_id)
    monkeypatch.setattr(service, '_require_plugin', lambda: plugin)
    monkeypatch.setattr(service, 'get_caller_plugin_id', lambda: 'training-workspace')
    monkeypatch.setattr(service, 'get_actor_user_id', lambda default=None: actor_user_id)
    monkeypatch.setattr(service, 'get_invocation_project_ids', lambda: (project.key.id,))
    monkeypatch.setattr('backend.services.managed_repository_access.get_actor_user_id', lambda default=None: actor_user_id)
    monkeypatch.setattr('backend.services.managed_repository_access.get_invocation_project_ids', lambda: (project.key.id,))
    monkeypatch.setattr('backend.services.scm_membership._get_plugin', lambda: plugin)
    return service, host, plugin, snapshot, remote, store, source


def test_source_intent_replays_with_fixed_deadline_and_one_durable_audit(monkeypatch):
    _, host, _, snapshot, remote, store, source = environment(monkeypatch)
    assert store.prepare(snapshot, remote, now=datetime.now(timezone.utc) + timedelta(seconds=20)) == source
    assert len(host.gateway.declared_v3_models['ManagedSnapshotSource'].rows) == 1
    events = host.gateway.declared_v3_models['JobOutboxEvent'].rows
    assert len(events) == 1
    assert events[0]['payload_json']['snapshot_id'] == snapshot.id
    assert 'claim_token' not in events[0]['payload_json']
    assert not host.gateway.declared_v3_models.get('TrainingProjectSecret')


def ready_source(store, source):
    accepted = SimpleNamespace(claim_token='delegation-token', claim_id=str(uuid4()), claim_generation=1)
    grant_id = str(uuid4())
    return store.ready(source, accepted, grant_id=grant_id, fingerprint='SHA256:public'), accepted, grant_id


def test_ready_receipt_replay_has_no_version_or_audit_side_effect(monkeypatch):
    from backend.exceptions import Conflict

    _, host, _, _, _, store, source = environment(monkeypatch)
    ready, accepted, grant_id = ready_source(store, source)
    before = len(host.gateway.declared_v3_models['JobOutboxEvent'].rows)
    assert store.ready(source, accepted, grant_id=grant_id, fingerprint='SHA256:public') == ready
    assert store.ready(ready, accepted, grant_id=grant_id, fingerprint='SHA256:public') == ready
    assert len(host.gateway.declared_v3_models['JobOutboxEvent'].rows) == before
    with pytest.raises(Conflict):
        store.ready(ready, accepted, grant_id=grant_id, fingerprint='SHA256:other')
    assert store.get(source.id) == ready


def test_cleanup_snapshot_fence_and_audit_roll_back_together(monkeypatch):
    from backend.repositories.code_delivery import CodeDeliveryRepository

    _, host, _, snapshot, _, store, source = environment(monkeypatch)

    def reject_audit(_transaction, _source):
        raise RuntimeError('audit outbox unavailable')

    monkeypatch.setattr(store, '_audit', reject_audit)
    with pytest.raises(RuntimeError, match='audit outbox'):
        store.cleanup(source.id, snapshot_version=snapshot.version)
    assert store.get(source.id).state == 'preparing'
    assert CodeDeliveryRepository(host.context().data).snapshot(snapshot.id).version == snapshot.version


def test_cleanup_fences_the_snapshot_before_releasing_source(monkeypatch):
    from backend.repositories.code_delivery import CodeDeliveryRepository

    _, host, _, snapshot, _, store, source = environment(monkeypatch)
    assert store.cleanup(source.id, snapshot_version=snapshot.version).state == 'cleanup'
    assert CodeDeliveryRepository(host.context().data).snapshot(snapshot.id).version == snapshot.version + 1


def test_remote_cleanup_failure_does_not_skip_target_secret_revocation(monkeypatch):
    service, _, plugin, _, _, store, source = environment(monkeypatch)
    ready, _, _ = ready_source(store, source)
    calls = []
    plugin.host_delete_claimed_secret = lambda *_args: calls.append('target') or {'deleted': True, 'replayed': False, 'stale': False}

    def fail_remote(*_args):
        calls.append('native')
        raise RuntimeError('provider unavailable')

    plugin.host_call_scm_provider = fail_remote
    with pytest.raises(RuntimeError, match='cleanup is incomplete'):
        service._cleanup_one(plugin, store, ready)
    assert calls == ['target', 'native']
    assert store.get(source.id).state == 'cleanup'


def test_completed_cleanup_replay_does_not_repeat_remote_calls_or_reopen_state(monkeypatch):
    from backend.exceptions import Conflict

    service, _, plugin, _, _, store, source = environment(monkeypatch)
    cleanup = store.cleanup(source.id)
    completed = store.update(cleanup, state='completed')
    plugin.host_delete_claimed_secret = lambda *_args: pytest.fail('completed cleanup does not delete again')
    plugin.host_call_scm_provider = lambda *_args: pytest.fail('completed cleanup does not call SCM again')
    assert service._cleanup_one(plugin, store, completed) == completed
    assert store.get(source.id).version == completed.version
    with pytest.raises(Conflict):
        store.update(completed, state='cleanup')


@pytest.mark.parametrize('receipt', [
    {'deleted': False, 'replayed': False, 'stale': False},
    {'deleted': 1, 'replayed': False, 'stale': False},
    {'deleted': True, 'replayed': True, 'stale': False},
    {'deleted': False, 'replayed': False, 'stale': True},
])
def test_invalid_target_delete_receipt_still_attempts_native_cleanup(monkeypatch, receipt):
    service, _, plugin, _, _, store, source = environment(monkeypatch)
    ready, _, _ = ready_source(store, source)
    calls = []
    plugin.host_delete_claimed_secret = lambda *_args: receipt
    plugin.host_call_scm_provider = lambda *_args: calls.append('native') or {
        'code_repository_id': source.repository_id, 'consumer_resource_id': source.id, 'purpose': 'code_snapshot',
        'access': 'read', 'state': 'revoked'}
    with pytest.raises(RuntimeError, match='cleanup is incomplete'):
        service._cleanup_one(plugin, store, ready)
    assert calls == ['native']
    assert store.get(source.id).state == 'cleanup'


def test_reconcile_does_not_remark_row_already_cleaned_up(monkeypatch):
    """跨进程竞态下（scheduler+worker 各跑一轮），行已被任一轮标成 cleanup 后，
    失败轮次不得再用陈旧版本重复 update，否则每轮抛「记录版本已变化」刷屏（实测事故）。"""

    service, _, plugin, _, _, store, source = environment(monkeypatch)
    ready, _, _ = ready_source(store, source)
    cleaned = store.cleanup(source.id)  # 首轮已推进 ready→cleanup
    plugin.host_delete_claimed_secret = lambda *_args: {'deleted': True, 'replayed': False, 'stale': False}

    def boom(*_args):
        raise RuntimeError('provider unavailable')

    plugin.host_call_scm_provider = boom
    monkeypatch.setattr(store, 'due', lambda *_args, **_kwargs: (ready,))
    monkeypatch.setattr(store, 'get', lambda _id: cleaned)
    monkeypatch.setattr(store, 'update', lambda *_args, **_kwargs: pytest.fail('cleanup 行不得重复标记'))
    monkeypatch.setattr(
        'backend.services.managed_snapshot_sources.ManagedSnapshotSources', lambda _data: store
    )
    assert service.reconcile(plugin, {}) == {'completed': 0}
    assert cleaned.state == 'cleanup'


def test_spec_uses_actual_user_project_repository_and_claim_version(monkeypatch):
    service, _, _, snapshot, remote, _, source = environment(monkeypatch)
    value = service.api_source_spec({'snapshot_id': snapshot.id, 'snapshot_version': snapshot.version, 'cleanup': False})
    assert value['repository_id'] == remote.external_id
    assert value['repository_url'] == remote.url
    assert value['actor_user_id'] == 7
    assert value['expires_at'] == int(source.expires_at.timestamp())
    assert 'claim_token' not in value


@pytest.mark.parametrize('role,allowed', [('developer', True), ('viewer', False), (None, False)])
def test_source_spec_requires_current_write_membership_for_ordinary_users(monkeypatch, role, allowed):
    service, _, _, snapshot, _, _, _ = environment(monkeypatch, actor_user_id=8, role=role)
    payload = {'snapshot_id': snapshot.id, 'snapshot_version': snapshot.version, 'cleanup': False}
    if allowed:
        assert service.api_source_spec(payload)['actor_user_id'] == 8
    else:
        with pytest.raises(PluginPermissionError):
            service.api_source_spec(payload)


def test_nonmember_system_admin_cannot_inherit_a_private_snapshot_key(monkeypatch):
    from dataclasses import replace

    service, _, plugin, snapshot, _, _, _ = environment(monkeypatch, actor_user_id=8)
    profile = replace(plugin.ctx.users.get_current_profile(), is_superuser=True)
    plugin.ctx.users.get_current_profile = lambda: profile
    with pytest.raises(PluginPermissionError):
        service.api_source_spec({'snapshot_id': snapshot.id, 'snapshot_version': snapshot.version, 'cleanup': False})


@pytest.mark.parametrize('changed', ['actor', 'scope', 'caller', 'permission', 'archived', 'version'])
def test_spec_rejects_changed_identity_access_or_snapshot(monkeypatch, changed):
    service, host, plugin, snapshot, _, _, _ = environment(monkeypatch)
    payload = {'snapshot_id': snapshot.id, 'snapshot_version': snapshot.version, 'cleanup': False}
    if changed == 'actor':
        monkeypatch.setattr(service, 'get_actor_user_id', lambda default=None: 8)
    elif changed == 'scope':
        monkeypatch.setattr(service, 'get_invocation_project_ids', lambda: (str(uuid4()),))
    elif changed == 'caller':
        monkeypatch.setattr(service, 'get_caller_plugin_id', lambda: 'other-plugin')
    elif changed == 'permission':
        from src.plugin_sdk.system.users import UserPermissionCheckResponse
        plugin.ctx.users.check_permission = lambda **_kwargs: UserPermissionCheckResponse(False)
    elif changed == 'archived':
        host.gateway.declared_v3_models['Project'].rows[0]['archived'] = True
    else:
        payload['snapshot_version'] += 1
    with pytest.raises(PluginConflictError if changed == 'version' else PluginPermissionError):
        service.api_source_spec(payload)


def test_cleanup_spec_does_not_need_a_live_user_but_requires_a_persisted_cleanup_state(monkeypatch):
    service, _, plugin, snapshot, _, store, _ = environment(monkeypatch)
    payload = {'snapshot_id': snapshot.id, 'snapshot_version': 0, 'cleanup': True}
    with pytest.raises(PluginPermissionError):
        service.api_source_spec(payload)
    store.cleanup(snapshot.id)
    monkeypatch.setattr(service, 'get_actor_user_id', lambda default=None: None)
    plugin.ctx.users = None
    assert service.api_source_spec(payload)['cleanup'] is True


@pytest.mark.parametrize('changed', [{'actor_user_id': 99}, {'cleanup': 'false'}, {'snapshot_version': True}, {'snapshot_id': '../foreign'}])
def test_spec_rejects_unknown_and_malformed_fields(monkeypatch, changed):
    from src.plugin_sdk.errors import PluginValidationError

    service, _, _, snapshot, _, _, _ = environment(monkeypatch)
    with pytest.raises(PluginValidationError):
        service.api_source_spec({'snapshot_id': snapshot.id, 'snapshot_version': snapshot.version, 'cleanup': False, **changed})


def test_old_worker_finish_cannot_revoke_a_new_snapshot_claim(monkeypatch):
    service, host, plugin, snapshot, _, store, _ = environment(monkeypatch)
    records = host.context().data.repository('CodeSnapshot')
    records.update(RecordKey(snapshot.id), UpdateRecord({'error_message': ''}), expected_version=snapshot.version)
    plugin.host_call_scm_provider = lambda *_args: pytest.fail('old claim cannot revoke new credentials')
    service.finish(plugin, SimpleNamespace(snapshot_id=snapshot.id, version=snapshot.version))
    assert store.get(snapshot.id).state == 'preparing'


@pytest.mark.parametrize('retain_source', [True, 1])
def test_broker_accepts_only_a_scoped_short_copy_and_persists_the_complete_claim(monkeypatch, retain_source):
    import json
    import base64
    import hashlib
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from backend.exceptions import Conflict
    service, host, plugin, snapshot, remote, store, source = environment(monkeypatch)
    pair = Ed25519PrivateKey.generate()
    private = pair.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH, serialization.NoEncryption()).decode()
    pub = pair.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()
    fingerprint = 'SHA256:' + base64.b64encode(hashlib.sha256(base64.b64decode(pub.split()[1])).digest()).decode().rstrip('=')
    accepted = SimpleNamespace(plugin_id='training-core', namespace=source.namespace, key=source.key,
        metadata={'secret_delegation_issuer': 'training-workspace', 'secret_delegation_purpose': 'git-source-archive',
            'secret_delegation_retain_source': retain_source}, expires_at=source.expires_at, revoked=False,
        claim_token='delegation-token', claim_id=str(uuid4()), claim_generation=1, key_version=1,
        value=json.dumps({'kind': 'ssh_key', 'private_key': private, 'known_hosts': 'host-key'}))
    plugin.host_resolve_secret = lambda *_: accepted
    plugin.host_describe_secret = lambda *_: {'plugin_id': accepted.plugin_id, 'namespace': accepted.namespace,
        'key': accepted.key, 'revoked': accepted.revoked, 'expires_at': accepted.expires_at,
        'metadata': accepted.metadata, 'key_version': accepted.key_version}
    calls = []
    def provider(operation, payload):
        calls.append((operation, payload))
        if operation == 'training.snapshot.key.policy':
            return {'project_id': source.project_id, 'code_repository_id': source.repository_id,
                'ssh_clone_url': remote.url, 'ssh_known_hosts': 'host-key'}
        assert operation == 'training.snapshot.key.ensure'
        assert payload['actor'] == {'user_id': 7} and payload['access'] == 'read'
        assert payload['code_repository_id'] == source.repository_id
        return {'code_repository_id': source.repository_id, 'consumer_resource_id': source.id,
            'purpose': 'code_snapshot', 'access': 'read', 'state': 'active', 'fingerprint': fingerprint,
            'ssh_known_hosts': 'host-key', 'grant_id': str(uuid4())}
    plugin.host_call_scm_provider = provider
    plugin.plugin_id = 'training-core'
    issued = []
    plugin.host_issue_invocation_delegation = lambda **kwargs: issued.append(kwargs) or SimpleNamespace(reference='native-delegation')
    def delegated(target, api, reference, purpose, payload):
        assert target == 'training-core' and api == 'training.code_snapshot.native_prepare'
        assert issued[-1]['final_user_id'] == source.actor_user_id and issued[-1]['project_ids'] == (source.project_id,)
        return service.native_prepare(payload)
    plugin.call_plugin_api_delegated = delegated
    monkeypatch.setattr(service, 'get_caller_plugin_id', lambda: 'training-core')
    monkeypatch.setattr(service, 'get_invocation_delegation_id', lambda: 'delegated')
    claim = SimpleNamespace(snapshot_id=snapshot.id, project_id=snapshot.project_id,
        repository_url=remote.url, ref=snapshot.ref, version=snapshot.version)
    if retain_source is not True:
        with pytest.raises(PluginConflictError):
            service.resolve(plugin, claim)
        assert store.get(snapshot.id).state == 'preparing'
        return
    binding = service.resolve(plugin, claim)
    saved = store.get(snapshot.id)
    assert saved.state == 'ready'
    assert (saved.claim_id, saved.claim_generation, saved.claim_token) == (accepted.claim_id, 1, accepted.claim_token)
    assert binding.namespace == source.namespace and binding.key == source.key
    assert [operation for operation, _ in calls] == ['training.snapshot.key.policy', 'training.snapshot.key.ensure']
    assert not host.gateway.declared_v3_models.get('TrainingProjectSecret')
    assert all('claim_token' not in row['payload_json'] for row in host.gateway.declared_v3_models['JobOutboxEvent'].rows)


def test_legacy_empty_snapshot_ref_uses_the_same_default_branch_as_the_worker(monkeypatch):
    service, host, plugin, snapshot, remote, _, _ = environment(monkeypatch)
    changed = host.context().data.repository('CodeSnapshot').update(RecordKey(snapshot.id), UpdateRecord({'ref': ''}), expected_version=snapshot.version)
    claim = SimpleNamespace(snapshot_id=snapshot.id, project_id=snapshot.project_id, repository_url=remote.url,
        ref=remote.default_branch, version=changed.version)
    current, _ = service._claim_facts(plugin, claim)
    assert current.ref == ''


@pytest.mark.parametrize('archive_failure', [False, True])
def test_existing_worker_resolves_and_finishes_managed_source_without_an_editor(archive_failure):
    from backend.services.code_snapshot_worker_v3 import CodeSnapshotWorkerDependencies, CodeSnapshotWorkerV3Service, CredentialBinding, SourceArchive
    from test_v3_code_snapshot_materialization import _host, _git_snapshot, NOW

    host = _host()
    _, snapshot_id = _git_snapshot(host)
    remote = host.gateway.declared_v3_models['CodeRepository'].rows[0]
    remote.update(external_id=str(uuid4()), credential_ref='')
    calls = []

    def archive(**kwargs):
        assert kwargs['credential_namespace'] == 'snapshot-source'
        assert kwargs['credential_key'] == snapshot_id
        if archive_failure:
            raise RuntimeError('archive unavailable')
        return SourceArchive('code/managed.tar.gz', 'd' * 64, 123, 'a' * 40)

    dependencies = CodeSnapshotWorkerDependencies(create_git_archive=archive, storage_head_size=lambda _key: 0,
        storage_sha256=lambda _key: '', storage_delete=lambda _key: None,
        resolve_credential=lambda *_args: pytest.fail('no user Secret is selected'),
        revoke_credential=lambda *_args: pytest.fail('source cleanup owns this credential'),
        resolve_managed_credential=lambda claim: calls.append(('resolve', claim.snapshot_id)) or CredentialBinding('snapshot-source', claim.snapshot_id, 'claim'),
        finish_managed_source=lambda claim: calls.append(('finish', claim.snapshot_id)))
    result = CodeSnapshotWorkerV3Service(host.context().data, dependencies).materialize({'snapshot_id': snapshot_id}, now=NOW)
    assert result['status'] == ('failed' if archive_failure else 'ready')
    assert calls == [('resolve', snapshot_id), ('finish', snapshot_id)]



def test_failure_chain_text_keeps_wrapped_cause_reason() -> None:
    """清理失败日志必须带出被包装的真实原因。

    ``_cleanup_one`` 抛的是 RuntimeError('snapshot source cleanup is
    incomplete')，真实原因（实测是 scm-gitea 的 ssh_known_hosts 未配置）
    只在 __cause__ 里。只打 str(exc) 时运维看到的永远是包装文案，定位不到
    配置缺失。
    """
    from backend.services.managed_snapshot_sources import _failure_chain_text

    try:
        try:
            raise RuntimeError('ssh_known_hosts 未配置')
        except RuntimeError as inner:
            raise RuntimeError('snapshot source cleanup is incomplete') from inner
    except RuntimeError as outer:
        text = _failure_chain_text(outer)

    assert 'snapshot source cleanup is incomplete' in text
    assert 'ssh_known_hosts' in text, f'被包装的真实原因丢失: {text}'


def test_failure_chain_text_handles_self_reference() -> None:
    """异常链出现自引用时不能死循环。"""
    from backend.services.managed_snapshot_sources import _failure_chain_text

    error = RuntimeError('boom')
    error.__cause__ = error

    assert 'boom' in _failure_chain_text(error)
