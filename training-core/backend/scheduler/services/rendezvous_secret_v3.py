"""面向纯声明式 gang 的宿主加密、重启安全的 rendezvous 密钥。"""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from re import fullmatch
from typing import Protocol
from uuid import UUID

from src.plugin_sdk.errors import PluginConflictError


_PLUGIN_ID = "training-core"
_NAMESPACE = "gang-rendezvous"
_MAX_LIFETIME = timedelta(days=7)
_HEX_SECRET_PATTERN = r"[0-9a-f]{64}"


class _GangSecretIdentityMismatchError(ValueError):
    """宿主密钥材料格式合法，但已不再持有持久化的认领凭据。"""


class GangSecretHost(Protocol):
    """宿主密钥认领/解析/删除能力的最小协议，供用例注入。"""

    def host_claim_secret(
        self,
        namespace: str,
        key: str,
        value: str,
        claim_token: str,
        **kwargs,
    ) -> object:
        """认领并写入一条宿主密钥；已存在时由宿主判定冲突或重放。"""
        ...

    def host_resolve_secret(self, namespace: str, key: str) -> object:
        """读取并解密已认领的宿主密钥明文。"""
        ...

    def host_delete_claimed_secret(
        self,
        namespace: str,
        key: str,
        claim_token: str,
        claim_id: str,
        claim_generation: int,
    ) -> object:
        """按 claim 身份比较删除宿主密钥，返回删除/重放/过期三态。"""
        ...


@dataclass(frozen=True)
class GangRendezvousSecret:
    """gang rendezvous 密钥及其 fencing 认领凭据快照。"""

    gang_id: str
    secret_ref: str
    claim_token: str = field(repr=False)
    claim_id: str = field(repr=False)
    claim_generation: int = field(repr=False)
    value: str = field(repr=False)
    created: bool = False

    def __post_init__(self) -> None:
        """校验 gang ID、引用与 token 的派生一致性，以及 claim 凭据与明文格式。"""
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
    """密钥比较删除的结果三态：deleted、replayed、stale 必须恰好命中一个。"""

    deleted: bool
    replayed: bool
    stale: bool

    def __post_init__(self) -> None:
        """校验三态均为 bool 且互斥（恰好一个为真）。"""
        outcomes = (self.deleted, self.replayed, self.stale)
        if any(type(value) is not bool for value in outcomes):
            raise TypeError("gang secret 删除结果必须是 bool")
        if sum(outcomes) != 1:
            raise ValueError("gang secret 删除结果必须且只能有一个状态")


def _canonical_uuid(value: object, *, field_name: str) -> str:
    """校验字符串为规范小写 UUID 形式，非规范写法一律拒绝。"""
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
    """校验时间为精确的 UTC datetime，并重建为规范 UTC 实例保留 fold 语义。"""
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
    """由插件 ID 与 gang ID 派生确定性的 fencing 认领 token。"""
    return sha256(
        f"{_PLUGIN_ID}:gang-rendezvous:{gang_id}".encode("ascii")
    ).hexdigest()


def _secret_ref(gang_id: str) -> str:
    """构造宿主密钥的规范引用路径。"""
    return f"plugin-secret://{_PLUGIN_ID}/{_NAMESPACE}/{gang_id}"


def _metadata(gang_id: str, root_job_id: str) -> dict[str, str]:
    """构造宿主密钥的元数据，标注归属 gang、根任务与用途。"""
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
    """校验宿主 claim 响应的结构与事实，并返回是否为新创建。

    Args:
        payload: 宿主 claim 响应载荷。
        gang_id: 期望的 gang ID。
        root_job_id: 期望的根任务 ID。
        claim_token: 期望的 fencing 认领 token。
        expires_at: 期望的过期时间。
        candidate: 本次尝试写入的候选明文，用于确认宿主未回显明文。

    Returns:
        True 表示本次为新建，False 表示命中已有密钥。

    Raises:
        ValueError: 响应字段集合、身份、版本、元数据、过期时间或认领凭据不符。
    """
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
    """校验宿主 resolve 响应的结构与事实，并重建密钥快照。

    Args:
        resolved: 宿主 resolve 响应对象。
        gang_id: 期望的 gang ID。
        claim_token: 期望的 fencing 认领 token。
        created: 是否标记为新建。

    Returns:
        校验通过的 GangRendezvousSecret。

    Raises:
        ValueError: 响应缺属性、身份或版本不符，或字段结构非法。
        _GangSecretIdentityMismatchError: 认领 token 不匹配，表示 fencing 身份已失效。
    """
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
    """创建一次密钥，或在并发/崩溃重放后解析出既有胜者的密钥。

    Args:
        host: 宿主密钥能力协议实现。
        gang_id: gang ID，须为规范 UUID。
        root_job_id: 根任务 ID，须为规范 UUID。
        expires_at: 密钥过期时间，须为精确 UTC datetime。
        now: 当前时间基准，须为精确 UTC datetime。

    Returns:
        密钥快照；claim 冲突时转为解析既有密钥。

    Raises:
        ValueError: 身份、时间或期限区间（不得超过 7 天）校验失败。
        RuntimeError: 系统随机数生成器返回非法值。
    """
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
    """解析并解密既有的 gang rendezvous 密钥，供重放路径复用。

    Args:
        host: 宿主密钥能力协议实现。
        gang_id: gang ID，须为规范 UUID。

    Returns:
        校验通过的密钥快照，created 标记为 False。

    Raises:
        ValueError: gang_id 非规范 UUID，或 resolve 响应身份与 fencing token 不符。
    """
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
    """按 claim 身份比较删除 gang rendezvous 密钥，防止误删更新的认领。

    Args:
        host: 宿主密钥能力协议实现。
        gang_id: gang ID，须为规范 UUID。
        claim_id: 期望删除的认领 ID，须为规范 UUID。
        claim_generation: 期望的认领代号，须为正整数。

    Returns:
        删除结果三态字典封装。

    Raises:
        ValueError: 身份、代号非法，或宿主比较删除响应结构不符。
    """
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
