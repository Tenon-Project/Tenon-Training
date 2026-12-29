"""工作区维护仓储：恢复点清理、运行时绑定对账、任务重试与空闲/过期状态流转。"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Mapping
from uuid import UUID

from src.plugin_sdk.data import (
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
from src.plugin_sdk.errors import PluginConflictError

from ..state import InvalidStateTransition, transition_workspace
from .lifecycle import WorkspaceLifecycleRepository, _stop_fence_matches


def _record(value: RecordDTO) -> dict[str, object]:
    """将 RecordDTO 转为字典（含 id 与版本字段），校验无关联字段。"""
    if type(value) is not RecordDTO or value.relations:
        raise ValueError("workspace maintenance 响应无效")
    result = dict(value.fields)
    result["id"] = str(value.key.id)
    if value.version is not None:
        result["sync_version" if "sync_version" in value.fields else "version"] = value.version
    return result


def _version(value: RecordDTO, field: str, *, minimum: int = 1) -> int:
    """校验并返回记录版本号（须不小于 minimum）。"""
    if type(value.version) is not int or value.version < minimum:
        raise ValueError(f"{field} version 无效")
    return value.version


def _datetime(value: object, field: str) -> datetime:
    """解析时间字段，无效时抛异常。"""
    parsed = parse_datetime_value(value)
    if parsed is None:
        raise ValueError(f"workspace {field} invalid")
    return parsed


def _one(repository, *filters: DataFilter) -> RecordDTO | None:
    """查询唯一记录，响应无效抛异常，不存在返回 None。"""
    page = repository.list(DataQuery(
        filters=tuple(filters), ordering=(DataSort("id"),), page=1, page_size=1,
    ))
    if type(page) is not PageDTO or page.total != len(page.records) or page.total > 1:
        raise ValueError("workspace maintenance 单项响应无效")
    return page.records[0] if page.records else None


def _bounded_list(repository, *, filters=(), ordering=(DataSort("id"),), limit: int) -> tuple[RecordDTO, ...]:
    """查询有界限的行列表（最多两页，按 limit 截断）。"""
    if limit <= 0:
        return ()
    page_size = min(limit, 500)
    rows: list[RecordDTO] = []
    for page_number in (1, 2):
        page = repository.list(DataQuery(
            filters=tuple(filters), ordering=tuple(ordering), page=page_number, page_size=page_size,
        ))
        if type(page) is not PageDTO or len(page.records) > page_size:
            raise ValueError("workspace maintenance 查询超出上限")
        rows.extend(page.records)
        if len(rows) >= min(page.total, limit):
            break
    return tuple(rows[:limit])


class WorkspaceMaintenanceRepository:
    """工作区维护仓储：恢复点清理、运行时绑定对账、任务重试与空闲/过期状态流转。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """初始化仓储：校验并注入数据客户端。"""
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    def cleanup_candidates(self, *, cutoff: datetime, keep_versions: int, limit: int) -> tuple[str, ...]:
        """查询恢复点清理候选（清理中优先，其次超出保留版本数的已应用点）。"""
        repository = self.__data.repository("WorkspaceRecoveryPoint")
        deleting = _bounded_list(
            repository,
            filters=(
                DataFilter("state", "eq", "deleting"),
                DataFilter("deleted_at", "is_null", True),
                DataFilter("recovery_ref", "is_null", False),
            ),
            ordering=(DataSort("updated_at"), DataSort("id")),
            limit=limit,
        )
        result = [str(row.key.id) for row in deleting]
        if len(result) >= limit:
            return tuple(result)
        applied = _bounded_list(
            repository,
            filters=(
                DataFilter("state", "eq", "applied"),
                DataFilter("applied_at", "is_null", False),
                DataFilter("applied_at", "lte", cutoff),
                DataFilter("deleted_at", "is_null", True),
                DataFilter("recovery_ref", "is_null", False),
            ),
            ordering=(DataSort("workspace_id"), DataSort("applied_at", "desc"), DataSort("created_at", "desc"), DataSort("id", "desc")),
            limit=1000,
        )
        grouped: dict[str, list[RecordDTO]] = {}
        for row in applied:
            grouped.setdefault(str(row.fields.get("workspace_id")), []).append(row)
        for workspace_id in sorted(grouped):
            for row in grouped[workspace_id][keep_versions:]:
                result.append(str(row.key.id))
                if len(result) >= limit:
                    return tuple(result)
        return tuple(result)

    def begin_cleanup(
        self, *, recovery_id: str, cutoff: datetime, keep_versions: int
    ) -> dict[str, object] | None:
        """开始清理单个恢复点：校验保留限额并递增尝试数，返回清理请求。"""
        with self.__data.transaction() as transaction:
            repository = transaction.repository("WorkspaceRecoveryPoint")
            row = repository.get(key=RecordKey(recovery_id))
            if (
                row is None
                or row.fields.get("deleted_at") is not None
                or row.fields.get("recovery_ref") is None
            ):
                return None
            if row.fields.get("state") == "applied":
                applied_at = row.fields.get("applied_at")
                if applied_at is None or _datetime(applied_at, "applied_at") > cutoff:
                    return None
                protected = _bounded_list(
                    repository,
                    filters=(
                        DataFilter("workspace_id", "eq", row.fields.get("workspace_id")),
                        DataFilter("state", "eq", "applied"),
                        DataFilter("deleted_at", "is_null", True),
                    ),
                    ordering=(DataSort("applied_at", "desc"), DataSort("created_at", "desc"), DataSort("id", "desc")),
                    limit=keep_versions,
                )
                if any(item.key == row.key for item in protected):
                    return None
            elif row.fields.get("state") != "deleting":
                return None
            attempts = row.fields.get("cleanup_attempts")
            if type(attempts) is not int or attempts < 0:
                raise ValueError("recovery cleanup attempts invalid")
            updated = repository.update(
                row.key,
                UpdateRecord({
                    "state": "deleting", "cleanup_attempts": attempts + 1,
                    "error_code": "", "error_message": "",
                }),
                expected_version=_version(row, "recovery point"),
            )
            fields = updated.fields
            return {
                "recovery_id": str(updated.key.id),
                "expected_version": _version(updated, "recovery point"),
                "request": {
                    "schema_version": 1,
                    "workspace_id": str(fields.get("workspace_id")),
                    "volume_ref": str(fields.get("volume_ref")),
                    "recovery_ref": str(fields.get("recovery_ref")),
                    "source_template_id": str(fields.get("source_template_id")),
                    "target_template_id": str(fields.get("target_template_id")),
                    "idempotency_key": str(fields.get("idempotency_key")),
                },
            }

    def finish_cleanup(
        self, *, recovery_id: str, expected_version: int, now: datetime, succeeded: bool
    ) -> bool:
        """落定恢复点清理结果：成功标记删除，失败记录错误码。"""
        with self.__data.transaction() as transaction:
            repository = transaction.repository("WorkspaceRecoveryPoint")
            row = repository.get(key=RecordKey(recovery_id))
            if row is None or row.fields.get("state") != "deleting" or row.fields.get("deleted_at") is not None:
                return False
            if _version(row, "recovery point") != expected_version:
                return False
            changes = (
                {"state": "deleted", "deleted_at": now, "error_code": "", "error_message": ""}
                if succeeded
                else {
                    "error_code": "runtime_recovery_cleanup_failed",
                    "error_message": "Runtime recovery cleanup failed",
                }
            )
            repository.update(row.key, UpdateRecord(changes), expected_version=expected_version)
            return True

    def runtime_binding_candidates(self, *, limit: int) -> tuple[dict[str, object], ...]:
        """查询持有租约且处于活动状态的运行时绑定。"""
        rows = _bounded_list(
            self.__data.repository("WorkspaceRuntimeBinding"),
            filters=(
                DataFilter("lease_id", "is_null", False),
                DataFilter("runtime_state", "in", ("acquiring", "active", "stopping")),
            ),
            ordering=(DataSort("synced_at"), DataSort("id")),
            limit=limit,
        )
        return tuple(_record(row) for row in rows)

    def deploy_key_migration_tasks(
        self, *, limit: int
    ) -> tuple[dict[str, object], ...]:
        """查询部署密钥迁移任务（待吊销或收敛中的 Git 绑定）。"""
        bindings = _bounded_list(
            self.__data.repository("WorkspaceGitBinding"),
            filters=(DataFilter('deploy_key_state', 'eq', 'revoking'),),
            ordering=(DataSort("id"),),
            limit=limit,
        )
        bindings += _bounded_list(
            self.__data.repository('WorkspaceGitBinding'),
            filters=(DataFilter('deploy_key_state', 'in', ('pending', 'active')),),
            ordering=(DataSort('id'),), limit=limit - len(bindings),
        )
        workspaces = self.__data.repository("Workspace")
        operations = self.__data.repository("WorkspaceOperation")
        tasks: list[dict[str, object]] = []
        for binding in bindings:
            if (
                binding.fields.get("deploy_key_state") == "active"
                and str(binding.fields.get("ssh_clone_url") or "").startswith("ssh://")
            ):
                continue
            workspace_id = str(binding.fields.get("workspace_id") or "")
            workspace = workspaces.get(key=RecordKey(workspace_id))
            if (
                workspace is None
                or workspace.fields.get("deleted_at") is not None
                or workspace.fields.get("state") == "provisioning" and binding.fields.get('deploy_key_state') != 'revoking'
                # 删除中（未墓碑）且密钥不在吊销排空期：create 收敛重跑会对已吊销
                # 的密钥重新 ensure 复活绑定行，teardown 归 delete 操作；revoking
                # 排空期的持久化清理仍须派发。
                or workspace.fields.get("desired_state") == "deleted" and binding.fields.get('deploy_key_state') != 'revoking'
            ):
                continue
            filters = [DataFilter('workspace_id', 'eq', workspace_id), DataFilter('kind', 'eq', 'create')]
            if binding.fields.get('deploy_key_state') != 'revoking':
                filters.append(DataFilter('state', 'eq', 'succeeded'))
            operation = _one(operations, *filters)
            if operation is None:
                continue
            tasks.append({
                "operation_id": str(operation.key.id),
                "workspace_id": workspace_id,
                "kind": "create",
                "workspace_version": _version(workspace, "workspace"),
                "binding_version": _version(binding, "Git binding"),
            })
        return tuple(tasks)

    def normalize_failed_workspace_intents(self, *, limit: int) -> int:
        """归一化失败工作区的期望状态（按最近失败操作推断），返回变更数。"""
        workspaces = _bounded_list(
            self.__data.repository("Workspace"),
            filters=(DataFilter("state", "eq", "failed"),),
            ordering=(DataSort("id"),),
            limit=limit,
        )
        changed = 0
        for candidate in workspaces:
            with self.__data.transaction() as transaction:
                workspace_repository = transaction.repository("Workspace")
                workspace = workspace_repository.get(key=candidate.key)
                if workspace is None or workspace.fields.get("state") != "failed":
                    continue
                operations = _bounded_list(
                    transaction.repository("WorkspaceOperation"),
                    filters=(
                        DataFilter("workspace_id", "eq", str(workspace.key.id)),
                        DataFilter("state", "eq", "failed"),
                    ),
                    ordering=(
                        DataSort("updated_at", "desc"),
                        DataSort("id", "desc"),
                    ),
                    limit=1,
                )
                if not operations:
                    continue
                desired_state = {
                    "create": "deleted",
                    "start": "running",
                    "stop": "stopped",
                    "delete": "deleted",
                }.get(operations[0].fields.get("kind"))
                if desired_state is None:
                    # Resize and other auxiliary operations do not define a
                    # Workspace lifecycle intent.  They must not block the
                    # maintenance batch for unrelated failed Workspaces.
                    continue
                if workspace.fields.get("desired_state") == desired_state:
                    continue
                workspace_repository.update(
                    workspace.key,
                    UpdateRecord({"desired_state": desired_state}),
                    expected_version=_version(workspace, "workspace"),
                )
                changed += 1
        return changed

    def bump_deploy_key_migration_version(
        self, *, workspace_id: str, expected_version: int
    ) -> bool:
        """将部署密钥状态回置为 pending 以重试迁移（版本匹配时生效）。"""
        with self.__data.transaction() as transaction:
            binding = _one(
                transaction.repository("WorkspaceGitBinding"),
                DataFilter("workspace_id", "eq", workspace_id),
            )
            if (
                binding is None
                or binding.fields.get("deploy_key_state") not in {"pending", "active"}
                or _version(binding, "Git binding") != expected_version
            ):
                return False
            transaction.repository("WorkspaceGitBinding").update(
                binding.key,
                UpdateRecord({"deploy_key_state": "pending"}),
                expected_version=expected_version,
            )
            return True

    def release_inactive_runtime_binding(
        self,
        *,
        workspace_id: str,
        lease_id: str,
        expected_sync_version: int,
        now: datetime,
    ) -> bool:
        """释放失活运行时绑定：收敛工作区状态、失败操作、释放预留并吊销授权。"""
        with self.__data.transaction() as transaction:
            bindings = transaction.repository("WorkspaceRuntimeBinding")
            binding = _one(bindings, DataFilter("workspace_id", "eq", workspace_id))
            if (
                binding is None
                or _version(binding, "runtime binding") != expected_sync_version
                or binding.fields.get("lease_id") != lease_id
                or binding.fields.get("runtime_state") not in {"acquiring", "active", "stopping"}
            ):
                return False
            workspaces = transaction.repository("Workspace")
            workspace = workspaces.get(key=RecordKey(workspace_id))
            if workspace is None or workspace.fields.get("deleted_at") is not None:
                return False
            operations = transaction.repository('WorkspaceOperation')
            live = operations.list(DataQuery(filters=(DataFilter('workspace_id', 'eq', workspace_id),
                DataFilter('kind', 'in', ('start', 'stop')), DataFilter('state', 'in', ('pending', 'running'))),
                ordering=(DataSort('id'),), page_size=100, select=('kind',)))
            if type(live) is not PageDTO or live.total != len(live.records) or live.total > 100:
                raise ValueError('runtime reconciliation operation set is incomplete')
            operation_id = binding.fields.get('runtime_operation_id')
            if any(row.fields['kind'] == 'stop' or row.key.id != operation_id for row in live.records):
                return False
            reservation_repo = transaction.repository('WorkspaceReservation')
            reservation = _one(reservation_repo, DataFilter('workspace_id', 'eq', workspace_id))
            if reservation is not None and operation_id is not None and reservation.fields.get('operation_id') != operation_id:
                return False
            state = str(workspace.fields.get("state"))
            desired = workspace.fields.get("desired_state")
            # failed 且意图为 stopped（stop 请求失败但运行时已被确认缺席）时收敛到
            # stopped；failed 且意图为 running（start 失败）保持 failed 待显式重试。
            target = "stopped" if state == "stopping" or desired == "stopped" else "failed"
            changes: dict[str, object] = {
                "desired_state": "stopped", "idle_deadline": None,
                "max_run_deadline": None, "runtime_status_at": now,
            }
            if state != target:
                try:
                    changes["state"] = transition_workspace(state, target)
                except InvalidStateTransition:
                    return False
            if target == "stopped":
                changes["stopped_at"] = now
            workspace = workspaces.update(
                workspace.key, UpdateRecord(changes), expected_version=_version(workspace, "workspace")
            )
            if operation_id is not None:
                operations = transaction.repository("WorkspaceOperation")
                operation = operations.get(key=RecordKey(str(operation_id)))
                if (
                    operation is not None
                    and operation.fields.get("workspace_id") == workspace_id
                    and operation.fields.get("state") in {"pending", "running"}
                ):
                    operation_changes: dict[str, object] = {
                        "started_at": operation.fields.get("started_at") or now,
                        "completed_at": now,
                    }
                    operation_changes.update({
                        "state": "failed", "error_code": "runtime_lease_expired",
                        "error_message": "Workspace Runtime lease expired",
                    })
                    operations.update(
                        operation.key, UpdateRecord(operation_changes),
                        expected_version=_version(operation, "operation"),
                    )
            if reservation is not None and reservation.fields.get("released_at") is None:
                reservation_repo.update(
                    reservation.key, UpdateRecord({"state": "released", "released_at": now}),
                    expected_version=_version(reservation, "reservation"),
                )
            bindings.update(
                binding.key,
                UpdateRecord({
                    "lease_id": None, "runtime_operation_id": None,
                    "runtime_state": "released", "synced_at": now,
                }),
                expected_version=expected_sync_version,
            )
            for name in ("WorkspaceCredentialGrant", "WorkspaceCapabilityGrant"):
                repository = transaction.repository(name)
                active = _bounded_list(
                    repository,
                    filters=(
                        DataFilter("workspace_id", "eq", workspace_id),
                        DataFilter('lease_id', 'eq', lease_id),
                        DataFilter("revoked_at", "is_null", True),
                    ),
                    limit=100,
                )
                for grant in active:
                    repository.update(
                        grant.key,
                        UpdateRecord({"revoked_at": now, "revoke_reason": "runtime_lease_expired"}),
                        expected_version=_version(
                            grant,
                            name,
                            minimum=0 if name == "WorkspaceCapabilityGrant" else 1,
                        ),
                    )
            return True

    def image_migration_tasks(self, *, limit: int) -> tuple[dict[str, object], ...]:
        """查询已停止工作区的镜像迁移任务。"""
        bindings = _bounded_list(
            self.__data.repository("WorkspaceImageBinding"),
            filters=(
                DataFilter("state", "in", ("migration_required", "upgrade_failed")),
                DataFilter("target_template_id", "is_null", False),
            ),
            ordering=(DataSort("updated_at"), DataSort("workspace_id"), DataSort("id")),
            limit=limit,
        )
        tasks = []
        workspaces = self.__data.repository("Workspace")
        for binding in bindings:
            workspace = workspaces.get(key=RecordKey(str(binding.fields.get("workspace_id"))))
            if (
                workspace is not None
                and workspace.fields.get("deleted_at") is None
                and workspace.fields.get("state") in {"stopped", "dormant"}
                and workspace.fields.get("desired_state") == "stopped"
            ):
                tasks.append({
                    "workspace_id": str(workspace.key.id),
                    "binding_version": _version(binding, "image binding"),
                })
        return tuple(tasks)

    @staticmethod
    def _valid_retry(workspace: RecordDTO, operation: RecordDTO, transaction=None) -> tuple[bool, int]:
        """判断运行时任务是否可重试（校验状态机与版本），返回 (是否有效, 初始版本)。"""
        initial = int(operation.fields.get("expected_workspace_version")) + 1
        kind = operation.fields.get("kind")
        state = workspace.fields.get("state")
        desired = workspace.fields.get("desired_state")
        version = _version(workspace, "workspace")
        valid = (
            kind == "create" and state == "provisioning" and desired == "stopped" and version == initial
        ) or (
            kind == "delete" and state == "deleting" and desired == "deleted"
            and version == initial and operation.fields.get("actor_user_id") == 0
            and isinstance(operation.fields.get("request_json"), Mapping)
            and operation.fields["request_json"].get("reason") == "workspace_expired"
        ) or (
            kind == "start" and desired == "running" and (
                (state == "queued" and version == initial)
                or (state == "starting" and version == initial + 1)
            )
        ) or (
            kind == "stop" and state == "stopping" and desired == "stopped" and (
                (version == initial and not (isinstance(operation.fields.get('request_json'), Mapping)
                    and 'stop_fence' in operation.fields['request_json']))
                or (version >= initial and transaction is not None
                    and _stop_fence_matches(transaction, workspace, operation)))
            and (transaction is None or not WorkspaceLifecycleRepository._has_newer_operation(
                transaction.repository('WorkspaceOperation'), operation, str(workspace.key.id)))
        )
        return valid, initial

    def retry_runtime_tasks(self, *, now: datetime, limit: int) -> tuple[dict[str, object], ...]:
        """查询可重试的运行时任务并递增尝试数，返回任务列表。"""
        candidates = _bounded_list(
            self.__data.repository("WorkspaceOperation"),
            filters=(
                DataFilter("kind", "in", ("create", "start", "stop", "delete")),
                DataFilter("state", "in", ("pending", "running")),
                DataFilter("attempts", "lt", 120),
                DataFilter("updated_at", "lte", now - timedelta(seconds=30)),
            ),
            ordering=(DataSort("updated_at"), DataSort("id")),
            limit=limit,
        )
        tasks = []
        for candidate in candidates:
            with self.__data.transaction() as transaction:
                operations = transaction.repository("WorkspaceOperation")
                operation = operations.get(key=candidate.key)
                if operation is None or operation.fields.get("state") not in {"pending", "running"}:
                    continue
                if _version(operation, "operation") != _version(candidate, "operation"):
                    continue
                workspace = transaction.repository("Workspace").get(
                    key=RecordKey(str(operation.fields.get("workspace_id")))
                )
                if workspace is None or workspace.fields.get("deleted_at") is not None:
                    continue
                valid, initial = self._valid_retry(workspace, operation, transaction)
                if not valid:
                    continue
                attempts = operation.fields.get("attempts")
                if type(attempts) is not int or attempts >= 120:
                    continue
                operations.update(
                    operation.key, UpdateRecord({"attempts": attempts + 1}),
                    expected_version=_version(operation, "operation"),
                )
                tasks.append({
                    "operation_id": str(operation.key.id),
                    "workspace_id": str(workspace.key.id),
                    "kind": str(operation.fields.get("kind")),
                    "workspace_version": initial,
                })
        return tuple(tasks)

    def retry_training_tasks(self, *, now: datetime, limit: int) -> tuple[dict[str, object], ...]:
        """查询可重试的训练提交任务（请求无效则标记失败），返回任务列表。"""
        operations = _bounded_list(
            self.__data.repository("WorkspaceOperation"),
            filters=(
                DataFilter("kind", "eq", "submit_training"),
                DataFilter("state", "in", ("pending", "running")),
                DataFilter("attempts", "lt", 120),
                DataFilter("updated_at", "lte", now - timedelta(seconds=30)),
            ),
            ordering=(DataSort("updated_at"), DataSort("id")), limit=limit,
        )
        result = []
        for operation in operations:
            with self.__data.transaction() as transaction:
                operations_repository = transaction.repository("WorkspaceOperation")
                current = operations_repository.get(key=operation.key)
                if current is None or current.fields.get("state") not in {"pending", "running"}:
                    continue
                if _version(current, "operation") != _version(operation, "operation"):
                    continue
                workspace_id = str(current.fields.get("workspace_id"))
                workspace = transaction.repository("Workspace").get(
                    key=RecordKey(workspace_id)
                )
                if workspace is None or workspace.fields.get("deleted_at") is not None:
                    continue
                if not self._training_request_valid(current.fields.get("request_json")):
                    operations_repository.update(
                        current.key,
                        UpdateRecord({
                            "state": "failed",
                            "error_code": "training_config_invalid",
                            "error_message": "训练环境预设版本不能为空，请先配置环境预设后重试",
                            "completed_at": now,
                        }),
                        expected_version=_version(current, "operation"),
                    )
                    continue
                result.append({
                    "operation_id": str(current.key.id),
                    "workspace_id": workspace_id,
                    "attempt": current.fields.get("attempts"),
                })
        return tuple(result)

    @staticmethod
    def _training_request_valid(request: object) -> bool:
        """校验训练请求含合法的环境预设版本 id。"""
        if not isinstance(request, Mapping):
            return False
        options = request.get("options")
        if not isinstance(options, Mapping):
            return False
        config = options.get("config")
        if not isinstance(config, Mapping):
            return False
        env_preset_version_id = config.get("env_preset_version_id")
        if not isinstance(env_preset_version_id, str) or not env_preset_version_id.strip():
            return False
        try:
            normalized = str(UUID(env_preset_version_id))
        except (AttributeError, TypeError, ValueError):
            return False
        return normalized == env_preset_version_id

    def overdue_stop_candidates(self, *, now: datetime, limit: int) -> tuple[dict[str, object], ...]:
        """查询逾期停止候选（超过最大运行时长或空闲超时）。"""
        repository = self.__data.repository("Workspace")
        maximum = _bounded_list(
            repository,
            filters=(
                DataFilter("state", "in", ("running", "idle")),
                DataFilter("max_run_deadline", "is_null", False),
                DataFilter("max_run_deadline", "lte", now),
            ),
            ordering=(DataSort("id"),), limit=limit,
        )
        result = [{"workspace": _record(row), "reason": "max_runtime"} for row in maximum]
        seen = {item["workspace"]["id"] for item in result}
        if len(result) < limit:
            idle = _bounded_list(
                repository,
                filters=(
                    DataFilter("state", "eq", "idle"),
                    DataFilter("idle_deadline", "is_null", False),
                    DataFilter("idle_deadline", "lte", now),
                ),
                ordering=(DataSort("id"),), limit=limit,
            )
            for row in idle:
                record = _record(row)
                if record["id"] not in seen:
                    result.append({"workspace": record, "reason": "idle_timeout"})
                if len(result) >= limit:
                    break
        return tuple(result)

    def imminent_stop_candidates(
        self,
        *,
        now: datetime,
        notice_lead_seconds: int = 120,
        limit: int,
    ) -> tuple[dict[str, object], ...]:
        """扫描 120 秒内即将逾期停止的候选工作区。

        :param now: 当前时间（UTC）。
        :param notice_lead_seconds: 预警提前秒数（默认 120）。
        :param limit: 最多返回的候选数量。
        :returns: 候选元组，每个为 ``{"workspace": dict, "reason": str}``。
        """
        cutoff = now + timedelta(seconds=notice_lead_seconds)
        repository = self.__data.repository("Workspace")
        maximum = _bounded_list(
            repository,
            filters=(
                DataFilter("state", "in", ("running", "idle")),
                DataFilter("max_run_deadline", "is_null", False),
                DataFilter("max_run_deadline", "lte", cutoff),
                DataFilter("stop_notice_sent_at", "is_null", True),
            ),
            ordering=(DataSort("id"),), limit=limit,
        )
        result = [{"workspace": _record(row), "reason": "max_runtime"} for row in maximum]
        seen = {item["workspace"]["id"] for item in result}
        if len(result) < limit:
            idle = _bounded_list(
                repository,
                filters=(
                    DataFilter("state", "eq", "idle"),
                    DataFilter("idle_deadline", "is_null", False),
                    DataFilter("idle_deadline", "lte", cutoff),
                    DataFilter("stop_notice_sent_at", "is_null", True),
                ),
                ordering=(DataSort("id"),), limit=limit,
            )
            for row in idle:
                record = _record(row)
                if record["id"] not in seen:
                    result.append({"workspace": record, "reason": "idle_timeout"})
                if len(result) >= limit:
                    break
        return tuple(result)

    def mark_stop_notice_sent(
        self,
        *,
        workspace_id: str,
        expected_version: int,
        now: datetime,
    ) -> bool:
        """记录 stop_notice 已发送时间戳用于去重。

        :param workspace_id: 工作区 UUID。
        :param expected_version: 乐观版本号。
        :param now: 当前时间（UTC）。
        :returns: 是否成功更新。
        """
        with self.__data.transaction() as transaction:
            repository = transaction.repository("Workspace")
            row = repository.get(key=RecordKey(workspace_id))
            if row is None:
                return False
            if _version(row, "workspace") != expected_version:
                return False
            if row.fields.get("stop_notice_sent_at") is not None:
                return False
            repository.update(
                row.key,
                UpdateRecord({"stop_notice_sent_at": now}),
                expected_version=expected_version,
            )
            return True

    def mark_idle(self, *, now: datetime, grace_seconds: int, limit: int) -> int:
        """将空闲到期的运行中工作区标记为空闲，返回变更数。"""
        rows = _bounded_list(
            self.__data.repository("Workspace"),
            filters=(
                DataFilter("state", "eq", "running"),
                DataFilter("idle_deadline", "is_null", False),
                DataFilter("idle_deadline", "lte", now),
            ),
            ordering=(DataSort("id"),), limit=limit,
        )
        changed = 0
        for candidate in rows:
            try:
                with self.__data.transaction() as transaction:
                    repository = transaction.repository("Workspace")
                    row = repository.get(key=candidate.key)
                    if row is None or row.fields.get("state") != "running":
                        continue
                    # The activity write may have won between the bounded scan
                    # and this transaction's authoritative re-read.
                    idle_deadline = row.fields.get("idle_deadline")
                    if idle_deadline is None or _datetime(idle_deadline, "idle_deadline") > now:
                        continue
                    max_run_deadline = row.fields.get("max_run_deadline")
                    if max_run_deadline is not None:
                        if _datetime(max_run_deadline, "max_run_deadline") <= now:
                            continue
                    try:
                        state = transition_workspace("running", "idle")
                    except InvalidStateTransition:
                        continue
                    repository.update(
                        row.key,
                        UpdateRecord({"state": state, "idle_deadline": now + timedelta(seconds=grace_seconds)}),
                        expected_version=_version(row, "workspace"),
                    )
            except PluginConflictError:
                # Activity won the CAS after the authoritative re-read.
                continue
            changed += 1
        return changed

    def expired_candidates(self, *, now: datetime, cutoff: datetime, limit: int):
        """查询已过期且超过保留期的工作区。"""
        rows = _bounded_list(
            self.__data.repository("Workspace"),
            filters=(
                DataFilter("state", "eq", "expired"),
                DataFilter("desired_state", "eq", "stopped"),
                DataFilter("deleted_at", "is_null", True),
                DataFilter("stopped_at", "lte", cutoff),
                DataFilter("expires_at", "lte", now),
            ),
            limit=limit,
        )
        return tuple(_record(row) for row in rows)

    def mark_state(
        self, *, current: str, target: str, timestamp_field: str, now: datetime, cutoff: datetime, limit: int
    ) -> int:
        """将停止超过一定时间的工作区批量流转到目标状态，返回变更数。"""
        rows = _bounded_list(
            self.__data.repository("Workspace"),
            filters=(
                DataFilter("state", "eq", current),
                DataFilter("stopped_at", "is_null", False),
                DataFilter("stopped_at", "lte", cutoff),
            ),
            ordering=(DataSort("id"),), limit=limit,
        )
        changed = 0
        for candidate in rows:
            with self.__data.transaction() as transaction:
                repository = transaction.repository("Workspace")
                row = repository.get(key=candidate.key)
                if (
                    row is None
                    or row.fields.get("state") != current
                    or row.fields.get("stopped_at") is None
                    or _datetime(row.fields["stopped_at"], "stopped_at") > cutoff
                ):
                    continue
                try:
                    state = transition_workspace(current, target)
                except InvalidStateTransition:
                    continue
                repository.update(
                    row.key, UpdateRecord({"state": state, timestamp_field: now}),
                    expected_version=_version(row, "workspace"),
                )
                changed += 1
        return changed


__all__ = ["WorkspaceMaintenanceRepository"]
