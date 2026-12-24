"""Core-owned short-lived, read-only snapshot Git credentials."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime, timezone

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from src.plugin_sdk.data import RecordKey
from src.plugin_sdk.errors import PluginConflictError, PluginNotFoundError
from src.plugin_sdk.time import parse_datetime_value

from ..exceptions import Conflict, Forbidden, ValidationError
from .scm_membership import ScmMembershipQuery, _membership_snapshot


def identity(source):
    return {
        "actor": {"user_id": source.actor_user_id},
        "project_id": source.project_id,
        "code_repository_id": source.repository_id,
        "consumer_resource_id": source.id,
        "purpose": "code_snapshot",
    }


def check_actor(plugin, source):
    member = _membership_snapshot(
        ScmMembershipQuery(source.project_id, source.actor_user_id), managed=True
    )
    account = plugin.ctx.users.get_account_status(user_id=source.actor_user_id)
    permission = plugin.ctx.users.check_permission(
        user_id=source.actor_user_id, permissions=("plugin.training-core.project.read",)
    )
    project = plugin.ctx.data.repository("Project").get(
        key=RecordKey(source.project_id), select=("archived", "membership_version")
    )
    if (
        member["desired_role"] not in {"admin", "write"}
        or account.user_id != source.actor_user_id
        or account.is_active is not True
        or permission.allowed is not True
        or project is None
        or project.fields["archived"] is not False
        or project.fields["membership_version"] != member["membership_version"]
        or source.expires_at <= datetime.now(timezone.utc)
    ):
        raise Forbidden("Snapshot Git permission denied")


def prepare(plugin, source, remote):
    check_actor(plugin, source)
    scope = identity(source)
    policy = plugin.host_call_scm_provider(
        "training.snapshot.key.policy",
        {key: scope[key] for key in ("actor", "project_id", "code_repository_id")},
    )
    if (
        type(policy) is not dict
        or policy.get("project_id") != source.project_id
        or policy.get("code_repository_id") != source.repository_id
        or policy.get("ssh_clone_url") != remote.url
        or not isinstance(policy.get("ssh_known_hosts"), str)
        or not policy["ssh_known_hosts"]
    ):
        raise ValidationError(code="training.code_snapshot_failed")
    try:
        resolved = plugin.host_resolve_secret(source.namespace, source.key)
    except KeyError:
        pair = Ed25519PrivateKey.generate()
        private = pair.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.OpenSSH,
            serialization.NoEncryption(),
        ).decode("ascii")
        public = (
            pair.public_key()
            .public_bytes(
                serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
            )
            .decode("ascii")
        )
        fingerprint = "SHA256:" + base64.b64encode(
            hashlib.sha256(base64.b64decode(public.split()[1])).digest()
        ).decode("ascii").rstrip("=")
        token = "snapshot-" + hashlib.sha256(source.id.encode()).hexdigest()
        metadata = {
            "snapshot_id": source.id,
            "project_id": source.project_id,
            "repository_id": source.repository_id,
            "public_key": public,
            "fingerprint": fingerprint,
        }
        try:
            plugin.host_claim_secret(
                source.namespace,
                source.key,
                json.dumps(
                    {
                        "kind": "ssh_key",
                        "private_key": private,
                        "known_hosts": policy["ssh_known_hosts"],
                    }
                ),
                token,
                metadata=metadata,
                expires_at=source.expires_at,
                allow_reclaim=False,
            )
        except PluginConflictError:
            pass
        resolved = plugin.host_resolve_secret(source.namespace, source.key)
    description = plugin.host_describe_secret(source.namespace, source.key)
    if (
        type(description) is not dict
        or description.get("plugin_id") != "training-core"
        or description.get("namespace") != source.namespace
        or description.get("key") != source.key
        or description.get("revoked") is not False
        or parse_datetime_value(description.get("expires_at")) != source.expires_at
        or description.get("key_version") != resolved.key_version
        or resolved.plugin_id != "training-core"
        or resolved.namespace != source.namespace
        or resolved.key != source.key
        or not resolved.claim_id
        or not resolved.claim_token
        or resolved.claim_generation < 1
        or type(description.get("metadata")) is not dict
    ):
        raise Conflict(code="training.code_snapshot_failed")
    metadata = description["metadata"]
    native_scope = (
        metadata.get("snapshot_id"),
        metadata.get("project_id"),
        metadata.get("repository_id"),
    ) == (source.id, source.project_id, source.repository_id)
    legacy_scope = (
        metadata.get("secret_delegation_issuer") == "training-workspace"
        and metadata.get("secret_delegation_purpose") == "git-source-archive"
        and metadata.get("secret_delegation_retain_source") is True
        and (not source.claim_id or source.claim_id == resolved.claim_id)
    )
    if not native_scope and not legacy_scope:
        raise Conflict(code="training.code_snapshot_failed")
    material = json.loads(resolved.value)
    if (
        set(material) != {"kind", "private_key", "known_hosts"}
        or material["kind"] != "ssh_key"
        or material["known_hosts"] != policy["ssh_known_hosts"]
    ):
        raise Conflict(code="training.code_snapshot_failed")
    # Derive the public key from the actual retained private material, including old delegations.
    pair = serialization.load_ssh_private_key(
        material["private_key"].encode(), password=None
    )
    if not isinstance(pair, Ed25519PrivateKey):
        raise Conflict(code="training.code_snapshot_failed")
    public = (
        pair.public_key()
        .public_bytes(
            serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
        )
        .decode("ascii")
    )
    fingerprint = "SHA256:" + base64.b64encode(
        hashlib.sha256(base64.b64decode(public.split()[1])).digest()
    ).decode("ascii").rstrip("=")
    check_actor(plugin, source)
    result = plugin.host_call_scm_provider(
        "training.snapshot.key.ensure",
        {
            **scope,
            "access": "read",
            "public_key": public,
            "expires_at": int(source.expires_at.timestamp()),
            "idempotency_key": f"managed-snapshot:{source.id}",
        },
    )
    if (
        type(result) is not dict
        or result.get("code_repository_id") != source.repository_id
        or result.get("consumer_resource_id") != source.id
        or result.get("purpose") != "code_snapshot"
        or result.get("access") != "read"
        or result.get("state") != "active"
        or result.get("fingerprint") != fingerprint
        or result.get("ssh_known_hosts") != policy["ssh_known_hosts"]
    ):
        raise Conflict(code="training.code_snapshot_failed")
    check_actor(plugin, source)
    return resolved, result["grant_id"], fingerprint


def cleanup(plugin, source):
    scope = identity(source)
    try:
        status = plugin.host_call_scm_provider("training.snapshot.key.status", scope)
    except PluginNotFoundError:
        return {"snapshot_id": source.id, "revoked": True}
    if (
        type(status) is not dict
        or status.get("code_repository_id") != source.repository_id
        or status.get("consumer_resource_id") != source.id
        or status.get("purpose") != "code_snapshot"
        or status.get("access") != "read"
    ):
        raise Conflict(code="training.code_snapshot_failed")
    if status.get("state") == "active":
        status = plugin.host_call_scm_provider(
            "training.snapshot.key.revoke",
            {
                **scope,
                "reason": "snapshot ended",
                "idempotency_key": f"managed-snapshot-revoke:{source.id}",
            },
        )
    if (
        not isinstance(status, dict)
        or status.get("code_repository_id") != source.repository_id
        or status.get("consumer_resource_id") != source.id
        or status.get("purpose") != "code_snapshot"
        or status.get("access") != "read"
        or status.get("state") not in {"active", "revoking", "revoked"}
    ):
        raise Conflict(code="training.code_snapshot_failed")
    return {"snapshot_id": source.id, "revoked": status["state"] == "revoked"}
