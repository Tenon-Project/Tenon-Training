from __future__ import annotations

from datetime import datetime, timedelta
from typing import Mapping
from uuid import UUID

from src.plugin_sdk.data import (
    CreateRecord,
    DataClient,
    DataFilter,
    DataPredicate,
    NamedQueryRequest,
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
# The host's declared-data gateway accepts at most 200 values per IN filter.
_FILTER_CHUNK = 200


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

    def private_editor_create_identity(self, *, project_id: str, owner_user_id: int,
                                       repository_id: str) -> tuple[str, str]:
        from .private_editor_lineage import private_editor_create_identity

        key, name, _ = private_editor_create_identity(self.__data, project_id=project_id,
            owner_user_id=owner_user_id, repository_id=repository_id)
        return key, name

    def count_workspaces(self, *, project_id: str, owner_user_id: int) -> int:
        """统计某 (project, user) 的全部工作区（含墓碑），仅供统计。

        历史墓碑清理可能令数量回退，因此不得用于生成生命周期幂等键。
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

    def list_running_slot_workspaces(self, *, owner_user_id: int) -> tuple[dict[str, object], ...]:
        from .lifecycle import _RUNNING_SLOT_STATES
        if type(owner_user_id) is not int or owner_user_id < 1:
            raise ValueError("workspace owner is invalid")
        result = []
        with self.__data.transaction() as transaction:
            number = 1
            total = None
            while True:
                page = transaction.repository("Workspace").list(DataQuery(
                    filters=(DataFilter("owner_user_id", "eq", owner_user_id),
                             DataFilter("deleted_at", "is_null", True),
                             DataFilter("state", "in", (*_RUNNING_SLOT_STATES, "failed"))),
                    ordering=(DataSort("id"),), page=number, page_size=100,
                ))
                if type(page) is not PageDTO or not 0 <= page.total <= 10000 or (total is not None and total != page.total):
                    raise ValueError("workspace slot set changed")
                total = page.total
                if len(page.records) != min(100, max(0, total - (number - 1) * 100)):
                    raise ValueError("workspace slot set incomplete")
                rows = [_record(row) for row in page.records]
                if any(row.get("owner_user_id") != owner_user_id for row in rows):
                    raise ValueError("workspace slot owner differs")
                pending = pending_runtime_workspace_ids(transaction,
                    tuple(str(row["id"]) for row in rows if row.get("state") == "failed"))
                result.extend(row for row in rows if row.get("state") in _RUNNING_SLOT_STATES or row["id"] in pending)
                if number * 100 >= total:
                    break
                number += 1
        return tuple(result)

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
        return self._workspace_rows(workspaces)

    def list_workspaces_for_projects(
        self,
        *,
        project_ids: tuple[str, ...],
        owner_user_id: int | None,
        include_runtime_bindings: bool = True,
    ) -> tuple[dict[str, object], ...]:
        """Batch authorized project scope, retaining the 500 rows/project limit."""
        if (type(project_ids) is not tuple
                or any(type(value) is not str or str(UUID(value)) != value for value in project_ids)
                or len(set(project_ids)) != len(project_ids)
                or (owner_user_id is not None and (type(owner_user_id) is not int or owner_user_id <= 0))):
            raise ValueError("workspace project scope is invalid")
        if not project_ids:
            return ()
        result: list[dict[str, object]] = []
        for offset in range(0, len(project_ids), _FILTER_CHUNK):
            project_chunk = project_ids[offset:offset + _FILTER_CHUNK]
            filters = [
                DataFilter("project_id", "in", project_chunk),
                DataFilter("deleted_at", "is_null", True),
            ]
            if owner_user_id is not None:
                filters.append(DataFilter("owner_user_id", "eq", owner_user_id))
            page_number = 1
            counts: dict[str, int] = {}
            total = None
            max_rows = 500 * len(project_chunk)
            workspace_repository = self.__data.repository("Workspace")
            while True:
                page = workspace_repository.list(DataQuery(
                    filters=tuple(filters), ordering=(DataSort("id"),),
                    page=page_number, page_size=500,
                ))
                rows = _records(page, maximum=max_rows)
                if (page.page != page_number or page.page_size != 500
                        or (total is not None and page.total != total)
                        or len(rows) != min(500, max(0, page.total - (page_number - 1) * 500))):
                    raise ValueError("workspace project catalog changed or incomplete")
                total = page.total
                for row in rows:
                    project_id = row.fields.get("project_id")
                    if (project_id not in project_chunk
                            or row.fields.get("deleted_at") is not None
                            or (owner_user_id is not None and row.fields.get("owner_user_id") != owner_user_id)):
                        raise ValueError("workspace project scope is invalid")
                    counts[project_id] = counts.get(project_id, 0) + 1
                    if counts[project_id] > 500:
                        raise ValueError("workspace project row limit exceeded")
                result.extend(self._workspace_rows(rows, include_runtime_bindings=include_runtime_bindings))
                if page_number * 500 >= total:
                    break
                page_number += 1
        return tuple(result)

    def _workspace_rows(
        self,
        workspaces: tuple[RecordDTO, ...],
        *,
        include_runtime_bindings: bool = True,
    ) -> tuple[dict[str, object], ...]:
        ids = tuple(str(item.key.id) for item in workspaces)
        reservations: list[RecordDTO] = []
        bindings: list[RecordDTO] = []
        for offset in range(0, len(ids), _FILTER_CHUNK):
            chunk = ids[offset:offset + _FILTER_CHUNK]
            reservations.extend(_records(
                self.__data.repository("WorkspaceReservation").list(DataQuery(
                    filters=(DataFilter("workspace_id", "in", chunk),),
                    ordering=(DataSort("id"),), page=1, page_size=500,
                )),
                maximum=500,
            ))
            if include_runtime_bindings:
                bindings.extend(_records(
                    self.__data.repository("WorkspaceRuntimeBinding").list(DataQuery(
                        filters=(DataFilter("workspace_id", "in", chunk),),
                        ordering=(DataSort("id"),), page=1, page_size=500,
                    )),
                    maximum=500,
                ))
        quota_by_workspace: dict[str, tuple[object, object, int | None, int | None]] = {}
        for item in reservations:
            wid = str(item.fields.get("workspace_id"))
            raw_cpu = item.fields.get("cpu_millicores")
            raw_mem = item.fields.get("memory_bytes")
            cpu = raw_cpu if type(raw_cpu) is int and raw_cpu > 0 else None
            mem = raw_mem if type(raw_mem) is int and raw_mem > 0 else None
            quota_by_workspace[wid] = (
                item.fields.get("disk_bytes"),
                item.fields.get("disk_inodes"),
                cpu,
                mem,
            )
        binding_by_workspace = {
            str(item.fields.get("workspace_id")): item.fields
            for item in bindings
        }
        result = []
        for item in workspaces:
            record = _record(item)
            quota, inode_quota, cpu_limit, mem_limit = quota_by_workspace.get(record["id"], (0, 0, None, None))
            if (
                type(quota) is not int
                or quota < 0
                or type(inode_quota) is not int
                or inode_quota < 0
            ):
                raise ValueError("workspace disk quota 响应无效")
            record["disk_quota_bytes"] = quota
            record["disk_quota_inodes"] = inode_quota
            record["reservation_cpu_millicores"] = cpu_limit
            record["reservation_memory_bytes"] = mem_limit
            binding = binding_by_workspace.get(record["id"]) if include_runtime_bindings else None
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
        reservations = []
        for offset in range(0, len(workspace_ids), _FILTER_CHUNK):
            reservations.extend(_records(
                self.__data.repository("WorkspaceReservation").list(DataQuery(
                    filters=(DataFilter("workspace_id", "in", workspace_ids[offset:offset + _FILTER_CHUNK]),),
                    ordering=(DataSort("id"),), page=1, page_size=500,
                )),
                maximum=500,
            ))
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
        # 预先批量拉取非签名模板的 WorkspaceEnvTarget，消除按模板 N+1 查询
        unsigned_ids = tuple(
            str(row.key.id)
            for row in rows
            if isinstance(row.fields.get("signature_ref"), str)
            and not row.fields.get("signature_ref", "").startswith(RUNTIME_RELEASE_SIGNATURE_REF_PREFIX)
        )
        env_targets_by_key: dict[tuple[str, str], str] = {}
        env_repo = None
        if unsigned_ids:
            from .environment import EnvironmentRepository

            env_repo = EnvironmentRepository(self.__data)
            for offset in range(0, len(unsigned_ids), _FILTER_CHUNK):
                chunk = unsigned_ids[offset:offset + _FILTER_CHUNK]
                target_repository = self.__data.repository("WorkspaceEnvTarget")
                # WorkspaceEnvTarget declares a 100-row page limit. Bound the
                # history scan; unresolved targets use the exact lookup below.
                for page_number in range(1, 6):
                    page = target_repository.list(DataQuery(
                        filters=(DataFilter("artifact_id", "in", chunk),),
                        ordering=(DataSort("id"),),
                        page=page_number,
                        page_size=100,
                    ))
                    if (type(page) is not PageDTO or page.page != page_number
                            or page.page_size != 100 or page.total < len(page.records)
                            or len(page.records) != min(100, max(0, page.total - (page_number - 1) * 100))):
                        raise ValueError("workspace environment target page is invalid")
                    for tr in page.records:
                        artifact_id = str(tr.fields.get("artifact_id") or "")
                        if artifact_id not in chunk:
                            raise ValueError("workspace environment target scope is invalid")
                        key = (artifact_id, str(tr.fields.get("arch") or ""))
                        if key not in env_targets_by_key and tr.fields.get("source_revision_id"):
                            env_targets_by_key[key] = str(tr.fields["source_revision_id"])
                    if page_number * 100 >= page.total:
                        break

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
                if signature_ref or len(architectures) != 1 or env_repo is None:
                    raise ValueError("runtime template provenance 响应无效")
                source_rev = env_targets_by_key.get((str(row.key.id), architectures[0]))
                if source_rev is not None:
                    from .environment import EnvironmentTarget

                    digest = env_repo._target_digest(
                        self.__data,
                        EnvironmentTarget(architectures[0], str(row.key.id), source_rev),
                    )
                else:
                    digest = env_repo.artifact_digest(str(row.key.id), architectures[0])
                if digest != fields.get("image_digest"):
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
        """只有系统恢复停止与同代计量已发布时，才允许自动打开原会话。"""
        usage = self.current_recovery_restart_usage(workspace_id=workspace_id, project_id=project_id,
            owner_user_id=owner_user_id, expected_version=expected_version)
        return usage is not None and usage["delivered"] is True

    def current_recovery_restart_usage(self, *, workspace_id: str, project_id: str,
                                       owner_user_id: int, expected_version: int) -> dict[str, object] | None:
        """仅返回同会话恢复停止的精确计量/outbox 身份；内部使用，不向编辑器暴露。"""
        from .lifecycle import _stop_binding_identity, _stop_reservation_digest

        with self.__data.transaction() as transaction:
            workspaces = transaction.repository("Workspace")
            row = workspaces.get(key=RecordKey(workspace_id))
            if (row is None or row.version != expected_version
                    or row.fields.get("project_id") != project_id
                    or row.fields.get("owner_user_id") != owner_user_id
                    or row.fields.get("state") != "stopped"
                    or row.fields.get("desired_state") != "stopped"
                    or row.fields.get("deleted_at") is not None
                    or row.fields.get("storage_recovery_mode") is not False):
                return None
            operations = transaction.repository("WorkspaceOperation")
            lifecycle = (DataFilter("workspace_id", "eq", workspace_id),
                         DataFilter("kind", "in", ("create", "start", "stop", "delete")))
            page = operations.list(DataQuery(filters=lifecycle, ordering=(DataSort("created_at", "desc"),
                                   DataSort("id", "desc")), page_size=1))
            if type(page) is not PageDTO or len(page.records) != min(page.total, 1):
                raise ValueError("workspace recovery lifecycle query is invalid")
            if not page.records:
                return None
            stop = page.records[0]
            fields = stop.fields
            request = fields.get("request_json")
            if (fields.get("kind") != "stop" or fields.get("state") != "succeeded"
                    or fields.get("actor_user_id") != 0
                    or not isinstance(request, Mapping) or request.get("reason") != "storage_recovery_ready"):
                return None
            lineage = fields.get("expected_workspace_version")
            if type(lineage) is not int or lineage < 1:
                return None
            newer = operations.list(DataQuery(filters=(*lifecycle, DataFilter("expected_workspace_version", "gt", lineage)),
                                               page_size=1, select=("kind",)))
            if type(newer) is not PageDTO or len(newer.records) != min(newer.total, 1) or newer.records:
                return None

            # 已成功停止的租约不可再从当前 binding 读取明文 lease_id；使用当时保存的
            # stop_fence 与仍保留的同一 placement identity 证明 lineage。缺失旧凭据时
            # 只允许用户显式打开，而不是猜测其恢复会话。
            fence = request.get("stop_fence")
            binding = _one(transaction.repository("WorkspaceRuntimeBinding"), DataFilter("workspace_id", "eq", workspace_id))
            if (not isinstance(fence, Mapping) or type(fence.get("schema")) is not int or fence["schema"] != 1
                    or type(fence.get("lease")) is not str or len(fence["lease"]) != 64
                    or any(char not in "0123456789abcdef" for char in fence["lease"])
                    or binding is None or binding.fields.get("runtime_state") != "released"
                    or binding.fields.get("lease_id") is not None or binding.fields.get("runtime_operation_id") is not None
                    or binding.fields.get("pool_id") != row.fields.get("runtime_pool_id")
                    or not binding.fields.get("placement_id")
                    or type(binding.fields.get("placement_version")) is not int or binding.fields["placement_version"] < 1
                    or fence.get("binding_identity") != _stop_binding_identity(str(binding.key.id), binding.fields)):
                return None

            start_page = operations.list(DataQuery(filters=(DataFilter("workspace_id", "eq", workspace_id),
                DataFilter("kind", "eq", "start")), ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")), page_size=1))
            if type(start_page) is not PageDTO or len(start_page.records) != min(start_page.total, 1):
                raise ValueError("workspace recovery start query is invalid")
            if not start_page.records:
                return None
            start = start_page.records[0].fields
            start_request = start.get("request_json")
            start_lineage = start.get("expected_workspace_version")
            started_at = parse_datetime_value(start.get("started_at"))
            completed_at = parse_datetime_value(start.get("completed_at"))
            if (start.get("state") != "succeeded" or type(start_lineage) is not int or not 0 < start_lineage < lineage
                    or not isinstance(start_request, Mapping) or start_request.get("storage_recovery") is not True
                    or started_at is None or completed_at is None or started_at > completed_at
                    or completed_at != parse_datetime_value(row.fields.get("last_started_at"))):
                return None

            generation = row.fields.get("storage_usage_generation")
            reserved = _one(transaction.repository("WorkspaceReservation"), DataFilter("workspace_id", "eq", workspace_id))
            if (type(generation) is not int or generation < 1 or reserved is None
                    or reserved.fields.get("state") != "released"
                    # 停止时的 reservation 不因释放状态更新而改变其稳定身份。绑定
                    # 对应的恢复 start，拒绝随后被替换的 reservation 或缺失凭据的旧记录。
                    or reserved.fields.get("operation_id") != str(start_page.records[0].key.id)
                    or fence.get("reservation") != _stop_reservation_digest(reserved)
                    or type(reserved.fields.get("storage_allocation_id")) is not str
                    or not reserved.fields["storage_allocation_id"]):
                return None
            usage = _one(transaction.repository("WorkspaceStorageUsage"),
                         DataFilter("workspace_id", "eq", workspace_id), DataFilter("generation", "eq", generation))
            outbox = _one(transaction.repository("WorkspaceStorageAccountingOutbox"),
                          DataFilter("workspace_id", "eq", workspace_id), DataFilter("event_kind", "eq", "usage_publish"),
                          DataFilter("generation", "eq", generation))
            measured_at = parse_datetime_value(row.fields.get("storage_measured_at"))
            values = {"logical_bytes": row.fields.get("storage_logical_bytes"),
                      "physical_bytes": row.fields.get("storage_physical_bytes"),
                      "inodes": row.fields.get("storage_inodes")}
            if (usage is None or outbox is None or measured_at is None
                    or usage.fields.get("source") != "runtime_agent"
                    or parse_datetime_value(usage.fields.get("measured_at")) != measured_at
                    # 首次计量可能在 start 完成前写入；以同一数据库的创建/开始时间
                    # 证明它不是上一代运行时残留的旧计量。
                    or (usage_created := parse_datetime_value(usage.fields.get("created_at"))) is None
                    or usage_created < started_at
                    or any(type(value) is not int or value < 0 or usage.fields.get(name) != value
                           for name, value in values.items())):
                return None
            key = f"workspace-storage-publish:{workspace_id}:{generation}"
            payload = outbox.fields.get("payload_json")
            expected_payload = {
                "owner_plugin_id": "training-workspace", "project_id": project_id,
                "user_id": owner_user_id, "workspace_id": workspace_id, "resource_kind": "workspace_volume",
                "allocation_id": reserved.fields["storage_allocation_id"], "generation": generation,
                **values, "accounting_complete": True, "idempotency_key": key,
            }
            if (outbox.fields.get("idempotency_key") != key
                    or not isinstance(payload, Mapping) or set(payload) != {*expected_payload, "measured_at"}
                    or payload.get("accounting_complete") is not True
                    or type(payload.get("generation")) is not int or type(payload.get("user_id")) is not int
                    or any(type(payload.get(name)) is not int for name in values)
                    or any(payload.get(name) != value for name, value in expected_payload.items())
                    or parse_datetime_value(payload.get("measured_at")) != measured_at
                    or type(outbox.version) is not int or outbox.version < 1):
                return None
            outbox_state = outbox.fields.get("state")
            delivered_at = parse_datetime_value(outbox.fields.get("delivered_at"))
            created_at = parse_datetime_value(outbox.fields.get("created_at"))
            if (outbox_state not in {"pending", "processing", "failed", "delivered"}
                    or created_at is None or created_at < usage_created
                    or (outbox_state == "delivered" and (delivered_at is None or delivered_at < created_at))
                    or (outbox_state != "delivered" and delivered_at is not None)):
                return None
            current = workspaces.get(key=RecordKey(workspace_id))
            if current is None or current.version != row.version:
                return None
            return {
                "workspace_id": workspace_id, "stop_operation_id": str(stop.key.id),
                "placement_version": binding.fields["placement_version"], "generation": generation,
                "outbox_id": str(outbox.key.id), "outbox_version": outbox.version,
                "outbox_state": outbox_state, "delivered": outbox_state == "delivered",
            }

    def create_operation_state(self, workspace_id: str) -> str | None:
        """Return the terminal creation fact without leaking operation details."""
        operation = _one(
            self.__data.repository("WorkspaceOperation"),
            DataFilter("workspace_id", "eq", workspace_id),
            DataFilter("kind", "eq", "create"),
        )
        return str(operation.fields["state"]) if operation is not None else None

    def traffic_by_workspace(
        self, pairs: tuple[tuple[str, str], ...], *, detailed: bool = False,
    ) -> dict[tuple[str, str], dict[str, int]]:
        names = ("ingress_bytes", "egress_bytes", "peak_connections")
        if detailed:
            names += (
                "window_count", "active_milliseconds", "rate_limit_events",
                "backpressure_milliseconds", "abnormal_disconnects", "estimated_cost_microunits",
            )
        repository = self.__data.repository("WorkspaceTrafficUsage")
        result = {}
        for offset in range(0, len(pairs), 25):
            batch = pairs[offset:offset + 25]
            totals = {pair: dict.fromkeys(names, 0) for pair in batch}
            predicate = DataPredicate.any_of(*(
                DataPredicate.all_of(
                    DataFilter("workspace_id", "eq", workspace_id),
                    DataFilter("project_id", "eq", project_id),
                )
                for workspace_id, project_id in batch
            ))
            page = repository.query_grouped(tuple(
                NamedQueryRequest("traffic_" + name, filters=predicate) for name in names
            ))
            rows = _records(page, maximum=len(totals))
            if page.total != len(rows):
                raise ValueError("traffic summary 分组不完整")
            seen = set()
            for row in rows:
                pair = (row.fields.get("workspace_id"), row.fields.get("project_id"))
                if pair not in totals or pair in seen:
                    raise ValueError("traffic summary 分组无效")
                seen.add(pair)
                for name in names:
                    value = row.fields.get("traffic_" + name)
                    if type(value) is not int or value < 0:
                        raise ValueError("traffic summary 数值无效")
                    totals[pair][name] = value
            result.update(totals)
        return result

    def traffic_summary(self, *, workspace_id: str, project_id: str) -> dict[str, int]:
        pair = (workspace_id, project_id)
        return self.traffic_by_workspace((pair,), detailed=True)[pair]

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
