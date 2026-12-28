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


# 运行时租约响应的字段白名单，以及 Bearer capability 允许声明的作用域集合。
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
    """把入参规范化为小写规范 UUID 字符串。

    Args:
        value: 待校验的原始值。
        field: 用于错误信息的字段名。

    Returns:
        规范化后的 UUID 字符串。

    Raises:
        ValueError: 不是字符串、无法解析或大小写不规范时抛出。
    """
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
    """把入参解析为带时区的 datetime，字符串必须与其自身回写形式一致。

    Args:
        value: datetime 实例或规范化时间字符串。
        field: 用于错误信息的字段名。

    Returns:
        带时区的 datetime。

    Raises:
        WorkspaceProtocolError: 类型不符、字符串无法解析或不含时区偏移时抛出。
    """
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
    """校验运行时租约响应确为活跃且未过期，并绑定到指定工作区。

    Args:
        value: 控制面返回的租约响应。
        workspace_id: 期望的工作区标识。
        now: 当前时刻，用于过期判定。

    Returns:
        规范化后的租约字典。

    Raises:
        WorkspaceProtocolError: 字段集合、工作区归属或租约 ID 非法时抛出。
        WorkspaceForbidden: 租约非活跃、围栏版本无效或已过期时抛出。
    """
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
        """绑定能力仓储与两项外部依赖。

        Args:
            repository: 能力声明式仓储。
            resolve_runtime_lease: 解析工作区当前运行时租约的回调。
            now: 返回当前时刻的回调。

        Raises:
            TypeError: 仓储类型不精确或依赖不可调用时抛出。
        """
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
        """校验 Bearer capability 并返回其归属的最终用户上下文。

        校验链依次为：标识与作用域格式、令牌摘要命中有效授权、项目与工作区归属、
        作用域覆盖（git:write 可覆盖 git:read）、有效期、工作区归属与活动状态，
        最后要求授权绑定的租约与围栏代次与控制面当前租约完全一致。

        Args:
            token: 客户端提交的 capability 令牌原文。
            project_id: 请求声明的项目标识。
            workspace_id: 请求声明的工作区标识。
            required_scope: 本次调用要求的作用域。

        Returns:
            仅含授权归属用户标识的执行者上下文。

        Raises:
            ValueError: 项目或工作区标识不是规范 UUID 时抛出。
            WorkspaceForbidden: 令牌、作用域、归属、有效期、工作区状态或租约校验失败时抛出。
        """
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
