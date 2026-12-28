"""training-workspace Runtime 事件仓储：存储用量、运行上下文与训练提交的事务入口。"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Mapping

from src.plugin_sdk.data import (
    CreateRecord,
    DataClient,
    DataFilter,
    DataQuery,
    DataSort,
    PageDTO,
    RecordDTO,
    RecordKey,
    UpdateRecord,
)
from src.plugin_sdk.time import parse_datetime_value

from ..state import InvalidStateTransition, transition_workspace
from ..storage import classify_storage_usage


def _version(value: RecordDTO, field: str) -> int:
    """读取并校验记录的乐观版本号（必须为 >=1 的整数）。"""
    if type(value.version) is not int or value.version < 1:
        raise ValueError(f"{field} version 无效")
    return value.version


def _one(repository, *filters: DataFilter) -> RecordDTO | None:
    """按过滤条件取唯一记录；响应不唯一或非法时抛 ValueError。"""
    page = repository.list(DataQuery(
        filters=tuple(filters), ordering=(DataSort("id"),), page=1, page_size=1,
    ))
    if type(page) is not PageDTO or page.total != len(page.records) or page.total > 1:
        raise ValueError("workspace runtime event 单项响应无效")
    return page.records[0] if page.records else None


def _runtime_identity(
    runtime: RecordDTO | None,
    event: Mapping[str, object],
    *,
    states: frozenset[str] = frozenset({"active"}),
    allow_released_tail: bool = False,
) -> None:
    """校验事件与 Runtime 租约绑定一致（lease/placement/状态匹配）。"""
    if runtime is None:
        raise ValueError("workspace Runtime lease binding differs")
    state = runtime.fields.get("runtime_state")
    placement_matches = (
        runtime.fields.get("placement_version") == event["placement_version"]
    )
    active_matches = (
        state in states
        and runtime.fields.get("lease_id") == event["lease_id"]
        and placement_matches
    )
    released_tail_matches = (
        allow_released_tail
        and state == "released"
        and runtime.fields.get("lease_id") is None
        and placement_matches
    )
    if not active_matches and not released_tail_matches:
        raise ValueError("workspace Runtime lease binding differs")


def _enqueue_storage_usage_outbox(
    transaction,
    *,
    workspace: RecordDTO,
    reservation: RecordDTO,
    workspace_id: str,
    generation: int,
    logical_bytes: int,
    physical_bytes: int,
    inodes: int,
    measured_at: datetime,
) -> None:
    """在事务内创建存储用量发布 outbox 条目（幂等键防重）。"""
    project_id = workspace.fields.get("project_id")
    owner_user_id = workspace.fields.get("owner_user_id")
    allocation_id = reservation.fields.get("storage_allocation_id")
    if type(project_id) is not str or type(owner_user_id) is not int:
        raise ValueError("workspace storage accounting owner is invalid")
    if allocation_id is not None and type(allocation_id) is not str:
        raise ValueError("workspace storage allocation identity is invalid")
    idempotency_key = f"workspace-storage-publish:{workspace_id}:{generation}"
    payload: dict[str, object] = {
        "owner_plugin_id": "training-workspace",
        "project_id": project_id,
        "user_id": owner_user_id,
        "workspace_id": workspace_id,
        "resource_kind": "workspace_volume",
        "generation": generation,
        "logical_bytes": logical_bytes,
        "physical_bytes": physical_bytes,
        "inodes": inodes,
        "measured_at": measured_at.isoformat(),
        "accounting_complete": True,
        "idempotency_key": idempotency_key,
    }
    if allocation_id is not None:
        payload["allocation_id"] = allocation_id
    transaction.repository("WorkspaceStorageAccountingOutbox").create(
        CreateRecord({
            "workspace_id": workspace_id,
            "event_kind": "usage_publish",
            "generation": generation,
            "payload_json": payload,
            "state": "pending",
            "attempts": 0,
            "available_at": measured_at,
            "lease_expires_at": None,
            "delivered_at": None,
            "last_error": "",
        }),
        idempotency_key=idempotency_key,
    )


class WorkspaceRuntimeEventRepository:
    """Runtime 事件仓储：处理来自 Runtime Agent 的用量、上下文与提交事件。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """保存数据客户端；必须是精确的 DataClient 实例。"""
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    def training_status(self, operation_id: str, context: dict) -> dict:
        """查询训练提交操作的状态与 job id（需与上下文绑定一致）。"""
        row = self.__data.repository("WorkspaceOperation").get(key=RecordKey(operation_id))
        if row is None:
            raise ValueError("training operation unavailable")
        fields = row.fields
        if (fields["kind"] != "submit_training" or fields["workspace_id"] != context["workspace_id"]
                or fields["actor_user_id"] != context["actor"]["user_id"]
                or fields["request_json"]["project_id"] != context["project_id"]):
            raise ValueError("training operation unavailable")
        state = fields["state"]
        return {"state": state, "job_id": fields["result_json"]["job_id"] if state == "succeeded" else ""}

    def record_volume_usage(
        self,
        *,
        event: Mapping[str, object],
        logical_bytes: int,
        physical_bytes: int,
        inodes: int,
        generation: int,
        measured_at: datetime,
    ) -> dict[str, object]:
        """记录工作区卷用量并联动配额治理。

        Args:
            event: Runtime 事件（含 workspace_id/lease_id/placement_version）。
            logical_bytes: 逻辑占用字节。
            physical_bytes: 物理占用字节。
            inodes: inode 占用。
            generation: 用量代际（幂等与冲突判定依据）。
            measured_at: 测量时间。

        Returns:
            含配额、状态、代际与是否重放/新建治理任务的结果字典。
        """
        workspace_id = str(event["workspace_id"])
        with self.__data.transaction() as transaction:
            workspaces = transaction.repository("Workspace")
            workspace = workspaces.get(key=RecordKey(workspace_id))
            runtime = _one(
                transaction.repository("WorkspaceRuntimeBinding"),
                DataFilter("workspace_id", "eq", workspace_id),
            )
            reservation = _one(
                transaction.repository("WorkspaceReservation"),
                DataFilter("workspace_id", "eq", workspace_id),
            )
            if workspace is None or workspace.fields.get("deleted_at") is not None or reservation is None:
                raise LookupError("workspace Runtime lease binding differs")
            _runtime_identity(
                runtime,
                event,
                states=frozenset({"acquiring", "active"}),
                allow_released_tail=True,
            )
            disk_bytes = reservation.fields.get("disk_bytes")
            disk_inodes = reservation.fields.get("disk_inodes")
            if (
                type(disk_bytes) is not int
                or disk_bytes < 1
                or type(disk_inodes) is not int
                or disk_inodes < 1
            ):
                raise ValueError("workspace disk reservation invalid")
            current_generation = workspace.fields.get("storage_usage_generation")
            if type(current_generation) is not int or current_generation < 0:
                raise ValueError("workspace storage generation invalid")
            usages = transaction.repository("WorkspaceStorageUsage")
            if generation < current_generation:
                raise ValueError("workspace storage usage generation is stale")
            if generation == current_generation:
                existing = _one(
                    usages,
                    DataFilter("workspace_id", "eq", workspace_id),
                    DataFilter("generation", "eq", generation),
                )
                expected = {
                    "logical_bytes": logical_bytes,
                    "physical_bytes": physical_bytes,
                    "inodes": inodes,
                }
                if existing is None or any(
                    existing.fields.get(field) != value
                    for field, value in expected.items()
                ) or parse_datetime_value(
                    existing.fields.get("measured_at")
                ) != measured_at:
                    raise ValueError("workspace storage generation conflicts")
                status, dimensions = classify_storage_usage(
                    logical_bytes=logical_bytes,
                    inodes=inodes,
                    bytes_limit=disk_bytes,
                    inodes_limit=disk_inodes,
                )
                if workspace.fields.get("storage_status") != status:
                    raise ValueError("workspace storage cache differs")
                _enqueue_storage_usage_outbox(
                    transaction,
                    workspace=workspace,
                    reservation=reservation,
                    workspace_id=workspace_id,
                    generation=generation,
                    logical_bytes=logical_bytes,
                    physical_bytes=physical_bytes,
                    inodes=inodes,
                    measured_at=measured_at,
                )
                return {
                    "bytes_limit": disk_bytes,
                    "inodes_limit": disk_inodes,
                    "status": status,
                    "dimensions": dimensions,
                    "generation": generation,
                    "replayed": True,
                    "governance_created": False,
                }

            status, dimensions = classify_storage_usage(
                logical_bytes=logical_bytes,
                inodes=inodes,
                bytes_limit=disk_bytes,
                inodes_limit=disk_inodes,
            )
            usages.create(
                CreateRecord({
                    "workspace_id": workspace_id,
                    "generation": generation,
                    "logical_bytes": logical_bytes,
                    "physical_bytes": physical_bytes,
                    "inodes": inodes,
                    "measured_at": measured_at,
                    "source": "runtime_agent",
                }),
                idempotency_key=f"workspace-volume-usage:{workspace_id}:{generation}",
            )
            _enqueue_storage_usage_outbox(
                transaction,
                workspace=workspace,
                reservation=reservation,
                workspace_id=workspace_id,
                generation=generation,
                logical_bytes=logical_bytes,
                physical_bytes=physical_bytes,
                inodes=inodes,
                measured_at=measured_at,
            )
            previous_status = workspace.fields.get("storage_status")
            over_limit_since = workspace.fields.get("storage_over_limit_since")
            if status == "over_limit" and previous_status != "over_limit":
                over_limit_since = measured_at
            elif status != "over_limit":
                over_limit_since = None
            updated = workspaces.update(
                workspace.key,
                UpdateRecord({
                    "storage_logical_bytes": logical_bytes,
                    "storage_physical_bytes": physical_bytes,
                    "storage_inodes": inodes,
                    "storage_usage_generation": generation,
                    "storage_measured_at": measured_at,
                    "storage_status": status,
                    "storage_over_limit_since": over_limit_since,
                }),
                expected_version=_version(workspace, "workspace"),
            )
            if updated.fields.get("storage_usage_generation") != generation:
                raise ValueError("workspace storage cache update differs")

            governance_created = False
            governance = transaction.repository("WorkspaceStorageGovernanceTask")
            if status == "over_limit" and previous_status != "over_limit":
                governance.create(
                    CreateRecord({
                        "workspace_id": workspace_id,
                        "owner_user_id": workspace.fields.get("owner_user_id"),
                        "observed_generation": generation,
                        "state": "pending",
                        "reason_dimensions_json": list(dimensions),
                        "attempts": 0,
                        "available_at": measured_at,
                        "notification_sent_at": None,
                        "stop_requested_at": None,
                        "resolved_at": None,
                        "last_error": "",
                    }),
                    idempotency_key=(
                        f"workspace-storage-governance:{workspace_id}:{generation}"
                    ),
                )
                governance_created = True
            elif status != "over_limit" and previous_status == "over_limit":
                page = governance.list(DataQuery(
                    filters=(
                        DataFilter("workspace_id", "eq", workspace_id),
                        DataFilter(
                            "state", "in", ("pending", "notified", "stopping", "failed")
                        ),
                    ),
                    ordering=(DataSort("id"),),
                    page=1,
                    page_size=500,
                ))
                if type(page) is not PageDTO or page.total != len(page.records) or page.total > 500:
                    raise ValueError("workspace storage governance query invalid")
                for task in page.records:
                    governance.update(
                        task.key,
                        UpdateRecord({
                            "state": "resolved",
                            "resolved_at": measured_at,
                            "last_error": "",
                        }),
                        expected_version=_version(task, "storage governance"),
                    )
            return {
                "bytes_limit": disk_bytes,
                "inodes_limit": disk_inodes,
                "status": status,
                "dimensions": dimensions,
                "generation": generation,
                "replayed": False,
                "governance_created": governance_created,
                # Internal and post-commit only; never part of the Agent ACK.
                "recovery_probe": (workspace.fields.get("storage_recovery_mode") is True
                    and workspace.fields.get("state") in {"running", "idle"}
                    and workspace.fields.get("desired_state") == "running"
                    and runtime.fields.get("runtime_state") == "active"),
                "recovery_tail": (workspace.fields.get("state") == "stopped"
                    and runtime.fields.get("runtime_state") == "released"),
            }

    def runtime_context(self, *, event: Mapping[str, object]) -> dict[str, object]:
        """组装 Runtime 事件处理所需上下文（项目、配额、存储状态与 actor）。"""
        workspace_id = str(event["workspace_id"])
        with self.__data.transaction() as transaction:
            workspace = transaction.repository("Workspace").get(key=RecordKey(workspace_id))
            runtime = _one(
                transaction.repository("WorkspaceRuntimeBinding"),
                DataFilter("workspace_id", "eq", workspace_id),
            )
            reservation = _one(
                transaction.repository("WorkspaceReservation"),
                DataFilter("workspace_id", "eq", workspace_id),
            )
            if (
                workspace is None
                or workspace.fields.get("deleted_at") is not None
                or workspace.fields.get("state") not in {"running", "idle"}
                or workspace.fields.get("desired_state") != "running"
                or workspace.fields.get("storage_recovery_mode") is True
                or reservation is None
            ):
                raise LookupError("workspace Runtime is unavailable")
            _runtime_identity(runtime, event)
            owner = workspace.fields.get("owner_user_id")
            storage = workspace.fields.get("storage_logical_bytes")
            quota = reservation.fields.get("disk_bytes")
            inode_quota = reservation.fields.get("disk_inodes")
            generation = workspace.fields.get("storage_usage_generation")
            status = workspace.fields.get("storage_status")
            measured_at_raw = workspace.fields.get("storage_measured_at")
            measured_at = parse_datetime_value(measured_at_raw)
            if measured_at_raw is not None and measured_at is None:
                raise ValueError("workspace storage measured_at invalid")
            if (
                type(owner) is not int
                or type(storage) is not int
                or type(quota) is not int
                or type(inode_quota) is not int
                or type(generation) is not int
                or type(status) is not str
            ):
                raise ValueError("workspace Runtime context invalid")
            return {
                "project_id": str(workspace.fields.get("project_id")),
                "workspace_id": workspace_id,
                "storage_logical_bytes": storage,
                "disk_quota_bytes": quota,
                "disk_quota_inodes": inode_quota,
                "storage_usage_generation": generation,
                "storage_status": status,
                "storage_measured_at": measured_at,
                "actor": {
                    "user_id": owner,
                    "username": f"user-{owner}",
                    "is_superuser": False,
                },
            }

    def native_stop_context(self, *, event: Mapping[str, object]) -> dict[str, object]:
        """只解析该已认证 runtime 自己的私有工作区。"""
        workspace_id = str(event['workspace_id'])
        with self.__data.transaction() as transaction:
            workspace = transaction.repository('Workspace').get(key=RecordKey(workspace_id))
            binding = _one(transaction.repository('WorkspaceRuntimeBinding'), DataFilter('workspace_id', 'eq', workspace_id))
            if workspace is None or workspace.fields.get('deleted_at') is not None:
                raise LookupError('workspace is unavailable')
            fields = workspace.fields
            owner = fields.get('owner_user_id')
            if (type(owner) is not int or owner < 1 or fields.get('resource_class') != 'private-editor-default'
                    or not (fields.get('name') == f'private-editor-{owner}' or str(fields.get('name')).startswith(f'private-editor-{owner}-'))
                    or fields.get('state') not in {'running', 'idle', 'stopping', 'failed'}):
                raise LookupError('private workspace is unavailable')
            _runtime_identity(binding, event)
            project_id = fields.get('project_id')
            if type(project_id) is not str or not project_id:
                raise ValueError('private workspace project is invalid')
            return {'workspace_id': workspace_id, 'project_id': project_id, 'owner_user_id': owner,
                    'version': _version(workspace, 'workspace'), **{key: fields.get(key) for key in (
                        'name', 'state', 'desired_state', 'dirty_state', 'unsaved_file_count', 'git_change_count',
                        'active_terminal_count', 'active_task_count', 'debug_active', 'runtime_status_at')}}

    def native_stop_status(self, *, event: Mapping[str, object], context: Mapping[str, object], operation_id: str) -> dict[str, object]:
        """查询原生停止操作状态（校验租约权威哈希与操作绑定）。"""
        from .lifecycle import _stop_hash
        row = self.__data.repository('WorkspaceOperation').get(key=RecordKey(operation_id))
        if row is None:
            raise LookupError('stop operation unavailable')
        fields = row.fields
        request = fields.get('request_json')
        authority = _stop_hash([event['lease_id'], event['fencing_epoch'], event['placement_version']])
        if (fields.get('kind') != 'stop' or fields.get('workspace_id') != context['workspace_id']
                or fields.get('actor_user_id') != context['owner_user_id'] or not isinstance(request, Mapping)
                or request.get('stop_intent_channel') != 'runtime' or request.get('stop_intent_authority_hash') != authority):
            raise LookupError('stop operation unavailable')
        state = fields.get('state')
        if state not in {'pending', 'running', 'succeeded', 'failed', 'cancelled'}:
            raise ValueError('stop operation state invalid')
        result = {'state': state}
        if state in {'failed', 'cancelled'}:
            result['error_code'] = ('runtime_stop_save_blocked' if fields.get('error_code') == 'runtime_stop_save_blocked'
                                    else 'workspace_stop_failed')
        return result

    def record_activity(
        self,
        *,
        event: Mapping[str, object],
        occurred_at: datetime,
        status: Mapping[str, object] | None,
    ) -> str:
        """记录用户活动：刷新空闲截止，必要时从 idle 转回 running。"""
        workspace_id = str(event["workspace_id"])
        with self.__data.transaction() as transaction:
            workspaces = transaction.repository("Workspace")
            workspace = workspaces.get(key=RecordKey(workspace_id))
            runtime = _one(
                transaction.repository("WorkspaceRuntimeBinding"),
                DataFilter("workspace_id", "eq", workspace_id),
            )
            if workspace is None or workspace.fields.get("deleted_at") is not None:
                raise LookupError("workspace is unavailable")
            _runtime_identity(runtime, event)
            state = workspace.fields.get("state")
            if state not in {"running", "idle"}:
                raise ValueError("workspace does not accept activity")
            maximum_raw = workspace.fields.get("max_run_deadline")
            if maximum_raw is not None:
                maximum = parse_datetime_value(maximum_raw)
                if maximum is None:
                    raise ValueError("workspace maximum runtime invalid")
                if maximum <= occurred_at:
                    raise ValueError("workspace maximum runtime has elapsed")
            idle_timeout = workspace.fields.get("idle_timeout_seconds")
            if type(idle_timeout) is not int or idle_timeout < 1:
                raise ValueError("workspace idle timeout invalid")
            changes: dict[str, object] = {
                "last_activity_at": occurred_at,
                "idle_deadline": occurred_at + timedelta(seconds=idle_timeout),
            }
            if state == "idle":
                # Real activity begins a new idle episode. Do not resend an
                # imminent maximum-runtime notice every time the user types.
                if maximum_raw is None or maximum > occurred_at + timedelta(seconds=120):
                    changes["stop_notice_sent_at"] = None
                try:
                    changes["state"] = transition_workspace("idle", "running")
                except InvalidStateTransition as exc:
                    raise ValueError("workspace state rejects activity") from exc
            if status is not None:
                changes.update({
                    "dirty_state": status["dirty_state"],
                    "unsaved_file_count": status["unsaved_file_count"],
                    "git_change_count": status["git_change_count"],
                    "active_terminal_count": status["active_terminal_count"],
                    "active_task_count": status["active_task_count"],
                    "debug_active": status["debug_active"],
                    "runtime_status_at": occurred_at,
                })
            updated = workspaces.update(
                workspace.key,
                UpdateRecord(changes),
                expected_version=_version(workspace, "workspace"),
            )
            return str(updated.fields.get("state"))

    def create_training_submission(
        self,
        *,
        event: Mapping[str, object],
        submission_identity: str,
        request: Mapping[str, object],
    ) -> tuple[dict[str, object], bool]:
        """以幂等键创建（或重放）训练提交操作记录。"""
        workspace_id = str(event["workspace_id"])
        idempotency_key = f"runtime-submit:{submission_identity}"
        with self.__data.transaction() as transaction:
            workspace = transaction.repository("Workspace").get(key=RecordKey(workspace_id))
            runtime = _one(
                transaction.repository("WorkspaceRuntimeBinding"),
                DataFilter("workspace_id", "eq", workspace_id),
            )
            git = _one(
                transaction.repository("WorkspaceGitBinding"),
                DataFilter("workspace_id", "eq", workspace_id),
            )
            if (
                workspace is None
                or workspace.fields.get("deleted_at") is not None
                or workspace.fields.get("state") not in {"running", "idle"}
                or workspace.fields.get("desired_state") != "running"
            ):
                raise LookupError("workspace cannot submit training")
            _runtime_identity(runtime, event)
            if (
                git is None
                or git.fields.get("state") != "active"
                or git.fields.get("project_id") != workspace.fields.get("project_id")
            ):
                raise LookupError("workspace Git binding is unavailable")
            expected_request = {
                **dict(request),
                "project_id": str(workspace.fields.get("project_id")),
                "repository_id": str(git.fields.get("code_repository_id")),
            }
            operations = transaction.repository("WorkspaceOperation")
            operation = _one(
                operations, DataFilter("idempotency_key", "eq", idempotency_key)
            )
            replayed = operation is not None
            if operation is not None:
                if (
                    operation.fields.get("workspace_id") != workspace_id
                    or operation.fields.get("kind") != "submit_training"
                    or operation.fields.get("request_json") != expected_request
                ):
                    raise ValueError("training submission idempotency key conflicts")
            else:
                owner = workspace.fields.get("owner_user_id")
                if type(owner) is not int or owner < 1:
                    raise ValueError("workspace owner invalid")
                operation = operations.create(CreateRecord({
                    "workspace_id": workspace_id,
                    "actor_user_id": owner,
                    "kind": "submit_training",
                    "state": "pending",
                    "expected_workspace_version": _version(workspace, "workspace"),
                    "request_json": expected_request,
                    "result_json": {},
                    "error_code": "",
                    "error_message": "",
                    "attempts": 0,
                    "started_at": None,
                    "completed_at": None,
                }), idempotency_key=idempotency_key)
            attempts = operation.fields.get("attempts")
            if type(attempts) is not int or attempts < 0:
                raise ValueError("training submission attempts invalid")
            return {
                "operation_id": str(operation.key.id),
                "workspace_id": workspace_id,
                "attempt": attempts,
                "state": str(operation.fields.get("state")),
            }, replayed


__all__ = ["WorkspaceRuntimeEventRepository"]
