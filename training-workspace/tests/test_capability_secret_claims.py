from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.plugin_sdk.errors import PluginConflictError


@dataclass
class SecretRow:
    value: str = field(repr=False)
    claim_token: str = field(repr=False)
    metadata: dict
    expiry: datetime
    claim_id: str = field(default_factory=lambda: str(uuid4()))
    generation: int = 1
    revoked: bool = False


class SecretHost:
    def __init__(self):
        self.rows = {}
        self.deletions = []
        self.fail_delete = False

    def reference(self, namespace, key):
        row = self.rows[(namespace, key)]
        return {
            'plugin_id': 'training-workspace', 'namespace': namespace, 'key': key,
            'secret_ref': f'plugin-secret://training-workspace/{namespace}/{key}',
            'key_version': 1, 'masked_value': '***ENCRYPTED***', 'metadata': row.metadata,
            'expires_at': row.expiry.isoformat(), 'revoked': row.revoked,
        }

    def host_claim_secret(self, namespace, key, value, claim_token, *, metadata, expires_at):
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
        return self.reference(namespace, key)

    def host_resolve_secret(self, namespace, key):
        row = self.rows[(namespace, key)]
        if row.revoked:
            raise KeyError('revoked')
        return SimpleNamespace(
            plugin_id='training-workspace', namespace=namespace, key=key,
            secret_ref=f'plugin-secret://training-workspace/{namespace}/{key}', value=row.value,
            key_version=1, claim_token=row.claim_token, claim_id=row.claim_id, claim_generation=row.generation,
        )

    def host_delete_claimed_secret(self, namespace, key, claim_token, claim_id, claim_generation):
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
    from backend.capability_contracts import CapabilitySecretIntent

    now = datetime(2026, 10, 24, 8, tzinfo=timezone.utc)
    return CapabilitySecretIntent(
        project_id=str(uuid4()), workspace_id=str(uuid4()), user_id=7,
        operation_id=str(uuid4()), lease_id=str(uuid4()), fencing_epoch=3,
        scopes=('git:read', 'git:write'), audience='runtime', expires_at=now + timedelta(hours=1), now=now,
    )


def test_concurrent_issuers_recover_same_claim_hash_and_expiry():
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
    from backend.capability_contracts import CapabilitySecretIntent

    request = intent()
    assert CapabilitySecretIntent.from_payload(request.payload()) == request
    assert set(request.payload()) == {'project_id', 'workspace_id', 'user_id', 'operation_id', 'lease_id', 'fencing_epoch', 'audience', 'scopes', 'created_at', 'expires_at'}


@pytest.mark.parametrize('changed', [
    {'unknown': True}, {'user_id': True}, {'scopes': 'git:write'}, {'fencing_epoch': 0},
    {'created_at': '2026-10-24T08:00:00'}, {'expires_at': 'not-a-time'},
])
def test_intent_checkpoint_rejects_unknown_fields_and_invalid_values(changed):
    from backend.capability_contracts import CapabilitySecretIntent
    from backend.exceptions import WorkspaceProtocolError

    with pytest.raises((ValueError, WorkspaceProtocolError)):
        CapabilitySecretIntent.from_payload({**intent().payload(), **changed})


def test_orphan_recovery_only_resolves_and_deletes_existing_claim():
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
    from backend.exceptions import WorkspaceProtocolError
    from backend.services.capability_secrets import claim_capability_secret

    host, request = SecretHost(), intent()
    claim_capability_secret(host, request, 'a' * 64)
    values = {'project_id': str(uuid4()), 'lease_id': str(uuid4()), 'user_id': 8, 'scopes': ('git:read',), 'fencing_epoch': 4}
    with pytest.raises(WorkspaceProtocolError):
        claim_capability_secret(host, replace(request, **{changed: values[changed]}), 'b' * 64)
    assert not host.deletions


def test_old_cleanup_cannot_delete_replacement_claim():
    from backend.services.capability_secrets import claim_capability_secret, delete_capability_secret

    host, request = SecretHost(), intent()
    old = claim_capability_secret(host, request, 'a' * 64)
    delete_capability_secret(host, old)
    new = claim_capability_secret(host, request, 'b' * 64)
    delete_capability_secret(host, old)
    assert new.claim_generation == 2
    assert host.rows[('runtime-capability', request.key)].revoked is False


def test_runtime_and_inference_and_operations_have_independent_claims():
    from backend.services.capability_secrets import claim_capability_secret

    host, request = SecretHost(), intent()
    runtime = claim_capability_secret(host, request, 'a' * 64)
    inference = claim_capability_secret(host, replace(request, audience='inference', scopes=('inference:use',)), 'b' * 64)
    later = claim_capability_secret(host, replace(request, operation_id=str(uuid4())), 'c' * 64)
    assert len({runtime.secret_ref, inference.secret_ref, later.secret_ref}) == 3


@pytest.mark.parametrize('response', [None, {}, {'deleted': 1, 'replayed': False, 'stale': False}, {'deleted': False, 'replayed': False, 'stale': False}, {'deleted': True, 'replayed': True, 'stale': False}, {'deleted': True, 'replayed': False, 'stale': False, 'unknown': True}])
def test_delete_rejects_malformed_response(response):
    from backend.exceptions import WorkspaceProtocolError
    from backend.services.capability_secrets import claim_capability_secret, delete_capability_secret

    host, request = SecretHost(), intent()
    claim = claim_capability_secret(host, request, 'a' * 64)
    host.host_delete_claimed_secret = lambda *_args: response
    with pytest.raises(WorkspaceProtocolError):
        delete_capability_secret(host, claim)


def test_failed_grant_write_does_not_delete_another_issuers_claim():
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
    from backend.capability_contracts import secret_key

    with pytest.raises(ValueError):
        secret_key(reference)
