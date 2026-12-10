"""Host-encrypted, restart-safe rendezvous secrets for declaration-only gangs."""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from re import fullmatch
from typing import Protocol
from uuid import UUID

from src.plugin_sdk.errors import PluginConflictError


_PLUGIN_ID = "training-scheduler"
_NAMESPACE = "gang-rendezvous"
_MAX_LIFETIME = timedelta(days=7)
_HEX_SECRET_PATTERN = r"[0-9a-f]{64}"


class _GangSecretIdentityMismatchError(ValueError):
    """Host material is well-formed but no longer owns the persisted claim."""


class GangSecretHost(Protocol):
    def host_claim_secret(
        self,
        namespace: str,
        key: str,
        value: str,
        claim_token: str,
        **kwargs,
    ) -> object: ...

    def host_resolve_secret(self, namespace: str, key: str) -> object: ...

    def host_delete_claimed_secret(
        self,
        namespace: str,
        key: str,
        claim_token: str,
        claim_id: str,
        claim_generation: int,
    ) -> object: ...


@dataclass(frozen=True)
class GangRendezvousSecret:
    gang_id: str
    secret_ref: str
    claim_token: str = field(repr=False)
    claim_id: str = field(repr=False)
    claim_generation: int = field(repr=False)
    value: str = field(repr=False)
    created: bool = False

    def __post_init__(self) -> None:
        _canonical_uuid(self.gang_id, field_name="gang_id")
        if self.secret_ref != _secret_ref(self.gang_id):
            raise ValueError("gang secret_ref 无效")
        if self.claim_token != _claim_token(self.gang_id):
            raise ValueError("gang claim_token 无效")
        _canonical_uuid(self.claim_id, field_name="claim_id")
        if type(self.claim_generation) is not int or not 1 <= self.claim_generation <= 2**63 - 1:
            raise ValueError("gang claim_generation 无效")
        if type(self.value) is not str or fullmatch(_HEX_SECRET_PATTERN, self.value) is None:
            raise ValueError("gang rendezvous secret 无效")
        if type(self.created) is not bool:
            raise TypeError("gang secret created 必须是 bool")


@dataclass(frozen=True)
class GangSecretDeleteResult:
    deleted: bool
    replayed: bool
    stale: bool

    def __post_init__(self) -> None:
        outcomes = (self.deleted, self.replayed, self.stale)
        if any(type(value) is not bool for value in outcomes):
            raise TypeError("gang secret 删除结果必须是 bool")
        if sum(outcomes) != 1:
            raise ValueError("gang secret 删除结果必须且只能有一个状态")


def _canonical_uuid(value: object, *, field_name: str) -> str:
    if type(value) is not str or value != value.strip():
        raise ValueError(f"{field_name} 无效")
    try:
        parsed = UUID(value)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 无效") from exc
    canonical = str(parsed)
    if value != canonical:
        raise ValueError(f"{field_name} 必须是规范 UUID")
    return canonical


def _strict_utc_datetime(value: object, *, field_name: str) -> datetime:
    if (
        type(value) is not datetime
        or value.tzinfo is None
        or value.utcoffset() != timedelta(0)
    ):
        raise ValueError(f"{field_name} 必须是精确 UTC datetime")
    return datetime(
        value.year,
        value.month,
        value.day,
        value.hour,
        value.minute,
        value.second,
        value.microsecond,
        tzinfo=timezone.utc,
        fold=value.fold,
    )


def _claim_token(gang_id: str) -> str:
    return sha256(
        f"training-scheduler:gang-rendezvous:{gang_id}".encode("ascii")
    ).hexdigest()


def _secret_ref(gang_id: str) -> str:
    return f"plugin-secret://{_PLUGIN_ID}/{_NAMESPACE}/{gang_id}"


def _metadata(gang_id: str, root_job_id: str) -> dict[str, str]:
    return {
        "gang_id": gang_id,
        "root_job_id": root_job_id,
        "purpose": "ddp-rendezvous",
    }


def _validate_claim_payload(
    payload: object,
    *,
    gang_id: str,
    root_job_id: str,
    claim_token: str,
    expires_at: datetime,
    candidate: str,
) -> bool:
    if type(payload) is not dict or set(payload) != {
        "plugin_id",
        "namespace",
        "key",
        "secret_ref",
        "key_version",
        "masked_value",
        "metadata",
        "expires_at",
        "revoked",
        "claim_token",
        "claim_id",
        "claim_generation",
        "created",
    }:
        raise ValueError("宿主 gang secret claim 响应结构无效")
    key_version = payload["key_version"]
    masked_value = payload["masked_value"]
    created = payload["created"]
    claim_generation = payload["claim_generation"]
    claim_id = payload["claim_id"]
    try:
        canonical_claim_id = _canonical_uuid(claim_id, field_name="claim_id")
    except ValueError as exc:
        raise ValueError("宿主 gang secret claim 响应事实无效") from exc
    if (
        payload["plugin_id"] != _PLUGIN_ID
        or payload["namespace"] != _NAMESPACE
        or payload["key"] != gang_id
        or payload["secret_ref"] != _secret_ref(gang_id)
        or type(key_version) is not int
        or key_version < 0
        or type(masked_value) is not str
        or not masked_value
        or masked_value == candidate
        or payload["metadata"] != _metadata(gang_id, root_job_id)
        or payload["expires_at"] != expires_at.isoformat()
        or payload["revoked"] is not False
        or payload["claim_token"] != claim_token
        or canonical_claim_id != claim_id
        or type(claim_generation) is not int
        or not 1 <= claim_generation <= 2**63 - 1
        or type(created) is not bool
    ):
        raise ValueError("宿主 gang secret claim 响应事实无效")
    return created


def _validate_resolved(
    resolved: object,
    *,
    gang_id: str,
    claim_token: str,
    created: bool,
) -> GangRendezvousSecret:
    try:
        plugin_id = resolved.plugin_id
        namespace = resolved.namespace
        key = resolved.key
        secret_ref = resolved.secret_ref
        value = resolved.value
        key_version = resolved.key_version
        resolved_claim_token = resolved.claim_token
        claim_id = resolved.claim_id
        claim_generation = resolved.claim_generation
    except AttributeError as exc:
        raise ValueError("宿主 gang secret resolve 响应结构无效") from exc
    try:
        canonical_claim_id = _canonical_uuid(claim_id, field_name="claim_id")
    except ValueError as exc:
        raise ValueError("宿主 gang secret resolve 响应事实无效") from exc
    if (
        plugin_id != _PLUGIN_ID
        or namespace != _NAMESPACE
        or key != gang_id
        or secret_ref != _secret_ref(gang_id)
        or type(key_version) is not int
        or key_version < 0
        or type(value) is not str
        or fullmatch(_HEX_SECRET_PATTERN, value) is None
        or canonical_claim_id != claim_id
        or type(claim_generation) is not int
        or not 1 <= claim_generation <= 2**63 - 1
    ):
        raise ValueError("宿主 gang secret resolve 响应事实无效")
    if resolved_claim_token != claim_token:
        raise _GangSecretIdentityMismatchError(
            "宿主 gang secret resolve fencing 身份已失效",
        )
    return GangRendezvousSecret(
        gang_id=gang_id,
        secret_ref=secret_ref,
        claim_token=claim_token,
        claim_id=claim_id,
        claim_generation=claim_generation,
        value=value,
        created=created,
    )


def ensure_gang_rendezvous_secret(
    host: GangSecretHost,
    *,
    gang_id: str,
    root_job_id: str,
    expires_at: datetime,
    now: datetime,
) -> GangRendezvousSecret:
    """Create once or resolve the winner after a concurrent/crash replay."""

    gang_id = _canonical_uuid(gang_id, field_name="gang_id")
    root_job_id = _canonical_uuid(root_job_id, field_name="root_job_id")
    current_time = _strict_utc_datetime(now, field_name="now")
    expiry = _strict_utc_datetime(expires_at, field_name="expires_at")
    if not current_time < expiry <= current_time + _MAX_LIFETIME:
        raise ValueError("gang secret 期限无效")
    claim_token = _claim_token(gang_id)
    candidate = secrets.token_hex(32)
    if fullmatch(_HEX_SECRET_PATTERN, candidate) is None:
        raise RuntimeError("gang secret 生成器返回非法值")
    try:
        payload = host.host_claim_secret(
            _NAMESPACE,
            gang_id,
            candidate,
            claim_token,
            metadata=_metadata(gang_id, root_job_id),
            expires_at=expiry,
        )
    except PluginConflictError:
        return resolve_gang_rendezvous_secret(host, gang_id=gang_id)
    created = _validate_claim_payload(
        payload,
        gang_id=gang_id,
        root_job_id=root_job_id,
        claim_token=claim_token,
        expires_at=expiry,
        candidate=candidate,
    )
    return GangRendezvousSecret(
        gang_id=gang_id,
        secret_ref=_secret_ref(gang_id),
        claim_token=claim_token,
        claim_id=payload["claim_id"],
        claim_generation=payload["claim_generation"],
        value=candidate,
        created=created,
    )


def resolve_gang_rendezvous_secret(
    host: GangSecretHost,
    *,
    gang_id: str,
) -> GangRendezvousSecret:
    gang_id = _canonical_uuid(gang_id, field_name="gang_id")
    claim_token = _claim_token(gang_id)
    resolved = host.host_resolve_secret(_NAMESPACE, gang_id)
    return _validate_resolved(
        resolved,
        gang_id=gang_id,
        claim_token=claim_token,
        created=False,
    )


def delete_gang_rendezvous_secret(
    host: GangSecretHost,
    *,
    gang_id: str,
    claim_id: str,
    claim_generation: int,
) -> GangSecretDeleteResult:
    gang_id = _canonical_uuid(gang_id, field_name="gang_id")
    claim_id = _canonical_uuid(claim_id, field_name="claim_id")
    if type(claim_generation) is not int or not 1 <= claim_generation <= 2**63 - 1:
        raise ValueError("claim_generation 无效")
    payload = host.host_delete_claimed_secret(
        _NAMESPACE,
        gang_id,
        _claim_token(gang_id),
        claim_id,
        claim_generation,
    )
    if type(payload) is not dict or set(payload) != {"deleted", "replayed", "stale"}:
        raise ValueError("宿主 gang secret compare-delete 响应结构无效")
    return GangSecretDeleteResult(
        deleted=payload["deleted"],
        replayed=payload["replayed"],
        stale=payload["stale"],
    )


__all__ = (
    "GangRendezvousSecret",
    "GangSecretDeleteResult",
    "delete_gang_rendezvous_secret",
    "ensure_gang_rendezvous_secret",
    "resolve_gang_rendezvous_secret",
)
