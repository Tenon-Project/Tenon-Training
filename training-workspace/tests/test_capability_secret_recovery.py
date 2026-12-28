"""校验能力密钥撤销与孤儿申领的持久化恢复、并发竞态与检查点防篡改边界。

覆盖：删除失败后待清理项持久化并可重放、过期授权先撤权再清理、旧租约与他租约
互不影响、游标分批覆盖全部待清理项、败者写入失败不误删胜者凭据、孤儿凭据在操作
终态后按窗口清理、重放签发不延长原过期时间，以及检查点作用域被篡改与工作载荷
非类型化时拒绝执行。
"""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from test_capability_secret_claims import SecretHost
from test_v3_capability_reads import OPERATION_ID, _host, _start, _workspace


def environment():
    """搭建带活跃租约与固定时钟的能力凭据环境，接好假密钥宿主。

    Returns:
        tuple: (假宿主, 假密钥宿主, 能力仓储, 能力服务, 签发请求, 基准时间)。
    """
    from backend.repositories.capability import WorkspaceCapabilityRepository
    from backend.services.capability import WorkspaceCapabilityService
    from backend.services.capability_secrets import claim_capability_secret, delete_capability_secret, recover_capability_secret

    host, secret_host = _host(), SecretHost()
    project_id, lease_id = str(uuid4()), str(uuid4())
    workspace_id = str(_workspace(host, project_id=project_id, owner_user_id=21).id)
    _start(host, workspace_id, lease_id)
    now = datetime(2026, 10, 24, 8, tzinfo=timezone.utc)
    repository = WorkspaceCapabilityRepository(host.context().data)
    lease = {'workspace_id': workspace_id, 'lease_id': lease_id, 'fencing_epoch': 3,
        'placement_version': 2, 'active': True, 'expires_at': (now + timedelta(minutes=30)).isoformat()}
    service = WorkspaceCapabilityService(repository, resolve_runtime_lease=lambda _id: dict(lease),
        store_secret=lambda intent, token: claim_capability_secret(secret_host, intent, token),
        delete_secret=lambda claim: delete_capability_secret(secret_host, claim),
        recover_secret=lambda intent, current: recover_capability_secret(secret_host, intent, current), now=lambda: now)
    request = {'workspace_id': workspace_id, 'project_id': project_id, 'user_id': 21,
        'operation_id': OPERATION_ID, 'scopes': ('git:read', 'git:write')}
    return host, secret_host, repository, service, request, now


def test_failed_secret_delete_is_durable_and_retried_without_active_grant():
    """验证密钥删除失败时授权先失效并留下待清理项，恢复后重放成功且不重复计数。"""
    host, secret_host, repository, service, request, now = environment()
    issued = service.issue(**request)
    secret_host.fail_delete = True
    assert service.revoke_workspace(request['workspace_id'], reason='membership_changed') == 1
    assert repository.get_active_grant_for_lease(workspace_id=request['workspace_id'], lease_id=issued['lease_id'], fencing_epoch=3) is None
    pending = repository.pending_secret_cleanup(now=now).items
    assert len(pending) == 1
    assert pending[0].secret_ref == issued['secret_ref']
    secret_host.fail_delete = False
    assert service.cleanup_revoked_secrets() == {'completed': 1, 'failed': 0, 'next_cursor': None}
    assert not repository.pending_secret_cleanup(now=now).items
    assert service.cleanup_revoked_secrets() == {'completed': 0, 'failed': 0, 'next_cursor': None}
    assert host.gateway.declared_v3_models['WorkspaceCapabilityGrant'].rows[0]['secret_deleted_at'] == now


def test_delete_success_before_ack_failure_can_be_replayed(monkeypatch):
    """验证密钥已删除但确认写库失败时，待清理项保留并可重放完成。"""
    from backend.repositories.capability import WorkspaceCapabilityRepository

    _, secret_host, repository, service, request, now = environment()
    service.issue(**request)
    original = WorkspaceCapabilityRepository.complete_secret_cleanup

    def unavailable(*_args, **_kwargs):
        """模拟确认写库不可用，用于制造删除成功但回执丢失的窗口。"""
        raise RuntimeError('database unavailable')

    monkeypatch.setattr(WorkspaceCapabilityRepository, 'complete_secret_cleanup', unavailable)
    service.revoke_workspace(request['workspace_id'], reason='workspace_stopped')
    assert next(iter(secret_host.rows.values())).revoked
    assert len(repository.pending_secret_cleanup(now=now).items) == 1
    monkeypatch.setattr(WorkspaceCapabilityRepository, 'complete_secret_cleanup', original)
    assert service.cleanup_revoked_secrets() == {'completed': 1, 'failed': 0, 'next_cursor': None}


@pytest.mark.parametrize('changed', ['operation', 'workspace', 'binding', 'policy'])
def test_stale_start_cannot_commit_new_grant(changed):
    """验证操作取消、期望停止、绑定漂移或策略降级时不得提交新的能力授权。"""
    host, _, repository, service, request, _ = environment()
    models = host.gateway.declared_v3_models
    if changed == 'operation':
        models['WorkspaceOperation'].rows[0]['state'] = 'cancelled'
    elif changed == 'workspace':
        models['Workspace'].rows[0]['desired_state'] = 'stopped'
    elif changed == 'binding':
        models['WorkspaceRuntimeBinding'].rows[0]['lease_id'] = str(uuid4())
    else:
        models['WorkspaceCodeAccessPolicy'].rows[0]['role'] = 'read'
    with pytest.raises(ValueError):
        service.issue(**request)
    assert not models['WorkspaceCapabilityGrant'].rows
    assert repository.get_active_grant_for_lease(workspace_id=request['workspace_id'], lease_id=str(uuid4()), fencing_epoch=3) is None


def test_expired_grant_is_revoked_before_secret_cleanup():
    """验证过期授权在密钥清理前先被标记撤销，且撤销原因为 expired。"""
    host, _, repository, service, request, now = environment()
    service.issue(**request)
    rows = host.gateway.declared_v3_models['WorkspaceCapabilityGrant'].rows
    rows[0]['expires_at'] = now - timedelta(seconds=1)
    pending = repository.pending_secret_cleanup(now=now).items
    assert len(pending) == 1
    assert rows[0]['revoked_at'] == now
    assert rows[0]['revoke_reason'] == 'expired'


def test_old_lease_cleanup_does_not_revoke_other_lease_claim():
    """验证针对旧租约的清理不影响他租约的活跃授权，也不产生待清理项。"""
    host, _, repository, service, request, now = environment()
    issued = service.issue(**request)
    assert service.revoke_workspace(request['workspace_id'], reason='workspace_start_superseded', lease_id=str(uuid4())) == 0
    assert repository.get_active_grant_for_lease(workspace_id=request['workspace_id'], lease_id=issued['lease_id'], fencing_epoch=3) is not None
    assert not repository.pending_secret_cleanup(now=now).items


def test_cleanup_cursor_reaches_later_batches_even_if_earlier_deletes_failed():
    """验证游标分批覆盖全部待清理项，末批游标为空且重复查询结果稳定。"""
    from hashlib import sha256

    host, _, repository, service, request, now = environment()
    service.issue(**request)
    rows = host.gateway.declared_v3_models['WorkspaceCapabilityGrant'].rows
    source = dict(rows[0])
    rows.clear()
    for index in range(201):
        digest = sha256(f'grant-{index}'.encode()).hexdigest()
        rows.append({**source, 'id': f'{index:08x}-0000-4000-8000-000000000000',
            'token_hash': digest, 'token_hash_prefix': digest[:16], 'revoked_at': now,
            'revoke_reason': 'workspace_stopped'})
    first = repository.pending_secret_cleanup(now=now)
    second = repository.pending_secret_cleanup(now=now, after_id=first.next_cursor)
    third = repository.pending_secret_cleanup(now=now, after_id=second.next_cursor)
    assert [len(batch.items) for batch in (first, second, third)] == [100, 100, 1]
    assert len({item.grant_id for batch in (first, second, third) for item in batch.items}) == 201
    assert third.next_cursor is None
    assert repository.pending_secret_cleanup(now=now).items == first.items


def test_losing_writer_failure_keeps_successful_writers_claim(monkeypatch):
    """验证败者写入失败不会删除胜者已提交的授权与密钥凭据。"""
    from backend.repositories.capability import WorkspaceCapabilityRepository
    from backend.services.capability import WorkspaceCapabilityService
    from backend.services.capability_secrets import claim_capability_secret, delete_capability_secret, recover_capability_secret

    host, secret_host, repository, successful, request, now = environment()
    other_repository = WorkspaceCapabilityRepository(host.context().data)
    original = WorkspaceCapabilityRepository.replace_active_grant
    winner = []

    def write(self, **kwargs):
        """只允许胜者仓储落库，败者仓储写入时抛错模拟竞态失败。"""
        if self is other_repository:
            raise RuntimeError('losing writer failed')
        return original(self, **kwargs)

    def claim(intent, token):
        """申领密钥后让胜者先完成提交，构造败者滞后的时序。"""
        claimed = claim_capability_secret(secret_host, intent, token)
        winner.append(successful.issue(**request))
        return claimed

    monkeypatch.setattr(WorkspaceCapabilityRepository, 'replace_active_grant', write)
    losing = WorkspaceCapabilityService(other_repository, resolve_runtime_lease=successful._resolve_runtime_lease,
        store_secret=claim, delete_secret=lambda value: delete_capability_secret(secret_host, value),
        recover_secret=lambda intent, current: recover_capability_secret(secret_host, intent, current), now=lambda: now)
    with pytest.raises(RuntimeError, match='losing writer failed'):
        losing.issue(**request)
    active = repository.get_active_grant_for_lease(workspace_id=request['workspace_id'], lease_id=winner[0]['lease_id'], fencing_epoch=3)
    assert active is not None
    assert not secret_host.deletions
    assert not next(iter(secret_host.rows.values())).revoked


def test_orphan_claim_survives_database_failure_and_is_cleaned_after_terminal_start(monkeypatch):
    """验证授权写库失败留下孤儿凭据，操作终态后按观察窗口收敛为 complete。"""
    from backend.repositories.capability import WorkspaceCapabilityRepository

    host, secret_host, repository, service, request, now = environment()

    def unavailable(*_args, **_kwargs):
        """模拟授权写库不可用，制造已申领但未落授权的孤儿状态。"""
        raise RuntimeError('grant write unavailable')

    monkeypatch.setattr(WorkspaceCapabilityRepository, 'replace_active_grant', unavailable)
    with pytest.raises(RuntimeError, match='grant write unavailable'):
        service.issue(**request)
    operation = host.gateway.declared_v3_models['WorkspaceOperation'].rows[0]
    assert operation['capability_cleanup_state'] == 'pending'
    assert operation['result_json']['capability_intents']['runtime']['operation_id'] == OPERATION_ID
    assert not host.gateway.declared_v3_models['WorkspaceCapabilityGrant'].rows
    assert not next(iter(secret_host.rows.values())).revoked
    operation['state'] = 'failed'
    assert service.cleanup_orphan_secrets() == {'completed': 0, 'failed': 0, 'next_cursor': None}
    assert next(iter(secret_host.rows.values())).revoked
    assert operation['capability_cleanup_state'] == 'watch'
    service._now = lambda: now + timedelta(hours=1, seconds=1)
    assert service.cleanup_orphan_secrets() == {'completed': 1, 'failed': 0, 'next_cursor': None}
    assert operation['capability_cleanup_state'] == 'complete'
    assert not repository.pending_orphan_cleanup().items


def test_late_claim_is_revisited_until_original_expiry():
    """验证迟到的申领在观察窗口内被反复回访，直到原过期时间后才收敛清理。"""
    from backend.services.capability_secrets import claim_capability_secret

    host, secret_host, repository, service, request, now = environment()
    delayed = []

    def interrupted(intent, _token):
        """记录意图后在申领前中断，模拟迟到的凭据写入。"""
        delayed.append(intent)
        raise RuntimeError('interrupted before claim')

    service._store_secret = interrupted
    with pytest.raises(RuntimeError, match='interrupted before claim'):
        service.issue(**request)
    operation = host.gateway.declared_v3_models['WorkspaceOperation'].rows[0]
    operation['state'] = 'cancelled'
    service.cleanup_orphan_secrets()
    assert operation['capability_cleanup_state'] == 'watch'
    assert not secret_host.rows
    claim_capability_secret(secret_host, delayed[0], 'a' * 64)
    assert not next(iter(secret_host.rows.values())).revoked
    service.cleanup_orphan_secrets()
    assert next(iter(secret_host.rows.values())).revoked
    assert len(repository.pending_orphan_cleanup().items) == 1
    service._now = lambda: now + timedelta(hours=2)
    service.cleanup_orphan_secrets()
    assert not repository.pending_orphan_cleanup().items


def test_reservation_replay_cannot_extend_original_expiry():
    """验证重复签发沿用原过期时间，且不重开已完成的孤儿清理。"""
    host, _, _, service, request, now = environment()
    issued = service.issue(**request)
    service._now = lambda: now + timedelta(minutes=5)
    replay = service.issue(**request)
    assert replay['expires_at'] == issued['expires_at']
    operation = host.gateway.declared_v3_models['WorkspaceOperation'].rows[0]
    assert operation['capability_cleanup_state'] == 'complete'
    operation['state'] = 'failed'
    assert service.cleanup_orphan_secrets() == {'completed': 0, 'failed': 0, 'next_cursor': None}


def test_orphan_cleanup_rejects_checkpoint_scope_tampering():
    """验证检查点作用域被篡改时查询即报错，且不触发任何密钥删除。"""
    host, secret_host, repository, service, request, _ = environment()

    def interrupted(_intent, _token):
        """在申领阶段直接中断，留下待清理的孤儿检查点。"""
        raise RuntimeError('interrupted')

    service._store_secret = interrupted
    with pytest.raises(RuntimeError):
        service.issue(**request)
    operation = host.gateway.declared_v3_models['WorkspaceOperation'].rows[0]
    operation['state'] = 'failed'
    operation['result_json']['capability_intents']['runtime']['workspace_id'] = str(uuid4())
    with pytest.raises(ValueError, match='scope differs'):
        repository.pending_orphan_cleanup()
    assert not secret_host.deletions


@pytest.mark.parametrize('payload', [None, [], {'unknown': True}, {'workspace_id': str(uuid4())}])
def test_cleanup_worker_rejects_untyped_or_expanded_payload(payload):
    """验证清理 worker 拒绝非字典载荷、空载荷与携带未知字段的载荷。"""
    from backend.services.capability import capability_cleanup_worker

    with pytest.raises(ValueError):
        capability_cleanup_worker(payload)
