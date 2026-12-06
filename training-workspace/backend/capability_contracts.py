from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Protocol
from uuid import UUID

from .exceptions import WorkspaceProtocolError


_PLUGIN = 'training-workspace'
_NAMESPACE = 'runtime-capability'
_REFERENCE_FIELDS = frozenset({
    'plugin_id', 'namespace', 'key', 'secret_ref', 'key_version',
    'masked_value', 'metadata', 'expires_at', 'revoked',
})


def _uuid(value: object) -> str:
    if type(value) is not str or str(UUID(value)) != value:
        raise ValueError('capability Secret identity is invalid')
    return value


def _positive(value: object) -> int:
    if type(value) is not int or not 1 <= value < 2**63:
        raise ValueError('capability Secret version is invalid')
    return value


def _expiry(value: object) -> datetime:
    """解析检查点时间，不替无时区输入补造时区。"""
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00')) if type(value) is str else value
    if type(parsed) is not datetime or parsed.tzinfo is None or parsed.utcoffset() is None:
        raise WorkspaceProtocolError('capability Secret expiry is invalid')
    return parsed


@dataclass(frozen=True)
class CapabilitySecretIntent:
    project_id: str
    workspace_id: str
    user_id: int
    operation_id: str
    lease_id: str
    fencing_epoch: int
    scopes: tuple[str, ...]
    audience: str
    expires_at: datetime
    now: datetime

    def __post_init__(self) -> None:
        for value in (self.project_id, self.workspace_id, self.operation_id, self.lease_id):
            _uuid(value)
        _positive(self.user_id)
        _positive(self.fencing_epoch)
        if self.audience not in {'runtime', 'inference'} or type(self.scopes) is not tuple:
            raise ValueError('capability Secret scope is invalid')
        allowed = {'git:read', 'git:write', 'workspace:activity', 'training:submit'}
        if self.audience == 'inference':
            allowed = {'inference:use'}
        if not self.scopes or any(type(scope) is not str or scope not in allowed for scope in self.scopes):
            raise ValueError('capability Secret scope is invalid')
        if tuple(sorted(set(self.scopes))) != self.scopes:
            raise ValueError('capability Secret scope is invalid')
        if not _expiry(self.now) < _expiry(self.expires_at) <= self.now + timedelta(days=1):
            raise ValueError('capability Secret lifetime is invalid')

    @property
    def key(self) -> str:
        suffix = 'active' if self.audience == 'runtime' else 'inference'
        return f'workspace-{self.workspace_id}-{self.operation_id}-{suffix}'

    @property
    def secret_ref(self) -> str:
        return f'plugin-secret://{_PLUGIN}/{_NAMESPACE}/{self.key}'

    @property
    def metadata(self) -> dict[str, object]:
        return {
            'purpose': 'workspace_runtime_capability', 'project_id': self.project_id,
            'workspace_id': self.workspace_id, 'user_id': self.user_id,
            'operation_id': self.operation_id, 'lease_id': self.lease_id,
            'fencing_epoch': self.fencing_epoch, 'audience': self.audience,
            'scopes': list(self.scopes),
        }

    def payload(self) -> dict[str, object]:
        return {key: value for key, value in self.metadata.items() if key != 'purpose'} | {
            'created_at': self.now.isoformat(), 'expires_at': self.expires_at.isoformat(),
        }

    @classmethod
    def from_payload(cls, payload: object) -> 'CapabilitySecretIntent':
        fields = {'project_id', 'workspace_id', 'user_id', 'operation_id', 'lease_id',
            'fencing_epoch', 'audience', 'scopes', 'created_at', 'expires_at'}
        if type(payload) is not dict or set(payload) != fields or type(payload['scopes']) is not list:
            raise ValueError('capability Secret checkpoint is invalid')
        if type(payload['created_at']) is not str or type(payload['expires_at']) is not str:
            raise ValueError('capability Secret checkpoint time is invalid')
        return cls(
            project_id=payload['project_id'], workspace_id=payload['workspace_id'], user_id=payload['user_id'],
            operation_id=payload['operation_id'], lease_id=payload['lease_id'], fencing_epoch=payload['fencing_epoch'],
            scopes=tuple(payload['scopes']), audience=payload['audience'],
            expires_at=_expiry(payload['expires_at']), now=_expiry(payload['created_at']),
        )


@dataclass(frozen=True)
class CapabilitySecretClaim:
    secret_ref: str
    token_hash: str
    claim_id: str
    claim_generation: int
    expires_at: datetime

    def __post_init__(self) -> None:
        secret_key(self.secret_ref)
        if type(self.token_hash) is not str or len(self.token_hash) != 64 or any(c not in '0123456789abcdef' for c in self.token_hash):
            raise ValueError('capability Secret digest is invalid')
        _uuid(self.claim_id)
        _positive(self.claim_generation)
        _expiry(self.expires_at)


class CapabilitySecretHost(Protocol):
    def host_claim_secret(self, namespace: str, key: str, value: str, claim_token: str, *, metadata: dict[str, object], expires_at: datetime) -> object: ...
    def host_describe_secret(self, namespace: str, key: str) -> object: ...
    def host_resolve_secret(self, namespace: str, key: str) -> object: ...
    def host_delete_claimed_secret(self, namespace: str, key: str, claim_token: str, claim_id: str, claim_generation: int) -> object: ...


def secret_key(secret_ref: str) -> str:
    prefix = f'plugin-secret://{_PLUGIN}/{_NAMESPACE}/workspace-'
    if type(secret_ref) is not str or not secret_ref.startswith(prefix):
        raise ValueError('capability SecretRef is invalid')
    key = secret_ref.rsplit('/', 1)[-1]
    body = key.removeprefix('workspace-')
    if len(body) < 74 or body[36:37] != '-' or body[73:] not in {'-active', '-inference'}:
        raise ValueError('capability SecretRef is invalid')
    _uuid(body[:36])
    _uuid(body[37:73])
    return key


def _claim_token(secret_ref: str) -> str:
    secret_key(secret_ref)
    return sha256(secret_ref.encode('ascii')).hexdigest()
