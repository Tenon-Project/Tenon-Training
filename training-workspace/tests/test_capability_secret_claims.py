"""校验能力密钥申领的并发收敛、冲突重试、检查点往返与清理隔离边界。

覆盖：并发申领恢复出同一哈希与有效期、补读缺失时保留可重试冲突、意图检查点
往返不含令牌且拒绝非法字段、孤儿恢复只撤销已有申领、跨作用域与过期清理不得
误删他人凭据，以及删除响应畸形时按协议错误拒绝。
"""

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.plugin_sdk.errors import PluginConflictError


@dataclass
class SecretRow:
    """假宿主中一条已落库的能力密钥记录，repr 屏蔽明文与申领令牌。"""

    value: str = field(repr=False)
    claim_token: str = field(repr=False)
    metadata: dict
    expiry: datetime
    claim_id: str = field(default_factory=lambda: str(uuid4()))
    generation: int = 1
    revoked: bool = False


class SecretHost:
    """假宿主密钥服务：按 (命名空间, 键) 存行，模拟申领、解析与删除语义。"""

    def __init__(self):
        """初始化行存储、删除记录与删除失败开关。"""
        self.rows = {}
        self.deletions = []
        self.fail_delete = False

    def reference(self, namespace, key):
        """返回该键的脱敏引用信息，不含明文值。"""
        row = self.rows[(namespace, key)]
        return {
            'plugin_id': 'training-workspace', 'namespace': namespace, 'key': key,
            'secret_ref': f'plugin-secret://training-workspace/{namespace}/{key}',
            'key_version': 1, 'masked_value': '***ENCRYPTED***', 'metadata': row.metadata,
            'expires_at': row.expiry.isoformat(), 'revoked': row.revoked,
        }

    def host_claim_secret(self, namespace, key, value, claim_token, *, metadata, expires_at):
        """模拟宿主申领：新建或复用已撤销行，占用不一致时抛冲突错误。"""
        row = self.rows.get((namespace, key))
        created = row is None or row.revoked
        if row is not None and not row.revoked:
            if (row.value, row.claim_token, row.metadata, row.expiry) != (value, claim_token, metadata, expires_at):
                raise PluginConflictError('occupied')
        if created:
            row = SecretRow(value, claim_token, dict(metadata), expires_at, generation=1 if row is None else row.generation + 1)
            self.rows[(namespace, key)] = row
        return {
            **self.reference(namespace, key), 'claim_token': claim_token,
            'claim_id': row.claim_id, 'claim_generation': row.generation, 'created': created,
        }

    def host_describe_secret(self, namespace, key):
        """返回该键的脱敏引用信息，供上层校验存在性。"""
        return self.reference(namespace, key)

    def host_resolve_secret(self, namespace, key):
        """解析出明文与申领凭证；已撤销的键抛 KeyError 表示不存在。"""
        row = self.rows[(namespace, key)]
        if row.revoked:
            raise KeyError('revoked')
        return SimpleNamespace(
            plugin_id='training-workspace', namespace=namespace, key=key,
            secret_ref=f'plugin-secret://training-workspace/{namespace}/{key}', value=row.value,
            key_version=1, claim_token=row.claim_token, claim_id=row.claim_id, claim_generation=row.generation,
        )

    def host_delete_claimed_secret(self, namespace, key, claim_token, claim_id, claim_generation):
        """按申领凭证删除密钥；凭证不匹配视为过期，重复删除标记为重放。"""
        if self.fail_delete:
            raise RuntimeError('Secret service unavailable')
        row = self.rows.get((namespace, key))
        self.deletions.append((namespace, key, claim_generation))
        if row is None or (row.claim_token, row.claim_id, row.generation) != (claim_token, claim_id, claim_generation):
            return {'deleted': False, 'replayed': False, 'stale': True}
        replay = row.revoked
        row.revoked = True
        return {'deleted': not replay, 'replayed': replay, 'stale': False}


def intent():
    """构造一份固定时间基准的能力密钥申领意图，含项目、工作区与租约标识。

    Returns:
        CapabilitySecretIntent: 过期时间为基准时间加一小时的申领意图。
    """
    from backend.capability_contracts import CapabilitySecretIntent

    now = datetime(2026, 10, 24, 8, tzinfo=timezone.utc)
    return CapabilitySecretIntent(
        project_id=str(uuid4()), workspace_id=str(uuid4()), user_id=7,
        operation_id=str(uuid4()), lease_id=str(uuid4()), fencing_epoch=3,
        scopes=('git:read', 'git:write'), audience='runtime', expires_at=now + timedelta(hours=1), now=now,
    )


def test_concurrent_issuers_recover_same_claim_hash_and_expiry():
    """验证并发申领者收敛到同一结果与同一行，且返回结果不泄漏明文令牌。"""
    from backend.services.capability_secrets import claim_capability_secret

    host, request = SecretHost(), intent()
    winner = claim_capability_secret(host, request, 'a' * 64)
    repeated = claim_capability_secret(host, replace(request, now=request.now + timedelta(seconds=2), expires_at=request.expires_at + timedelta(seconds=2)), 'b' * 64)
    assert repeated == winner
    assert len(host.rows) == 1
    assert host.rows[('runtime-capability', request.key)].value == 'a' * 64
    assert 'a' * 64 not in repr(winner)


@pytest.mark.parametrize('missing_at', ('describe', 'resolve'))
def test_claim_conflict_preserves_retry_when_persisted_secret_is_unavailable(
    missing_at: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """事务回滚或并发删除导致补读缺失时，保留原始可重试冲突。"""

    from backend.services.capability_secrets import claim_capability_secret

    host, request = SecretHost(), intent()
    winner = claim_capability_secret(host, request, 'a' * 64) if missing_at == 'resolve' else None
    original_claim = host.host_claim_secret
    original_resolve = host.host_resolve_secret
    conflict = PluginConflictError('temporary storage conflict', retry_after=2)
    claim_failed = False
    resolve_failed = False

    def claim_once(*args: object, **kwargs: object) -> dict[str, object]:
        """模拟宿主在回滚完成后返回一次可重试冲突。"""
        nonlocal claim_failed
        if not claim_failed:
            claim_failed = True
            raise conflict
        return original_claim(*args, **kwargs)

    def resolve_once(namespace: str, key: str) -> object:
        """已存在材料在并发补读窗口失效一次。"""
        nonlocal resolve_failed
        if missing_at == 'resolve' and not resolve_failed:
            resolve_failed = True
            raise KeyError('secret not found')
        return original_resolve(namespace, key)

    monkeypatch.setattr(host, 'host_claim_secret', claim_once)
    monkeypatch.setattr(host, 'host_resolve_secret', resolve_once)
    with pytest.raises(PluginConflictError) as captured:
        claim_capability_secret(host, request, 'b' * 64)
    assert captured.value is conflict
    assert captured.value.retryable is True and captured.value.retry_after == 2
    assert not host.deletions
    if winner is None:
        assert host.rows == {}
    else:
        assert host.rows[('runtime-capability', request.key)].value == 'a' * 64
    recovered = claim_capability_secret(host, request, 'b' * 64)
    assert len(host.rows) == 1
    if winner is not None:
        assert recovered == winner
    else:
        from hashlib import sha256
        assert recovered.claim_generation == 1
        assert recovered.expires_at == request.expires_at
        assert recovered.token_hash == sha256(('b' * 64).encode()).hexdigest()
        assert host.rows[('runtime-capability', request.key)].value == 'b' * 64


def test_intent_checkpoint_round_trip_contains_no_token():
    """验证意图检查点往返保持等价，且载荷字段集合不含任何令牌或明文。"""
    from backend.capability_contracts import CapabilitySecretIntent

    request = intent()
    assert CapabilitySecretIntent.from_payload(request.payload()) == request
    assert set(request.payload()) == {'project_id', 'workspace_id', 'user_id', 'operation_id', 'lease_id', 'fencing_epoch', 'audience', 'scopes', 'created_at', 'expires_at'}


@pytest.mark.parametrize('changed', [
    {'unknown': True}, {'user_id': True}, {'scopes': 'git:write'}, {'fencing_epoch': 0},
    {'created_at': '2026-10-24T08:00:00'}, {'expires_at': 'not-a-time'},
])
def test_intent_checkpoint_rejects_unknown_fields_and_invalid_values(changed):
    """验证检查点携带未知字段、类型不符或时间格式非法时解析被拒。"""
    from backend.capability_contracts import CapabilitySecretIntent
    from backend.exceptions import WorkspaceProtocolError

    with pytest.raises((ValueError, WorkspaceProtocolError)):
        CapabilitySecretIntent.from_payload({**intent().payload(), **changed})


def test_orphan_recovery_only_resolves_and_deletes_existing_claim():
    """验证孤儿恢复只处理已存在的申领，无记录时不凭空创建。"""
    from backend.services.capability_secrets import claim_capability_secret, recover_capability_secret

    host, request = SecretHost(), intent()
    recover_capability_secret(host, request, request.now)
    assert not host.rows
    claim_capability_secret(host, request, 'a' * 64)
    recover_capability_secret(host, request, request.now)
    assert next(iter(host.rows.values())).revoked
    assert len(host.rows) == 1


@pytest.mark.parametrize('changed', ['project_id', 'lease_id', 'user_id', 'scopes', 'fencing_epoch'])
def test_claim_collision_cannot_reuse_other_scope(changed):
    """验证项目、租约、用户、作用域或纪元任一不同都构成冲突，不得复用他人凭据。"""
    from backend.exceptions import WorkspaceProtocolError
    from backend.services.capability_secrets import claim_capability_secret

    host, request = SecretHost(), intent()
    claim_capability_secret(host, request, 'a' * 64)
    values = {'project_id': str(uuid4()), 'lease_id': str(uuid4()), 'user_id': 8, 'scopes': ('git:read',), 'fencing_epoch': 4}
    with pytest.raises(WorkspaceProtocolError):
        claim_capability_secret(host, replace(request, **{changed: values[changed]}), 'b' * 64)
    assert not host.deletions


def test_old_cleanup_cannot_delete_replacement_claim():
    """验证旧申领的清理不会误删替代者新建的凭据，替代申领保持有效。"""
    from backend.services.capability_secrets import claim_capability_secret, delete_capability_secret

    host, request = SecretHost(), intent()
    old = claim_capability_secret(host, request, 'a' * 64)
    delete_capability_secret(host, old)
    new = claim_capability_secret(host, request, 'b' * 64)
    delete_capability_secret(host, old)
    assert new.claim_generation == 2
    assert host.rows[('runtime-capability', request.key)].revoked is False


def test_runtime_and_inference_and_operations_have_independent_claims():
    """验证运行时、推理受众与不同操作各自派生独立引用，互不覆盖。"""
    from backend.services.capability_secrets import claim_capability_secret

    host, request = SecretHost(), intent()
    runtime = claim_capability_secret(host, request, 'a' * 64)
    inference = claim_capability_secret(host, replace(request, audience='inference', scopes=('inference:use',)), 'b' * 64)
    later = claim_capability_secret(host, replace(request, operation_id=str(uuid4())), 'c' * 64)
    assert len({runtime.secret_ref, inference.secret_ref, later.secret_ref}) == 3


@pytest.mark.parametrize('response', [None, {}, {'deleted': 1, 'replayed': False, 'stale': False}, {'deleted': False, 'replayed': False, 'stale': False}, {'deleted': True, 'replayed': True, 'stale': False}, {'deleted': True, 'replayed': False, 'stale': False, 'unknown': True}])
def test_delete_rejects_malformed_response(response):
    """验证删除回执缺失、类型不符、语义矛盾或夹带未知字段时按协议错误拒绝。"""
    from backend.exceptions import WorkspaceProtocolError
    from backend.services.capability_secrets import claim_capability_secret, delete_capability_secret

    host, request = SecretHost(), intent()
    claim = claim_capability_secret(host, request, 'a' * 64)
    host.host_delete_claimed_secret = lambda *_args: response
    with pytest.raises(WorkspaceProtocolError):
        delete_capability_secret(host, claim)


def test_failed_grant_write_does_not_delete_another_issuers_claim():
    """验证后一次申领收敛到同一结果，且不触发对他人凭据的删除。"""
    from backend.services.capability_secrets import claim_capability_secret

    host, request = SecretHost(), intent()
    first = claim_capability_secret(host, request, 'a' * 64)
    second = claim_capability_secret(host, request, 'b' * 64)
    assert first == second
    assert not host.deletions


@pytest.mark.parametrize('reference', [
    'plugin-secret://other/runtime-capability/workspace-probe',
    'plugin-secret://training-workspace/workspace-inference/key',
    'plugin-secret://training-workspace/runtime-capability/workspace-probe',
])
def test_cleanup_ref_cannot_escape_capability_namespace(reference):
    """验证跨插件、跨命名空间与键名不符的清理引用在解析阶段被拒。"""
    from backend.capability_contracts import secret_key

    with pytest.raises(ValueError):
        secret_key(reference)
