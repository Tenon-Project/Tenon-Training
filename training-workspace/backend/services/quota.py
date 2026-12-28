"""向 Training Core 总览暴露工作区自身的配额事实。"""

from __future__ import annotations

from collections.abc import Mapping
from uuid import UUID

from ..exceptions import WorkspaceProtocolError, WorkspaceValidationError
from ..repositories import WorkspaceAccessRepository
from ..repositories.runtime_start_facts import pending_runtime_workspace_ids


_ACTIVE_STATES = frozenset({
    "pending", "provisioning", "queued", "starting", "running", "idle", "stopping", "deleting",
})
_STORAGE_MODE_NAMES = {
    "node_local": "node_local",
    "shared": "shared",
    "unknown": "workspace",
}


def _strict_positive_int(value: object, field: str) -> int:
    """校验值是严格正整数。"""
    if type(value) is not int or value <= 0:
        raise WorkspaceValidationError(f"{field} must be a positive integer")
    return value


def _strict_nonnegative_int(value: object, field: str) -> int:
    """校验值是非负整数。"""
    if type(value) is not int or value < 0:
        raise WorkspaceProtocolError(f"{field} is invalid")
    return value


def _uuid(value: object, field: str) -> str:
    """校验字段值是规范形式的 UUID 字符串。"""
    if type(value) is not str:
        raise WorkspaceValidationError(f"{field} must be a UUID")
    try:
        normalized = str(UUID(value))
    except (TypeError, ValueError, AttributeError) as error:
        raise WorkspaceValidationError(f"{field} must be a UUID") from error
    if normalized != value:
        raise WorkspaceValidationError(f"{field} must be canonical")
    return value


def _runtime_type(row: Mapping[str, object]) -> str:
    """取运行时实例的类型名，优先用池名，回落到目标类型或 workspace。"""
    pool_name = row.get("runtime_pool_name")
    target_kind = row.get("runtime_target_kind")
    if type(pool_name) is not str or len(pool_name) > 120:
        raise WorkspaceProtocolError("runtime pool name is invalid")
    if type(target_kind) is not str or len(target_kind) > 24:
        raise WorkspaceProtocolError("runtime target kind is invalid")
    return pool_name.strip() or target_kind.strip() or "workspace"


def quota_snapshot(payload: object) -> dict[str, object]:
    """汇总某用户在某项目下的工作区配额占用快照。

    Args:
        payload: 查询载荷，须恰好含 user_id 与 project_id。

    Returns:
        含运行时实例数、并发占用与上限、存储用量、按类型分组的明细及
        source_state 的字典。

    Raises:
        WorkspaceValidationError: 载荷形状、user_id 或 project_id 非法时抛出。
        WorkspaceProtocolError: 工作区事实、状态、存储用量或设置值非法时抛出。
    """
    if not isinstance(payload, Mapping) or set(payload) != {"user_id", "project_id"}:
        raise WorkspaceValidationError("quota snapshot payload is invalid")
    user_id = _strict_positive_int(payload["user_id"], "user_id")
    project_id = _uuid(payload["project_id"], "project_id")
    from ..api._helpers import plugin_service

    plugin = plugin_service()
    try:
        rows = WorkspaceAccessRepository(plugin.ctx.data).list_workspaces(
            project_id=project_id,
            owner_user_id=user_id,
        )
    except (TypeError, ValueError) as error:
        raise WorkspaceProtocolError("workspace quota facts are invalid") from error

    runtime_usage: dict[str, int] = {}
    storage_usage: dict[str, int] = {}
    runtime_instances = 0
    workspace_concurrency = 0
    storage_total = 0
    pending = pending_runtime_workspace_ids(plugin.ctx.data, tuple(row['id'] for row in rows if row.get('state') == 'failed'))
    for row in rows:
        state = row.get("state")
        if type(state) is not str:
            raise WorkspaceProtocolError("workspace state is invalid")
        storage_bytes = _strict_nonnegative_int(
            row.get("storage_logical_bytes"), "storage_logical_bytes"
        )
        storage_total += storage_bytes
        storage_mode = row.get("runtime_storage_mode", "unknown")
        if type(storage_mode) is not str or storage_mode not in _STORAGE_MODE_NAMES:
            raise WorkspaceProtocolError("workspace storage mode is invalid")
        storage_name = _STORAGE_MODE_NAMES[storage_mode]
        storage_usage[storage_name] = storage_usage.get(storage_name, 0) + storage_bytes
        if state not in _ACTIVE_STATES and row['id'] not in pending:
            continue
        runtime_instances += 1
        workspace_concurrency += 1
        runtime_name = _runtime_type(row)
        runtime_usage[runtime_name] = runtime_usage.get(runtime_name, 0) + 1

    max_workspaces = _strict_positive_int(
        plugin.get_setting("max_workspaces_per_user", 10), "max_workspaces_per_user"
    )
    max_running = _strict_positive_int(
        plugin.get_setting("max_running_workspaces_per_user", 1),
        "max_running_workspaces_per_user",
    )
    return {
        "runtime_instances_used": runtime_instances,
        "workspace_concurrency_used": workspace_concurrency,
        "workspace_concurrency_limit": max_running,
        "storage_used_bytes": storage_total,
        "runtime_instance_types": [
            {"type": name, "used": used}
            for name, used in sorted(runtime_usage.items(), key=lambda item: item[0].casefold())
        ],
        "storage_types": [
            {"type": name, "used_bytes": used}
            for name, used in sorted(storage_usage.items(), key=lambda item: item[0].casefold())
        ],
        "source_state": "fresh",
    }


__all__ = ("quota_snapshot",)
