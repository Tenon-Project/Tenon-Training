from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone

from src.plugin_sdk.errors import PluginError
from src.plugin_sdk.time import ensure_aware_datetime

from ..constants import RUNTIME_RELEASE_SIGNATURE_REF_PREFIX
from ..dtos import ActorContext
from ..exceptions import (
    WorkspaceConflictError,
    WorkspaceForbidden,
    WorkspaceNotFound,
    WorkspaceProtocolError,
    WorkspaceValidationError,
)
from ..repositories import WorkspaceImageRolloutRepository
from .template_definition import validate_template_definition
from .runtime_defaults import validate_runtime_defaults


_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_HEX_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,119}$")
_KEY_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SEMVER = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
_ARCHITECTURES = {"x86_64", "amd64", "arm64", "aarch64", "loongarch64", "loong64"}
_POOL_FIELDS = frozenset({
    "id", "name", "target_kind", "storage_mode", "architectures", "health",
    "draining", "available",
})
_POOL_TARGET_KINDS = frozenset({"panel_local", "dedicated_hosts", "node_group", "fixed_node"})
_POOL_STORAGE_MODES = frozenset({"node_local", "shared"})
_CREATE_FIELDS = frozenset({"attestation"})
_MAX_EXPLICIT_CANARY_WORKSPACES = 100
_VERIFIED_REQUIRED_FIELDS = frozenset({
    "name", "version", "image_digest", "extension_digest", "architectures",
    "runtime_defaults", "config_schema_version", "volume_schema_version",
    "min_gateway_version", "min_agent_version", "min_protocol_version",
    "sbom_ref", "signature_ref", "release_key_id", "attestation_hash",
    "vulnerability_state", "verified_at",
})
_VERIFIED_OPTIONAL_FIELDS = frozenset({"template_definition"})


def _positive_int(value: object, field: str) -> int:
    if type(value) is not int or value < 1:
        raise WorkspaceProtocolError(f"verified release {field} is invalid")
    return value


def _uuid(value: object, field: str) -> str:
    if type(value) is not str:
        raise WorkspaceProtocolError(f"{field} must be a UUID")
    try:
        normalized = str(uuid.UUID(value))
    except ValueError as error:
        raise WorkspaceProtocolError(f"{field} must be a UUID") from error
    if normalized != value:
        raise WorkspaceProtocolError(f"{field} must be canonical")
    return value


def _utc_aware(value: datetime) -> datetime:
    return ensure_aware_datetime(value).astimezone(timezone.utc)


class WorkspaceImageRolloutService:
    def __init__(
        self,
        repository: WorkspaceImageRolloutRepository | None,
        *,
        verify_release: Callable[[object], object] | None = None,
        list_runtime_pools: Callable[[dict[str, object]], object] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        if repository is not None and type(repository) is not WorkspaceImageRolloutRepository:
            raise TypeError("repository must be WorkspaceImageRolloutRepository")
        if verify_release is not None and not callable(verify_release):
            raise TypeError("verify_release must be callable")
        if list_runtime_pools is not None and not callable(list_runtime_pools):
            raise TypeError("list_runtime_pools must be callable")
        if not callable(now):
            raise TypeError("now must be callable")
        self._repository = repository
        self._verify_release = verify_release
        self._list_runtime_pools = list_runtime_pools
        self._now = now

    def _repo(self) -> WorkspaceImageRolloutRepository:
        if self._repository is None:
            raise WorkspaceProtocolError("image rollout repository is unavailable")
        return self._repository

    @staticmethod
    def _require_admin(actor: ActorContext) -> None:
        if not isinstance(actor, ActorContext) or actor.is_anonymous or not actor.is_superuser:
            raise WorkspaceForbidden("system superuser is required")

    def _verified(self, value: object) -> dict[str, object]:
        try:
            verified = self._verify_release(value)
        except Exception as error:
            raise WorkspaceProtocolError("release verification failed") from error
        if (
            not isinstance(verified, Mapping)
            or not _VERIFIED_REQUIRED_FIELDS.issubset(verified)
            or set(verified) - _VERIFIED_REQUIRED_FIELDS - _VERIFIED_OPTIONAL_FIELDS
        ):
            raise WorkspaceProtocolError("verified release fields are invalid")
        result = dict(verified)
        if not _NAME.fullmatch(str(result["name"])):
            raise WorkspaceProtocolError("verified release name is invalid")
        _positive_int(result["version"], "version")
        for field in ("image_digest", "extension_digest"):
            if not _DIGEST.fullmatch(str(result[field])):
                raise WorkspaceProtocolError(f"verified release {field} is invalid")
        architectures = result["architectures"]
        if (
            type(architectures) is not list
            or not architectures
            or len(architectures) != len(set(architectures))
            or any(item not in _ARCHITECTURES for item in architectures)
        ):
            raise WorkspaceProtocolError("verified release architectures are invalid")
        validate_runtime_defaults(result["runtime_defaults"])
        for field in ("config_schema_version", "volume_schema_version", "min_protocol_version"):
            _positive_int(result[field], field)
        for field in ("min_gateway_version", "min_agent_version"):
            if not _SEMVER.fullmatch(str(result[field])):
                raise WorkspaceProtocolError(f"verified release {field} is invalid")
        if not str(result["sbom_ref"]).startswith("minio-object://"):
            raise WorkspaceProtocolError("verified release SBOM reference is invalid")
        result["template_definition"] = validate_template_definition(
            result.get("template_definition", {})
        )
        if not str(result["signature_ref"]).startswith(
            RUNTIME_RELEASE_SIGNATURE_REF_PREFIX
        ):
            raise WorkspaceProtocolError("verified release signature reference is invalid")
        if not _KEY_ID.fullmatch(str(result["release_key_id"])):
            raise WorkspaceProtocolError("verified release key ID is invalid")
        if not _HEX_DIGEST.fullmatch(str(result["attestation_hash"])):
            raise WorkspaceProtocolError("verified release attestation hash is invalid")
        if result["vulnerability_state"] != "clean":
            raise WorkspaceProtocolError("verified release vulnerability state rejects rollout")
        verified_at = result["verified_at"]
        current = self._now()
        if not isinstance(verified_at, datetime) or not isinstance(current, datetime):
            raise WorkspaceProtocolError("verified release timestamp is invalid")
        verified_at = _utc_aware(verified_at)
        if verified_at > _utc_aware(current) + timedelta(minutes=5):
            raise WorkspaceProtocolError("verified release timestamp is invalid")
        result["verified_at"] = verified_at
        return result

    def list_releases(self, actor: ActorContext) -> tuple[dict[str, object], ...]:
        self._require_admin(actor)
        try:
            return self._repo().list_releases()
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceProtocolError(str(error)) from error

    def get_release(self, actor: ActorContext, *, template_id: str) -> dict[str, object]:
        self._require_admin(actor)
        template_id = _uuid(template_id, "template_id")
        try:
            release = self._repo().get_release(template_id)
            if release is None:
                raise WorkspaceNotFound("runtime template is unavailable")
            name = release.get("name")
            if type(name) is not str or not name:
                raise ValueError("runtime template name is invalid")
            return {
                "release": release,
                "history": self._repo().list_release_history(name),
            }
        except WorkspaceNotFound:
            raise
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceProtocolError(str(error)) from error

    def list_runtime_pool_catalog(self, actor: ActorContext) -> dict[str, object]:
        self._require_admin(actor)
        if self._list_runtime_pools is None:
            raise WorkspaceProtocolError("runtime pool catalog is unavailable")
        try:
            raw = self._list_runtime_pools(actor.to_plugin_payload())
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceProtocolError(str(error)) from error
        if not isinstance(raw, (list, tuple)):
            raise WorkspaceProtocolError("runtime pool catalog is invalid")
        pools: list[dict[str, object]] = []
        for item in raw:
            if not isinstance(item, Mapping) or set(item) != _POOL_FIELDS:
                raise WorkspaceProtocolError("runtime pool catalog fields are invalid")
            pool = dict(item)
            if not isinstance(pool.get("id"), str):
                raise WorkspaceProtocolError("runtime pool ID is invalid")
            _uuid(pool["id"], "pool.id")
            if (
                type(pool.get("name")) is not str
                or not 1 <= len(pool["name"]) <= 100
                or pool.get("target_kind") not in _POOL_TARGET_KINDS
                or pool.get("storage_mode") not in _POOL_STORAGE_MODES
                or type(pool.get("health")) is not str
                or type(pool.get("draining")) is not bool
                or type(pool.get("available")) is not bool
            ):
                raise WorkspaceProtocolError("runtime pool catalog values are invalid")
            architectures = pool.get("architectures")
            if (
                type(architectures) is not list
                or not architectures
                or any(type(value) is not str or value not in _ARCHITECTURES for value in architectures)
                or len(architectures) != len(set(architectures))
            ):
                raise WorkspaceProtocolError("runtime pool architectures are invalid")
            pools.append({
                "id": pool["id"],
                "name": pool["name"],
                "target_kind": pool["target_kind"],
                "storage_mode": pool["storage_mode"],
                "architectures": list(architectures),
                "health": pool["health"],
                "draining": pool["draining"],
                "available": pool["available"],
            })
        return {"items": tuple(pools)}

    def create_draft(self, actor: ActorContext, value: object) -> dict[str, object]:
        self._require_admin(actor)
        if self._verify_release is None:
            raise WorkspaceProtocolError("release verification service is unavailable")
        if not isinstance(value, Mapping) or set(value) != _CREATE_FIELDS:
            raise WorkspaceProtocolError("release registration fields are invalid")
        release = self._verified(value["attestation"])
        try:
            return self._repo().create_draft(release)
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceConflictError(str(error)) from error

    @staticmethod
    def _canary_selected(template_id: str, workspace_id: str, percent: int) -> bool:
        bucket = int.from_bytes(
            hashlib.sha256(f"{template_id}:{workspace_id}".encode("ascii")).digest()[:8],
            "big",
        ) % 10_000
        return bucket < percent * 100

    def transition(
        self,
        actor: ActorContext,
        *,
        template_id: str,
        target_state: str,
        canary_percent: int,
        rollback_target_id: str,
        block_reason: str,
        workspace_ids: object = None,
    ) -> dict[str, object]:
        self._require_admin(actor)
        template_id = _uuid(template_id, "template_id")
        if target_state not in {"canary", "active", "blocked"}:
            raise WorkspaceConflictError("runtime template transition is unavailable")
        selected_ids = None
        eligible_pools = None
        if workspace_ids is not None:
            if (target_state != "canary" or type(canary_percent) is not int or canary_percent != 0
                    or type(workspace_ids) is not list or not 1 <= len(workspace_ids) <= _MAX_EXPLICIT_CANARY_WORKSPACES):
                raise WorkspaceValidationError("workspace_ids requires a targeted canary with canary_percent zero")
            try:
                selected_ids = tuple(_uuid(item, "workspace_id") for item in workspace_ids)
            except WorkspaceProtocolError as error:
                raise WorkspaceValidationError("workspace_ids must contain canonical workspace UUIDs") from error
            if len(set(selected_ids)) != len(selected_ids):
                raise WorkspaceValidationError("workspace_ids contains duplicate workspace IDs")
            pools = self.list_runtime_pool_catalog(actor)["items"]
            eligible_pools = {
                pool["id"]: tuple(pool["architectures"])
                for pool in pools
                if pool["available"] and not pool["draining"]
            }
        elif target_state == "canary":
            if type(canary_percent) is not int or not 1 <= canary_percent <= 100:
                raise WorkspaceProtocolError("canary_percent must be between 1 and 100")
        elif type(canary_percent) is not int or canary_percent != 0:
            raise WorkspaceProtocolError("non-canary transition requires canary_percent zero")
        reason = str(block_reason or "").strip()
        if target_state == "blocked":
            if not 1 <= len(reason) <= 500:
                raise WorkspaceProtocolError("blocked transition requires a block reason")
        elif reason:
            raise WorkspaceProtocolError("publish transition cannot include a block reason")
        rollback_id = None if rollback_target_id == "" else _uuid(
            rollback_target_id, "rollback_target_id"
        )
        current = self._now()
        if not isinstance(current, datetime):
            raise WorkspaceProtocolError("rollout timestamp is invalid")
        try:
            return self._repo().transition(
                template_id=template_id,
                target_state=target_state,
                canary_percent=canary_percent,
                rollback_target_id=rollback_id,
                block_reason=reason,
                now=_utc_aware(current),
                canary_selected=self._canary_selected,
                workspace_ids=selected_ids,
                eligible_pools=eligible_pools,
            )
        except TypeError as error:
            raise WorkspaceProtocolError(str(error)) from error
        except (LookupError, PluginError, ValueError) as error:
            raise WorkspaceConflictError(str(error)) from error

    def resolve_for_start(
        self, workspace_id: str, *, operation_id: str | None = None,
        pool_architectures: tuple[str, ...] = (), placement_architecture: str | None = None,
        preferred_digest: str | None = None,
    ) -> dict[str, object]:
        """固定当前启动操作对应的环境版本和实际架构。"""
        workspace_id = _uuid(workspace_id, "workspace_id")
        try:
            return self._repo().resolve_for_start(
                workspace_id, operation_id=operation_id,
                pool_architectures=pool_architectures, placement_architecture=placement_architecture,
                preferred_digest=preferred_digest,
            )
        except (LookupError, PluginError, TypeError, ValueError) as error:
            raise WorkspaceConflictError(str(error)) from error

    def start_candidates(self, workspace: Mapping[str, object], operation: Mapping[str, object],
                         pool_architectures: tuple[str, ...]) -> dict[str, object] | None:
        """读取已验证的启动候选，不在事务内调用外部调度。"""
        try:
            return self._repo().start_candidates(workspace, operation, pool_architectures)
        except (LookupError, PluginError, TypeError, ValueError) as error:
            raise WorkspaceConflictError(str(error)) from error


__all__ = ["WorkspaceImageRolloutService"]
