"""已审批的项目删除：预留精确的已停止工作区集合并等待真实清理。"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from hashlib import sha256
from uuid import UUID, NAMESPACE_URL, uuid5

from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, DataSort, PageDTO, RecordKey, UpdateRecord
from src.plugin_sdk.errors import PluginConflictError
from src.plugin_sdk.runtime import get_actor_user_id, get_caller_plugin_id, get_invocation_project_ids

from ..exceptions import WorkspaceConflictError, WorkspaceForbidden, WorkspaceProtocolError, WorkspaceValidationError
from ..repositories.runtime_start_facts import pending_runtime_workspace_ids
from ..runtime_host import workspace_runtime_host

_MAX_SCOPE = 500
_SCOPE_FIELDS = {"id", "version", "owner_user_id", "state", "recovery_points"}
_RECLAIM_FIELDS = {"project_id", "approval_id", "actor_user_id", "workspaces"}
_STOPPED = {"stopped", "dormant", "expired", "failed"}


def _uuid(value: object) -> str:
    """校验并返回规范 UUID 字符串，非法时抛异常。"""
    if type(value) is not str:
        raise WorkspaceValidationError("project deletion identity is invalid")
    try:
        if str(UUID(value)) == value:
            return value
    except ValueError:
        pass
    raise WorkspaceValidationError("project deletion identity is invalid")


def _positive(value: object) -> int:
    """校验并返回正整数，非法时抛异常。"""
    if type(value) is not int or value <= 0:
        raise WorkspaceValidationError("project deletion version or actor is invalid")
    return value


def _normalized_request(value: object) -> dict[str, object]:
    """规范化并严格校验工作区回收请求（字段集、UUID、排序与唯一性）。"""
    if type(value) is not dict or set(value) != _RECLAIM_FIELDS:
        raise WorkspaceValidationError("project workspace reclamation request is invalid")
    project_id = _uuid(value["project_id"])
    approval_id = _uuid(value["approval_id"])
    actor = _positive(value["actor_user_id"])
    workspaces = value["workspaces"]
    if type(workspaces) is not list or len(workspaces) > _MAX_SCOPE:
        raise WorkspaceValidationError("project workspace scope is invalid")
    rows = []
    for row in workspaces:
        if type(row) is not dict or set(row) != _SCOPE_FIELDS or type(row["state"]) is not str or row["state"] not in _STOPPED:
            raise WorkspaceValidationError("project workspace scope is invalid")
        recovery = row["recovery_points"]
        if type(recovery) is not list or len(recovery) > _MAX_SCOPE:
            raise WorkspaceValidationError("project recovery scope is invalid")
        points = []
        for item in recovery:
            if type(item) is not dict or set(item) != {"id", "version"}:
                raise WorkspaceValidationError("project recovery scope is invalid")
            points.append({"id": _uuid(item["id"]), "version": _positive(item["version"])})
        points.sort(key=lambda point: point["id"])
        if len({point["id"] for point in points}) != len(points) or points != recovery:
            raise WorkspaceValidationError("project recovery scope must be unique and ordered")
        rows.append({"id": _uuid(row["id"]), "version": _positive(row["version"]),
                     "owner_user_id": _positive(row["owner_user_id"]), "state": row["state"],
                     "recovery_points": points})
    rows.sort(key=lambda row: row["id"])
    if len({row["id"] for row in rows}) != len(rows) or rows != workspaces:
        raise WorkspaceValidationError("project workspace scope must be unique and ordered")
    return {"project_id": project_id, "approval_id": approval_id, "actor_user_id": actor, "workspaces": rows}


def _trusted_caller(project_id: str, *, actor_required: bool) -> int | None:
    """校验调用方为 training-core 且在项目范围内，可选要求可信用户。"""
    if get_caller_plugin_id() != "training-core":
        raise WorkspaceForbidden("project workspace reclamation requires training-core")
    projects = get_invocation_project_ids()
    if projects and project_id not in projects:
        raise WorkspaceForbidden("project workspace reclamation scope differs")
    actor = get_actor_user_id(default=None)
    if actor_required and (type(actor) is not int or actor <= 0):
        raise WorkspaceForbidden("project workspace inspection requires a trusted user")
    return actor


def verify_approved_scope(value: object, *, plugin=None) -> dict[str, object]:
    """要求当前有效的 Core 侧审批，而非仅调用方传入的审批 id。"""
    request = _normalized_request(value)
    if plugin is None:
        from ..api._helpers import plugin_service
        plugin = plugin_service()
    result = plugin.call_plugin_api("training-core", "training.project_delete.verify_workspace_scope", request)
    expected = {"project_id": request["project_id"], "approval_id": request["approval_id"],
                "actor_user_id": request["actor_user_id"], "approved": True}
    if type(result) is not dict or set(result) != set(expected) or result.get("approved") is not True or result != expected:
        raise WorkspaceForbidden("project workspace reclamation approval is invalid")
    return request


def _complete_rows(repository, *filters, limit: int = _MAX_SCOPE, order=("id",)):
    """查询完整行集（分页不完整或超出上限时抛协议异常）。"""
    page = repository.list(DataQuery(filters=tuple(filters), ordering=tuple(DataSort(item) for item in order),
                                     page=1, page_size=limit))
    if type(page) is not PageDTO or page.page != 1 or page.total != len(page.records) or page.total > limit:
        raise WorkspaceProtocolError("project workspace scope is incomplete")
    return page.records


def _one(repo, *filters):
    """查询唯一行，不存在返回 None。"""
    rows = _complete_rows(repo, *filters, limit=1)
    return rows[0] if rows else None


def _all_active(scope, project_id):
    """查询项目下所有未删除的工作区行。"""
    return _complete_rows(scope.repository("Workspace"), DataFilter("project_id", "eq", project_id),
                          DataFilter("deleted_at", "is_null", True))


def _snapshot(row, project_id, scope):
    """构造工作区快照，校验归属、已停止状态并附带恢复点清单。"""
    if row is None or row.fields.get("project_id") != project_id or row.fields.get("deleted_at") is not None:
        raise WorkspaceConflictError("project workspace identity differs")
    state = row.fields.get("state")
    desired = row.fields.get("desired_state")
    if state not in _STOPPED or (desired != "stopped" and not (state == "failed" and desired in {"deleted", "running"})):
        raise WorkspaceConflictError("请先正常结束项目中正在运行或状态未确认的工作区")
    workspace_id = _uuid(str(row.key.id))
    points = [{"id": _uuid(str(point.key.id)), "version": _positive(point.version)}
              for point in _recovery_rows(scope, workspace_id)]
    return {"id": workspace_id, "version": _positive(row.version),
            "owner_user_id": _positive(row.fields.get("owner_user_id")), "state": state,
            "recovery_points": sorted(points, key=lambda point: point["id"])}


def _recovery_rows(scope, workspace_id):
    """查询工作区下未删除的恢复点行。"""
    return _complete_rows(scope.repository("WorkspaceRecoveryPoint"),
                          DataFilter("workspace_id", "eq", workspace_id),
                          DataFilter("deleted_at", "is_null", True))


def _recovery_ref(fields, workspace_id):
    """推导并校验恢复点引用串（失败创建允许确定性引用）。"""
    # Agent recovery.create uses exactly this workspace + idempotency digest.
    # For a terminal failed create whose native result was never recorded,
    # use that deterministic reference only; the native deletion still validates
    # the manifest's exact original identities (or confirms absence).
    key = fields.get("idempotency_key")
    if type(key) is not str or not key:
        raise WorkspaceConflictError("工作区恢复点身份未确认")
    expected = f"workspace-recovery://{workspace_id}/{sha256(key.encode('utf-8')).hexdigest()[:32]}"
    existing = fields.get("recovery_ref")
    if existing is None and fields.get("state") == "failed":
        return expected
    if existing != expected:
        raise WorkspaceConflictError("工作区恢复点身份未确认")
    return expected


def _image_ready(scope, workspace_id, *, fence=False):
    """校验镜像绑定与恢复点状态已确认；fence 时串行化绑定版本防并发迁移。"""
    repository = scope.repository("WorkspaceImageBinding")
    binding = _one(repository, DataFilter("workspace_id", "eq", workspace_id))
    if binding is not None and binding.fields.get("state") == "migrating":
        raise WorkspaceConflictError("工作区恢复点迁移尚未完成，请稍后重试")
    for row in _recovery_rows(scope, workspace_id):
        if row.fields.get("state") not in {"applied", "restored", "failed", "deleting"}:
            raise WorkspaceConflictError("工作区恢复点状态尚未确认，请稍后重试")
        _recovery_ref(row.fields, workspace_id)
    if fence and binding is not None:
        # Image migration claims this same versioned row while workspace is stopped.
        # Serializing its version with our workspace CAS prevents an in-flight migration
        # from creating or restoring a recovery after reclamation is admitted.
        repository.update(binding.key, UpdateRecord({"state": binding.fields["state"]}),
                          expected_version=binding.version)


def _local_ready(scope, workspace_id: str) -> None:
    """校验运行资源已清理、无未完成操作且镜像与绑定状态已确认。"""
    if pending_runtime_workspace_ids(scope, (workspace_id,)):
        raise WorkspaceConflictError("工作区运行资源仍在清理，请稍后重试")
    operations = scope.repository("WorkspaceOperation")
    active = operations.list(DataQuery(filters=(DataFilter("workspace_id", "eq", workspace_id),
                            DataFilter("state", "in", ("pending", "running"))), page_size=1))
    if type(active) is not PageDTO or len(active.records) != min(active.total, 1):
        raise WorkspaceProtocolError("workspace operation scope is incomplete")
    if active.total:
        raise WorkspaceConflictError("工作区仍有尚未完成的操作，请稍后重试")
    _image_ready(scope, workspace_id)
    binding = _one(scope.repository("WorkspaceRuntimeBinding"), DataFilter("workspace_id", "eq", workspace_id))
    if binding is not None and (binding.fields.get("lease_id") is not None or
                               binding.fields.get("runtime_operation_id") is not None or
                               binding.fields.get("runtime_state") not in {"released", "unbound"}):
        raise WorkspaceConflictError("工作区运行资源仍未确认释放，请先正常结束工作区")


def _absence(resolve, workspace_id: str) -> None:
    """解析并校验工作区运行资源确已缺席。"""
    actual = resolve(workspace_id)
    if type(actual) is not dict or set(actual) != {"workspace_id", "absent"} or actual["workspace_id"] != workspace_id or type(actual["absent"]) is not bool:
        raise WorkspaceProtocolError("workspace runtime absence response is invalid")
    if actual["absent"] is not True:
        raise WorkspaceConflictError("工作区运行资源未确认释放，请先正常结束工作区")


def inspect_project(payload: object, *, plugin=None, resolve_absence=None) -> dict[str, object]:
    """检查项目可删除的工作区集合（需项目管理权限，逐一校验就绪与缺席）。"""
    if type(payload) is not dict or set(payload) not in ({"project_id"}, {"project_id", "include_details"}) or ("include_details" in payload and payload["include_details"] is not True):
        raise WorkspaceValidationError("project workspace inspection request is invalid")
    project_id = _uuid(payload["project_id"])
    actor = _trusted_caller(project_id, actor_required=True)
    if plugin is None:
        from ..api._helpers import plugin_service
        plugin = plugin_service()
    role = plugin.call_plugin_api("training-core", "training.project.access",
                                  {"user_id": actor}, project_id)
    if type(role) is not dict or set(role) != {"project_id", "role"} or role["project_id"] != project_id or role["role"] not in {"owner", "admin", "superuser"}:
        raise WorkspaceForbidden("project workspace inspection requires project management")
    resolve = resolve_absence or workspace_runtime_host(plugin).resolve_runtime_absence
    snapshots = []
    display = []
    try:
        for row in _all_active(plugin.ctx.data, project_id):
            snapshot = _snapshot(row, project_id, plugin.ctx.data)
            _local_ready(plugin.ctx.data, snapshot["id"])
            _absence(resolve, snapshot["id"])
            snapshots.append(snapshot)
            if payload.get("include_details"):
                measured = row.fields.get("storage_physical_bytes")
                observation = (str(measured) if type(measured) is int and measured >= 0
                               and row.fields.get("storage_measured_at") is not None
                               and int(row.fields.get("storage_usage_generation") or 0) > 0 else None)
                display.append({"id": snapshot["id"], "name": row.fields["name"],
                                "observed_physical_bytes": observation})
    except WorkspaceConflictError as error:
        return {"project_id": project_id, "workspaces": [], "reason": error.message}
    result = {"project_id": project_id, "workspaces": sorted(snapshots, key=lambda row: row["id"])}
    if payload.get("include_details"):
        result["display"] = sorted(display, key=lambda row: row["id"])
    return result


def _operation_id(request, workspace_id):
    """由审批与工作区派生确定性的删除操作 id。"""
    return str(uuid5(NAMESPACE_URL, f"training-workspace/project-delete/{request['approval_id']}/{request['project_id']}/{workspace_id}"))


def _check_replay(row, operation, request, snapshot):
    """校验重放操作与原审批范围完全一致，不一致抛冲突。"""
    fields = operation.fields
    if (fields.get("workspace_id") != snapshot["id"] or fields.get("actor_user_id") != request["actor_user_id"]
            or fields.get("kind") != "delete" or fields.get("expected_workspace_version") != snapshot["version"]
            or fields.get("request_json") != {"workspace_version": snapshot["version"], "approved_project_delete": request}
            or row.fields.get("project_id") != request["project_id"] or row.fields.get("owner_user_id") != snapshot["owner_user_id"]):
        raise WorkspaceConflictError("工作区回收操作与原审批范围不一致")


def _released(scope, workspace_id, project_id, owner_user_id, operation_id):
    """判断工作区存储是否已完全释放（恢复点、预留与 outbox 均已交付）。"""
    if _recovery_rows(scope, workspace_id):
        return False
    reservation = _one(scope.repository("WorkspaceReservation"), DataFilter("workspace_id", "eq", workspace_id))
    if reservation is None or reservation.fields.get("state") != "released" or reservation.fields.get("released_at") is None:
        return False
    reservation_id = reservation.fields.get("storage_reservation_id")
    if reservation_id is None:
        # A failed-create with no ever-committed storage reservation has nothing to release.
        return reservation.fields.get("storage_allocation_id") is None
    if reservation.fields.get("storage_allocation_id") is not None:
        from .terminal_storage import terminal_receipt
        workspace = scope.repository("Workspace").get(key=RecordKey(workspace_id))
        terminal = terminal_receipt(scope, workspace_id=workspace_id, operation_id=operation_id)
        if terminal is not None:
            if (terminal.fields.get("state") != "delivered" or terminal.fields.get("delivered_at") is None
                    or terminal.fields.get("workspace_id") != workspace_id
                    or terminal.fields.get("generation") != workspace.fields.get("storage_usage_generation")):
                return False
        elif workspace is None or workspace.fields.get("storage_usage_generation") != 0:
            return False
    release = _one(scope.repository("WorkspaceStorageAccountingOutbox"),
                   DataFilter("idempotency_key", "eq", f"workspace-storage-release-outbox:{reservation_id}"))
    payload = release.fields.get("payload_json") if release is not None else None
    return bool(release is not None and release.fields.get("workspace_id") == workspace_id
                and release.fields.get("event_kind") == "reservation_release" and
                release.fields.get("state") == "delivered" and release.fields.get("delivered_at") is not None
                and isinstance(payload, Mapping) and payload.get("reservation_id") == reservation_id
                and payload.get("workspace_id") == workspace_id and payload.get("project_id") == project_id
                and payload.get("user_id") == owner_user_id and payload.get("owner_plugin_id") == "training-workspace"
                and payload.get("resource_kind") == "workspace_volume")


def _result(project_id, state, reason=None, *, completed=(), progress=()):
    """构造项目删除结果字典（含状态、原因、已完成与进度）。"""
    return {"project_id": project_id, "state": state, **({"reason": reason} if reason else {}),
            "completed_workspace_ids": list(completed), "workspace_progress": list(progress)}


def _progress_entry(scope, row, snapshot, phase):
    """只把精确已审批的恢复点墓碑报告为已完成。"""
    completed = []
    repository = scope.repository("WorkspaceRecoveryPoint")
    for point in snapshot["recovery_points"]:
        record = repository.get(key=RecordKey(point["id"]))
        if (record is not None and record.fields.get("workspace_id") == snapshot["id"]
                and record.fields.get("volume_ref") == row.fields.get("volume_ref")
                and record.fields.get("state") == "deleted" and record.fields.get("deleted_at") is not None
                and record.version > point["version"]):
            completed.append(point["id"])
    if phase == "recovery_points" and len(completed) == len(snapshot["recovery_points"]):
        phase = "volume"
    return {"id": snapshot["id"], "name": row.fields.get("name") or snapshot["id"][:8],
            "phase": phase, "completed_recovery_ids": completed}


def reclaim_project(value: object, *, plugin=None, resolve_absence=None, dispatch=None) -> dict[str, object]:
    """回收已审批的项目工作区：校验范围、CAS 认领并派发删除任务。"""
    request = _normalized_request(value)
    project_id = request["project_id"]
    actor = _trusted_caller(project_id, actor_required=False)
    if actor is not None and actor != request["actor_user_id"]:
        raise WorkspaceForbidden("project workspace reclamation actor differs")
    if plugin is None:
        from ..api._helpers import plugin_service
        plugin = plugin_service()
    verify_approved_scope(request, plugin=plugin)
    resolve = resolve_absence or workspace_runtime_host(plugin).resolve_runtime_absence
    if dispatch is None:
        from ..api._helpers import _dispatch_operation
        dispatch = _dispatch_operation
    snapshots = request["workspaces"]
    approved_ids = {item["id"] for item in snapshots}

    # Host proof is checked before admission and again by the standard delete worker.
    # No runtime is stopped forcibly. The user's new approval explicitly includes stopped
    # workspace files and recoverable/uncommitted work, so historical dirty flags are not
    # a reason to strand an already stopped workspace indefinitely.
    from .terminal_storage import enqueue_terminal_zero, recheck_legacy_native, terminal_receipt
    legacy_rechecked = {}
    for snapshot in snapshots:
        wid = snapshot["id"]
        operation_id = _operation_id(request, wid)
        operation = plugin.ctx.data.repository("WorkspaceOperation").get(key=RecordKey(operation_id))
        if operation is None:
            try:
                _absence(resolve, wid)
            except WorkspaceConflictError as error:
                return _result(project_id, "blocked", error.message)
        elif operation.fields.get("state") == "succeeded":
            row = plugin.ctx.data.repository("Workspace").get(key=RecordKey(wid))
            if row is None:
                return _result(project_id, "blocked", "已删除工作区回执缺失")
            try:
                _check_replay(row, operation, request, snapshot)
                if (row.fields.get("state") == "deleted" and row.fields.get("deleted_at") is not None
                        and operation.fields.get("result_json") == {"volume_deleted": True}
                        and row.fields.get("storage_usage_generation", 0) > 0
                        and terminal_receipt(plugin.ctx.data, workspace_id=wid, operation_id=operation_id) is None):
                    reservation = _one(plugin.ctx.data.repository("WorkspaceReservation"), DataFilter("workspace_id", "eq", wid))
                    if reservation is None or reservation.fields.get("storage_allocation_id") is None:
                        return _result(project_id, "blocked", "已删除工作区账本绑定缺失")
                    recheck_legacy_native(plugin, row, operation)
                    legacy_rechecked[wid] = row.version
            except WorkspaceConflictError as error:
                return _result(project_id, "blocked", error.message)

    tasks = []
    pending = False
    progress = []
    completed = []
    try:
        with plugin.ctx.data.transaction() as transaction:
            rows = transaction.repository("Workspace")
            operations = transaction.repository("WorkspaceOperation")
            if any(str(row.key.id) not in approved_ids for row in _all_active(transaction, project_id)):
                raise WorkspaceConflictError("项目工作区清单已变化，请重新确认删除范围")
            # Atomically claim every approved workspace using the exact pre-approval versions.
            # No work is dispatched until all claims commit; any changed row rolls back the batch.
            for snapshot in snapshots:
                workspace_id = snapshot["id"]
                row = rows.get(key=RecordKey(workspace_id))
                if row is None or row.fields.get("project_id") != project_id or row.fields.get("owner_user_id") != snapshot["owner_user_id"]:
                    raise WorkspaceConflictError("项目工作区已变化，请重新确认删除范围")
                operation_id = _operation_id(request, workspace_id)
                replay = operations.get(key=RecordKey(operation_id))
                if replay is not None:
                    _check_replay(row, replay, request, snapshot)
                    state = replay.fields.get("state")
                    if state == "succeeded":
                        if (row.fields.get("state") != "deleted" or row.fields.get("deleted_at") is None
                                or replay.fields.get("result_json") != {"volume_deleted": True}):
                            raise WorkspaceConflictError("工作区销毁回执与当前状态不一致")
                        if workspace_id in legacy_rechecked:
                            if row.version != legacy_rechecked[workspace_id]:
                                raise WorkspaceConflictError("已删除工作区账本版本发生变化")
                            changes = enqueue_terminal_zero(transaction, workspace=row, operation_id=operation_id,
                                                           now=datetime.now(timezone.utc))
                            if changes:
                                row = rows.update(row.key, UpdateRecord(changes), expected_version=row.version)
                        if not _released(transaction, workspace_id, project_id, snapshot["owner_user_id"], operation_id):
                            pending = True
                            progress.append(_progress_entry(transaction, row, snapshot, "ledger"))
                        else:
                            completed.append(workspace_id)
                            progress.append(_progress_entry(transaction, row, snapshot, "completed"))
                    elif state in {"pending", "running"}:
                        if row.fields.get("state") != "deleting" or row.fields.get("desired_state") != "deleted":
                            raise WorkspaceConflictError("工作区回收状态已变化")
                        pending = True
                        progress.append(_progress_entry(transaction, row, snapshot,
                                                        "queued" if state == "pending" else "recovery_points"))
                        if state == "pending":
                            tasks.append({"operation_id": operation_id, "workspace_id": workspace_id,
                                          "kind": "delete", "workspace_version": row.version})
                    else:
                        raise WorkspaceConflictError("工作区回收失败，请重新发起删除审批")
                    continue

                if _snapshot(row, project_id, transaction) != snapshot:
                    raise WorkspaceConflictError("项目工作区已变化，请重新确认删除范围")
                _local_ready(transaction, workspace_id)
                _image_ready(transaction, workspace_id, fence=True)
                # Re-read after claiming the image-binding fence; any recovery scope
                # change after approval must not be silently adopted.
                if _snapshot(row, project_id, transaction) != snapshot:
                    raise WorkspaceConflictError("项目工作区恢复点已变化，请重新确认删除范围")
                claimed = rows.update(row.key, UpdateRecord({"state": "deleting", "desired_state": "deleted"}),
                                      expected_version=snapshot["version"])
                operations.create(CreateRecord({
                    "workspace_id": workspace_id, "actor_user_id": request["actor_user_id"],
                    "kind": "delete", "state": "pending", "expected_workspace_version": snapshot["version"],
                    "request_json": {"workspace_version": snapshot["version"], "approved_project_delete": request},
                    "result_json": {}, "error_code": "", "error_message": "", "attempts": 0,
                    "started_at": None, "completed_at": None,
                }), idempotency_key=f"project-workspace-delete:{operation_id}", key=RecordKey(operation_id))
                tasks.append({"operation_id": operation_id, "workspace_id": workspace_id,
                              "kind": "delete", "workspace_version": claimed.version})
                progress.append(_progress_entry(transaction, claimed, snapshot, "queued"))
                pending = True
    except WorkspaceConflictError as error:
        return _result(project_id, "blocked", error.message)
    for task in tasks:
        dispatch(task)
    return _result(project_id, "pending" if pending else "complete", completed=completed, progress=progress)


def verify_delete_operation(workspace, operation) -> None:
    """标准删除 worker 在执行不可逆宿主动作前复核持久化范围。"""
    request_json = operation.get("request_json")
    if not isinstance(request_json, Mapping) or "approved_project_delete" not in request_json:
        return
    request = _normalized_request(request_json["approved_project_delete"])
    workspace_id = workspace["id"]
    snapshot = next((item for item in request["workspaces"] if item["id"] == workspace_id), None)
    if (snapshot is None or request["project_id"] != workspace["project_id"]
            or snapshot["owner_user_id"] != workspace["owner_user_id"]
            or operation["id"] != _operation_id(request, workspace_id)
            or operation["actor_user_id"] != request["actor_user_id"]
            or operation["expected_workspace_version"] != snapshot["version"]
            or request_json["workspace_version"] != snapshot["version"]):
        raise WorkspaceForbidden("project workspace reclamation operation scope differs")
    verify_approved_scope(request)


def reclaim_recovery_points(workspace, operation, *, plugin=None, delete_recovery=None) -> None:
    """只删除这个精确已审批已停止工作区的已知恢复资产。

    由标准删除 worker 在重新审批与原生运行时缺席确认后、卷删除前调用。
    保留每个恢复审计墓碑。未知、活动或外部恢复点一律 fail closed。
    """
    if plugin is None:
        from ..api._helpers import plugin_service
        plugin = plugin_service()
    delete = delete_recovery or workspace_runtime_host(plugin).delete_recovery_point
    data = plugin.ctx.data
    workspace_id = _uuid(workspace["id"])
    request_scope = _normalized_request(operation["request_json"]["approved_project_delete"])
    item = next((row for row in request_scope["workspaces"] if row["id"] == workspace_id), None)
    if item is None:
        raise WorkspaceForbidden("workspace recovery scope is absent from approval")
    approved = {point["id"]: point["version"] for point in item["recovery_points"]}
    if any(str(row.key.id) not in approved for row in _recovery_rows(data, workspace_id)):
        raise WorkspaceConflictError("workspace recovery scope changed after approval")
    _delete_points(data, workspace, approved, delete)


def reclaim_private_recovery_points(workspace, *, data, delete_recovery):
    """回收 deleting 状态工作区的恢复点（校验范围与版本后删除）。"""
    workspace_id = _uuid(workspace["id"])
    if (workspace["state"] != "deleting" or workspace["desired_state"] != "deleted"
            or workspace["volume_ref"] != f"workspace-volume://{workspace_id}"):
        raise WorkspaceConflictError("workspace recovery deletion scope differs")
    versions = {str(row.key.id): row.version for row in _recovery_rows(data, workspace_id)}
    _delete_points(data, workspace, versions, delete_recovery)


def _delete_points(data, workspace, approved, delete):
    """逐个删除已审批恢复点：暂存、调用删除回调并校验回执。"""
    from ..repositories.maintenance import WorkspaceMaintenanceRepository
    workspace_id = _uuid(workspace["id"])
    for recovery_id, approved_version in approved.items():
        with data.transaction() as transaction:
            repository = transaction.repository("WorkspaceRecoveryPoint")
            current = repository.get(key=RecordKey(recovery_id))
            if current is None:
                raise WorkspaceConflictError("workspace recovery facts disappeared")
            fields = current.fields
            if fields.get("workspace_id") != workspace_id or fields.get("volume_ref") != workspace["volume_ref"]:
                raise WorkspaceConflictError("workspace recovery identity differs")
            if fields.get("deleted_at") is not None:
                if fields.get("state") != "deleted":
                    raise WorkspaceConflictError("workspace recovery tombstone differs")
                continue
            if (fields.get("state") not in {"applied", "restored", "failed", "deleting"}
                    or (current.version != approved_version and fields.get("state") != "deleting")
                    or current.version < approved_version):
                raise WorkspaceConflictError("workspace recovery version or state differs")
            recovery_ref = _recovery_ref(fields, workspace_id)
            attempts = fields.get("cleanup_attempts")
            if type(attempts) is not int or attempts < 0:
                raise WorkspaceProtocolError("workspace recovery cleanup attempts are invalid")
            staged = repository.update(current.key, UpdateRecord({
                "state": "deleting", "cleanup_attempts": attempts + 1, "error_code": "", "error_message": "",
                "recovery_ref": recovery_ref,
            }), expected_version=current.version)
            request = {
                "schema_version": 1, "workspace_id": workspace_id, "volume_ref": workspace["volume_ref"],
                "recovery_ref": recovery_ref, "source_template_id": _uuid(fields["source_template_id"]),
                "target_template_id": _uuid(fields["target_template_id"]), "idempotency_key": fields["idempotency_key"],
            }
        result = delete(request)
        if (type(result) is not dict or set(result) != {"workspace_id", "volume_ref", "recovery_ref", "deleted"}
                or result["workspace_id"] != workspace_id or result["volume_ref"] != request["volume_ref"]
                or result["recovery_ref"] != request["recovery_ref"] or result["deleted"] is not True):
            raise WorkspaceProtocolError("workspace recovery deletion receipt is invalid")
        if not WorkspaceMaintenanceRepository(data).finish_cleanup(
                recovery_id=str(staged.key.id), expected_version=staged.version,
                now=datetime.now(timezone.utc), succeeded=True):
            raise PluginConflictError(message="workspace recovery deletion receipt is awaiting reconciliation",
                                      retryable=True, retry_after=5)
