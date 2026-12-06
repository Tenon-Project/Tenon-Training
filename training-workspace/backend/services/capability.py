from __future__ import annotations

import hashlib
import secrets
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from uuid import UUID

from ..dtos import ActorContext
from ..exceptions import WorkspaceConflictError, WorkspaceForbidden, WorkspaceProtocolError
from ..repositories import WorkspaceCapabilityRepository
from .capability_v3 import WorkspaceCapabilityAuthenticator
from ..capability_contracts import CapabilitySecretClaim, CapabilitySecretIntent


_LEASE_FIELDS = frozenset({
    "workspace_id", "lease_id", "fencing_epoch", "placement_version",
    "active", "expires_at",
})
_ALLOWED_SCOPES = frozenset({
    "git:read", "git:write", "workspace:activity", "training:submit", "inference:use",
})
_ISSUABLE_STATES = frozenset({"queued", "starting", "running", "idle"})


def capability_cleanup_worker(payload: object) -> dict[str, object]:
    return _run_secret_cleanup(payload, orphan=False)


def capability_orphan_cleanup_worker(payload: object) -> dict[str, object]:
    return _run_secret_cleanup(payload, orphan=True)


def _run_secret_cleanup(payload: object, *, orphan: bool) -> dict[str, object]:
    if type(payload) is not dict or set(payload) - {'after_id'}:
        raise ValueError('capability cleanup payload is invalid')
    after_id = _uuid(payload['after_id'], 'after_id') if 'after_id' in payload else None
    from ..api._helpers import capability_service, plugin_service

    service = capability_service()
    result = service.cleanup_orphan_secrets(after_id=after_id) if orphan else service.cleanup_revoked_secrets(after_id=after_id)
    task_type = 'training_workspace.capability_orphan_cleanup' if orphan else 'training_workspace.capability_cleanup'
    if result['next_cursor'] is not None:
        plugin_service().host_enqueue_task(
            'default', task_type, {'after_id': result['next_cursor']},
            idempotency_key=f"{task_type}:{int(datetime.now(timezone.utc).timestamp()) // 60}:{result['next_cursor']}",
        )
    if result['failed']:
        raise WorkspaceConflictError('workspace capability cleanup is incomplete')
    return result


def workspace_capability_secret_ref(workspace_id: str, operation_id: str) -> str:
    normalized = _uuid(workspace_id, "workspace_id")
    operation = _uuid(operation_id, 'operation_id')
    return (
        "plugin-secret://training-workspace/runtime-capability/"
        f"workspace-{normalized}-{operation}-active"
    )


def workspace_inference_capability_secret_ref(workspace_id: str, operation_id: str) -> str:
    normalized = _uuid(workspace_id, "workspace_id")
    operation = _uuid(operation_id, 'operation_id')
    return (
        "plugin-secret://training-workspace/runtime-capability/"
        f"workspace-{normalized}-{operation}-inference"
    )


class WorkspaceCapabilityService:
    """Issue and revoke workspace capabilities through declared data only."""

    def __init__(
        self,
        repository: WorkspaceCapabilityRepository,
        *,
        resolve_runtime_lease: Callable[[str], Mapping[str, object]],
        store_secret: Callable[[CapabilitySecretIntent, str], CapabilitySecretClaim],
        delete_secret: Callable[[CapabilitySecretClaim], None],
        recover_secret: Callable[[CapabilitySecretIntent, datetime], None],
        now: Callable[[], datetime] | None = None,
        token_urlsafe: Callable[[int], str] | None = None,
    ) -> None:
        if type(repository) is not WorkspaceCapabilityRepository:
            raise TypeError("repository must be WorkspaceCapabilityRepository")
        if not all(callable(item) for item in (resolve_runtime_lease, store_secret, delete_secret, recover_secret)):
            raise TypeError("workspace capability dependencies are invalid")
        self._repository = repository
        self._resolve_runtime_lease = resolve_runtime_lease
        self._store_secret = store_secret
        self._delete_secret = delete_secret
        self._recover_secret = recover_secret
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._token_urlsafe = token_urlsafe or secrets.token_urlsafe

    def issue(
        self,
        *,
        project_id: str,
        workspace_id: str,
        user_id: int,
        operation_id: str,
        scopes: tuple[str, ...],
        audience: str = "runtime",
    ) -> dict[str, object]:
        project_id = _uuid(project_id, "project_id")
        workspace_id = _uuid(workspace_id, "workspace_id")
        operation_id = _uuid(operation_id, 'operation_id')
        if type(user_id) is not int or user_id < 1:
            raise ValueError("user_id is invalid")
        normalized_scopes = _scopes(scopes)
        if audience not in {"runtime", "inference"}:
            raise ValueError("workspace capability audience is invalid")
        if audience == "inference" and normalized_scopes != ("inference:use",):
            raise ValueError("inference capability must have only inference:use")
        if audience == "runtime" and "inference:use" in normalized_scopes:
            raise ValueError("runtime capability must not include inference:use")
        secret_ref_for_audience = (
            workspace_capability_secret_ref(workspace_id, operation_id)
            if audience == "runtime"
            else workspace_inference_capability_secret_ref(workspace_id, operation_id)
        )
        now = _aware(self._now(), "now")
        workspace = self._repository.get_owned_active_workspace(
            project_id=project_id,
            workspace_id=workspace_id,
            owner_user_id=user_id,
        )
        if workspace is None:
            raise WorkspaceForbidden("workspace identity differs")
        if workspace.state not in _ISSUABLE_STATES:
            raise WorkspaceConflictError("workspace runtime is not starting or active")
        lease = _lease(
            self._resolve_runtime_lease(workspace_id),
            workspace_id,
            now,
            allow_acquiring=workspace.state == "starting",
        )
        if not 60 <= workspace.max_runtime_seconds <= 86_400:
            raise WorkspaceProtocolError("workspace max runtime is invalid")
        expires_at = now + timedelta(seconds=workspace.max_runtime_seconds)
        token = self._token_urlsafe(48)
        if (
            type(token) is not str
            or not 43 <= len(token) <= 256
            or any(character.isspace() for character in token)
        ):
            raise RuntimeError("secure workspace capability generation failed")
        intent = CapabilitySecretIntent(
            project_id=project_id, workspace_id=workspace_id, user_id=user_id,
            operation_id=operation_id, lease_id=lease['lease_id'],
            fencing_epoch=lease['fencing_epoch'], scopes=normalized_scopes,
            audience=audience, expires_at=expires_at, now=now,
        )
        intent = self._repository.reserve_secret_intent(intent)
        claim = self._store_secret(intent, token)
        if type(claim) is not CapabilitySecretClaim or claim.secret_ref != secret_ref_for_audience or not now < claim.expires_at == intent.expires_at:
            raise WorkspaceProtocolError('workspace capability Secret claim differs')
        grant, _superseded_refs, _replayed = self._repository.replace_active_grant(
            workspace_id=workspace_id,
            project_id=project_id,
            user_id=user_id,
            operation_id=operation_id,
            scopes=normalized_scopes,
            token_hash=claim.token_hash,
            secret_ref=claim.secret_ref,
            secret_claim_id=claim.claim_id,
            secret_claim_generation=claim.claim_generation,
            lease_id=lease["lease_id"],
            fencing_epoch=lease["fencing_epoch"],
            audience=audience,
            expires_at=claim.expires_at,
            revoked_at=now,
            idempotency_key=(
                f"capability:{audience}:{workspace_id}:{lease['lease_id']}:"
                f"{lease['fencing_epoch']}"
            ),
        )
        return _issued(grant)

    def revoke_workspace(self, workspace_id: str, *, reason: str, code_access_version: int | None = None, lease_id: str | None = None) -> int:
        workspace_id = _uuid(workspace_id, "workspace_id")
        if type(reason) is not str or reason != reason.strip() or not 1 <= len(reason) <= 120:
            raise ValueError("capability revoke reason is invalid")
        refs = self._repository.revoke_active_grants(
            workspace_id=workspace_id,
            revoked_at=_aware(self._now(), "now"),
            reason=reason,
            code_access_version=code_access_version,
            lease_id=lease_id,
        )
        self.cleanup_revoked_secrets(workspace_id=workspace_id, lease_id=lease_id)
        return len(refs)

    def cleanup_revoked_secrets(self, *, workspace_id: str | None = None, lease_id: str | None = None, after_id: str | None = None) -> dict[str, object]:
        now = _aware(self._now(), 'now')
        batch = self._repository.pending_secret_cleanup(now=now, workspace_id=workspace_id, lease_id=lease_id, after_id=after_id)
        completed = 0
        failed = 0
        for item in batch.items:
            try:
                self._delete_secret(CapabilitySecretClaim(
                    item.secret_ref, item.token_hash, item.claim_id,
                    item.claim_generation, item.expires_at,
                ))
                self._repository.complete_secret_cleanup(item, now=now)
                completed += 1
            except Exception:
                failed += 1
        return {'completed': completed, 'failed': failed, 'next_cursor': batch.next_cursor}

    def cleanup_orphan_secrets(self, *, after_id: str | None = None) -> dict[str, object]:
        now = _aware(self._now(), 'now')
        batch = self._repository.pending_orphan_cleanup(after_id=after_id)
        completed = failed = 0
        for item in batch.items:
            try:
                for intent in item.intents:
                    self._recover_secret(intent, now)
                completed += int(self._repository.complete_orphan_cleanup(item, now=now))
            except Exception:
                failed += 1
        return {'completed': completed, 'failed': failed, 'next_cursor': batch.next_cursor}

    def authenticate(
        self,
        token: object,
        *,
        project_id: str,
        workspace_id: str,
        required_scope: str,
    ) -> ActorContext:
        return WorkspaceCapabilityAuthenticator(
            self._repository,
            resolve_runtime_lease=self._resolve_runtime_lease,
            now=self._now,
        ).authenticate(
            token,
            project_id=project_id,
            workspace_id=workspace_id,
            required_scope=required_scope,
        )

    def authenticate_inference(self, token: object) -> dict[str, object]:
        """从 capability 自身推导受限推理身份，避免由数据面声称项目归属。"""
        if (
            type(token) is not str
            or not 43 <= len(token) <= 256
            or any(character.isspace() for character in token)
        ):
            raise WorkspaceForbidden("workspace capability is invalid")
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        grant = self._repository.get_active_grant_by_token_hash(digest)
        if grant is None or grant.scopes != ("inference:use",) or not grant.secret_ref.endswith("-inference"):
            raise WorkspaceForbidden("workspace capability is invalid")
        actor = self.authenticate(
            token,
            project_id=grant.project_id,
            workspace_id=grant.workspace_id,
            required_scope="inference:use",
        )
        return {
            "actor": actor,
            "workspace_id": grant.workspace_id,
            "project_id": grant.project_id,
            "owner_user_id": grant.user_id,
        }


def _issued(grant) -> dict[str, object]:
    return {
        "grant_id": grant.grant_id,
        "secret_ref": grant.secret_ref,
        "mount_path": (
            "/run/secrets/workspace-inference-capability"
            if grant.secret_ref.endswith("-inference")
            else "/run/secrets/workspace-capability"
        ),
        "scopes": list(grant.scopes),
        "lease_id": grant.lease_id,
        "fencing_epoch": grant.fencing_epoch,
        "expires_at": grant.expires_at,
    }


def _lease(
    value: object,
    workspace_id: str,
    now: datetime,
    *,
    allow_acquiring: bool = False,
) -> dict[str, object]:
    if not isinstance(value, Mapping) or set(value) != _LEASE_FIELDS:
        raise WorkspaceProtocolError("runtime lease response fields are invalid")
    result = dict(value)
    if result["workspace_id"] != workspace_id:
        raise WorkspaceProtocolError("runtime lease workspace differs")
    if result["lease_id"] is None or (result["active"] is not True and not allow_acquiring):
        raise WorkspaceForbidden("workspace runtime lease is inactive")
    result["lease_id"] = _uuid(result["lease_id"], "lease_id")
    for field in ("fencing_epoch", "placement_version"):
        if type(result[field]) is not int or result[field] < 1:
            raise WorkspaceProtocolError("runtime lease version is invalid")
    if _aware(result["expires_at"], "lease expiry") <= now:
        raise WorkspaceForbidden("workspace runtime lease has expired")
    return result


def _scopes(value: object) -> tuple[str, ...]:
    if type(value) is not tuple or not value or len(value) > 8:
        raise ValueError("workspace capability scopes are invalid")
    result = tuple(sorted(set(value)))
    if len(result) != len(value) or any(item not in _ALLOWED_SCOPES for item in result):
        raise ValueError("workspace capability scopes are invalid")
    return result


def _uuid(value: object, field: str) -> str:
    if type(value) is not str:
        raise ValueError(f"{field} must be a UUID")
    try:
        normalized = str(UUID(value))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a UUID") from exc
    if normalized != value:
        raise ValueError(f"{field} must be canonical")
    return normalized


def _aware(value: object, field: str) -> datetime:
    if type(value) is datetime and value.tzinfo is not None and value.utcoffset() is not None:
        return value.astimezone(timezone.utc)
    if type(value) is str and value == value.strip():
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise WorkspaceProtocolError(f"{field} is invalid") from exc
        if parsed.tzinfo is not None and parsed.utcoffset() is not None:
            return parsed.astimezone(timezone.utc)
    raise WorkspaceProtocolError(f"{field} is invalid")


__all__ = [
    "WorkspaceCapabilityService", "workspace_capability_secret_ref",
    "workspace_inference_capability_secret_ref",
]
