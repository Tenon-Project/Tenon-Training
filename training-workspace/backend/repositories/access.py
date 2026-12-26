from __future__ import annotations

from datetime import datetime, timedelta
from typing import Mapping
from uuid import UUID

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

from ..constants import RUNTIME_RELEASE_SIGNATURE_REF_PREFIX
from ..state import InvalidStateTransition, transition_workspace
from ..storage import classify_storage_usage
from .runtime_start_facts import pending_runtime_workspace_ids

# 策略调整允许的工作状态：未删除、未进入不可恢复终态的会话均可调整，
# 活跃会话（running/idle）在调整后立即重算空闲/最长运行截止时间。
_POLICY_ALLOWED_STATES = frozenset({
    "pending", "provisioning", "stopped", "queued", "starting",
    "running", "idle", "stopping", "dormant", "failed",
})


def _record(value: RecordDTO) -> dict[str, object]:
    if type(value) is not RecordDTO or value.relations:
        raise ValueError("workspace access 响应无效")
    result = dict(value.fields)
    result["id"] = str(value.key.id)
    if value.version is not None:
        result["version"] = value.version
    return result


def _records(page: PageDTO, *, maximum: int) -> tuple[RecordDTO, ...]:
    if (
        type(page) is not PageDTO
        or page.page < 1
        or page.total < len(page.records)
        or page.total > maximum
    ):
        raise ValueError("workspace access 查询响应无效")
    return page.records


def _single(page: PageDTO) -> RecordDTO | None:
    records = _records(page, maximum=1)
    if page.total != len(records):
        raise ValueError("workspace access 单项查询响应无效")
    return records[0] if records else None


def _one(repository, *filters: DataFilter) -> RecordDTO | None:
    return _single(repository.list(DataQuery(
        filters=tuple(filters), ordering=(DataSort("id"),), page=1, page_size=1,
    )))


def _version(value: RecordDTO, field: str) -> int:
    if type(value.version) is not int or value.version < 1:
        raise ValueError(f"{field} version 无效")
    return value.version


class WorkspaceAccessRepository:
    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    def workspace_repository(self, workspace_id: str, project_id: str) -> str:
        page = self.__data.repository('WorkspaceGitBinding').list(DataQuery(
            filters=(DataFilter('workspace_id', 'eq', workspace_id),), page_size=1,
            select=('workspace_id', 'project_id', 'code_repository_id'),
        ))
        if type(page) is not PageDTO or page.total != 1 or len(page.records) != 1:
            raise ValueError('private editor Git binding is unavailable')
        row = page.records[0].fields
        if row['workspace_id'] != workspace_id or row['project_id'] != project_id or type(row['code_repository_id']) is not str or str(UUID(row['code_repository_id'])) != row['code_repository_id']:
            raise ValueError('private editor Git binding scope is invalid')
        return row['code_repository_id']

    def count_workspaces(self, *, project_id: str, owner_user_id: int) -> int:
        """统计某 (project, user) 的全部工作区（含已删除墓碑）。

        用作私有编辑器确定性幂等键的代际判别：每删除一代，总数递增，
        幂等键随之改变，从而避免同一键在 delete→recreate 周期内与上一代
        已释放的 create 操作 / 存储台账幂等记录冲突；同一代内的并发
        ensure 因新建尚未落库而读到相同总数，仍得到相同键，可幂等去重。
        """
        count = self.__data.repository("Workspace").count(DataQuery(
            filters=(
                DataFilter("project_id", "eq", project_id),
                DataFilter("owner_user_id", "eq", owner_user_id),
            ),
        ))
        if type(count) is not int or count < 0:
            raise ValueError("workspace count 响应无效")
        return count

    def list_workspaces(
        self, *, project_id: str, owner_user_id: int | None
    ) -> tuple[dict[str, object], ...]:
        filters = [
            DataFilter("project_id", "eq", project_id),
            DataFilter("deleted_at", "is_null", True),
        ]
        if owner_user_id is not None:
            filters.append(DataFilter("owner_user_id", "eq", owner_user_id))
        workspaces = _records(self.__data.repository("Workspace").list(DataQuery(
            filters=tuple(filters), ordering=(DataSort("id"),), page=1, page_size=500,
        )), maximum=500)
        ids = tuple(str(item.key.id) for item in workspaces)
        reservations: tuple[RecordDTO, ...] = ()
        if ids:
            reservations = _records(
                self.__data.repository("WorkspaceReservation").list(DataQuery(
                    filters=(DataFilter("workspace_id", "in", ids),),
                    ordering=(DataSort("id"),), page=1, page_size=500,
                )),
                maximum=500,
            )
        quota_by_workspace = {
            str(item.fields.get("workspace_id")): (
                item.fields.get("disk_bytes"),
                item.fields.get("disk_inodes"),
            )
            for item in reservations
        }
        bindings: tuple[RecordDTO, ...] = ()
        if ids:
            bindings = _records(
                self.__data.repository("WorkspaceRuntimeBinding").list(DataQuery(
                    filters=(DataFilter("workspace_id", "in", ids),),
                    ordering=(DataSort("id"),), page=1, page_size=500,
                )),
                maximum=500,
            )
        binding_by_workspace = {
            str(item.fields.get("workspace_id")): item.fields
            for item in bindings
        }
        result = []
        for item in workspaces:
            record = _record(item)
            quota, inode_quota = quota_by_workspace.get(record["id"], (0, 0))
            if (
                type(quota) is not int
                or quota < 0
                or type(inode_quota) is not int
                or inode_quota < 0
            ):
                raise ValueError("workspace disk quota 响应无效")
            record["disk_quota_bytes"] = quota
            record["disk_quota_inodes"] = inode_quota
            binding = binding_by_workspace.get(record["id"])
            if binding is None:
                record["runtime_pool_name"] = ""
                record["runtime_target_kind"] = ""
                record["runtime_storage_mode"] = "unknown"
                record["runtime_binding_state"] = "unbound"
                record["runtime_placement_available"] = False
            else:
                pool_name = binding.get("pool_name")
                target_kind = binding.get("pool_target_kind")
                storage_mode = binding.get("pool_storage_mode")
                binding_state = binding.get("runtime_state")
                placement_id = binding.get("placement_id")
                if (
                    type(pool_name) is not str
                    or len(pool_name) > 120
                    or type(target_kind) is not str
                    or len(target_kind) > 24
                    or type(storage_mode) is not str
                    or storage_mode not in {"node_local", "shared"}
                    or type(binding_state) is not str
                    or len(binding_state) > 24
                    or (placement_id is not None and not isinstance(placement_id, str))
                ):
                    raise ValueError("workspace runtime binding 响应无效")
                record["runtime_pool_name"] = pool_name
                record["runtime_target_kind"] = target_kind
                record["runtime_storage_mode"] = storage_mode
                record["runtime_binding_state"] = binding_state
                record["runtime_placement_available"] = placement_id is not None
            result.append(record)
        return tuple(result)

    def reservation_limits_by_workspace(
        self, workspace_ids: tuple[str, ...]
    ) -> dict[str, tuple[int | None, int | None]]:
        if not workspace_ids:
            return {}
        reservations = _records(
            self.__data.repository("WorkspaceReservation").list(DataQuery(
                filters=(DataFilter("workspace_id", "in", workspace_ids),),
                ordering=(DataSort("id"),),
                page=1,
                page_size=500,
            )),
            maximum=500,
        )
        limits: dict[str, tuple[int | None, int | None]] = {}
        for item in reservations:
            wid = str(item.fields.get("workspace_id") or "")
            if not wid:
                continue
            raw_cpu = item.fields.get("cpu_millicores")
            raw_mem = item.fields.get("memory_bytes")
            cpu = raw_cpu if type(raw_cpu) is int and raw_cpu > 0 else None
            mem = raw_mem if type(raw_mem) is int and raw_mem > 0 else None
            limits[wid] = (cpu, mem)
        return limits

    def get_workspace(
        self,
        *,
        workspace_id: str,
        project_id: str,
        owner_user_id: int | None,
    ) -> dict[str, object] | None:
        workspace = self.__data.repository("Workspace").get(key=RecordKey(workspace_id))
        if workspace is None:
            return None
        fields = workspace.fields
        if (
            fields.get("project_id") != project_id
            or fields.get("deleted_at") is not None
            or (owner_user_id is not None and fields.get("owner_user_id") != owner_user_id)
        ):
            return None
        reservation = _one(
            self.__data.repository("WorkspaceReservation"),
            DataFilter("workspace_id", "eq", workspace_id),
        )
        record = _record(workspace)
        quota = reservation.fields.get("disk_bytes") if reservation is not None else 0
        inode_quota = (
            reservation.fields.get("disk_inodes") if reservation is not None else 0
        )
        if (
            type(quota) is not int
            or quota < 0
            or type(inode_quota) is not int
            or inode_quota < 0
        ):
            raise ValueError("workspace disk quota 响应无效")
        record["disk_quota_bytes"] = quota
        record["disk_quota_inodes"] = inode_quota
        return record

    def runtime_binding(self, *, workspace_id: str) -> dict[str, object] | None:
        row = _one(
            self.__data.repository("WorkspaceRuntimeBinding"),
            DataFilter("workspace_id", "eq", workspace_id),
        )
        if row is None:
            return None
        result = _record(row)
        for field in (
            "workspace_id", "pool_id", "placement_id", "lease_id",
            "runtime_operation_id",
        ):
            value = result.get(field)
            if value is None:
                continue
            if isinstance(value, UUID):
                result[field] = str(value)
            elif type(value) is not str:
                raise ValueError("workspace runtime binding UUID 响应无效")
        synced_at = result.get("synced_at")
        if synced_at is not None:
            parsed_synced_at = parse_datetime_value(synced_at)
            if parsed_synced_at is None:
                raise ValueError("workspace runtime binding 时间响应无效")
            result["synced_at"] = parsed_synced_at
        return result

    def environment(self):
        from .environment import EnvironmentRepository
        return EnvironmentRepository(self.__data).current()

    def list_runtime_templates(self) -> tuple[dict[str, object], ...]:
        rows = _records(
            self.__data.repository("WorkspaceRuntimeTemplateVersion").list(DataQuery(
                filters=(
                    DataFilter("vulnerability_state", "eq", "clean"),
                    DataFilter("rollout_state", "eq", "active"),
                    DataFilter("verified_at", "is_null", False),
                ),
                ordering=(DataSort("name"), DataSort("version"), DataSort("id")),
                page=1,
                page_size=500,
            )),
            maximum=500,
        )
        result = []
        for row in rows:
            fields = row.fields
            signature_ref = fields.get("signature_ref")
            sbom_ref = fields.get("sbom_ref")
            architectures = fields.get("architectures_json")
            version = fields.get("version")
            if (
                type(signature_ref) is not str
                or type(sbom_ref) is not str
                or not sbom_ref.startswith("minio-object://")
                or type(architectures) is not list
                or not architectures
                or any(type(item) is not str or not item for item in architectures)
                or type(version) is not int
            ):
                raise ValueError("runtime template 响应无效")
            if not signature_ref.startswith(RUNTIME_RELEASE_SIGNATURE_REF_PREFIX):
                from .environment import EnvironmentRepository
                if (signature_ref or len(architectures) != 1 or
                        EnvironmentRepository(self.__data).artifact_digest(str(row.key.id), architectures[0]) != fields.get("image_digest")):
                    raise ValueError("runtime template provenance 响应无效")
            elif fields.get("attestation_hash") is None:
                raise ValueError("runtime template attestation 响应无效")
            result.append({
                "id": str(row.key.id),
                "name": str(fields.get("name") or ""),
                "version": version,
                "architectures": list(architectures),
                "rollout_state": str(fields.get("rollout_state") or ""),
            })
        return tuple(result)

    def get_available_template(self, template_id: str) -> dict[str, object] | None:
        row = self.__data.repository("WorkspaceRuntimeTemplateVersion").get(
            key=RecordKey(template_id)
        )
        if row is None:
            return None
        fields = row.fields
        if not fields.get("signature_ref"):
            from .environment import EnvironmentRepository
            digest = EnvironmentRepository(self.__data).published_digest(template_id, fields["architectures_json"])
            if (digest == fields["image_digest"] and fields["rollout_state"] == "active"
                    and fields["vulnerability_state"] == "clean" and fields.get("verified_at") and fields.get("sbom_ref")):
                return _record(row)
            return None
        if (
            fields.get("vulnerability_state") != "clean"
            or fields.get("rollout_state") != "active"
            or fields.get("verified_at") is None
            or fields.get("attestation_hash") is None
            or not str(fields.get("signature_ref") or "").startswith(
                RUNTIME_RELEASE_SIGNATURE_REF_PREFIX
            )
            or not str(fields.get("sbom_ref") or "").startswith("minio-object://")
        ):
            return None
        return _record(row)

    def list_operations(
        self, *, workspace_id: str, limit: int
    ) -> tuple[dict[str, object], ...]:
        rows = _records(self.__data.repository("WorkspaceOperation").list(DataQuery(
            filters=(DataFilter("workspace_id", "eq", workspace_id),),
            ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
            page=1,
            page_size=limit,
        )), maximum=500)
        return tuple(_record(row) for row in rows)

    def current_image_preparation(self, *, workspace_id: str, project_id: str, owner_user_id: int,
                                  expected_version: int) -> dict[str, object] | None:
        """Expose the current owner's live pre-lease progress, never stale operations."""
        with self.__data.transaction() as transaction:
            workspaces = transaction.repository('Workspace')
            workspace = workspaces.get(key=RecordKey(workspace_id))
            if (workspace is None or workspace.version != expected_version
                    or workspace.fields.get('project_id') != project_id or workspace.fields.get('owner_user_id') != owner_user_id
                    or workspace.fields.get('state') != 'starting' or workspace.fields.get('desired_state') != 'running'
                    or workspace.fields.get('deleted_at') is not None):
                return None
            operations = transaction.repository('WorkspaceOperation')
            page = operations.list(DataQuery(filters=(DataFilter('workspace_id', 'eq', workspace_id),
                DataFilter('kind', 'in', ('create', 'start', 'stop', 'delete'))),
                ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')), page_size=1))
            if type(page) is not PageDTO or len(page.records) != min(page.total, 1):
                raise ValueError('workspace image preparation query invalid')
            if not page.records:
                return None
            fields = page.records[0].fields
            if fields.get('kind') != 'start' or fields.get('state') != 'running':
                return None
            result = fields.get('result_json')
            started = result.get('image_preparation_started_at') if isinstance(result, Mapping) else None
            if type(started) is not str:
                return None
            parsed = parse_datetime_value(started)
            if parsed is None or parsed.tzinfo is None:
                raise ValueError('workspace image preparation timestamp invalid')
            current = workspaces.get(key=RecordKey(workspace_id))
            if current is None or current.version != expected_version:
                return None
            return {'started_at': parsed.isoformat(), 'deadline_at': (parsed + timedelta(seconds=720)).isoformat()}

    def current_start_failure(self, *, workspace_id: str, project_id: str, owner_user_id: int,
                              expected_version: int) -> dict[str, object] | None:
        from ..exceptions import RUNTIME_START_FAILURE_CODES, runtime_start_failure
        with self.__data.transaction() as transaction:
            workspaces = transaction.repository('Workspace')
            workspace = workspaces.get(key=RecordKey(workspace_id))
            if (workspace is None or workspace.fields.get('project_id') != project_id
                    or workspace.fields.get('owner_user_id') != owner_user_id
                    or type(workspace.version) is not int or workspace.version < expected_version
                    or workspace.fields.get('state') != 'failed' or workspace.fields.get('desired_state') != 'running'
                    or workspace.fields.get('deleted_at') is not None):
                return None
            operations = transaction.repository('WorkspaceOperation')
            lifecycle = (DataFilter('workspace_id', 'eq', workspace_id), DataFilter('kind', 'in', ('create', 'start', 'stop', 'delete')))
            page = operations.list(DataQuery(filters=lifecycle, ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')), page_size=1))
            if type(page) is not PageDTO or len(page.records) != min(page.total, 1):
                raise ValueError('workspace lifecycle query is invalid')
            if not page.records:
                return None
            operation = page.records[0]
            fields = operation.fields
            if fields.get('kind') != 'start' or fields.get('state') != 'failed' or fields.get('error_code') not in RUNTIME_START_FAILURE_CODES:
                return None
            lineage = fields.get('expected_workspace_version')
            if type(lineage) is not int or lineage < 1:
                return None
            newer = operations.list(DataQuery(filters=(*lifecycle, DataFilter('expected_workspace_version', 'gt', lineage)), page_size=1, select=('kind',)))
            if type(newer) is not PageDTO or len(newer.records) != min(newer.total, 1) or newer.records:
                return None
            result = fields.get('result_json')
            details = result.get('start_failure_details') if isinstance(result, Mapping) else None
            try:
                failure = runtime_start_failure({'code': fields['error_code'], 'details': details if details is not None else {}})
            except (TypeError, ValueError):
                failure = {'code': fields['error_code'], 'details': {}}
            # Do not return a stale failure after a concurrent accepted start.
            current = workspaces.get(key=RecordKey(workspace_id))
            return failure if current is not None and current.version == workspace.version else None

    def current_recovery_restart_required(self, *, workspace_id: str, project_id: str,
                                          owner_user_id: int, expected_version: int) -> bool:
        """Only the latest confirmed system recovery stop permits one automatic reopen."""
        with self.__data.transaction() as transaction:
            workspaces = transaction.repository("Workspace")
            row = workspaces.get(key=RecordKey(workspace_id))
            if (row is None or row.version != expected_version
                    or row.fields.get("project_id") != project_id
                    or row.fields.get("owner_user_id") != owner_user_id
                    or row.fields.get("state") != "stopped"
                    or row.fields.get("desired_state") != "stopped"
                    or row.fields.get("deleted_at") is not None
                    or row.fields.get("storage_recovery_mode") is True):
                return False
            operations = transaction.repository("WorkspaceOperation")
            lifecycle = (DataFilter("workspace_id", "eq", workspace_id),
                         DataFilter("kind", "in", ("create", "start", "stop", "delete")))
            page = operations.list(DataQuery(filters=lifecycle, ordering=(DataSort("created_at", "desc"),
                                   DataSort("id", "desc")), page_size=1))
            if type(page) is not PageDTO or len(page.records) != min(page.total, 1):
                raise ValueError("workspace recovery lifecycle query is invalid")
            if not page.records:
                return False
            fields = page.records[0].fields
            request = fields.get("request_json")
            if (fields.get("kind") != "stop" or fields.get("state") != "succeeded"
                    or fields.get("actor_user_id") != 0
                    or not isinstance(request, Mapping) or request.get("reason") != "storage_recovery_ready"):
                return False
            lineage = fields.get("expected_workspace_version")
            if type(lineage) is not int or lineage < 1:
                return False
            newer = operations.list(DataQuery(filters=(*lifecycle, DataFilter("expected_workspace_version", "gt", lineage)),
                                               page_size=1, select=("kind",)))
            if type(newer) is not PageDTO or len(newer.records) != min(newer.total, 1) or newer.records:
                return False
            current = workspaces.get(key=RecordKey(workspace_id))
            return current is not None and current.version == row.version

    def create_operation_state(self, workspace_id: str) -> str | None:
        """Return the terminal creation fact without leaking operation details."""
        operation = _one(
            self.__data.repository("WorkspaceOperation"),
            DataFilter("workspace_id", "eq", workspace_id),
            DataFilter("kind", "eq", "create"),
        )
        return str(operation.fields["state"]) if operation is not None else None

    def traffic_summary(self, *, workspace_id: str, project_id: str) -> dict[str, int]:
        repository = self.__data.repository("WorkspaceTrafficUsage")
        page_number = 1
        rows: list[RecordDTO] = []
        while True:
            page = repository.list(DataQuery(
                filters=(
                    DataFilter("workspace_id", "eq", workspace_id),
                    DataFilter("project_id", "eq", project_id),
                ),
                ordering=(DataSort("window_started_at"), DataSort("id")),
                page=page_number,
                page_size=500,
            ))
            page_rows = _records(page, maximum=10_000)
            rows.extend(page_rows)
            if len(rows) > 10_000:
                raise ValueError("traffic summary window exceeds hard limit")
            if len(rows) >= page.total:
                break
            if not page_rows:
                raise ValueError("traffic summary pagination 无进展")
            page_number += 1
        names = (
            "ingress_bytes", "egress_bytes", "active_milliseconds",
            "rate_limit_events", "backpressure_milliseconds",
            "abnormal_disconnects", "estimated_cost_microunits",
        )
        totals = {name: 0 for name in names}
        peak_connections = 0
        for row in rows:
            for name in names:
                value = row.fields.get(name)
                if type(value) is not int or value < 0:
                    raise ValueError("traffic summary 数值无效")
                totals[name] += value
            peak = row.fields.get("peak_connections")
            if type(peak) is not int or peak < 0:
                raise ValueError("traffic summary peak 无效")
            peak_connections = max(peak_connections, peak)
        return {
            "window_count": len(rows),
            **totals,
            "peak_connections": peak_connections,
        }

    def resize(
        self,
        *,
        workspace_id: str,
        project_id: str,
        actor_user_id: int,
        expected_version: int,
        idempotency_key: str,
        disk_bytes: int,
        disk_inodes: int,
        storage_reservation_id: str | None,
        reason: str,
        now: datetime,
        environment_revision: str | None = None,
    ) -> tuple[dict[str, object], bool]:
        with self.__data.transaction() as transaction:
            operations = transaction.repository("WorkspaceOperation")
            existing = _one(
                operations, DataFilter("idempotency_key", "eq", idempotency_key)
            )
            workspaces = transaction.repository("Workspace")
            reservations = transaction.repository("WorkspaceReservation")
            if existing is not None:
                if existing.fields.get("workspace_id") != workspace_id or existing.fields.get("kind") != "resize":
                    raise ValueError("idempotency key conflicts")
                request = existing.fields.get("request_json")
                if (
                    not isinstance(request, Mapping)
                    or request.get("disk_bytes") != disk_bytes
                    or request.get("disk_inodes") != disk_inodes
                    or request.get("reason") != reason
                    or request.get("storage_reservation_id")
                    != storage_reservation_id
                ):
                    raise ValueError("idempotency key conflicts")
                workspace = workspaces.get(key=RecordKey(workspace_id))
                reservation = _one(reservations, DataFilter("workspace_id", "eq", workspace_id))
                if workspace is None or reservation is None:
                    raise ValueError("workspace resize facts unavailable")
                result = _record(workspace)
                result["disk_quota_bytes"] = reservation.fields.get("disk_bytes")
                result["disk_quota_inodes"] = reservation.fields.get("disk_inodes")
                return {"workspace": result, "operation": _record(existing)}, True
            workspace = workspaces.get(key=RecordKey(workspace_id))
            if (
                workspace is None
                or workspace.fields.get("project_id") != project_id
                or workspace.fields.get("deleted_at") is not None
            ):
                raise LookupError("workspace not found")
            state = workspace.fields.get("state")
            if state not in {"stopped", "dormant"} and not (environment_revision and state == "failed"
                    and not pending_runtime_workspace_ids(transaction, (workspace_id,))):
                raise ValueError("workspace must be stopped before resize")
            if _version(workspace, "workspace") != expected_version:
                raise ValueError("workspace version differs")
            reservation = _one(reservations, DataFilter("workspace_id", "eq", workspace_id))
            if reservation is None:
                raise ValueError("workspace storage reservation is unavailable")
            previous = reservation.fields.get("disk_bytes")
            previous_inodes = reservation.fields.get("disk_inodes")
            previous_storage_reservation_id = reservation.fields.get(
                "storage_reservation_id"
            )
            previous_storage_allocation_id = reservation.fields.get(
                "storage_allocation_id"
            )
            storage = workspace.fields.get("storage_logical_bytes")
            storage_inodes = workspace.fields.get("storage_inodes")
            if (
                type(previous) is not int
                or type(previous_inodes) is not int
                or type(storage) is not int
                or type(storage_inodes) is not int
            ):
                raise ValueError("workspace storage facts invalid")
            if environment_revision:
                from .environment import _head, EnvironmentRepository
                head = _head(transaction.repository("WorkspaceEnvHead"))
                if (not head or head.fields["active_revision_id"] != environment_revision
                        or EnvironmentRepository._resolve(transaction, environment_revision).resources.disk_bytes != disk_bytes
                        or disk_inodes != previous_inodes or storage >= disk_bytes):
                    raise ValueError("全局磁盘配额与当前工作区不匹配")
            elif disk_bytes < previous or disk_inodes < previous_inodes:
                raise TypeError("workspace storage limits cannot decrease")
            if disk_bytes == previous and disk_inodes == previous_inodes:
                raise TypeError("at least one workspace storage limit must increase")
            if disk_bytes < storage or disk_inodes < storage_inodes:
                raise ValueError("workspace storage limit is below current usage")
            previous_storage_status = workspace.fields.get("storage_status")
            previous_storage_over_limit_since = workspace.fields.get(
                "storage_over_limit_since"
            )
            storage_status, _dimensions = classify_storage_usage(
                logical_bytes=storage,
                inodes=storage_inodes,
                bytes_limit=disk_bytes,
                inodes_limit=disk_inodes,
            )
            workspace = workspaces.update(
                workspace.key,
                UpdateRecord({
                    **({"volume_capacity_bytes": workspace.fields.get("volume_capacity_bytes") or previous}
                       if environment_revision else {}),
                    "storage_status": storage_status,
                    "storage_over_limit_since": (
                        workspace.fields.get("storage_over_limit_since")
                        if storage_status == "over_limit"
                        else None
                    ),
                }),
                expected_version=expected_version,
            )
            reservations.update(
                reservation.key,
                UpdateRecord({
                    "disk_bytes": disk_bytes,
                    "disk_inodes": disk_inodes,
                    "storage_reservation_id": storage_reservation_id,
                }),
                expected_version=_version(reservation, "reservation"),
            )
            accounting_pending = storage_reservation_id is not None
            operation = operations.create(CreateRecord({
                "workspace_id": workspace_id,
                "actor_user_id": actor_user_id,
                "kind": "resize",
                "state": "pending" if accounting_pending else "succeeded",
                "expected_workspace_version": expected_version,
                "request_json": {
                    "previous_disk_bytes": previous,
                    "previous_disk_inodes": previous_inodes,
                    "previous_storage_reservation_id": (
                        previous_storage_reservation_id
                    ),
                    "previous_storage_allocation_id": (
                        previous_storage_allocation_id
                    ),
                    "previous_storage_status": previous_storage_status,
                    "previous_storage_over_limit_since": (
                        previous_storage_over_limit_since
                    ),
                    "disk_bytes": disk_bytes,
                    "disk_inodes": disk_inodes,
                    "storage_reservation_id": storage_reservation_id,
                    "reason": reason,
                },
                "result_json": {
                    "disk_bytes": disk_bytes,
                    "disk_inodes": disk_inodes,
                    "storage_status": storage_status,
                },
                "error_code": "",
                "error_message": "",
                "attempts": 0,
                "started_at": now,
                "completed_at": None if accounting_pending else now,
            }), idempotency_key=idempotency_key)
            result = _record(workspace)
            result["disk_quota_bytes"] = disk_bytes
            result["disk_quota_inodes"] = disk_inodes
            return {"workspace": result, "operation": _record(operation)}, False

    def finalize_resize_accounting(
        self,
        *,
        workspace_id: str,
        idempotency_key: str,
        storage_reservation_id: str,
        storage_allocation_id: str,
        now: datetime,
    ) -> dict[str, object]:
        with self.__data.transaction() as transaction:
            operations = transaction.repository("WorkspaceOperation")
            operation = _one(
                operations,
                DataFilter("idempotency_key", "eq", idempotency_key),
            )
            reservations = transaction.repository("WorkspaceReservation")
            reservation = _one(
                reservations,
                DataFilter("workspace_id", "eq", workspace_id),
            )
            if (
                operation is None
                or operation.fields.get("workspace_id") != workspace_id
                or operation.fields.get("kind") != "resize"
                or operation.fields.get("state") not in {"pending", "succeeded"}
                or reservation is None
            ):
                raise ValueError("workspace resize accounting facts unavailable")
            request = operation.fields.get("request_json")
            if (
                not isinstance(request, Mapping)
                or request.get("storage_reservation_id") != storage_reservation_id
                or reservation.fields.get("storage_reservation_id")
                != storage_reservation_id
            ):
                raise ValueError("workspace resize accounting binding differs")
            current_allocation_id = reservation.fields.get("storage_allocation_id")
            if current_allocation_id != storage_allocation_id:
                reservations.update(
                    reservation.key,
                    UpdateRecord({
                        "storage_allocation_id": storage_allocation_id,
                    }),
                    expected_version=_version(reservation, "reservation"),
                )
            result_json = operation.fields.get("result_json")
            if not isinstance(result_json, Mapping):
                raise ValueError("workspace resize operation result is invalid")
            if (
                operation.fields.get("state") != "succeeded"
                or result_json.get("storage_allocation_id") != storage_allocation_id
            ):
                operation = operations.update(
                    operation.key,
                    UpdateRecord({
                        "state": "succeeded",
                        "result_json": {
                            **dict(result_json),
                            "storage_reservation_id": storage_reservation_id,
                            "storage_allocation_id": storage_allocation_id,
                        },
                        "completed_at": now,
                    }),
                    expected_version=_version(operation, "operation"),
                )
            if result_json.get("storage_status") != "over_limit":
                governance = transaction.repository(
                    "WorkspaceStorageGovernanceTask"
                )
                page = governance.list(DataQuery(
                    filters=(
                        DataFilter("workspace_id", "eq", workspace_id),
                        DataFilter(
                            "state",
                            "in",
                            ("pending", "notified", "stopping", "failed"),
                        ),
                    ),
                    ordering=(DataSort("id"),),
                    page=1,
                    page_size=500,
                ))
                tasks = _records(page, maximum=500)
                if page.total != len(tasks):
                    raise ValueError("workspace storage governance query invalid")
                for task in tasks:
                    governance.update(
                        task.key,
                        UpdateRecord({
                            "state": "resolved",
                            "resolved_at": now,
                            "last_error": "",
                        }),
                        expected_version=_version(task, "storage governance"),
                    )
            return _record(operation)

    def rollback_resize_accounting(
        self,
        *,
        workspace_id: str,
        idempotency_key: str,
        storage_reservation_id: str,
        now: datetime,
        error_message: str,
    ) -> None:
        with self.__data.transaction() as transaction:
            operations = transaction.repository("WorkspaceOperation")
            operation = _one(
                operations,
                DataFilter("idempotency_key", "eq", idempotency_key),
            )
            workspaces = transaction.repository("Workspace")
            workspace = workspaces.get(key=RecordKey(workspace_id))
            reservations = transaction.repository("WorkspaceReservation")
            reservation = _one(
                reservations,
                DataFilter("workspace_id", "eq", workspace_id),
            )
            if operation is None or workspace is None or reservation is None:
                raise ValueError("workspace resize rollback facts unavailable")
            request = operation.fields.get("request_json")
            if (
                operation.fields.get("kind") != "resize"
                or operation.fields.get("state") not in {"pending", "succeeded"}
                or not isinstance(request, Mapping)
                or request.get("storage_reservation_id") != storage_reservation_id
                or reservation.fields.get("storage_reservation_id")
                != storage_reservation_id
            ):
                raise ValueError("workspace resize rollback binding differs")
            previous_disk_bytes = request.get("previous_disk_bytes")
            previous_disk_inodes = request.get("previous_disk_inodes")
            if (
                type(previous_disk_bytes) is not int
                or previous_disk_bytes < 1
                or type(previous_disk_inodes) is not int
                or previous_disk_inodes < 1
            ):
                raise ValueError("workspace resize rollback limits are invalid")
            workspaces.update(
                workspace.key,
                UpdateRecord({
                    "storage_status": request.get("previous_storage_status"),
                    "storage_over_limit_since": request.get(
                        "previous_storage_over_limit_since"
                    ),
                }),
                expected_version=_version(workspace, "workspace"),
            )
            reservations.update(
                reservation.key,
                UpdateRecord({
                    "disk_bytes": previous_disk_bytes,
                    "disk_inodes": previous_disk_inodes,
                    "storage_reservation_id": request.get(
                        "previous_storage_reservation_id"
                    ),
                    "storage_allocation_id": request.get(
                        "previous_storage_allocation_id"
                    ),
                }),
                expected_version=_version(reservation, "reservation"),
            )
            operations.update(
                operation.key,
                UpdateRecord({
                    "state": "failed",
                    "error_code": "storage_accounting_commit_failed",
                    "error_message": str(error_message)[:500],
                    "completed_at": now,
                }),
                expected_version=_version(operation, "operation"),
            )

    def update_policy(
        self,
        *,
        workspace_id: str,
        project_id: str,
        actor_user_id: int,
        expected_version: int,
        idempotency_key: str,
        idle_timeout_seconds: int,
        max_runtime_seconds: int,
        reason: str,
        now: datetime,
    ) -> tuple[dict[str, object], bool]:
        with self.__data.transaction() as transaction:
            operations = transaction.repository("WorkspaceOperation")
            existing = _one(
                operations, DataFilter("idempotency_key", "eq", idempotency_key)
            )
            workspaces = transaction.repository("Workspace")
            if existing is not None:
                if existing.fields.get("workspace_id") != workspace_id or existing.fields.get("kind") != "policy_update":
                    raise ValueError("idempotency key conflicts")
                request = existing.fields.get("request_json")
                if (
                    not isinstance(request, Mapping)
                    or request.get("idle_timeout_seconds") != idle_timeout_seconds
                    or request.get("max_runtime_seconds") != max_runtime_seconds
                    or request.get("reason") != reason
                ):
                    raise ValueError("idempotency key conflicts")
                workspace = workspaces.get(key=RecordKey(workspace_id))
                if workspace is None:
                    raise ValueError("workspace policy facts unavailable")
                return {"workspace": _record(workspace), "operation": _record(existing)}, True
            workspace = workspaces.get(key=RecordKey(workspace_id))
            if (
                workspace is None
                or workspace.fields.get("project_id") != project_id
                or workspace.fields.get("deleted_at") is not None
            ):
                raise LookupError("workspace not found")
            state = workspace.fields.get("state")
            if state not in _POLICY_ALLOWED_STATES:
                raise ValueError("workspace state does not accept policy update")
            if _version(workspace, "workspace") != expected_version:
                raise ValueError("workspace version differs")
            previous_idle = workspace.fields.get("idle_timeout_seconds")
            previous_max = workspace.fields.get("max_runtime_seconds")
            if type(previous_idle) is not int or type(previous_max) is not int:
                raise ValueError("workspace policy facts invalid")
            if idle_timeout_seconds == previous_idle and max_runtime_seconds == previous_max:
                raise TypeError("at least one workspace policy limit must change")
            changes: dict[str, object] = {
                "idle_timeout_seconds": idle_timeout_seconds,
                "max_runtime_seconds": max_runtime_seconds,
            }
            idle_deadline: datetime | None = None
            max_run_deadline: datetime | None = None
            if state in {"running", "idle"}:
                idle_base = parse_datetime_value(
                    workspace.fields.get("last_activity_at")
                ) or now
                max_base = parse_datetime_value(
                    workspace.fields.get("last_started_at")
                ) or now
                idle_deadline = idle_base + timedelta(seconds=idle_timeout_seconds)
                max_run_deadline = max_base + timedelta(seconds=max_runtime_seconds)
                changes["idle_deadline"] = idle_deadline
                changes["max_run_deadline"] = max_run_deadline
            workspace = workspaces.update(
                workspace.key,
                UpdateRecord(changes),
                expected_version=expected_version,
            )
            operation = operations.create(CreateRecord({
                "workspace_id": workspace_id,
                "actor_user_id": actor_user_id,
                "kind": "policy_update",
                "state": "succeeded",
                "expected_workspace_version": expected_version,
                "request_json": {
                    "previous_idle_timeout_seconds": previous_idle,
                    "previous_max_runtime_seconds": previous_max,
                    "idle_timeout_seconds": idle_timeout_seconds,
                    "max_runtime_seconds": max_runtime_seconds,
                    "reason": reason,
                },
                "result_json": {
                    "idle_timeout_seconds": idle_timeout_seconds,
                    "max_runtime_seconds": max_runtime_seconds,
                    "idle_deadline": idle_deadline.isoformat() if idle_deadline else None,
                    "max_run_deadline": max_run_deadline.isoformat() if max_run_deadline else None,
                    "reason": reason,
                },
                "error_code": "",
                "error_message": "",
                "attempts": 0,
                "started_at": now,
                "completed_at": now,
            }), idempotency_key=idempotency_key)
            return {"workspace": _record(workspace), "operation": _record(operation)}, False

    def report_activity(
        self,
        *,
        workspace_id: str,
        project_id: str,
        owner_user_id: int,
        now: datetime,
    ) -> dict[str, object]:
        with self.__data.transaction() as transaction:
            workspaces = transaction.repository("Workspace")
            row = workspaces.get(key=RecordKey(workspace_id))
            if row is None or row.fields.get("project_id") != project_id or row.fields.get("deleted_at") is not None:
                raise LookupError("workspace not found")
            if row.fields.get("owner_user_id") != owner_user_id:
                raise PermissionError("only the workspace owner may report activity")
            state = row.fields.get("state")
            if state not in {"running", "idle"}:
                raise ValueError("workspace does not accept activity")
            maximum_raw = row.fields.get("max_run_deadline")
            if maximum_raw is not None:
                maximum = parse_datetime_value(maximum_raw)
                if maximum is None:
                    raise ValueError("workspace maximum runtime invalid")
                if maximum <= now:
                    raise ValueError("workspace maximum runtime has elapsed")
            idle_timeout = row.fields.get("idle_timeout_seconds")
            if type(idle_timeout) is not int or idle_timeout < 1:
                raise ValueError("workspace idle timeout invalid")
            changes: dict[str, object] = {
                "last_activity_at": now,
                "idle_deadline": now + timedelta(seconds=idle_timeout),
            }
            if state == "idle":
                # Real activity begins a new idle episode. Do not resend an
                # imminent maximum-runtime notice every time the user types.
                if maximum_raw is None or maximum > now + timedelta(seconds=120):
                    changes["stop_notice_sent_at"] = None
                try:
                    changes["state"] = transition_workspace("idle", "running")
                except InvalidStateTransition as exc:
                    raise ValueError("workspace state rejects activity") from exc
            updated = workspaces.update(
                row.key, UpdateRecord(changes), expected_version=_version(row, "workspace")
            )
            return _record(updated)


__all__ = ["WorkspaceAccessRepository"]
