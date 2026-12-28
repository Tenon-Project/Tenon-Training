"""记录原生工作区删除成功后的持久化终端存储回执。"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Mapping
from uuid import UUID

from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, DataSort, RecordKey, UpdateRecord
from src.plugin_sdk.runtime import get_caller_plugin_id
from src.plugin_sdk.time import parse_datetime_value

from ..exceptions import WorkspaceConflictError, WorkspaceForbidden, WorkspaceProtocolError


def _one(scope, name, *filters):
    """在给定过滤条件下取唯一一条记录。

    Args:
        scope: 数据网关或事务对象。
        name: 仓储名称。
        filters: 过滤条件。

    Returns:
        唯一记录；无匹配时返回 None。

    Raises:
        WorkspaceConflictError: 匹配到多条记录或分页计数与记录数不一致时抛出。
    """
    page = scope.repository(name).list(DataQuery(filters=filters, ordering=(DataSort("id"),), page=1, page_size=1))
    if page.total > 1 or page.total != len(page.records):
        raise WorkspaceConflictError("terminal storage identity differs")
    return page.records[0] if page.records else None


def terminal_key(operation_id: str) -> str:
    """返回终端存储回执的幂等键。"""
    return f"workspace-storage-destroyed:{operation_id}"


def enqueue_terminal_zero(transaction, *, workspace, operation_id: str, now: datetime) -> dict:
    """调用方已核实确为那次原生删除；原子追加下一次用量测量。

    Args:
        transaction: 事务对象。
        workspace: 工作区记录。
        operation_id: 删除操作标识。
        now: 本次测量的时间戳。

    Returns:
        归零后的存储用量字段字典；无存储分配或回执已存在时返回空字典。

    Raises:
        WorkspaceConflictError: 存储预留缺失、身份或世代号非法时抛出。
    """
    workspace_id = str(workspace.key.id)
    reservation = _one(transaction, "WorkspaceReservation", DataFilter("workspace_id", "eq", workspace_id))
    if reservation is None:
        raise WorkspaceConflictError("workspace storage reservation is missing")
    allocation_id = reservation.fields.get("storage_allocation_id")
    reservation_id = reservation.fields.get("storage_reservation_id")
    if allocation_id is None:
        return {}
    if type(reservation_id) is not str or type(allocation_id) is not str:
        raise WorkspaceConflictError("workspace storage reservation differs")
    key = terminal_key(operation_id)
    existing = _one(transaction, "WorkspaceStorageAccountingOutbox", DataFilter("idempotency_key", "eq", key))
    if existing is not None:
        return {}
    generation = workspace.fields.get("storage_usage_generation")
    if type(generation) is not int or generation < 0 or generation >= 2**63 - 1:
        raise WorkspaceConflictError("workspace storage generation is invalid")
    generation += 1
    project_id, owner = workspace.fields.get("project_id"), workspace.fields.get("owner_user_id")
    volume_ref = workspace.fields.get("volume_ref")
    if volume_ref != f"workspace-volume://{workspace_id}" or type(owner) is not int or owner < 1:
        raise WorkspaceConflictError("workspace volume identity differs")
    payload = {"owner_plugin_id": "training-workspace", "project_id": project_id, "user_id": owner,
               "workspace_id": workspace_id, "resource_kind": "workspace_volume", "allocation_id": allocation_id,
               "generation": generation, "logical_bytes": 0, "physical_bytes": 0, "inodes": 0,
               "measured_at": now.isoformat(), "accounting_complete": True, "idempotency_key": key,
               "deletion_receipt": {"operation_id": operation_id, "reservation_id": reservation_id, "volume_ref": volume_ref}}
    transaction.repository("WorkspaceStorageUsage").create(CreateRecord({
        "workspace_id": workspace_id, "generation": generation, "logical_bytes": 0, "physical_bytes": 0,
        "inodes": 0, "measured_at": now, "source": "runtime_delete"}), idempotency_key=key)
    transaction.repository("WorkspaceStorageAccountingOutbox").create(CreateRecord({
        "workspace_id": workspace_id, "event_kind": "usage_publish", "generation": generation,
        "payload_json": payload, "state": "pending", "attempts": 0, "available_at": now,
        "lease_expires_at": None, "delivered_at": None, "last_error": ""}), idempotency_key=key)
    return {"storage_logical_bytes": 0, "storage_physical_bytes": 0, "storage_inodes": 0,
            "storage_usage_generation": generation, "storage_measured_at": now,
            "storage_status": "within_limit", "storage_over_limit_since": None}


def terminal_receipt(scope, *, workspace_id: str, operation_id: str):
    """按删除操作取回对应的终端存储回执记录。"""
    return _one(scope, "WorkspaceStorageAccountingOutbox", DataFilter("idempotency_key", "eq", terminal_key(operation_id)))


def verify_receipt(value: object, *, plugin=None) -> dict:
    """核验终端存储回执与已持久化的删除事实完全一致。

    Args:
        value: training-core 传入的回执字典。
        plugin: 可选的插件宿主对象，缺省时从服务上下文取。

    Returns:
        原回执附加 confirmed 标志的字典。

    Raises:
        WorkspaceForbidden: 调用方不是 training-core、回执身份或世代号非法，
            或回执与工作区、操作、预留、出箱记录不匹配时抛出。
    """
    if get_caller_plugin_id() != "training-core" or type(value) is not dict or set(value) != {
        "workspace_id", "project_id", "user_id", "operation_id", "reservation_id", "allocation_id",
        "volume_ref", "generation", "measured_at"}:
        raise WorkspaceForbidden("terminal storage receipt requires training-core")
    for key in ("workspace_id", "project_id", "operation_id", "reservation_id", "allocation_id"):
        try:
            if type(value[key]) is not str or str(UUID(value[key])) != value[key]:
                raise ValueError()
        except (ValueError, TypeError):
            raise WorkspaceForbidden("terminal storage receipt identity differs") from None
    if type(value["user_id"]) is not int or type(value["generation"]) is not int or value["generation"] < 1:
        raise WorkspaceForbidden("terminal storage receipt generation differs")
    if plugin is None:
        from ..api._helpers import plugin_service
        plugin = plugin_service()
    scope = plugin.ctx.data
    wid, oid = value["workspace_id"], value["operation_id"]
    workspace = scope.repository("Workspace").get(key=RecordKey(wid))
    operation = scope.repository("WorkspaceOperation").get(key=RecordKey(oid))
    reservation = _one(scope, "WorkspaceReservation", DataFilter("workspace_id", "eq", wid))
    receipt = terminal_receipt(scope, workspace_id=wid, operation_id=oid)
    if (workspace is None or operation is None or reservation is None or receipt is None
            or workspace.fields.get("state") != "deleted" or workspace.fields.get("desired_state") != "deleted"
            or workspace.fields.get("deleted_at") is None or workspace.fields.get("project_id") != value["project_id"]
            or workspace.fields.get("owner_user_id") != value["user_id"] or workspace.fields.get("volume_ref") != value["volume_ref"]
            or workspace.fields.get("storage_usage_generation") != value["generation"]
            or any(workspace.fields.get(key) != 0 for key in ("storage_logical_bytes", "storage_physical_bytes", "storage_inodes"))
            or operation.fields.get("workspace_id") != wid or operation.fields.get("kind") != "delete"
            or operation.fields.get("state") != "succeeded" or operation.fields.get("result_json") != {"volume_deleted": True}
            or reservation.fields.get("storage_reservation_id") != value["reservation_id"]
            or reservation.fields.get("storage_allocation_id") != value["allocation_id"]
            or receipt.fields.get("workspace_id") != wid or receipt.fields.get("generation") != value["generation"]
            or receipt.fields.get("event_kind") != "usage_publish"):
        raise WorkspaceForbidden("terminal storage receipt does not match persisted destruction")
    expected = {"owner_plugin_id": "training-workspace", "project_id": value["project_id"], "user_id": value["user_id"],
                "workspace_id": wid, "resource_kind": "workspace_volume", "allocation_id": value["allocation_id"],
                "generation": value["generation"], "logical_bytes": 0, "physical_bytes": 0, "inodes": 0,
                "measured_at": value["measured_at"], "accounting_complete": True, "idempotency_key": terminal_key(oid),
                "deletion_receipt": {"operation_id": oid, "reservation_id": value["reservation_id"], "volume_ref": value["volume_ref"]}}
    if receipt.fields.get("payload_json") != expected:
        raise WorkspaceForbidden("terminal storage payload differs")
    return {**value, "confirmed": True}


def recheck_legacy_native(plugin, workspace, operation) -> None:
    """重放原始的原生删除命令，绝不依据插件侧墓碑推断资源已不存在。

    Args:
        plugin: 插件宿主对象。
        workspace: 工作区记录。
        operation: 删除操作记录。

    Raises:
        WorkspaceConflictError: 卷引用不符、运行时缺席未确认或原生放置回执
            不可用时抛出。
        WorkspaceProtocolError: 原生删除重放的回执与预期不一致时抛出。
    """
    from ..runtime_host import workspace_runtime_host
    host = workspace_runtime_host(plugin)
    wid, oid = str(workspace.key.id), str(operation.key.id)
    ref = workspace.fields.get("volume_ref")
    if ref != f"workspace-volume://{wid}":
        raise WorkspaceConflictError("legacy workspace storage reference differs")
    if host.resolve_runtime_absence(wid) != {"workspace_id": wid, "absent": True}:
        raise WorkspaceConflictError("legacy Workspace runtime absence is not confirmed")
    placement = host.resolve_runtime_placement(wid)
    if (not isinstance(placement, Mapping) or placement.get("workspace_id") != wid
            or placement.get("pool_id") != workspace.fields.get("runtime_pool_id") or placement.get("pool_id") is None):
        raise WorkspaceConflictError("legacy Workspace native placement receipt is unavailable")
    result = host.delete_volume({"schema_version": 1, "workspace_id": wid, "volume_ref": ref,
                                 "idempotency_key": f"workspace-runtime-delete:{oid}"})
    if result != {"workspace_id": wid, "volume_ref": ref, "deleted": True}:
        raise WorkspaceProtocolError("legacy Workspace native deletion replay differs")
