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

from ..state import InvalidStateTransition, transition_operation, transition_workspace
from .runtime_start_facts import pending_failed_runtime_count, pending_runtime_workspace_ids, release_start_facts, revoke_start_grants


_RUNNING_SLOT_STATES = ("queued", "starting", "running", "idle", "stopping", "deleting")


def _record(value: RecordDTO) -> dict[str, object]:
    if type(value) is not RecordDTO or value.relations:
        raise ValueError("workspace lifecycle 响应无效")
    result = dict(value.fields)
    result["id"] = str(value.key.id)
    if value.version is not None:
        result["version"] = value.version
    return result


def _records(page: PageDTO, *, maximum: int) -> tuple[RecordDTO, ...]:
    if (
        type(page) is not PageDTO
        or page.total != len(page.records)
        or page.total > maximum
        or page.page != 1
    ):
        raise ValueError("workspace lifecycle 查询响应无效")
    return page.records


def _single(page: PageDTO) -> RecordDTO | None:
    records = _records(page, maximum=1)
    return records[0] if records else None


def _version(value: RecordDTO, field: str, *, minimum: int = 1) -> int:
    if type(value.version) is not int or value.version < minimum:
        raise ValueError(f"{field} version 无效")
    return value.version


def _query_one(repository, *filters: DataFilter) -> RecordDTO | None:
    return _single(repository.list(DataQuery(
        filters=tuple(filters),
        ordering=(DataSort("id"),),
        page=1,
        page_size=1,
    )))


class WorkspaceLifecycleRepository:
    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    @staticmethod
    def _has_newer_operation(operations, operation: RecordDTO, workspace_id: str) -> bool:
        version = operation.fields.get('expected_workspace_version')
        if type(version) is not int or version < 0:
            raise ValueError('operation workspace version is invalid')
        page = operations.list(DataQuery(filters=(DataFilter('workspace_id', 'eq', workspace_id),
            DataFilter('kind', 'in', ('create', 'start', 'stop', 'delete')),
            DataFilter('expected_workspace_version', 'gt', version)), ordering=(DataSort('id'),), select=('kind',), page_size=1))
        if type(page) is not PageDTO or len(page.records) != min(1, page.total):
            raise ValueError('workspace operation lineage is invalid')
        return bool(page.records)

    @staticmethod
    def _result(
        workspace: RecordDTO,
        operation: RecordDTO,
        *,
        dispatch_required: bool | None = None,
    ) -> dict[str, object]:
        result: dict[str, object] = {
            "workspace": _record(workspace),
            "operation": _record(operation),
        }
        if dispatch_required is not None:
            result["_dispatch_required"] = dispatch_required
        return result

    @staticmethod
    def _operation_replay(repository, idempotency_key: str) -> RecordDTO | None:
        return _query_one(
            repository,
            DataFilter("idempotency_key", "eq", idempotency_key),
        )

    @staticmethod
    def _lock_admission(transaction, owner_user_id: int) -> None:
        repository = transaction.repository("WorkspaceQuotaLock")
        admission = _query_one(
            repository,
            DataFilter("owner_user_id", "eq", owner_user_id),
        )
        if admission is None:
            admission = repository.create(
                CreateRecord({"owner_user_id": owner_user_id}),
                idempotency_key=f"workspace-admission:{owner_user_id}",
            )
        version = _version(admission, "workspace admission")
        locked = repository.update(
            admission.key,
            UpdateRecord({"owner_user_id": owner_user_id}),
            expected_version=version,
        )
        if _version(locked, "workspace admission") != version + 1:
            raise ValueError("workspace admission CAS 响应无效")

    def create(
        self,
        values: Mapping[str, object],
        *,
        max_workspaces_per_user: int,
        accounting_required: bool,
    ) -> dict[str, object]:
        if type(accounting_required) is not bool:
            raise TypeError("accounting_required must be a boolean")
        owner_user_id = int(values["owner_user_id"])
        idempotency_key = str(values["idempotency_key"])
        with self.__data.transaction() as transaction:
            operations = transaction.repository("WorkspaceOperation")
            replay = self._operation_replay(operations, idempotency_key)
            if replay is not None:
                if replay.fields.get("kind") != "create":
                    raise ValueError("idempotency key conflicts")
                workspace = transaction.repository("Workspace").get(
                    key=RecordKey(str(replay.fields.get("workspace_id"))),
                )
                if workspace is None:
                    raise ValueError("workspace is unavailable")
                reservation_repository = transaction.repository(
                    "WorkspaceReservation"
                )
                reservation = _query_one(
                    reservation_repository,
                    DataFilter("workspace_id", "eq", str(workspace.key.id)),
                )
                if reservation is None:
                    raise ValueError("workspace storage reservation is unavailable")
                request = replay.fields.get("request_json")
                source = values.get('repository_source', 'new')
                if not isinstance(request, Mapping) or request.get('repository_source', 'new') != source or source == 'project' and (request.get('code_repository_id'), request.get('repository_default_branch')) != (values['code_repository_id'], values['repository_default_branch']):
                    raise ValueError('idempotency key conflicts')
                expected = {
                    "project_id": values["project_id"],
                    "name": values["name"],
                    "runtime_pool_id": values["runtime_pool_id"],
                    "runtime_template_version_id": values[
                        "runtime_template_version_id"
                    ],
                    "resource_class": values["resource_class"],
                    "repository_name": values["repository_name"],
                    "cpu_millicores": values["cpu_millicores"],
                    "memory_bytes": values["memory_bytes"],
                    "disk_bytes": values["disk_bytes"],
                    "disk_inodes": values["disk_inodes"],
                    "idle_timeout_seconds": values.get("idle_timeout_seconds", 30 * 60),
                }
                if not isinstance(request, Mapping) or any(
                    request.get(field) != value for field, value in expected.items()
                ):
                    raise ValueError("idempotency key conflicts")
                result = self._result(
                    workspace,
                    replay,
                    dispatch_required=(
                        accounting_required
                        and (
                            replay.fields.get("state") == "pending"
                            and reservation.fields.get("storage_allocation_id")
                            is not None
                        )
                    ),
                )
                result["_storage_reservation_id"] = reservation.fields.get(
                    "storage_reservation_id"
                )
                result["_storage_allocation_id"] = reservation.fields.get(
                    "storage_allocation_id"
                )
                return result

            self._lock_admission(transaction, owner_user_id)
            workspaces = transaction.repository("Workspace")
            retained = workspaces.count(DataQuery(filters=(
                DataFilter("owner_user_id", "eq", owner_user_id),
                DataFilter("deleted_at", "is_null", True),
            )))
            if type(retained) is not int or retained < 0:
                raise ValueError("workspace count 响应无效")
            if retained >= max_workspaces_per_user:
                raise ValueError("retained workspace limit reached")
            constrained = workspaces.count(DataQuery(filters=(
                DataFilter("owner_user_id", "eq", owner_user_id),
                DataFilter("deleted_at", "is_null", True),
                DataFilter("storage_status", "in", ("warning", "over_limit")),
            )))
            if type(constrained) is not int or constrained < 0:
                raise ValueError("workspace storage admission response invalid")
            if constrained:
                raise ValueError("workspace storage admission is constrained")

            volume_id = str(values["volume_id"])
            idle_timeout_seconds = values.get("idle_timeout_seconds", 30 * 60)
            if (
                isinstance(idle_timeout_seconds, bool)
                or not isinstance(idle_timeout_seconds, int)
                or not 60 <= idle_timeout_seconds <= 24 * 60 * 60
            ):
                raise ValueError("workspace idle timeout invalid")
            workspace = workspaces.create(CreateRecord({
                "project_id": values["project_id"],
                "owner_user_id": owner_user_id,
                "name": values["name"],
                "state": "provisioning",
                "desired_state": "stopped",
                "runtime_pool_id": values["runtime_pool_id"],
                "runtime_template_version_id": values["runtime_template_version_id"],
                "resource_class": values["resource_class"],
                "idle_timeout_seconds": idle_timeout_seconds,
                "volume_ref": f"workspace-volume://{volume_id}",
                "storage_logical_bytes": 0,
                "storage_physical_bytes": 0,
                "storage_inodes": 0,
                "storage_usage_generation": 0,
                "storage_measured_at": None,
                "storage_status": "unknown",
                "storage_over_limit_since": None,
                "deleted_at": None,
            }), idempotency_key=f"workspace:{idempotency_key}")
            workspace_id = str(workspace.key.id)
            # The host owns record IDs, so bind the volume after the canonical
            # workspace ID exists and before any operation can be dispatched.
            workspace = workspaces.update(
                workspace.key,
                UpdateRecord({
                    "volume_ref": f"workspace-volume://{workspace_id}",
                }),
                expected_version=_version(workspace, "workspace"),
            )
            operation = operations.create(CreateRecord({
                "workspace_id": workspace_id,
                "actor_user_id": owner_user_id,
                "kind": "create",
                "state": "pending",
                "expected_workspace_version": 0,
                "request_json": {
                    "project_id": values["project_id"],
                    "name": values["name"],
                    "runtime_pool_id": values["runtime_pool_id"],
                    "runtime_template_version_id": values[
                        "runtime_template_version_id"
                    ],
                    "resource_class": values["resource_class"],
                    "repository_name": values["repository_name"],
                    "project_display_name": values["project_id"],
                    "repository_source": values.get('repository_source', 'new'),
                    "repository_default_branch": values.get('repository_default_branch', 'main'),
                    "code_repository_id": values['code_repository_id'],
                    "volume_id": volume_id,
                    "cpu_millicores": values["cpu_millicores"],
                    "memory_bytes": values["memory_bytes"],
                    "disk_bytes": values["disk_bytes"],
                    "disk_inodes": values["disk_inodes"],
                    "idle_timeout_seconds": idle_timeout_seconds,
                },
                "result_json": {},
                "error_code": "",
                "error_message": "",
                "attempts": 0,
                "started_at": None,
                "completed_at": None,
            }), idempotency_key=idempotency_key)
            operation_id = str(operation.key.id)
            transaction.repository("WorkspaceImageBinding").create(CreateRecord({
                "workspace_id": workspace_id,
                "current_template_id": values["runtime_template_version_id"],
                "target_template_id": None,
                "state": "current",
                "current_config_schema_version": values["runtime_config_schema_version"],
                "current_volume_schema_version": values["runtime_volume_schema_version"],
                "target_assigned_at": None,
                "upgrade_deadline": None,
                "last_error_code": "",
            }), idempotency_key=f"workspace-image:{idempotency_key}")
            transaction.repository("WorkspaceGitBinding").create(CreateRecord({
                "workspace_id": workspace_id,
                "project_id": values["project_id"],
                "code_repository_id": values["code_repository_id"],
                "provider_kind": "git",
                "https_clone_url": "",
                "ssh_clone_url": "",
                "default_branch": values.get('repository_default_branch', 'main'),
                "checkout_ref": values.get('repository_default_branch', 'main'),
                "initial_commit": "",
                "last_push_commit": "",
                "state": "provisioning",
            }), idempotency_key=f"workspace-git:{idempotency_key}")
            transaction.repository("WorkspaceReservation").create(CreateRecord({
                "workspace_id": workspace_id,
                "pool_id": values["runtime_pool_id"],
                "operation_id": operation_id,
                "state": "reserved",
                "cpu_millicores": values["cpu_millicores"],
                "memory_bytes": values["memory_bytes"],
                "disk_bytes": values["disk_bytes"],
                "disk_inodes": values["disk_inodes"],
                "storage_reservation_id": None,
                "storage_allocation_id": None,
                "expires_at": values["reservation_expires_at"],
                "released_at": None,
            }), idempotency_key=f"workspace-reservation:{idempotency_key}")
            result = self._result(
                workspace,
                operation,
                dispatch_required=not accounting_required,
            )
            result["_storage_reservation_id"] = None
            result["_storage_allocation_id"] = None
            return result

    def bind_create_reservation(
        self,
        *,
        workspace_id: str,
        idempotency_key: str,
        storage_reservation_id: str,
    ) -> dict[str, object]:
        with self.__data.transaction() as transaction:
            operations = transaction.repository("WorkspaceOperation")
            operation = self._operation_replay(operations, idempotency_key)
            workspace = transaction.repository("Workspace").get(
                key=RecordKey(workspace_id)
            )
            reservations = transaction.repository("WorkspaceReservation")
            reservation = _query_one(
                reservations,
                DataFilter("workspace_id", "eq", workspace_id),
            )
            if (
                operation is None
                or operation.fields.get("workspace_id") != workspace_id
                or operation.fields.get("kind") != "create"
                or operation.fields.get("state") != "pending"
                or workspace is None
                or reservation is None
            ):
                raise ValueError("workspace create accounting facts unavailable")
            current = reservation.fields.get("storage_reservation_id")
            if current not in {None, storage_reservation_id}:
                raise ValueError("workspace storage reservation differs")
            if current is None:
                reservation = reservations.update(
                    reservation.key,
                    UpdateRecord({
                        "storage_reservation_id": storage_reservation_id,
                    }),
                    expected_version=_version(reservation, "reservation"),
                )
            result = self._result(workspace, operation, dispatch_required=False)
            result["_storage_reservation_id"] = reservation.fields.get(
                "storage_reservation_id"
            )
            result["_storage_allocation_id"] = reservation.fields.get(
                "storage_allocation_id"
            )
            return result

    def finalize_create_accounting(
        self,
        *,
        workspace_id: str,
        idempotency_key: str,
        storage_reservation_id: str,
        storage_allocation_id: str,
    ) -> dict[str, object]:
        with self.__data.transaction() as transaction:
            operations = transaction.repository("WorkspaceOperation")
            operation = self._operation_replay(operations, idempotency_key)
            workspace = transaction.repository("Workspace").get(
                key=RecordKey(workspace_id)
            )
            reservations = transaction.repository("WorkspaceReservation")
            reservation = _query_one(
                reservations,
                DataFilter("workspace_id", "eq", workspace_id),
            )
            if (
                operation is None
                or operation.fields.get("workspace_id") != workspace_id
                or operation.fields.get("kind") != "create"
                or operation.fields.get("state") != "pending"
                or workspace is None
                or reservation is None
                or reservation.fields.get("storage_reservation_id")
                != storage_reservation_id
            ):
                raise ValueError("workspace create accounting facts unavailable")
            current = reservation.fields.get("storage_allocation_id")
            if current not in {None, storage_allocation_id}:
                raise ValueError("workspace storage allocation differs")
            if current is None:
                reservations.update(
                    reservation.key,
                    UpdateRecord({
                        "storage_allocation_id": storage_allocation_id,
                    }),
                    expected_version=_version(reservation, "reservation"),
                )
            result_json = operation.fields.get("result_json")
            if not isinstance(result_json, Mapping):
                raise ValueError("workspace create operation result is invalid")
            if (
                result_json.get("storage_reservation_id")
                != storage_reservation_id
                or result_json.get("storage_allocation_id")
                != storage_allocation_id
            ):
                operation = operations.update(
                    operation.key,
                    UpdateRecord({
                        "result_json": {
                            **dict(result_json),
                            "storage_reservation_id": storage_reservation_id,
                            "storage_allocation_id": storage_allocation_id,
                        },
                    }),
                    expected_version=_version(operation, "operation"),
                )
            return self._result(workspace, operation, dispatch_required=True)

    def request_operation(
        self,
        *,
        kind: str,
        target_state: str,
        desired_state: str,
        workspace_id: str,
        project_id: str,
        actor_user_id: int,
        expected_version: int,
        operation_id: str,
        idempotency_key: str,
        allow_project_admin: bool,
        system_reason: str,
        now: datetime,
        max_running_workspaces_per_user: int,
        code_access_version: int | None = None,
    ) -> dict[str, object]:
        with self.__data.transaction() as transaction:
            if system_reason == 'membership_changed':
                if type(code_access_version) is not int or code_access_version < 1:
                    raise ValueError('membership stop requires a code access version')
                policies = transaction.repository('WorkspaceCodeAccessPolicy')
                page = policies.list(DataQuery(filters=(DataFilter('workspace_id', 'eq', workspace_id),), page_size=2,
                    select=('project_id', 'source_version', 'role')))
                if (page.total != 1 or len(page.records) != 1 or page.records[0].fields['project_id'] != project_id
                        or page.records[0].fields['source_version'] != code_access_version):
                    raise ValueError('workspace code access changed before stop')
                policy = page.records[0]
                policies.update(policy.key, UpdateRecord({'role': policy.fields['role']}), expected_version=policy.version)
            operations = transaction.repository("WorkspaceOperation")
            replay = self._operation_replay(operations, idempotency_key)
            workspaces = transaction.repository("Workspace")
            if replay is not None:
                if (
                    str(replay.key.id) != operation_id
                    or replay.fields.get("workspace_id") != workspace_id
                    or replay.fields.get("kind") != kind
                ):
                    raise ValueError("idempotency key conflicts")
                workspace = workspaces.get(key=RecordKey(workspace_id))
                if workspace is None:
                    raise ValueError("workspace is unavailable")
                return self._result(
                    workspace,
                    replay,
                    dispatch_required=replay.fields.get("state") == "pending",
                )

            workspace = workspaces.get(key=RecordKey(workspace_id))
            if workspace is None:
                raise ValueError("workspace is unavailable")
            fields = workspace.fields
            if fields.get("project_id") != project_id:
                raise ValueError("workspace project differs")
            owner_user_id = fields.get("owner_user_id")
            if type(owner_user_id) is not int or owner_user_id < 1:
                raise ValueError("workspace owner 无效")
            if owner_user_id != actor_user_id and not allow_project_admin and not system_reason:
                raise ValueError("workspace owner differs")
            if _version(workspace, "workspace") != expected_version:
                raise ValueError("workspace version differs")

            if kind == 'stop':
                starts = operations.list(DataQuery(filters=(DataFilter('workspace_id', 'eq', workspace_id), DataFilter('kind', 'eq', 'start'),
                    DataFilter('state', 'in', ('pending', 'running'))), page_size=100, select=('state',)))
                if starts.total > 100 or len(starts.records) != starts.total:
                    raise ValueError('workspace start operation set is incomplete')
                for start in starts.records:
                    operations.update(start.key, UpdateRecord({'state': 'cancelled', 'completed_at': now}), expected_version=start.version)

            reservation = None
            if kind == "start":
                if pending_runtime_workspace_ids(transaction, (workspace_id,)):
                    raise ValueError('workspace runtime cleanup is pending')
                pending_resize = _query_one(
                    operations,
                    DataFilter("workspace_id", "eq", workspace_id),
                    DataFilter("kind", "eq", "resize"),
                    DataFilter("state", "eq", "pending"),
                )
                if pending_resize is not None:
                    raise ValueError("workspace resize accounting is pending")
                reservation = _query_one(
                    transaction.repository("WorkspaceReservation"),
                    DataFilter("workspace_id", "eq", workspace_id),
                )
                if reservation is None:
                    raise ValueError("workspace storage reservation is unavailable")
                storage_bytes = fields.get("storage_logical_bytes")
                storage_inodes = fields.get("storage_inodes")
                disk_bytes = reservation.fields.get("disk_bytes")
                disk_inodes = reservation.fields.get("disk_inodes")
                if (
                    type(storage_bytes) is not int
                    or type(storage_inodes) is not int
                    or type(disk_bytes) is not int
                    or type(disk_inodes) is not int
                    or storage_bytes >= disk_bytes
                    or storage_inodes >= disk_inodes
                    or fields.get("storage_status") == "over_limit"
                ):
                    raise ValueError("workspace storage limit exceeded")
                self._lock_admission(transaction, owner_user_id)
                active = workspaces.count(DataQuery(filters=(
                    DataFilter("owner_user_id", "eq", owner_user_id),
                    DataFilter("deleted_at", "is_null", True),
                    DataFilter("state", "in", _RUNNING_SLOT_STATES),
                )))
                if type(active) is not int or active < 0:
                    raise ValueError("workspace count 响应无效")
                active += pending_failed_runtime_count(transaction, owner_user_id=owner_user_id)
                if active >= max_running_workspaces_per_user:
                    raise ValueError("running workspace limit reached")

            try:
                next_state = transition_workspace(str(fields.get("state")), target_state)
            except InvalidStateTransition as exc:
                raise ValueError(f"workspace state rejects {kind}") from exc
            workspace = workspaces.update(
                workspace.key,
                UpdateRecord({"state": next_state, "desired_state": desired_state}),
                expected_version=expected_version,
            )
            operation = operations.create(CreateRecord({
                "workspace_id": workspace_id,
                "actor_user_id": actor_user_id,
                "kind": kind,
                "state": "pending",
                "expected_workspace_version": expected_version,
                "request_json": {
                    "workspace_version": expected_version,
                    **({"reason": system_reason} if system_reason else {}),
                },
                "result_json": {},
                "error_code": "",
                "error_message": "",
                "attempts": 0,
                "started_at": None,
                "completed_at": None,
            }), idempotency_key=idempotency_key, key=RecordKey(operation_id))
            if reservation is not None:
                transaction.repository("WorkspaceReservation").update(
                    reservation.key,
                    UpdateRecord({
                        "operation_id": str(operation.key.id),
                        "state": "reserved",
                        "expires_at": now + timedelta(minutes=5),
                        "released_at": None,
                    }),
                    expected_version=_version(reservation, "reservation"),
                )
            return self._result(workspace, operation, dispatch_required=True)

    def begin_operation(
        self,
        *,
        operation_id: str,
        workspace_id: str,
        expected_version: int,
        now: datetime,
    ) -> dict[str, object]:
        with self.__data.transaction() as transaction:
            operations = transaction.repository("WorkspaceOperation")
            operation = operations.get(key=RecordKey(operation_id))
            workspaces = transaction.repository("Workspace")
            workspace = workspaces.get(key=RecordKey(workspace_id))
            if operation is None or operation.fields.get("workspace_id") != workspace_id:
                raise ValueError("operation is unavailable")
            if workspace is None:
                raise ValueError("workspace is unavailable")
            state = operation.fields.get("state")
            if state == "running":
                return self._result(workspace, operation)
            if state != "pending":
                raise ValueError("operation is terminal")
            if _version(workspace, "workspace") != expected_version:
                raise ValueError("workspace version differs")
            try:
                next_operation_state = transition_operation(str(state), "running")
                if operation.fields.get("kind") == "start":
                    next_workspace_state = transition_workspace(
                        str(workspace.fields.get("state")), "starting"
                    )
                    workspace = workspaces.update(
                        workspace.key,
                        UpdateRecord({"state": next_workspace_state}),
                        expected_version=expected_version,
                    )
            except InvalidStateTransition as exc:
                raise ValueError("operation state rejects begin") from exc
            attempts = operation.fields.get("attempts")
            if type(attempts) is not int or attempts < 0:
                raise ValueError("operation attempts 无效")
            operation = operations.update(
                operation.key,
                UpdateRecord({
                    "state": next_operation_state,
                    "attempts": attempts + 1,
                    "started_at": now,
                }),
                expected_version=_version(operation, "operation"),
            )
            return self._result(workspace, operation)

    def _release_runtime_facts(
        self,
        transaction,
        *,
        workspace_id: str,
        now: datetime,
        reason: str,
    ) -> None:
        reservation_repo = transaction.repository("WorkspaceReservation")
        reservation = _query_one(
            reservation_repo,
            DataFilter("workspace_id", "eq", workspace_id),
        )
        if reservation is not None and reason in {'workspace_stopped', 'workspace_deleted'}:
            operations = transaction.repository('WorkspaceOperation')
            target = operations.get(key=RecordKey(str(reservation.fields.get('operation_id'))))
            if target is not None and target.fields.get('workspace_id') == workspace_id and target.fields.get('kind') == 'start' and target.fields.get('state') in {'failed', 'cancelled'} and target.fields.get('runtime_start_cleanup_state') == 'pending':
                operations.update(target.key, UpdateRecord({'runtime_start_cleanup_state': 'complete'}), expected_version=target.version)
        if reservation is not None and reservation.fields.get("released_at") is None:
            reservation_repo.update(
                reservation.key,
                UpdateRecord({"state": "released", "released_at": now}),
                expected_version=_version(reservation, "reservation"),
            )
        runtime_repo = transaction.repository("WorkspaceRuntimeBinding")
        binding = _query_one(runtime_repo, DataFilter("workspace_id", "eq", workspace_id))
        if binding is not None:
            runtime_repo.update(
                binding.key,
                UpdateRecord({
                    "lease_id": None,
                    "runtime_operation_id": None,
                    "runtime_state": "released",
                    "synced_at": now,
                }),
                expected_version=_version(binding, "runtime binding"),
            )
        for name in ("WorkspaceCredentialGrant", "WorkspaceCapabilityGrant"):
            repository = transaction.repository(name)
            active = _records(repository.list(DataQuery(
                filters=(
                    DataFilter("workspace_id", "eq", workspace_id),
                    DataFilter("revoked_at", "is_null", True),
                ),
                ordering=(DataSort("id"),),
                page=1,
                page_size=100,
            )), maximum=100)
            for grant in active:
                repository.update(
                    grant.key,
                    UpdateRecord({"revoked_at": now, "revoke_reason": reason}),
                    expected_version=_version(
                        grant,
                        name,
                        minimum=0 if name == "WorkspaceCapabilityGrant" else 1,
                    ),
                )

    @staticmethod
    def _enqueue_storage_release(
        transaction,
        *,
        workspace: RecordDTO,
        workspace_id: str,
        now: datetime,
        reservation_id_override: object = None,
    ) -> None:
        reservation = _query_one(
            transaction.repository("WorkspaceReservation"),
            DataFilter("workspace_id", "eq", workspace_id),
        )
        if reservation is None:
            raise ValueError("workspace storage reservation is unavailable")
        reservation_id = reservation.fields.get("storage_reservation_id")
        if reservation_id is None:
            reservation_id = reservation_id_override
        if reservation_id is None:
            return
        project_id = workspace.fields.get("project_id")
        owner_user_id = workspace.fields.get("owner_user_id")
        if (
            type(reservation_id) is not str
            or type(project_id) is not str
            or type(owner_user_id) is not int
            or owner_user_id < 1
        ):
            raise ValueError("workspace storage release binding is invalid")
        release_key = f"workspace-storage-release:{reservation_id}"
        transaction.repository("WorkspaceStorageAccountingOutbox").create(
            CreateRecord({
                "workspace_id": workspace_id,
                "event_kind": "reservation_release",
                "generation": 0,
                "payload_json": {
                    "owner_plugin_id": "training-workspace",
                    "project_id": project_id,
                    "user_id": owner_user_id,
                    "workspace_id": workspace_id,
                    "resource_kind": "workspace_volume",
                    "reservation_id": reservation_id,
                    "idempotency_key": release_key,
                },
                "state": "pending",
                "attempts": 0,
                "available_at": now,
                "lease_expires_at": None,
                "delivered_at": None,
                "last_error": "",
            }),
            idempotency_key=(
                f"workspace-storage-release-outbox:{reservation_id}"
            ),
        )

    def complete_operation(
        self,
        *,
        kind: str,
        target_state: str,
        operation_id: str,
        workspace_id: str,
        expected_version: int,
        result: Mapping[str, object],
        now: datetime,
    ) -> dict[str, object]:
        with self.__data.transaction() as transaction:
            operations = transaction.repository("WorkspaceOperation")
            operation = operations.get(key=RecordKey(operation_id))
            workspaces = transaction.repository("Workspace")
            workspace = workspaces.get(key=RecordKey(workspace_id))
            if (
                operation is None
                or operation.fields.get("workspace_id") != workspace_id
                or operation.fields.get("kind") != kind
            ):
                raise ValueError("operation is unavailable")
            if workspace is None:
                raise ValueError("workspace is unavailable")
            operation_state = operation.fields.get("state")
            if operation_state == "succeeded":
                return self._result(workspace, operation)
            if operation_state in {"failed", "cancelled"}:
                raise ValueError("operation is terminal")
            if self._has_newer_operation(operations, operation, workspace_id):
                raise ValueError('workspace operation was superseded')
            if kind == "start" and operation_state != "running":
                raise ValueError("operation must begin before completion")
            if _version(workspace, "workspace") != expected_version:
                raise ValueError("workspace version differs")
            try:
                if operation_state == "pending":
                    operation_state = transition_operation("pending", "running")
                next_operation_state = transition_operation(str(operation_state), "succeeded")
                next_workspace_state = transition_workspace(
                    str(workspace.fields.get("state")), target_state
                )
            except InvalidStateTransition as exc:
                raise ValueError("operation state rejects completion") from exc
            workspace_changes: dict[str, object] = {"state": next_workspace_state}
            if kind == "create":
                workspace_changes["stopped_at"] = now
            elif kind == "start":
                idle_timeout = workspace.fields.get("idle_timeout_seconds")
                max_runtime = workspace.fields.get("max_runtime_seconds")
                if type(idle_timeout) is not int or type(max_runtime) is not int:
                    raise ValueError("workspace runtime limits 无效")
                workspace_changes.update({
                    "last_started_at": now,
                    "stopped_at": None,
                    "last_activity_at": now,
                    "idle_deadline": now + timedelta(seconds=idle_timeout),
                    "max_run_deadline": now + timedelta(seconds=max_runtime),
                    # 工作区重新启动时重置 stop_notice 去重戳，允许下一轮预警。
                    "stop_notice_sent_at": None,
                })
            elif kind == "stop":
                workspace_changes["stopped_at"] = now
                self._release_runtime_facts(
                    transaction, workspace_id=workspace_id, now=now, reason="workspace_stopped"
                )
            elif kind == "delete":
                workspace_changes["deleted_at"] = now
                self._enqueue_storage_release(
                    transaction,
                    workspace=workspace,
                    workspace_id=workspace_id,
                    now=now,
                )
                self._release_runtime_facts(
                    transaction, workspace_id=workspace_id, now=now, reason="workspace_deleted"
                )
            workspace = workspaces.update(
                workspace.key,
                UpdateRecord(workspace_changes),
                expected_version=expected_version,
            )
            attempts = operation.fields.get("attempts")
            if type(attempts) is not int or attempts < 0:
                raise ValueError("operation attempts 无效")
            operation = operations.update(
                operation.key,
                UpdateRecord({
                    "state": next_operation_state,
                    "result_json": dict(result),
                    **({'runtime_start_cleanup_state': 'complete'} if kind == 'start' else {}),
                    "attempts": attempts + 1,
                    "started_at": operation.fields.get("started_at") or now,
                    "completed_at": now,
                }),
                expected_version=_version(operation, "operation"),
            )
            return self._result(workspace, operation)

    def fail_operation(
        self,
        *,
        operation_id: str,
        workspace_id: str,
        error_code: str,
        error_message: str,
        now: datetime,
        storage_reservation_id: object = None,
    ) -> dict[str, object]:
        with self.__data.transaction() as transaction:
            operations = transaction.repository("WorkspaceOperation")
            operation = operations.get(key=RecordKey(operation_id))
            workspaces = transaction.repository("Workspace")
            workspace = workspaces.get(key=RecordKey(workspace_id))
            if operation is None or operation.fields.get("workspace_id") != workspace_id:
                raise ValueError("operation is unavailable")
            if workspace is None:
                raise ValueError("workspace is unavailable")
            operation_state = operation.fields.get("state")
            if operation_state == "failed":
                return self._result(workspace, operation)
            if operation_state in {"succeeded", "cancelled"}:
                return self._result(workspace, operation)
            current_workspace_version = _version(workspace, "workspace")
            operation_kind = operation.fields.get("kind")
            desired_state = {
                "create": "deleted",
                "start": "running",
                "stop": "stopped",
                "delete": "deleted",
            }.get(operation_kind)
            if desired_state is None:
                raise ValueError("operation kind rejects failure")
            if self._has_newer_operation(operations, operation, workspace_id):
                attempts = operation.fields.get('attempts')
                if type(attempts) is not int or attempts < 0:
                    raise ValueError('operation attempts is invalid')
                operation = operations.update(operation.key, UpdateRecord({
                    'state': 'failed', 'error_code': error_code, 'error_message': error_message,
                    'attempts': attempts + 1, 'started_at': operation.fields.get('started_at') or now, 'completed_at': now,
                }), expected_version=operation.version)
                if operation_kind == 'start':
                    revoke_start_grants(transaction, workspace_id=workspace_id, operation_id=operation_id, now=now)
                return self._result(workspace, operation)
            try:
                next_operation_state = transition_operation(str(operation_state), "failed")
                next_workspace_state = transition_workspace(
                    str(workspace.fields.get("state")), "failed"
                )
            except InvalidStateTransition as exc:
                raise ValueError("operation state rejects failure") from exc
            if operation.fields.get("kind") == "create":
                self._enqueue_storage_release(
                    transaction,
                    workspace=workspace,
                    workspace_id=workspace_id,
                    now=now,
                    reservation_id_override=storage_reservation_id,
                )
            workspace = workspaces.update(
                workspace.key,
                UpdateRecord({
                    "state": next_workspace_state,
                    "desired_state": desired_state,
                }),
                expected_version=current_workspace_version,
            )
            attempts = operation.fields.get("attempts")
            if type(attempts) is not int or attempts < 0:
                raise ValueError("operation attempts 无效")
            operation = operations.update(
                operation.key,
                UpdateRecord({
                    "state": next_operation_state,
                    "error_code": error_code,
                    "error_message": error_message,
                    "attempts": attempts + 1,
                    "started_at": operation.fields.get("started_at") or now,
                    "completed_at": now,
                }),
                expected_version=_version(operation, "operation"),
            )
            if operation_kind == "start":
                revoke_start_grants(transaction, workspace_id=workspace_id, operation_id=operation_id, now=now)
                if operation.fields.get('runtime_start_cleanup_state') != 'pending':
                    release_start_facts(transaction, workspace_id=workspace_id, operation_id=operation_id,
                        now=now, confirmed_lease_id=None)
            return self._result(workspace, operation)


__all__ = ["WorkspaceLifecycleRepository"]
