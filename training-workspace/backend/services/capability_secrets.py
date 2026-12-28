"""工作区能力 Secret 生命周期服务：申领、清理与孤儿回收。

申领时把令牌摘要与引用元数据绑定到同一 SecretRef，宿主冲突时先描述再解析出
原令牌并重放申领；回收路径只删除归属当前意图且未被他人接管的 Secret。
"""
from __future__ import annotations

from datetime import datetime
from hashlib import sha256

from src.plugin_sdk.errors import PluginConflictError

from ..exceptions import WorkspaceProtocolError
from ..capability_contracts import (
    CapabilitySecretClaim, CapabilitySecretHost, CapabilitySecretIntent,
    _NAMESPACE, _PLUGIN, _REFERENCE_FIELDS, _claim_token, _expiry, _positive, _uuid, secret_key,
)

def _reference(payload: object, intent: CapabilitySecretIntent, *, allow_revoked: bool = False) -> datetime:
    """校验宿主返回的 Secret 引用与申领意图完全一致，并给出其到期时刻。

    Args:
        payload: 宿主返回的 Secret 引用字典。
        intent: 本次能力 Secret 意图。
        allow_revoked: 是否允许引用处于已吊销状态，默认不允许。

    Returns:
        引用记录中的到期时刻。

    Raises:
        WorkspaceProtocolError: 字段集合、元数据、归属、状态或有效期不匹配时抛出。
    """
    if type(payload) is not dict or set(payload) != _REFERENCE_FIELDS:
        raise WorkspaceProtocolError('capability Secret reference is invalid')
    metadata = payload['metadata']
    if type(metadata) is not dict or set(metadata) != set(intent.metadata) or any(type(metadata[key]) is not type(value) or metadata[key] != value for key, value in intent.metadata.items()):
        raise WorkspaceProtocolError('capability Secret metadata differs')
    if type(payload['expires_at']) is not str:
        raise WorkspaceProtocolError('capability Secret expiry is invalid')
    expiry = _expiry(payload['expires_at'])
    if (
        payload['plugin_id'] != _PLUGIN or payload['namespace'] != _NAMESPACE
        or payload['key'] != intent.key or payload['secret_ref'] != intent.secret_ref
        or payload['metadata'] != intent.metadata
        or not (payload['revoked'] is False or allow_revoked and payload['revoked'] is True)
        or type(payload['key_version']) is not int or payload['key_version'] < 0
        or type(payload['masked_value']) is not str or not payload['masked_value']
        or not intent.now < expiry <= intent.expires_at
    ):
        raise WorkspaceProtocolError('capability Secret reference differs')
    return expiry


def claim_capability_secret(host: CapabilitySecretHost, intent: CapabilitySecretIntent, token: str) -> CapabilitySecretClaim:
    """按意图申领能力 Secret，返回只含摘要与认领标识的凭据对象。

    宿主返回冲突时说明该 Secret 已被同名意图占位：先描述引用确认有效期，
    再解析出原令牌并用同一认领令牌重放申领，避免产生第二份密钥材料。

    Args:
        host: 宿主 Secret 能力入口。
        intent: 能力 Secret 意图，含引用、元数据与有效期。
        token: 待托管的令牌原文，长度 43 至 256 且不含空白字符。

    Returns:
        含引用、令牌摘要、认领标识与代次、到期时刻的申领结果。

    Raises:
        TypeError: 意图类型不精确时抛出。
        ValueError: 令牌格式非法时抛出。
        PluginConflictError: 冲突后仍无法解析出可用令牌时抛出。
        WorkspaceProtocolError: 宿主响应与意图不一致或字段缺失时抛出。
    """
    if type(intent) is not CapabilitySecretIntent:
        raise TypeError('capability Secret intent is invalid')
    if type(token) is not str or not 43 <= len(token) <= 256 or any(c.isspace() for c in token):
        raise ValueError('capability token is invalid')
    expiry = intent.expires_at
    claim_token = _claim_token(intent.secret_ref)
    try:
        payload = host.host_claim_secret(_NAMESPACE, intent.key, token, claim_token, metadata=intent.metadata, expires_at=expiry)
    except PluginConflictError as conflict:
        try:
            expiry = _reference(host.host_describe_secret(_NAMESPACE, intent.key), intent)
            resolved = host.host_resolve_secret(_NAMESPACE, intent.key)
        except KeyError:
            raise conflict
        try:
            value = resolved.value
            if (
                resolved.plugin_id != _PLUGIN or resolved.namespace != _NAMESPACE
                or resolved.key != intent.key or resolved.secret_ref != intent.secret_ref
                or type(resolved.key_version) is not int or resolved.key_version < 0
                or resolved.claim_token != claim_token
                or type(value) is not str or not 43 <= len(value) <= 256
                or any(c.isspace() for c in value)
            ):
                raise WorkspaceProtocolError('capability Secret resolution differs')
            _uuid(resolved.claim_id)
            _positive(resolved.claim_generation)
        except AttributeError as exc:
            raise WorkspaceProtocolError('capability Secret resolution is invalid') from exc
        token = value
        payload = host.host_claim_secret(_NAMESPACE, intent.key, token, claim_token, metadata=intent.metadata, expires_at=expiry)
    fields = _REFERENCE_FIELDS | {'claim_token', 'claim_id', 'claim_generation', 'created'}
    if type(payload) is not dict or set(payload) != fields:
        raise WorkspaceProtocolError('capability Secret claim is invalid')
    canonical_expiry = _reference({key: payload[key] for key in _REFERENCE_FIELDS}, intent)
    if canonical_expiry != expiry or payload['claim_token'] != claim_token or type(payload['created']) is not bool or payload['masked_value'] == token:
        raise WorkspaceProtocolError('capability Secret claim differs')
    return CapabilitySecretClaim(intent.secret_ref, sha256(token.encode('utf-8')).hexdigest(), payload['claim_id'], payload['claim_generation'], expiry)


def delete_capability_secret(host: CapabilitySecretHost, claim: CapabilitySecretClaim) -> None:
    """按认领标识删除能力 Secret，并要求宿主给出恰好一种终态。

    Args:
        host: 宿主 Secret 能力入口。
        claim: 此前申领得到的凭据对象。

    Raises:
        TypeError: 凭据类型不精确时抛出。
        WorkspaceProtocolError: 响应字段集合非法，或 deleted、replayed、stale
            三个布尔值不全为布尔或之和不为 1 时抛出。
    """
    if type(claim) is not CapabilitySecretClaim:
        raise TypeError('capability Secret claim is invalid')
    payload = host.host_delete_claimed_secret(_NAMESPACE, secret_key(claim.secret_ref), _claim_token(claim.secret_ref), claim.claim_id, claim.claim_generation)
    if type(payload) is not dict or set(payload) != {'deleted', 'replayed', 'stale'}:
        raise WorkspaceProtocolError('capability Secret deletion is invalid')
    if any(type(value) is not bool for value in payload.values()) or sum(payload.values()) != 1:
        raise WorkspaceProtocolError('capability Secret deletion is invalid')


def recover_capability_secret(host: CapabilitySecretHost, intent: CapabilitySecretIntent, now: datetime) -> None:
    """回收意图对应的孤儿 Secret：已吊销或已过期则跳过，否则删除残留材料。

    Args:
        host: 宿主 Secret 能力入口。
        intent: 能力 Secret 意图。
        now: 当前时刻；不早于意图到期时间时直接返回。
    """
    if type(intent) is not CapabilitySecretIntent:
        raise TypeError('capability Secret intent is invalid')
    if _expiry(now) >= intent.expires_at:
        return
    try:
        description = host.host_describe_secret(_NAMESPACE, intent.key)
    except KeyError:
        return
    if type(description) is not dict or set(description) != _REFERENCE_FIELDS:
        raise WorkspaceProtocolError('capability Secret reference is invalid')
    if description['revoked'] is True:
        _reference(description, intent, allow_revoked=True)
        return
    expiry = _reference(description, intent)
    try:
        resolved = host.host_resolve_secret(_NAMESPACE, intent.key)
    except KeyError:
        return
    try:
        if (
            resolved.plugin_id != _PLUGIN or resolved.namespace != _NAMESPACE
            or resolved.key != intent.key or resolved.secret_ref != intent.secret_ref
            or resolved.claim_token != _claim_token(intent.secret_ref)
            or type(resolved.key_version) is not int or resolved.key_version < 0
            or type(resolved.value) is not str or not 43 <= len(resolved.value) <= 256
            or any(character.isspace() for character in resolved.value)
        ):
            raise WorkspaceProtocolError('orphan capability Secret differs')
        claim = CapabilitySecretClaim(intent.secret_ref, sha256(resolved.value.encode('utf-8')).hexdigest(), resolved.claim_id, resolved.claim_generation, expiry)
    except AttributeError as exc:
        raise WorkspaceProtocolError('orphan capability Secret is invalid') from exc
    delete_capability_secret(host, claim)
