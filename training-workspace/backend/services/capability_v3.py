"""Workspace capability 的 API-v2 认证边界。"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from datetime import datetime
from uuid import UUID

from src.plugin_sdk.time import parse_datetime_value

from ..dtos import ActorContext
from ..exceptions import WorkspaceForbidden, WorkspaceProtocolError
from ..repositories import WorkspaceCapabilityRepository


_LEASE_FIELDS = frozenset({
    "workspace_id",
    "lease_id",
    "fencing_epoch",
    "placement_version",
    "active",
    "expires_at",
})
_ALLOWED_SCOPES = frozenset({
    "git:read",
    "git:write",
    "workspace:activity",
    "training:submit",
    "inference:use",
})


def _uuid(value: object, *, field: str) -> str:
    if type(value) is not str:
        raise ValueError(f"{field} 无效")
    try:
        normalized = str(UUID(value))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError(f"{field} 无效") from exc
    if normalized != value:
        raise ValueError(f"{field} 无效")
    return normalized


def _aware_datetime(value: object, *, field: str) -> datetime:
    if type(value) is datetime:
        parsed = value
    elif type(value) is str and value == value.strip():
        parsed = parse_datetime_value(value)
        if parsed is None or parsed.isoformat() != value:
            raise WorkspaceProtocolError(f"{field} 无效")
    else:
        raise WorkspaceProtocolError(f"{field} 无效")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise WorkspaceProtocolError(f"{field} 无效")
    return parsed


def _lease(value: object, *, workspace_id: str, now: datetime) -> dict[str, object]:
    if not isinstance(value, Mapping) or set(value) != _LEASE_FIELDS:
        raise WorkspaceProtocolError("runtime lease 响应字段无效")
    result = dict(value)
    if result["workspace_id"] != workspace_id:
        raise WorkspaceProtocolError("runtime lease workspace 不一致")
    try:
        result["lease_id"] = _uuid(result["lease_id"], field="lease_id")
    except ValueError as exc:
        raise WorkspaceProtocolError("runtime lease ID 无效") from exc
    epoch = result["fencing_epoch"]
    placement_version = result["placement_version"]
    if (
        result["active"] is not True
        or type(epoch) is not int
        or epoch < 1
        or type(placement_version) is not int
        or placement_version < 1
        or _aware_datetime(result["expires_at"], field="lease expiry") <= now
    ):
        raise WorkspaceForbidden("workspace runtime lease 无效")
    return result


class WorkspaceCapabilityAuthenticator:
    """只使用声明式仓储验证 Workspace Bearer capability。"""

    __slots__ = ("__now", "__repository", "__resolve_runtime_lease")

    def __init__(
        self,
        repository: WorkspaceCapabilityRepository,
        *,
        resolve_runtime_lease: Callable[[str], Mapping[str, object]],
        now: Callable[[], datetime],
    ) -> None:
        if type(repository) is not WorkspaceCapabilityRepository:
            raise TypeError("repository 必须是 WorkspaceCapabilityRepository")
        if not callable(resolve_runtime_lease) or not callable(now):
            raise TypeError("capability 认证依赖无效")
        self.__repository = repository
        self.__resolve_runtime_lease = resolve_runtime_lease
        self.__now = now

    def authenticate(
        self,
        token: object,
        *,
        project_id: object,
        workspace_id: object,
        required_scope: object,
    ) -> ActorContext:
        normalized_project_id = _uuid(project_id, field="project_id")
        normalized_workspace_id = _uuid(workspace_id, field="workspace_id")
        if type(required_scope) is not str or required_scope not in _ALLOWED_SCOPES:
            raise WorkspaceForbidden("workspace capability scope 无效")
        if (
            type(token) is not str
            or not 43 <= len(token) <= 256
            or any(character.isspace() for character in token)
        ):
            raise WorkspaceForbidden("workspace capability 无效")
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        grant = self.__repository.get_active_grant_by_token_hash(digest)
        if grant is None:
            raise WorkspaceForbidden("workspace capability 无效")
        if grant.project_id != normalized_project_id:
            raise WorkspaceForbidden("workspace capability project 不一致")
        if grant.workspace_id != normalized_workspace_id:
            raise WorkspaceForbidden("workspace capability workspace 不一致")
        if required_scope not in grant.scopes and not (
            required_scope == "git:read" and "git:write" in grant.scopes
        ):
            raise WorkspaceForbidden("workspace capability scope 不足")
        now = _aware_datetime(self.__now(), field="now")
        if grant.expires_at <= now:
            raise WorkspaceForbidden("workspace capability 已过期")
        workspace = self.__repository.get_owned_active_workspace(
            project_id=normalized_project_id,
            workspace_id=normalized_workspace_id,
            owner_user_id=grant.user_id,
        )
        if workspace is None or workspace.state not in {"running", "idle"}:
            raise WorkspaceForbidden("workspace 未处于活动状态")
        lease = _lease(
            self.__resolve_runtime_lease(normalized_workspace_id),
            workspace_id=normalized_workspace_id,
            now=now,
        )
        if grant.lease_id != lease["lease_id"]:
            raise WorkspaceForbidden("workspace capability lease 不一致")
        if grant.fencing_epoch != lease["fencing_epoch"]:
            raise WorkspaceForbidden("workspace capability epoch 不一致")
        return ActorContext(user_id=grant.user_id)


__all__ = ("WorkspaceCapabilityAuthenticator",)
