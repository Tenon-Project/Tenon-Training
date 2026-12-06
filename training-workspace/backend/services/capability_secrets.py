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
    if type(claim) is not CapabilitySecretClaim:
        raise TypeError('capability Secret claim is invalid')
    payload = host.host_delete_claimed_secret(_NAMESPACE, secret_key(claim.secret_ref), _claim_token(claim.secret_ref), claim.claim_id, claim.claim_generation)
    if type(payload) is not dict or set(payload) != {'deleted', 'replayed', 'stale'}:
        raise WorkspaceProtocolError('capability Secret deletion is invalid')
    if any(type(value) is not bool for value in payload.values()) or sum(payload.values()) != 1:
        raise WorkspaceProtocolError('capability Secret deletion is invalid')


def recover_capability_secret(host: CapabilitySecretHost, intent: CapabilitySecretIntent, now: datetime) -> None:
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
