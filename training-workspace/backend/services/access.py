"""工作区访问服务模块：编排工作区查询、创建、启停、扩容与私有编辑会话的对外能力。"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Callable, Mapping
from urllib.parse import urlsplit

from src.plugin_sdk.errors import PluginError, PluginUnavailableError
from src.plugin_sdk.time import ensure_aware_datetime

from ..dtos import ActorContext, RuntimePoolPolicy
from ..exceptions import (
    WorkspaceConflictError,
    WorkspaceRunningLimitReached,
    WorkspaceStorageQuotaExceeded,
    WorkspaceStopIntentStale,
    WorkspaceRuntimeStartUnavailable,
    WorkspaceDependencyUnavailable,
    WorkspaceForbidden,
    WorkspaceNotFound,
    WorkspaceProtocolError,
    WorkspaceValidationError,
    WorkspaceRepositoryMismatch,
)
from ..repositories import WorkspaceAccessRepository
from ..storage import referenced_usage_matches_backend, usage_is_fresh
from .external_url import is_https_or_loopback_http
from .lifecycle import WorkspaceConflict, WorkspaceLifecycleService
from .editor_repository import EditorRepository
from .storage_accounting import WorkspaceStorageAccountingService


_PROJECT_ROLES = frozenset({"member", "admin", "owner", "superuser"})
_ADMIN_ROLES = frozenset({"admin", "owner", "superuser"})
_POOL_FIELDS = frozenset({
    "id", "name", "target_kind", "storage_mode", "architectures",
    "health", "draining", "available",
})
_POOL_TARGET_KINDS = frozenset(
    {"panel_local", "dedicated_hosts", "node_group", "fixed_node"}
)
_POOL_STORAGE_MODES = frozenset({"node_local", "shared"})
_CREATE_REQUIRED_FIELDS = frozenset({
    "name", "runtime_pool_id", "runtime_template_version_id", "resource_class",
    "repository_name", "idempotency_key", "cpu_millicores", "memory_bytes", "disk_bytes",
}) - {"runtime_pool_id"}
_CREATE_FIELDS = _CREATE_REQUIRED_FIELDS | {"runtime_pool_id", "idle_timeout_seconds"}
_IDLE_TIMEOUT_MIN_SECONDS = 60
_IDLE_TIMEOUT_MAX_SECONDS = 24 * 60 * 60
_DEFAULT_IDLE_TIMEOUT_SECONDS = 30 * 60
_OPERATION_RESULT_FIELDS = frozenset({
    "job_id", "snapshot_id", "job_state", "forced_with_unsaved_risk", "reason",
})
_PRIVATE_EDITOR_VIEW_FIELDS = frozenset({
    "id", "name", "state", "version", "last_activity_at",
})


def _utc_aware(value: datetime) -> datetime:
    """将时间转换为带时区的 UTC 时间。"""
    return ensure_aware_datetime(value).astimezone(timezone.utc)


def _uuid(value: object, field: str) -> str:
    """校验值为规范化的 UUID 字符串，否则抛出校验错误。"""
    if type(value) is not str:
        raise WorkspaceValidationError(f"{field} must be a UUID")
    try:
        normalized = str(uuid.UUID(value))
    except ValueError as error:
        raise WorkspaceValidationError(f"{field} must be a UUID") from error
    if normalized != value:
        raise WorkspaceValidationError(f"{field} must be canonical")
    return value


def _operation_record(value: Mapping[str, object]) -> dict[str, object]:
    """将操作记录转为对外视图，过滤结果字段并校验自动停止重试结构。"""
    raw_result = value.get("result_json")
    result_source = raw_result if isinstance(raw_result, Mapping) else {}
    result: dict[str, object] = {}
    for key in _OPERATION_RESULT_FIELDS:
        item = result_source.get(key)
        if key == "forced_with_unsaved_risk":
            if type(item) is bool:
                result[key] = item
        elif key == "reason":
            if type(item) is str and 0 < len(item) <= 200:
                result[key] = item
        elif isinstance(item, (str, uuid.UUID)) and 0 < len(str(item)) <= 64:
            result[key] = str(item)
    retry = result_source.get("automatic_stop_retry")
    if (
        value.get("kind") == "stop" and value.get("state") == "failed"
        and value.get("error_code") == "runtime_stop_save_blocked"
        and isinstance(retry, Mapping)
        and set(retry) == {"reason", "retry_at", "retry_seconds"}
        and retry.get("reason") == "idle_timeout"
        and type(retry.get("retry_seconds")) is int and retry["retry_seconds"] == 300
        and type(retry.get("retry_at")) is str and 0 < len(retry["retry_at"]) <= 64
    ):
        try:
            retry_at = datetime.fromisoformat(retry["retry_at"])
            if retry_at.utcoffset() is not None:
                result["automatic_stop_retry"] = {
                    "reason": "idle_timeout",
                    "retry_at": retry_at.astimezone(timezone.utc).isoformat(),
                    "retry_seconds": 300,
                }
        except (OverflowError, TypeError, ValueError):
            pass
    return {
        "id": str(value.get("id")),
        "workspace_id": str(value.get("workspace_id")),
        "actor_user_id": int(value.get("actor_user_id") or 0),
        "kind": str(value.get("kind") or ""),
        "state": str(value.get("state") or ""),
        "attempts": int(value.get("attempts") or 0),
        "error_code": str(value.get("error_code") or ""),
        "error_message": str(value.get("error_message") or ""),
        "result": result,
        "started_at": value.get("started_at"),
        "completed_at": value.get("completed_at"),
        "created_at": value.get("created_at"),
        "updated_at": value.get("updated_at"),
    }


def _lifecycle_error(error: WorkspaceConflict):
    """将生命周期冲突异常翻译为对应的领域错误类型。"""
    message = str(error)
    if message == "running workspace limit reached":
        return WorkspaceRunningLimitReached()
    if "invalid" in message or "must be" in message:
        return WorkspaceValidationError(message)
    return WorkspaceConflictError(message)


class WorkspaceAccessService:
    """工作区访问服务：聚合仓储、生命周期与宿主回调，向调用方提供工作区访问能力。"""

    def __init__(
        self,
        repository: WorkspaceAccessRepository | None,
        *,
        lifecycle: WorkspaceLifecycleService | None,
        resolve_project_role: Callable[[ActorContext, str], str],
        list_runtime_pools: Callable[[ActorContext], object],
        list_project_catalog_with_roles: Callable[[ActorContext], object] | None = None,
        resolve_project_web_entry: Callable[[ActorContext, str], object] | None = None,
        require_code_access: Callable[[str, int], int] | None = None,
        resolve_editor_repository: Callable[[str, int, str | None], EditorRepository] | None = None,
        runtime_pool_policy: RuntimePoolPolicy | None = None,
        clock: Callable[[], datetime] | None = None,
        storage_accounting: WorkspaceStorageAccountingService | None = None,
        list_user_summaries: Callable[[tuple[int, ...]], Mapping[int, Mapping[str, object]]] | None = None,
        resolve_runtime_placement: Callable[[str], object] | None = None,
        stop_intents=None,
    ) -> None:
        """初始化工作区访问服务：校验并注入仓储、生命周期、宿主回调、策略与时钟依赖。"""
        if repository is not None and type(repository) is not WorkspaceAccessRepository:
            raise TypeError("repository 必须是精确 WorkspaceAccessRepository")
        if lifecycle is not None and type(lifecycle) is not WorkspaceLifecycleService:
            raise TypeError("lifecycle 必须是精确 WorkspaceLifecycleService")
        self._repository = repository
        self._lifecycle = lifecycle
        self._resolve_project_role = resolve_project_role
        self._list_project_catalog_with_roles = list_project_catalog_with_roles
        self._list_runtime_pools = list_runtime_pools
        self._resolve_project_web_entry = resolve_project_web_entry
        if require_code_access is not None and not callable(require_code_access):
            raise TypeError('project code access resolver is invalid')
        self._require_code_access = require_code_access
        if resolve_editor_repository is not None and not callable(resolve_editor_repository):
            raise TypeError('editor repository resolver is invalid')
        self._resolve_editor_repository = resolve_editor_repository
        self._runtime_pool_policy = runtime_pool_policy or RuntimePoolPolicy(
            allowed_target_kinds=frozenset(_POOL_TARGET_KINDS),
            default_pool_id="",
            allow_project_pool_selection=True,
        )
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        if (
            storage_accounting is not None
            and type(storage_accounting) is not WorkspaceStorageAccountingService
        ):
            raise TypeError(
                "storage_accounting 必须是精确 WorkspaceStorageAccountingService"
            )
        self._storage_accounting = storage_accounting
        self._list_user_summaries = list_user_summaries
        self._resolve_runtime_placement = resolve_runtime_placement
        self._stop_intents = stop_intents
        # 单次服务实例（单次请求）内复用已校验的 (actor, project_id) 角色，避免重复跨插件鉴权。
        self._role_cache: dict[tuple[int | None, bool, str], str] = {}

    def _attach_owner_summaries(
        self, rows: tuple[dict[str, object], ...]
    ) -> tuple[dict[str, object], ...]:
        """为会话行补充宿主允许暴露的属主姓名与邮箱；属主缺失时留空由前端降级展示。"""
        if self._list_user_summaries is None or not rows:
            return rows
        owner_ids: list[int] = []
        for row in rows:
            owner_id = row.get("owner_user_id")
            if type(owner_id) is not int or owner_id <= 0:
                raise WorkspaceProtocolError("workspace owner reference is invalid")
            if owner_id not in owner_ids:
                owner_ids.append(owner_id)
        try:
            summaries = self._list_user_summaries(tuple(owner_ids))
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceProtocolError("user summaries are unavailable") from error
        if not isinstance(summaries, Mapping):
            raise WorkspaceProtocolError("user summaries response is invalid")
        for row in rows:
            summary = summaries.get(row["owner_user_id"])
            name = ""
            email = ""
            if summary is not None:
                if not isinstance(summary, Mapping):
                    raise WorkspaceProtocolError("user summary is invalid")
                username = summary.get("username")
                real_name = summary.get("real_name")
                if type(username) is not str or not len(username) <= 500:
                    raise WorkspaceProtocolError("user summary is invalid")
                if type(real_name) is not str or not len(real_name) <= 500:
                    raise WorkspaceProtocolError("user summary is invalid")
                name = real_name or username
                email_value = summary.get("email")
                if type(email_value) is not str or not len(email_value) <= 254:
                    raise WorkspaceProtocolError("user summary is invalid")
                email = email_value
            row["owner_name"] = name
            row["owner_email"] = email
        return rows

    def _repo(self) -> WorkspaceAccessRepository:
        """返回工作区访问仓储；未注入时抛出协议错误。"""
        if self._repository is None:
            raise WorkspaceProtocolError("workspace repository is unavailable")
        return self._repository

    def _lifecycle_service(self) -> WorkspaceLifecycleService:
        """返回工作区生命周期服务；未注入时抛出协议错误。"""
        if self._lifecycle is None:
            raise WorkspaceProtocolError("workspace lifecycle is unavailable")
        return self._lifecycle

    def _now(self) -> datetime:
        """返回当前 UTC 时间（经时钟回调并校验）。"""
        value = self._clock()
        if not isinstance(value, datetime):
            raise WorkspaceProtocolError("workspace clock is invalid")
        return _utc_aware(value)

    def _role(self, actor: ActorContext, project_id: object) -> tuple[str, str]:
        """校验操作者对项目归属并返回规范化项目 id 与角色（单次请求内复用结果）。"""
        if not isinstance(actor, ActorContext) or actor.is_anonymous:
            raise WorkspaceForbidden("authentication required")
        normalized_project_id = _uuid(project_id, "project_id")
        cache_key = (actor.user_id, bool(actor.is_superuser), normalized_project_id)
        cached_role = self._role_cache.get(cache_key)
        if cached_role is not None:
            return normalized_project_id, cached_role
        try:
            role = self._resolve_project_role(actor, normalized_project_id)
        except WorkspaceForbidden:
            raise
        except Exception as error:
            raise WorkspaceForbidden("project access denied") from error
        if role not in _PROJECT_ROLES:
            raise WorkspaceProtocolError("project role is invalid")
        self._role_cache[cache_key] = role
        return normalized_project_id, role

    def _assert_workspace_accessible(
        self, actor: ActorContext, *, project_id: str, role: str, workspace_id: str
    ) -> dict[str, object]:
        """轻量校验工作区存在且在当前操作者可见范围内，避免冗余 RPC 与重型详情装配。"""
        owner_scope = None if role in _ADMIN_ROLES else actor.user_id
        try:
            row = self._repo().get_workspace(
                project_id=project_id,
                workspace_id=workspace_id,
                owner_user_id=owner_scope,
            )
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceProtocolError(str(error)) from error
        if row is None or row.get("deleted_at") is not None or row.get("project_id") != project_id:
            raise WorkspaceNotFound("workspace not found")
        if owner_scope is not None and row.get("owner_user_id") != owner_scope:
            raise WorkspaceNotFound("workspace not found")
        return row

    def _available_pools(
        self,
        actor: ActorContext,
        *,
        project_id: str,
        include_unavailable: bool = False,
    ) -> tuple[dict[str, object], ...]:
        """校验项目角色后返回操作者可见的可用资源池。"""
        self._role(actor, project_id)
        return self._pools_for_authorized_actor(actor, include_unavailable=include_unavailable)

    def _pools_for_authorized_actor(
        self, actor: ActorContext, *, include_unavailable: bool = False,
    ) -> tuple[dict[str, object], ...]:
        """列出并严格校验操作者可见的运行时资源池字段。"""
        raw_pools = self._list_runtime_pools(actor)
        if not isinstance(raw_pools, (tuple, list)):
            raise WorkspaceProtocolError("pool catalog must be a list")
        result = []
        for item in raw_pools:
            if not isinstance(item, Mapping) or set(item) != _POOL_FIELDS:
                raise WorkspaceProtocolError("pool catalog fields are invalid")
            pool = dict(item)
            _uuid(pool["id"], "pool.id")
            if type(pool["name"]) is not str or not 1 <= len(pool["name"]) <= 100:
                raise WorkspaceProtocolError("pool name is invalid")
            if pool["target_kind"] not in _POOL_TARGET_KINDS:
                raise WorkspaceProtocolError("pool target kind is invalid")
            if pool["storage_mode"] not in _POOL_STORAGE_MODES:
                raise WorkspaceProtocolError("pool storage mode is invalid")
            if (
                type(pool["architectures"]) is not list
                or not pool["architectures"]
                or any(type(value) is not str or not value for value in pool["architectures"])
            ):
                raise WorkspaceProtocolError("pool architectures are invalid")
            if type(pool["health"]) is not str:
                raise WorkspaceProtocolError("pool health is invalid")
            if type(pool["draining"]) is not bool or type(pool["available"]) is not bool:
                raise WorkspaceProtocolError("pool availability is invalid")
            if (
                pool["target_kind"]
                in self._runtime_pool_policy.allowed_target_kinds
                and (include_unavailable or (pool["available"] and not pool["draining"]))
            ):
                result.append(pool)
        return tuple(result)

    def _configured_private_pool(self, actor: ActorContext, project_id: str) -> dict[str, object]:
        """返回配置的私有编辑器默认资源池并校验其可用性。"""
        pools = self._available_pools(actor, project_id=project_id, include_unavailable=True)
        pool = next((item for item in pools if item['id'] == self._runtime_pool_policy.default_pool_id), None)
        if pool is None:
            raise WorkspaceRuntimeStartUnavailable({'code': 'runtime_pool_missing', 'details': {}})
        if pool['draining']:
            raise WorkspaceRuntimeStartUnavailable({'code': 'runtime_pool_draining', 'details': {}})
        if pool['health'] != 'healthy':
            raise WorkspaceRuntimeStartUnavailable({'code': 'runtime_pool_down', 'details': {}})
        if not pool['available']:
            # The API's read capability only supplies a coarse scheduling probe. Do not allocate storage or invent quantities.
            raise WorkspaceRuntimeStartUnavailable({'code': 'runtime_pool_placement_unavailable', 'details': {}})
        return pool

    def list_pools(
        self,
        actor: ActorContext,
        *,
        project_id: str,
    ) -> tuple[dict[str, object], ...]:
        """返回操作者在项目下可见的可用资源池。"""
        return self._available_pools(actor, project_id=project_id)

    def pool_catalog(
        self,
        actor: ActorContext,
        *,
        project_id: str,
    ) -> dict[str, object]:
        """返回资源池目录及是否允许项目内选择资源池。"""
        _project_id, role = self._role(actor, project_id)
        pools = self._available_pools(actor, project_id=project_id)
        policy = self._runtime_pool_policy
        selection_allowed = (
            policy.allow_project_pool_selection and role in _ADMIN_ROLES
        )
        return {
            "items": pools,
            "selection_allowed": selection_allowed,
            "default_pool_id": policy.default_pool_id or None,
            "allowed_target_kinds": sorted(policy.allowed_target_kinds),
        }

    def list_my_running_workspaces(self, actor: ActorContext) -> dict[str, object]:
        """返回当前用户占用运行槽位的工作区（跨项目聚合）。"""
        if not isinstance(actor, ActorContext) or actor.is_anonymous:
            raise WorkspaceForbidden("authentication required")
        try:
            rows = self._repo().list_running_slot_workspaces(owner_user_id=actor.user_id)
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceProtocolError("workspace slots unavailable") from error
        if self._list_project_catalog_with_roles is None:
            raise WorkspaceProtocolError("project catalog is unavailable")
        names = {}
        for project in self._list_project_catalog_with_roles(actor):
            if not isinstance(project, Mapping) or project.get("role") not in _PROJECT_ROLES:
                raise WorkspaceProtocolError("project catalog role is invalid")
            project_id = _uuid(project.get("id"), "project.id")
            name = project.get("name")
            if not isinstance(name, str) or not name.strip() or project_id in names:
                raise WorkspaceProtocolError("project catalog is invalid")
            names[project_id] = name.strip()
        result = []
        for row in rows:
            project_id = row["project_id"]
            # Do not disclose the name or identifier of any project whose
            # membership has been revoked; its pending cleanup still counts.
            allowed = project_id in names
            result.append({
                "id": row["id"], "project_id": project_id if allowed else None,
                "project_name": names[project_id] if allowed else None,
                "name": row["name"] if allowed else None,
                "state": row["state"], "version": row["version"],
                "can_stop": allowed and (row["state"] in {"queued", "starting", "running", "idle"} or (row["state"] == "failed" and row["desired_state"] == "stopped")),
            })
        return {"items": result, "limit": self._lifecycle_service().running_workspace_limit}

    def list_workspaces(self, actor: ActorContext, *, project_id: str) -> tuple[dict[str, object], ...]:
        """返回项目下的工作区列表（管理员看全部，成员看自己）。"""
        project_id, role = self._role(actor, project_id)
        try:
            rows = self._repo().list_workspaces(
                project_id=project_id,
                owner_user_id=None if role in _ADMIN_ROLES else actor.user_id,
            )
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceProtocolError(str(error)) from error
        managed = self._repo().environment() is not None
        can_resize = role in _ADMIN_ROLES and not managed
        now = self._now()
        enriched = tuple(
            self._storage_view({**row, "can_resize": can_resize,
                                **({"environment_managed": True} if managed else {})}, now=now)
            for row in rows
        )
        return self._attach_owner_summaries(enriched)

    def list_admin_workspaces(
        self,
        actor: ActorContext,
        *,
        projects: tuple[Mapping[str, object], ...] | None = None,
        telemetry_only: bool = False,
    ) -> dict[str, object]:
        """返回管理员运行管理页所需的跨项目只读聚合。

        角色目录由 training-core 基于宿主身份统一校验，单次调用返回当前操作者角色；
        不信任调用者传入的 role，也不重复进入插件沙箱获取模板/池/工作区的角色。
        """
        if not isinstance(actor, ActorContext) or actor.is_anonymous:
            raise WorkspaceForbidden("authentication required")
        from_catalog = projects is None
        if from_catalog:
            if self._list_project_catalog_with_roles is None:
                raise WorkspaceProtocolError("project catalog is unavailable")
            catalog = self._list_project_catalog_with_roles(actor)
            if type(catalog) not in {list, tuple}:
                raise WorkspaceProtocolError("project catalog response is invalid")
            projects = tuple(catalog)
        if type(projects) is not tuple:
            raise WorkspaceValidationError("admin workspace projects must be a tuple")
        normalized_projects: list[dict[str, str]] = []
        roles: dict[str, str] = {}
        seen_project_ids: set[str] = set()
        for project in projects:
            if not isinstance(project, Mapping):
                raise WorkspaceProtocolError("admin workspace project is invalid")
            project_id = _uuid(project.get("id"), "project.id")
            name = project.get("name")
            if type(name) is not str or not 1 <= len(name.strip()) <= 200:
                raise WorkspaceProtocolError("admin workspace project name is invalid")
            if project_id in seen_project_ids:
                continue
            seen_project_ids.add(project_id)
            normalized_projects.append({"id": project_id, "name": name.strip()})
            if from_catalog:
                role = project.get("role")
                if type(role) is not str or role not in _PROJECT_ROLES:
                    raise WorkspaceProtocolError("project catalog role is invalid")
                roles[project_id] = role

        if not normalized_projects:
            return {
                "projects": [],
                "templates": [],
                "runtime_pools": [],
                "items": [],
            }

        first_project_id = normalized_projects[0]["id"]
        if not from_catalog:
            roles[first_project_id] = self._role(actor, first_project_id)[1]
        first_role = roles[first_project_id]
        if first_role not in _ADMIN_ROLES:
            raise WorkspaceForbidden("workspace administration required")
        if not from_catalog:
            for project in normalized_projects[1:]:
                project_id = project["id"]
                roles[project_id] = self._role(actor, project_id)[1]
        repository = self._repo()
        try:
            templates = [] if telemetry_only else repository.list_runtime_templates()
            managed = not telemetry_only and repository.environment() is not None
            groups = {}
            admin_ids = tuple(project["id"] for project in normalized_projects if roles[project["id"]] in _ADMIN_ROLES)
            member_ids = tuple(project["id"] for project in normalized_projects if roles[project["id"]] not in _ADMIN_ROLES)
            for project_ids, owner in ((admin_ids, None), (member_ids, actor.user_id)):
                rows_iter = (
                    repository.list_workspaces_for_projects(
                        project_ids=project_ids,
                        owner_user_id=owner,
                        include_runtime_bindings=False,
                    )
                    if telemetry_only
                    else repository.list_workspaces_for_projects(
                        project_ids=project_ids,
                        owner_user_id=owner,
                    )
                )
                for row in rows_iter:
                    project_id = row.get("project_id")
                    if project_id not in project_ids or (owner is not None and row.get("owner_user_id") != owner):
                        raise WorkspaceProtocolError("workspace project scope is invalid")
                    groups.setdefault(project_id, []).append(row)
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceProtocolError(str(error)) from error
        if telemetry_only:
            return {"items": [row for project in normalized_projects for row in groups.get(project["id"], ())]}
        runtime_pools = self._pools_for_authorized_actor(actor)
        items: list[dict[str, object]] = []
        now = self._now()
        for project in normalized_projects:
            project_id = project["id"]
            can_resize = roles[project_id] in _ADMIN_ROLES and not managed
            items.extend(
                {
                    **self._storage_view({**workspace, "can_resize": can_resize,
                        **({"environment_managed": True} if managed else {})}, now=now),
                    "project_id": project_id,
                    "project_name": project["name"],
                }
                for workspace in groups.get(project_id, ())
            )
        return {
            "projects": normalized_projects,
            "templates": templates,
            "runtime_pools": runtime_pools,
            "items": list(self._attach_owner_summaries(tuple(items))),
        }

    def require_admin_access(
        self,
        actor: ActorContext,
        *,
        projects: tuple[Mapping[str, object], ...],
    ) -> None:
        """校验操作者具备工作区管理权限（超管或项目管理员）。"""
        if actor.is_anonymous:
            raise WorkspaceForbidden("workspace administration required")
        if actor.is_superuser:
            return
        if not projects:
            raise WorkspaceForbidden("workspace administration required")
        first = projects[0]
        if not isinstance(first, Mapping):
            raise WorkspaceProtocolError("admin workspace project is invalid")
        project_id = _uuid(first.get("id"), "project.id")
        _, role = self._role(actor, project_id)
        if role not in _ADMIN_ROLES:
            raise WorkspaceForbidden("workspace administration required")

    def list_admin_workspace_telemetry(
        self,
        actor: ActorContext,
        *,
        projects: tuple[Mapping[str, object], ...] | None = None,
    ) -> dict[str, object]:
        """返回管理员卡片视图所需的各工作区真实资源遥测快照（存储 + 流量 + 预留配额）。"""
        catalog = self.list_admin_workspaces(actor, projects=projects, telemetry_only=True)
        sampled_at = self._now().astimezone(timezone.utc).isoformat()
        pairs = tuple((str(row["id"]), str(row["project_id"])) for row in catalog["items"])
        try:
            traffic_totals = self._repo().traffic_by_workspace(pairs)
        except (PluginError, TypeError, ValueError):
            traffic_totals = {}
        telemetry_items: list[dict[str, object]] = []
        for workspace in catalog["items"]:
            workspace_id = str(workspace["id"])
            project_id = str(workspace["project_id"])
            traffic = traffic_totals.get((workspace_id, project_id), {})
            storage_used = int(workspace.get("storage_logical_bytes") or 0)
            storage_quota = int(workspace.get("disk_quota_bytes") or 0)
            storage_percent = (
                round(min(100.0, (storage_used / storage_quota) * 100.0), 1)
                if storage_quota > 0
                else None
            )
            cpu_limit = workspace.get("reservation_cpu_millicores")
            memory_limit = workspace.get("reservation_memory_bytes")
            telemetry_items.append(
                {
                    "workspace_id": workspace_id,
                    "state": str(workspace.get("state") or "unknown"),
                    "cpu_percent": None,
                    "cpu_limit_millicores": cpu_limit,
                    "memory_used_bytes": None,
                    "memory_limit_bytes": memory_limit,
                    "memory_percent": None,
                    "storage_used_bytes": storage_used,
                    "storage_quota_bytes": storage_quota,
                    "storage_percent": storage_percent,
                    "storage_status": str(workspace.get("storage_status") or "unknown"),
                    "network_ingress_bytes": int(traffic["ingress_bytes"]) if traffic.get("ingress_bytes") is not None else None,
                    "network_egress_bytes": int(traffic["egress_bytes"]) if traffic.get("egress_bytes") is not None else None,
                    "network_peak_connections": int(traffic["peak_connections"]) if traffic.get("peak_connections") is not None else None,
                    "gpu_percent": None,
                    "gpu_memory_used_bytes": None,
                    "gpu_memory_total_bytes": None,
                    "gpu_count": None,
                    "sampled_at": sampled_at,
                }
            )
        return {
            "sampled_at": sampled_at,
            "items": telemetry_items,
        }

    def project_web_entry(
        self,
        actor: ActorContext,
        *,
        project_id: str,
    ) -> dict[str, str]:
        """解析并校验项目 SCM Web 入口 URL。"""
        project_id, _role = self._role(actor, project_id)
        if self._resolve_project_web_entry is None:
            raise WorkspaceDependencyUnavailable("SCM project entry is unavailable")
        try:
            result = self._resolve_project_web_entry(actor, project_id)
        except (LookupError, PluginUnavailableError) as error:
            raise WorkspaceDependencyUnavailable(
                "SCM project entry is unavailable"
            ) from error
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceProtocolError("SCM project entry response is invalid") from error
        if not isinstance(result, Mapping) or set(result) != {"url"}:
            raise WorkspaceProtocolError("SCM project entry response is invalid")
        url = result.get("url")
        if type(url) is not str or not 1 <= len(url) <= 500:
            raise WorkspaceProtocolError("SCM project entry URL is invalid")
        parsed = urlsplit(url)
        if (
            parsed.fragment
            or not parsed.path.startswith("/")
            or parsed.path.startswith("//")
            or (
                parsed.scheme
                or parsed.netloc
            )
            and not (
                parsed.scheme
                and parsed.netloc
                and is_https_or_loopback_http(parsed)
            )
        ):
            raise WorkspaceProtocolError("SCM project entry URL is invalid")
        return {"url": url}

    def list_runtime_templates(self, actor: ActorContext, *, project_id: str) -> tuple[dict[str, object], ...]:
        """返回可用的运行时模板列表。"""
        self._role(actor, project_id)
        try:
            return self._repo().list_runtime_templates()
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceProtocolError(str(error)) from error

    def get_workspace(self, actor: ActorContext, *, project_id: str, workspace_id: str, include_stop_intent: bool = False, owner_only: bool = False) -> dict[str, object]:
        """返回单个工作区详情：附加存储视图、宿主放置事实与可选停止意图。"""
        project_id, role = self._role(actor, project_id)
        workspace_id = _uuid(workspace_id, "workspace_id")
        try:
            result = self._repo().get_workspace(
                workspace_id=workspace_id,
                project_id=project_id,
                owner_user_id=None if role in _ADMIN_ROLES and not owner_only else actor.user_id,
            )
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceProtocolError(str(error)) from error
        if result is None:
            raise WorkspaceNotFound("workspace not found")
        if self._repo().environment() is not None:
            result = {**result, "environment_managed": True, "can_resize": False}
        # The storage accounting fields remain logical/physical usage facts;
        # the host's freshly verified hard limit may use a different metric.
        # A stale or inaccessible host probe must never create a hard-quota claim.
        if self._resolve_runtime_placement is not None:
            try:
                placement = self._resolve_runtime_placement(workspace_id)
            except (PluginError, TypeError, ValueError, LookupError):
                placement = None
            if (isinstance(placement, Mapping)
                    and placement.get("workspace_id") == workspace_id
                    and placement.get("pool_id") == result.get("runtime_pool_id")
                    and type(placement.get("disk_hard_quota")) is bool):
                backend = placement.get("storage_backend")
                metric = placement.get("disk_quota_metric")
                if (backend in ("named", "loop_ext4", "zfs_dataset")
                        and metric == ("referenced_bytes" if backend == "zfs_dataset" else "logical_bytes")
                        and (backend != "named" or placement["disk_hard_quota"] is False)):
                    result = {**result, "storage_backend": backend, "disk_quota_metric": metric,
                              "disk_hard_quota": placement["disk_hard_quota"]}
                    if backend == "zfs_dataset":
                        epoch = placement.get("storage_backend_verified_at")
                        result["storage_backend_verified_at"] = epoch if type(epoch) is int and epoch > 0 else None
                        result["storage_referenced_usage_verified"] = referenced_usage_matches_backend(
                            result.get("storage_measured_at"), epoch)
        result = self._attach_owner_summaries((self._storage_view(result, now=self._now()),))[0]
        if include_stop_intent and self._stop_intents is not None:
            intent = self._stop_intents.issue(workspace_id=workspace_id, project_id=project_id,
                actor_user_id=actor.user_id, allow_project_admin=role in _ADMIN_ROLES and not owner_only, expected_version=result['version'])
            if intent is None and result.get('state') in {'running', 'idle'}:
                refreshed = self.get_workspace(actor, project_id=project_id, workspace_id=workspace_id, **({"owner_only": True} if owner_only else {}))
                if refreshed['version'] != result['version']:
                    result = refreshed
                    intent = self._stop_intents.issue(workspace_id=workspace_id, project_id=project_id,
                        actor_user_id=actor.user_id, allow_project_admin=role in _ADMIN_ROLES and not owner_only, expected_version=result['version'])
            if intent is not None:
                result = {**result, 'stop_intent': intent}
        return result

    @staticmethod
    def _storage_view(
        workspace: Mapping[str, object], *, now: datetime
    ) -> dict[str, object]:
        """为工作区附加存储新鲜度视图（fresh/unknown/stale）。"""
        result = dict(workspace)
        generation = result.get("storage_usage_generation")
        if type(generation) is not int or generation < 0:
            raise WorkspaceProtocolError("workspace storage generation is invalid")
        result["storage_freshness"] = (
            "fresh"
            if usage_is_fresh(result.get("storage_measured_at"), now=now)
            else ("unknown" if generation == 0 else "stale")
        )
        return result

    def list_operations(
        self, actor: ActorContext, *, project_id: str, workspace_id: str, limit: int = 20
    ) -> tuple[dict[str, object], ...]:
        """返回工作区的操作记录列表（校验归属与数量上限）。"""
        project_id, role = self._role(actor, project_id)
        workspace_id = _uuid(workspace_id, "workspace_id")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise WorkspaceValidationError("operation limit must be between 1 and 100")
        self._assert_workspace_accessible(actor, project_id=project_id, role=role, workspace_id=workspace_id)
        try:
            rows = self._repo().list_operations(workspace_id=workspace_id, limit=limit)
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceProtocolError(str(error)) from error
        return tuple(_operation_record(row) for row in rows)

    def traffic_summary(self, actor: ActorContext, *, project_id: str, workspace_id: str) -> dict[str, object]:
        """返回工作区的网络流量摘要。"""
        project_id, role = self._role(actor, project_id)
        workspace_id = _uuid(workspace_id, "workspace_id")
        self._assert_workspace_accessible(actor, project_id=project_id, role=role, workspace_id=workspace_id)
        try:
            summary = self._repo().traffic_summary(workspace_id=workspace_id, project_id=project_id)
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceProtocolError(str(error)) from error
        return {"workspace_id": workspace_id, **summary}

    def diagnostics(
        self,
        actor: ActorContext,
        *,
        project_id: str,
        workspace_id: str,
    ) -> dict[str, object]:
        """返回单个会话的管理员安全、有出处的诊断事实。

        诊断面刻意不虚构请求日志、连接数、吞吐量或节点遥测。
        这些属于独立的 Runtime 能力，仅当宿主契约真正提供时才返回。
        """
        project_id, role = self._role(actor, project_id)
        if role not in _ADMIN_ROLES:
            raise WorkspaceForbidden("workspace diagnostics require administration")
        workspace_id = _uuid(workspace_id, "workspace_id")
        workspace = self.get_workspace(
            actor,
            project_id=project_id,
            workspace_id=workspace_id,
        )
        try:
            binding = self._repo().runtime_binding(workspace_id=workspace_id)
            operations = self._repo().list_operations(workspace_id=workspace_id, limit=1)
            traffic_source = self._repo().traffic_summary(
                workspace_id=workspace_id,
                project_id=project_id,
            )
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceProtocolError("workspace diagnostic facts are invalid") from error

        if binding is None:
            runtime = {
                "pool_name": "",
                "target_kind": "",
                "binding_state": "unbound",
                "placement_available": False,
                "synced_at": None,
            }
        else:
            pool_name = binding.get("pool_name")
            target_kind = binding.get("pool_target_kind")
            binding_state = binding.get("runtime_state")
            placement_id = binding.get("placement_id")
            synced_at = binding.get("synced_at")
            if (
                type(pool_name) is not str
                or len(pool_name) > 120
                or type(target_kind) is not str
                or len(target_kind) > 24
                or type(binding_state) is not str
                or len(binding_state) > 24
                or (placement_id is not None and not isinstance(placement_id, str))
                or (synced_at is not None and not isinstance(synced_at, datetime))
            ):
                raise WorkspaceProtocolError("workspace runtime binding facts are invalid")
            runtime = {
                "pool_name": pool_name,
                "target_kind": target_kind,
                "binding_state": binding_state,
                "placement_available": placement_id is not None,
                "synced_at": synced_at,
            }

        traffic = {
            key: traffic_source[key]
            for key in (
                "window_count",
                "ingress_bytes",
                "egress_bytes",
                "peak_connections",
                "active_milliseconds",
                "rate_limit_events",
                "backpressure_milliseconds",
                "abnormal_disconnects",
            )
        }
        latest_operation = _operation_record(operations[0]) if operations else None
        return {
            "workspace": workspace,
            "runtime": runtime,
            "traffic": {"workspace_id": workspace_id, **traffic},
            "latest_operation": latest_operation,
        }

    def create_configured_workspace(self, actor, *, project_id, value):
        """按配置的默认资源池与全局环境创建私有编辑器工作区。"""
        pool_id = value.get("runtime_pool_id") or self._runtime_pool_policy.default_pool_id
        pool = next((p for p in self.list_pools(actor, project_id=project_id) if p["id"] == pool_id), None)
        if pool is None:
            raise WorkspaceForbidden("工作区资源池不可用")
        settings = self._environment_settings(actor, project_id, pool)
        return self.create_workspace(actor, project_id=project_id, value={
            **value, **settings, "resource_class": "private-editor-default",
        })

    def _environment_settings(self, actor, project_id, pool):
        """解析全局环境或兼容模板，返回创建工作区所需的资源与镜像设置。"""
        current = self._repo().environment()
        if current:
            target = next((t for t in current.targets if t.arch in pool["architectures"]), None)
            if not target:
                raise WorkspaceConflictError("当前资源池没有可用的工作区镜像")
            resources = current.resources
            return {
                "runtime_template_version_id": target.artifact_id,
                "cpu_millicores": resources.cpu_millicores, "memory_bytes": resources.memory_bytes,
                "disk_bytes": resources.disk_bytes, "idle_timeout_seconds": resources.idle_timeout_seconds,
            }
        templates = self.list_runtime_templates(actor, project_id=project_id)
        template = next((t for t in templates if set(t["architectures"]).intersection(pool["architectures"])), None)
        if not template:
            raise WorkspaceConflictError("no compatible active code-server template is available")
        return {"runtime_template_version_id": str(template["id"]), "cpu_millicores": 2000,
                "memory_bytes": 4 << 30, "disk_bytes": 20 << 30,
                "idle_timeout_seconds": _DEFAULT_IDLE_TIMEOUT_SECONDS}

    def create_workspace(self, actor: ActorContext, *, project_id: str, value: object, repository_binding: EditorRepository | None = None) -> dict[str, object]:
        """创建工作区：校验字段、资源池与模板，组装载荷并委托生命周期服务。"""
        project_id, role = self._role(actor, project_id)
        if (
            not isinstance(value, Mapping)
            or not _CREATE_REQUIRED_FIELDS <= set(value) <= _CREATE_FIELDS
        ):
            raise WorkspaceValidationError("create fields are invalid")
        payload = dict(value)
        if repository_binding is not None and (type(repository_binding) is not EditorRepository or repository_binding.project_id != project_id or repository_binding.user_id != actor.user_id or payload['repository_name'] != repository_binding.name):
            raise WorkspaceProtocolError('editor repository binding differs from workspace')
        self._check_code_access(project_id, actor.user_id)
        idle_timeout = payload.get(
            "idle_timeout_seconds", _DEFAULT_IDLE_TIMEOUT_SECONDS
        )
        if (
            isinstance(idle_timeout, bool)
            or not isinstance(idle_timeout, int)
            or not _IDLE_TIMEOUT_MIN_SECONDS <= idle_timeout <= _IDLE_TIMEOUT_MAX_SECONDS
        ):
            raise WorkspaceValidationError("idle_timeout_seconds is invalid")
        payload["idle_timeout_seconds"] = idle_timeout
        repository_name = str(payload.get("repository_name") or "")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}" if repository_binding is not None else r"[a-z0-9][a-z0-9._-]{0,99}", repository_name):
            raise WorkspaceValidationError("repository_name is invalid")
        supplied_pool_id = payload.get("runtime_pool_id")
        policy = self._runtime_pool_policy
        if supplied_pool_id is not None:
            if (
                not policy.allow_project_pool_selection
                or role not in _ADMIN_ROLES
            ):
                raise WorkspaceForbidden(
                    "runtime pool selection requires project administration"
                )
            pool_id = _uuid(supplied_pool_id, "runtime_pool_id")
        else:
            if not policy.default_pool_id:
                raise WorkspaceConflictError(
                    "default runtime pool is not configured"
                )
            pool_id = policy.default_pool_id
        payload["runtime_pool_id"] = pool_id
        pools = {str(pool["id"]): pool for pool in self.list_pools(actor, project_id=project_id)}
        pool = pools.get(pool_id)
        if pool is None:
            raise WorkspaceForbidden("runtime pool is unavailable")
        current_environment = self._repo().environment()
        if current_environment:
            resources = current_environment.resources
            allowed_artifacts = {item.artifact_id for item in current_environment.targets if item.arch in pool["architectures"]}
            if (payload.get("runtime_template_version_id") not in allowed_artifacts
                    or any(payload.get(field) != expected for field, expected in {
                        "cpu_millicores": resources.cpu_millicores, "memory_bytes": resources.memory_bytes,
                        "disk_bytes": resources.disk_bytes, "idle_timeout_seconds": resources.idle_timeout_seconds,
                    }.items())):
                raise WorkspaceConflictError("工作区资源和镜像必须使用已生效的全局环境")
        template_id = _uuid(payload["runtime_template_version_id"], "runtime_template_version_id")
        try:
            template = self._repo().get_available_template(template_id)
        except PluginUnavailableError:
            raise
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceProtocolError(str(error)) from error
        architectures = template.get("architectures_json") if template else None
        if (
            template is None
            or type(architectures) is not list
            or not set(architectures).intersection(pool["architectures"])
        ):
            raise WorkspaceForbidden("runtime template is unavailable for this pool")
        defaults = template.get("runtime_defaults_json")
        if not isinstance(defaults, Mapping):
            raise WorkspaceProtocolError("runtime template defaults are invalid")
        disk_inodes = defaults.get("inodes_logical_limit")
        if type(disk_inodes) is not int or disk_inodes < 1:
            raise WorkspaceProtocolError("runtime template inode limit is invalid")
        create_payload = {
            **payload,
            "runtime_config_schema_version": int(template["config_schema_version"]),
            "runtime_volume_schema_version": int(template["volume_schema_version"]),
            "code_repository_id": repository_binding.repository_id if repository_binding is not None else str(uuid.uuid4()),
            "repository_source": 'project' if repository_binding is not None else 'new',
            "repository_default_branch": repository_binding.default_branch if repository_binding is not None else 'main',
            "volume_id": str(uuid.uuid4()),
            "project_id": project_id,
            "owner_user_id": actor.user_id,
            "operation_id": str(uuid.uuid4()),
            "reservation_expires_at": self._now() + timedelta(minutes=5),
            "disk_inodes": disk_inodes,
        }
        try:
            return self._lifecycle_service().create(create_payload)
        except WorkspaceConflict as error:
            raise _lifecycle_error(error) from error

    @staticmethod
    def _is_private_editor_workspace(
        workspace: Mapping[str, object],
        *,
        owner_user_id: int,
    ) -> bool:
        """以服务端固定命名空间识别普通用户唯一允许操作的会话。"""

        return (
            workspace.get("owner_user_id") == owner_user_id
            and (workspace.get("name") == f"private-editor-{owner_user_id}"
                 or str(workspace.get("name")).startswith(f"private-editor-{owner_user_id}-"))
            and workspace.get("resource_class") == "private-editor-default"
        )

    def _private_editor_workspace(
        self,
        actor: ActorContext,
        *,
        project_id: str,
        repository_id: str | None = None,
    ) -> tuple[str, Mapping[str, object] | None]:
        """定位当前用户的私有编辑器会话（唯一活动或按仓库匹配）。"""
        project_id, _role = self._role(actor, project_id)
        self._check_code_access(project_id, actor.user_id)
        try:
            existing = self._repo().list_workspaces(
                project_id=project_id,
                owner_user_id=actor.user_id,
            )
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceProtocolError(str(error)) from error
        private_workspaces = tuple(
            workspace
            for workspace in existing
            if self._is_private_editor_workspace(workspace, owner_user_id=actor.user_id)
        )
        active = [w for w in private_workspaces if w["state"] not in {"stopped", "dormant"}]
        if len(active) == 1:
            return project_id, active[0]
        if not active:
            if repository_id is None:
                return project_id, max(private_workspaces, key=lambda w: str(w.get("last_activity_at") or ""), default=None)
            for item in private_workspaces:
                try:
                    self._check_private_repository(item, project_id, repository_id)
                except WorkspaceRepositoryMismatch:
                    continue
                return project_id, item
            return project_id, None
        raise WorkspaceProtocolError("multiple active private editor workspaces found")

    def _check_code_access(self, project_id: str, user_id: int) -> None:
        """校验操作者对项目的代码访问权限并返回访问版本。"""
        if self._require_code_access is None:
            raise WorkspaceDependencyUnavailable('project code access is unavailable')
        version = self._require_code_access(project_id, user_id)
        if type(version) is not int or version < 1:
            raise WorkspaceProtocolError('project code access version is invalid')

    @staticmethod
    def _private_editor_view(workspace: Mapping[str, object]) -> dict[str, object]:
        """私有编辑页只能得到启动和跳转所需的最小会话投影。"""

        result = {field: workspace.get(field) for field in _PRIVATE_EDITOR_VIEW_FIELDS}
        if workspace.get("desired_disk_bytes") is not None:
            result.update({field: workspace.get(field) for field in (
                "desired_disk_bytes", "storage_recovery_mode", "storage_logical_bytes",
                "disk_quota_bytes", "storage_status",
            )})
        if (
            type(result["id"]) is not str
            or type(result["name"]) is not str
            or type(result["state"]) is not str
            or type(result["version"]) is not int
            or result["version"] < 1
            or result["last_activity_at"] is not None
            and not isinstance(result["last_activity_at"], (str, datetime))
        ):
            raise WorkspaceProtocolError("private editor workspace projection is invalid")
        return result

    def _check_private_repository(self, workspace: Mapping[str, object], project_id: str, repository_id: str | None) -> None:
        """校验私有编辑器会话绑定的仓库与期望一致。"""
        if repository_id is None:
            return
        expected = _uuid(repository_id, 'repository_id')
        try:
            actual = self._repo().workspace_repository(str(workspace['id']), project_id)
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceProtocolError('private editor repository is unavailable') from error
        if actual != expected:
            raise WorkspaceRepositoryMismatch()

    def _private_editor_current_failure(self, workspace: Mapping[str, object], project_id: str, owner_user_id: int) -> dict[str, object]:
        """返回私有编辑器会话的当前启动失败详情（仅 failed 状态）。"""
        if workspace.get('state') != 'failed':
            return {}
        try:
            failure = self._repo().current_start_failure(workspace_id=str(workspace['id']), project_id=project_id,
                owner_user_id=owner_user_id, expected_version=workspace['version'])
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceProtocolError('workspace start failure is invalid') from error
        return {'start_failure': failure} if failure is not None else {}

    def get_private_editor(self, actor: ActorContext, *, project_id: str, repository_id: str | None = None) -> dict[str, object]:
        """返回当前用户的私有编辑会话，不创建新的运行时资源。"""

        _project_id, workspace = self._private_editor_workspace(actor, project_id=project_id, repository_id=repository_id)
        for attempt in range(3):
            if workspace is None:
                return {"workspace": None}
            self._check_private_repository(workspace, _project_id, repository_id)
            failure = self._private_editor_current_failure(workspace, _project_id, actor.user_id)
            recovery_restart = {}
            image_progress = {}
            if workspace.get("state") == "starting":
                try:
                    progress = self._repo().current_image_preparation(workspace_id=str(workspace['id']),
                        project_id=_project_id, owner_user_id=actor.user_id, expected_version=workspace['version'])
                    if progress is not None:
                        image_progress = {"image_preparation": progress}
                except (PluginError, TypeError, ValueError) as error:
                    raise WorkspaceProtocolError("workspace image preparation progress invalid") from error
            if workspace.get("state") == "stopped":
                try:
                    if self._repo().current_recovery_restart_required(
                        workspace_id=str(workspace["id"]), project_id=_project_id,
                        owner_user_id=actor.user_id, expected_version=workspace["version"],
                    ):
                        recovery_restart = {"recovery_restart_required": True}
                except (PluginError, TypeError, ValueError) as error:
                    raise WorkspaceProtocolError("workspace recovery completion is invalid") from error
            if workspace.get('state') != 'failed' or failure or attempt == 2:
                return {"workspace": self._private_editor_view(self._storage_view(workspace, now=self._now())), **failure, **recovery_restart, **image_progress}
            # A late telemetry update or a concurrent explicit retry can change the original snapshot.
            _, refreshed = self._private_editor_workspace(actor, project_id=_project_id, repository_id=repository_id)
            if refreshed is None or (refreshed.get('id'), refreshed.get('version')) != (workspace.get('id'), workspace.get('version')):
                workspace = refreshed
                continue
            return {"workspace": self._private_editor_view(self._storage_view(workspace, now=self._now()))}
        raise AssertionError('private editor read did not converge')

    def _private_editor_creation_succeeded(self, workspace: Mapping[str, object]) -> bool:
        """判断私有编辑器会话的创建是否已成功（create 操作成功或存在启动历史）。"""
        try:
            state = self._repo().create_operation_state(str(workspace["id"]))
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceProtocolError("workspace creation facts are invalid") from error
        return state == "succeeded" or (state is None and workspace.get("last_started_at") is not None)

    def ensure_private_editor(self, actor: ActorContext, *, project_id: str, repository_id: str | None = None) -> dict[str, object]:
        """返回调用者的私有编辑会话，必要时按需创建其安全默认会话。

        面向用户的编辑流程不得暴露 Runtime Pool、模板或 cgroup 字段。
        这些值仍归策略所有；本方法只解析配置的默认资源池与兼容的活动模板。
        """
        project_id, existing = self._private_editor_workspace(
            actor,
            project_id=project_id, repository_id=repository_id,
        )
        if existing is not None and (
            existing.get("state") != "failed"
            or self._private_editor_creation_succeeded(existing)
        ):
            self._check_private_repository(existing, project_id, repository_id)
            return {
                "workspace": self._private_editor_view(
                    self._storage_view(existing, now=self._now())
                ),
                "created": False,
                **self._private_editor_current_failure(existing, project_id, actor.user_id),
            }
        if existing is not None:
            # failed 会话不可用且不能原地启动；终态失败的 create 不能直接用同一
            # 幂等键重建。先发起删除清理（failed→deleting 为合法转移；已在
            # deleting 时按幂等键重放返回进行中的删除）。worker 完成墓碑后，
            # 保留失败 create 与删除的审计记录，并由新 lineage 确定下一代。
            started = self._request(
                "delete",
                actor,
                project_id=project_id,
                workspace_id=str(existing.get("id")),
                expected_version=int(existing.get("version")),
                operation_id=str(uuid.uuid4()),
                idempotency_key=f"private-editor-cleanup:{existing.get('id')}",
            )
            workspace = started.get("workspace")
            if not isinstance(workspace, Mapping):
                raise WorkspaceProtocolError("private editor cleanup result is invalid")
            self._check_private_repository(workspace, project_id, repository_id)
            return {
                "workspace": self._private_editor_view(
                    self._storage_view(workspace, now=self._now())
                ),
                "created": False,
            }

        if self._resolve_editor_repository is None:
            raise WorkspaceDependencyUnavailable('project repository selection is unavailable')
        binding = self._resolve_editor_repository(project_id, actor.user_id, repository_id)
        if type(binding) is not EditorRepository or binding.project_id != project_id or binding.user_id != actor.user_id or repository_id is not None and binding.repository_id != repository_id:
            raise WorkspaceProtocolError('project repository selection is invalid')

        pool = self._configured_private_pool(actor, project_id)
        environment = self._environment_settings(actor, project_id, pool)

        # 新键由保留的同仓库 lineage 生成，而不是会因墓碑清理而回退的总数。
        try:
            key, name = self._repo().private_editor_create_identity(project_id=project_id,
                owner_user_id=actor.user_id, repository_id=binding.repository_id)
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceProtocolError(str(error)) from error
        try:
            result = self.create_workspace(
                actor,
                project_id=project_id,
                value={
                    "name": name,
                    **environment,
                    "resource_class": "private-editor-default",
                    "repository_name": binding.name,
                    "idempotency_key": key,
                },
                repository_binding=binding,
            )
        except WorkspaceStorageQuotaExceeded:
            raise
        except WorkspaceConflictError:
            try:
                _project_id, existing = self._private_editor_workspace(
                    actor,
                    project_id=project_id, repository_id=repository_id,
                )
            except (PluginError, TypeError, ValueError) as error:
                raise WorkspaceProtocolError(str(error)) from error
            if existing is None or (
                existing.get("state") == "failed"
                and not self._private_editor_creation_succeeded(existing)
            ):
                raise
            self._check_private_repository(existing, project_id, binding.repository_id)
            return {
                "workspace": self._private_editor_view(
                    self._storage_view(existing, now=self._now())
                ),
                "created": False,
            }
        if not isinstance(result, Mapping):
            raise WorkspaceProtocolError("private editor create result is invalid")
        workspace = result.get("workspace")
        if not isinstance(workspace, Mapping):
            raise WorkspaceProtocolError("private editor workspace result is invalid")
        return {
            "workspace": self._private_editor_view(workspace),
            "created": True,
        }

    def stop_private_editor(self, actor: ActorContext, *, project_id: str, repository_id: str,
                            workspace_id: str, expected_version: int) -> dict[str, object]:
        """停止私有编辑器会话：仓库不匹配时发起停止，否则报冲突。"""
        project_id, current = self._private_editor_workspace(actor, project_id=project_id)
        if not current or current["id"] != workspace_id or type(expected_version) is not int or current["version"] != expected_version:
            raise WorkspaceConflictError("workspace changed")
        if self._resolve_editor_repository is None:
            raise WorkspaceDependencyUnavailable("project repository selection is unavailable")
        binding = self._resolve_editor_repository(project_id, actor.user_id, repository_id)
        if not isinstance(binding, EditorRepository) or (binding.project_id, binding.user_id, binding.repository_id) != (project_id, actor.user_id, repository_id):
            raise WorkspaceProtocolError("project repository selection is invalid")
        try:
            self._check_private_repository(current, project_id, repository_id)
        except WorkspaceRepositoryMismatch:
            if current["state"] != "stopping":
                self.request_stop(actor, project_id=project_id, workspace_id=workspace_id,
                                  expected_version=expected_version, operation_id=str(uuid.uuid4()),
                                  idempotency_key=f"private-editor-stop:{workspace_id}:{expected_version}")
            return {"stopping": True}
        raise WorkspaceConflictError("workspace changed")

    def _require_recovery_restart(self, *, workspace_id: str, project_id: str,
                                  owner_user_id: int, expected_version: int) -> None:
        """校验存储恢复重启确认仍有效，否则抛出冲突。"""
        try:
            confirmed = self._repo().current_recovery_restart_required(
                workspace_id=workspace_id, project_id=project_id,
                owner_user_id=owner_user_id, expected_version=expected_version,
            )
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceProtocolError("workspace recovery completion is invalid") from error
        if not confirmed:
            raise WorkspaceConflictError("workspace recovery restart is stale or accounting is pending")

    def resume_recovered_private_editor(self, actor: ActorContext, *, project_id: str,
                                        workspace_id: str, expected_version: int,
                                        repository_id: str | None = None) -> dict[str, object]:
        """自动恢复只接受当前用户刚确认的同一会话，不创建或选择替代会话。"""
        project_id, existing = self._private_editor_workspace(
            actor, project_id=project_id, repository_id=repository_id)
        workspace_id = _uuid(workspace_id, "workspace_id")
        if (existing is None or existing.get("id") != workspace_id
                or existing.get("project_id") != project_id or existing.get("owner_user_id") != actor.user_id
                or existing.get("state") != "stopped"
                or type(expected_version) is not int or expected_version < 1
                or existing.get("version") != expected_version):
            raise WorkspaceConflictError("workspace recovery restart is stale")
        self._check_private_repository(existing, project_id, repository_id)
        self._require_recovery_restart(workspace_id=workspace_id, project_id=project_id,
                                       owner_user_id=actor.user_id, expected_version=expected_version)
        started = self._request(
            "start", actor, project_id=project_id, workspace_id=workspace_id,
            expected_version=expected_version, operation_id=str(uuid.uuid4()),
            idempotency_key=f"private-editor-open:{workspace_id}:{expected_version}",
            require_recovery_restart=True,
        )
        workspace = started.get("workspace")
        if not isinstance(workspace, Mapping) or workspace.get("id") != workspace_id:
            raise WorkspaceProtocolError("private editor recovery start result is invalid")
        return {"workspace": self._private_editor_view(workspace), "created": False}

    def open_private_editor(self, actor: ActorContext, *, project_id: str, repository_id: str | None = None) -> dict[str, object]:
        """按当前版本恢复本人的私有会话。"""

        ensured = self.ensure_private_editor(actor, project_id=project_id, repository_id=repository_id)
        workspace = ensured.get("workspace")
        if not isinstance(workspace, Mapping):
            raise WorkspaceProtocolError("private editor workspace result is invalid")
        if workspace.get("state") not in {"stopped", "dormant", "failed"}:
            return ensured
        workspace_id = workspace.get("id")
        version = workspace.get("version")
        if type(workspace_id) is not str or type(version) is not int or version < 1:
            raise WorkspaceProtocolError("private editor workspace state is invalid")
        if workspace.get("state") == "failed" and not self._private_editor_creation_succeeded(
            self.get_workspace(actor, project_id=project_id, workspace_id=workspace_id)
        ):
            raise WorkspaceConflictError("workspace creation has not completed successfully")
        started = self._request(
            "start",
            actor,
            project_id=project_id,
            workspace_id=workspace_id,
            expected_version=version,
            operation_id=str(uuid.uuid4()),
            idempotency_key=f"private-editor-open:{workspace_id}:{version}",
        )
        started_workspace = started.get("workspace")
        if not isinstance(started_workspace, Mapping):
            raise WorkspaceProtocolError("private editor start result is invalid")
        return {
            "workspace": self._private_editor_view(started_workspace),
            "created": False,
        }

    def resize_workspace(
        self,
        actor: ActorContext,
        *,
        project_id: str,
        workspace_id: str,
        expected_version: int,
        idempotency_key: str,
        disk_bytes: int,
        disk_inodes: int,
        reason: str,
        environment_revision: str | None = None,
    ) -> dict[str, object]:
        """扩容工作区磁盘：预留中央存储台账、执行扩容并提交分配，失败时回滚或延迟释放。"""
        project_id, role = self._role(actor, project_id)
        workspace_id = _uuid(workspace_id, "workspace_id")
        if environment_revision:
            current = self._repo().environment()
            if not current or current.revision_id != environment_revision or current.resources.disk_bytes != disk_bytes:
                raise WorkspaceConflictError("环境配置已更新")
            self.get_workspace(actor, project_id=project_id, workspace_id=workspace_id)
        elif role not in _ADMIN_ROLES:
            raise WorkspaceForbidden("workspace resize requires project administration")
        elif self._repo().environment() is not None:
            raise WorkspaceConflictError("工作区磁盘配额由全局环境统一管理")
        if type(expected_version) is not int or expected_version < 1:
            raise WorkspaceValidationError("expected_version is invalid")
        if type(idempotency_key) is not str or not 8 <= len(idempotency_key) <= 128:
            raise WorkspaceValidationError("idempotency_key is invalid")
        if type(disk_bytes) is not int or disk_bytes < 1:
            raise WorkspaceValidationError("disk_bytes is invalid")
        if type(disk_inodes) is not int or disk_inodes < 1:
            raise WorkspaceValidationError("disk_inodes is invalid")
        if type(reason) is not str or not 1 <= len(reason) <= 500 or reason != reason.strip():
            raise WorkspaceValidationError("resize reason is invalid")
        accounting = self._storage_accounting
        reservation = None
        facts = None
        if accounting is not None:
            try:
                facts = accounting.volume_facts(
                    workspace_id=workspace_id,
                    project_id=project_id,
                )
            except PluginUnavailableError:
                raise
            except (PluginError, TypeError, ValueError) as error:
                raise WorkspaceProtocolError(str(error)) from error
            if facts is None:
                raise WorkspaceNotFound("workspace not found")
            reservation = accounting.reserve(
                actor=actor.to_plugin_payload(),
                project_id=project_id,
                user_id=facts.owner_user_id,
                workspace_id=workspace_id,
                logical_bytes=disk_bytes,
                inodes=disk_inodes,
                idempotency_key=idempotency_key,
            )
        try:
            result, replayed = self._repo().resize(
                environment_revision=environment_revision,
                workspace_id=workspace_id,
                project_id=project_id,
                actor_user_id=actor.user_id,
                expected_version=expected_version,
                idempotency_key=idempotency_key,
                disk_bytes=disk_bytes,
                disk_inodes=disk_inodes,
                storage_reservation_id=(
                    reservation.reservation_id if reservation is not None else None
                ),
                reason=reason,
                now=self._now(),
            )
        except LookupError as error:
            if reservation is not None and accounting is not None and facts is not None:
                accounting.release_or_defer(
                    actor=actor.to_plugin_payload(),
                    payload=self._release_payload(
                        facts=facts,
                        reservation_id=reservation.reservation_id,
                    ),
                )
            raise WorkspaceNotFound("workspace not found") from error
        except TypeError as error:
            if reservation is not None and accounting is not None and facts is not None:
                accounting.release_or_defer(
                    actor=actor.to_plugin_payload(),
                    payload=self._release_payload(
                        facts=facts,
                        reservation_id=reservation.reservation_id,
                    ),
                )
            raise WorkspaceValidationError(str(error)) from error
        except PluginUnavailableError:
            raise
        except (PluginError, ValueError) as error:
            if reservation is not None and accounting is not None and facts is not None:
                accounting.release_or_defer(
                    actor=actor.to_plugin_payload(),
                    payload=self._release_payload(
                        facts=facts,
                        reservation_id=reservation.reservation_id,
                    ),
                )
            raise WorkspaceConflictError(str(error)) from error
        if reservation is not None and accounting is not None and facts is not None:
            raw_operation = result.get("operation")
            raw_result = (
                raw_operation.get("result_json")
                if isinstance(raw_operation, Mapping)
                else None
            )
            accounting_was_finalized = (
                isinstance(raw_operation, Mapping)
                and raw_operation.get("state") == "succeeded"
                and isinstance(raw_result, Mapping)
                and raw_result.get("storage_reservation_id")
                == reservation.reservation_id
                and isinstance(raw_result.get("storage_allocation_id"), str)
            )
            try:
                allocation_id = accounting.commit(
                    actor=actor.to_plugin_payload(),
                    project_id=project_id,
                    user_id=facts.owner_user_id,
                    workspace_id=workspace_id,
                    reservation_id=reservation.reservation_id,
                    logical_bytes=disk_bytes,
                    inodes=disk_inodes,
                    idempotency_key=idempotency_key,
                )
            except PluginUnavailableError:
                raise
            except Exception as error:
                try:
                    self._repo().rollback_resize_accounting(
                        workspace_id=workspace_id,
                        idempotency_key=idempotency_key,
                        storage_reservation_id=reservation.reservation_id,
                        now=self._now(),
                        error_message=str(error),
                    )
                finally:
                    accounting.release_or_defer(
                        actor=actor.to_plugin_payload(),
                        payload=self._release_payload(
                            facts=facts,
                            reservation_id=reservation.reservation_id,
                        ),
                    )
                raise
            try:
                result["operation"] = self._repo().finalize_resize_accounting(
                    workspace_id=workspace_id,
                    idempotency_key=idempotency_key,
                    storage_reservation_id=reservation.reservation_id,
                    storage_allocation_id=allocation_id,
                    now=self._now(),
                )
            except PluginUnavailableError:
                raise
            except (PluginError, TypeError, ValueError) as error:
                raise WorkspaceProtocolError(
                    "workspace storage allocation persistence failed"
                ) from error
            if replayed and not accounting_was_finalized:
                replayed = False
        result["operation"] = _operation_record(result["operation"])
        result["_replayed"] = replayed
        return result

    @staticmethod
    def _release_payload(*, facts, reservation_id: str) -> dict[str, object]:
        """组装中央存储释放事件的载荷字典。"""
        return {
            "owner_plugin_id": "training-workspace",
            "project_id": facts.project_id,
            "user_id": facts.owner_user_id,
            "workspace_id": facts.workspace_id,
            "resource_kind": "workspace_volume",
            "reservation_id": reservation_id,
            "idempotency_key": f"workspace-storage-release:{reservation_id}",
        }

    def update_workspace_policy(
        self,
        actor: ActorContext,
        *,
        project_id: str,
        workspace_id: str,
        expected_version: int,
        idempotency_key: str,
        idle_timeout_minutes: int,
        max_runtime_minutes: int,
        reason: str,
    ) -> dict[str, object]:
        """更新工作区运行策略（空闲超时与最大运行时），仅项目管理员可操作。"""
        project_id, role = self._role(actor, project_id)
        workspace_id = _uuid(workspace_id, "workspace_id")
        if role not in _ADMIN_ROLES:
            raise WorkspaceForbidden("workspace policy update requires project administration")
        if self._repo().environment() is not None:
            raise WorkspaceConflictError("工作区运行策略由全局环境统一管理")
        if type(expected_version) is not int or expected_version < 1:
            raise WorkspaceValidationError("expected_version is invalid")
        if type(idempotency_key) is not str or not 8 <= len(idempotency_key) <= 128:
            raise WorkspaceValidationError("idempotency_key is invalid")
        if type(idle_timeout_minutes) is not int or not 5 <= idle_timeout_minutes <= 1440:
            raise WorkspaceValidationError("idle_timeout_minutes must be between 5 and 1440")
        if type(max_runtime_minutes) is not int or not 30 <= max_runtime_minutes <= 4320:
            raise WorkspaceValidationError("max_runtime_minutes must be between 30 and 4320")
        if type(reason) is not str or not 1 <= len(reason) <= 200 or reason != reason.strip():
            raise WorkspaceValidationError("policy reason is invalid")
        try:
            result, replayed = self._repo().update_policy(
                workspace_id=workspace_id,
                project_id=project_id,
                actor_user_id=actor.user_id,
                expected_version=expected_version,
                idempotency_key=idempotency_key,
                idle_timeout_seconds=idle_timeout_minutes * 60,
                max_runtime_seconds=max_runtime_minutes * 60,
                reason=reason,
                now=self._now(),
            )
        except LookupError as error:
            raise WorkspaceNotFound("workspace not found") from error
        except TypeError as error:
            raise WorkspaceValidationError(str(error)) from error
        except PluginUnavailableError:
            raise
        except (PluginError, ValueError) as error:
            raise WorkspaceConflictError(str(error)) from error
        result = dict(result)
        result["operation"] = _operation_record(result["operation"])
        result["_replayed"] = replayed
        return result

    def report_activity(
        self, actor: ActorContext, *, project_id: str, workspace_id: str, now: datetime
    ) -> dict[str, object]:
        """上报工作区活动以刷新空闲计时。"""
        project_id, _ = self._role(actor, project_id)
        workspace_id = _uuid(workspace_id, "workspace_id")
        if not isinstance(now, datetime):
            raise WorkspaceValidationError("now must be a datetime")
        try:
            return self._repo().report_activity(
                workspace_id=workspace_id,
                project_id=project_id,
                owner_user_id=actor.user_id,
                now=_utc_aware(now),
            )
        except LookupError as error:
            raise WorkspaceNotFound("workspace not found") from error
        except PermissionError as error:
            raise WorkspaceForbidden(str(error)) from error
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceConflictError(str(error)) from error

    def request_start(self, actor: ActorContext, **kwargs) -> dict[str, object]:
        """请求启动工作区。"""
        return self._request("start", actor, **kwargs)

    def request_stop(self, actor: ActorContext, **kwargs) -> dict[str, object]:
        """请求停止工作区。"""
        return self._request("stop", actor, **kwargs)

    def request_delete(self, actor: ActorContext, **kwargs) -> dict[str, object]:
        """请求删除工作区。"""
        return self._request("delete", actor, **kwargs)

    def _request(
        self,
        kind: str,
        actor: ActorContext,
        *,
        project_id: str,
        workspace_id: str,
        expected_version: int,
        operation_id: str,
        idempotency_key: str,
        stop_intent: str | None = None,
        allow_unsaved: bool = False,
        require_recovery_restart: bool = False,
        owner_only: bool = False,
    ) -> dict[str, object]:
        """统一的工作区操作请求入口：校验角色与停止意图，处理存储恢复与配额，委托生命周期服务。"""
        if type(require_recovery_restart) is not bool or (require_recovery_restart and kind != "start"):
            raise WorkspaceValidationError("invalid recovery restart")
        project_id, role = self._role(actor, project_id)
        workspace_id = _uuid(workspace_id, "workspace_id")
        workspace = self.get_workspace(actor, project_id=project_id, workspace_id=workspace_id, **({"owner_only": True} if owner_only else {}))
        if owner_only and (kind != "stop" or (workspace.get("state") not in {"queued", "starting", "running", "idle"} and not (workspace.get("state") == "failed" and workspace.get("desired_state") == "stopped"))):
            raise WorkspaceConflictError("workspace is not stoppable")
        if owner_only and workspace.get("state") in {"running", "idle"} and stop_intent is None:
            raise WorkspaceStopIntentStale()
        intent_proof = None
        if type(allow_unsaved) is not bool or (allow_unsaved and (kind != 'stop' or stop_intent is None)):
            raise WorkspaceStopIntentStale()
        if stop_intent is not None:
            if kind != 'stop' or self._stop_intents is None:
                raise WorkspaceStopIntentStale()
            intent_proof = self._stop_intents.proof(token=stop_intent, workspace_id=workspace_id,
                project_id=project_id, actor_user_id=actor.user_id, expected_version=expected_version,
                **({'allow_unsaved': True} if allow_unsaved else {}))
        start_environment = None
        storage_recovery = False
        desired_disk_bytes = None
        quota_metric = "logical_bytes"
        quota_epoch = None
        if kind == "start" and self._storage_accounting is not None:
            try:
                facts = self._storage_accounting.volume_facts(
                    workspace_id=workspace_id,
                    project_id=project_id,
                )
            except PluginUnavailableError:
                raise
            except (PluginError, TypeError, ValueError) as error:
                raise WorkspaceProtocolError(str(error)) from error
            if facts is None:
                raise WorkspaceNotFound("workspace not found")
            environment = self._repo().environment()
            if environment and workspace["state"] in {"stopped", "dormant", "failed"}:
                start_environment = environment.revision_id
                desired_disk_bytes = environment.resources.disk_bytes
                if workspace.get("storage_backend") == "zfs_dataset" and workspace.get("disk_quota_metric") == "referenced_bytes":
                    quota_metric = "referenced_bytes"
                    quota_epoch = workspace.get("storage_backend_verified_at")
                    if type(quota_epoch) is not int or quota_epoch < 1:
                        raise WorkspaceConflictError("ZFS storage measurement provenance is unavailable")
                old_capacity = workspace.get("volume_capacity_bytes") or facts.disk_bytes
                # 降额前测量过期时先使用受限恢复会话复测原卷；未知数据不得直接复制/缩卷。
                storage_recovery = (facts.logical_bytes >= desired_disk_bytes
                    or (quota_metric == "referenced_bytes" and (facts.physical_bytes >= desired_disk_bytes
                        or ((facts.generation > 0 or workspace.get("last_started_at") is not None)
                            and not referenced_usage_matches_backend(facts.measured_at, quota_epoch))))
                    or facts.inodes >= facts.disk_inodes
                    or (old_capacity > desired_disk_bytes and workspace["state"] == "failed")
                    or (old_capacity > desired_disk_bytes and (facts.generation > 0 or workspace.get("last_started_at") is not None)
                        and not usage_is_fresh(facts.measured_at, now=self._now())))
                if (not storage_recovery and old_capacity != desired_disk_bytes
                        and (workspace.get("last_started_at") is not None or facts.generation > 0)):
                    placement = self._resolve_runtime_placement(workspace_id) if self._resolve_runtime_placement else None
                    if (not isinstance(placement, Mapping) or placement.get("workspace_id") != workspace_id
                            or placement.get("pool_id") != workspace["runtime_pool_id"]
                            or placement.get("disk_hard_quota") is not True):
                        if facts.status == "over_limit":
                            storage_recovery = True  # 仍允许在原卷上清理，不宣称已扩容。
                        else:
                            raise WorkspaceConflictError("storage backend does not support an enforceable capacity change")
                if not storage_recovery and facts.disk_bytes != desired_disk_bytes:
                    self.resize_workspace(
                        actor, project_id=project_id, workspace_id=workspace_id, expected_version=expected_version,
                        idempotency_key=f"env-resize:{workspace_id}:{environment.revision_id}:{expected_version}",
                        disk_bytes=desired_disk_bytes, disk_inodes=facts.disk_inodes,
                        reason="应用全局工作区磁盘配额", environment_revision=environment.revision_id,
                    )
                    expected_version = self.get_workspace(actor, project_id=project_id, workspace_id=workspace_id)["version"]
                    facts = self._storage_accounting.volume_facts(workspace_id=workspace_id, project_id=project_id)
                    if not facts or facts.disk_bytes != desired_disk_bytes:
                        raise WorkspaceConflictError("磁盘配额尚未生效")
            if not storage_recovery:
                self._storage_accounting.assert_writable(
                    facts, actor=actor.to_plugin_payload(), allow_pristine=True,
                    allow_stale_volume_recheck=True,
                )
        if require_recovery_restart:
            if storage_recovery:
                raise WorkspaceConflictError("workspace recovery restart needs another storage recovery")
            # 外部计量/额度读取（及应用配额）期间可能发生用户操作。提交前再次按
            # 当前精确版本验证系统停止 lineage，随后 lifecycle 版本锁防止竞态。
            self._require_recovery_restart(workspace_id=workspace_id, project_id=project_id,
                                           owner_user_id=actor.user_id, expected_version=expected_version)
        method = {
            "start": self._lifecycle_service().request_start,
            "stop": self._lifecycle_service().request_stop,
            "delete": self._lifecycle_service().request_delete,
        }[kind]
        try:
            return method(
                workspace_id=workspace_id,
                project_id=project_id,
                actor_user_id=actor.user_id,
                expected_version=expected_version,
                operation_id=operation_id,
                idempotency_key=idempotency_key,
                allow_project_admin=role in _ADMIN_ROLES and not owner_only,
                **({'stop_intent': intent_proof} if intent_proof is not None else {}),
                **({"environment_revision": start_environment,
                    "desired_disk_bytes": desired_disk_bytes,
                    "storage_recovery": storage_recovery,
                    "storage_quota_metric": quota_metric,
                    "storage_backend_verified_at": quota_epoch} if kind == "start" and start_environment else {}),
            )
        except WorkspaceConflict as error:
            raise _lifecycle_error(error) from error


__all__ = ["WorkspaceAccessService"]
