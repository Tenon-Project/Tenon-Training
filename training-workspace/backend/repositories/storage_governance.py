"""工作区存储治理仓储：查询候选治理任务并更新任务状态。"""
from __future__ import annotations

from datetime import datetime, timedelta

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
from ..storage import usage_is_fresh
from src.plugin_sdk.time import parse_datetime_value


def _version(value: RecordDTO, field: str) -> int:
    """校验并返回记录版本号（须为正整数）。"""
    if type(value.version) is not int or value.version < 1:
        raise ValueError(f"{field} version invalid")
    return value.version


def _record(value: RecordDTO) -> dict[str, object]:
    """将 RecordDTO 转为字典（含 id 与版本），校验无关联字段。"""
    if type(value) is not RecordDTO or value.relations:
        raise ValueError("workspace storage governance response invalid")
    result = dict(value.fields)
    result["id"] = str(value.key.id)
    result["version"] = _version(value, "storage governance")
    return result


class WorkspaceStorageGovernanceRepository:
    """工作区存储治理仓储：查询候选治理任务并更新任务状态。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """初始化仓储：校验并注入数据客户端。"""
        if type(data) is not DataClient:
            raise TypeError("data must be an exact DataClient")
        self.__data = data

    def candidates(
        self, *, now: datetime, limit: int
    ) -> tuple[dict[str, object], ...]:
        """查询可处理的治理任务候选及其关联工作区。"""
        page = self.__data.repository("WorkspaceStorageGovernanceTask").list(
            DataQuery(
                filters=(
                    DataFilter("state", "in", ("pending", "notified", "failed")),
                    DataFilter("available_at", "lte", now),
                ),
                ordering=(DataSort("available_at"), DataSort("id")),
                page=1,
                page_size=limit,
            )
        )
        if (
            type(page) is not PageDTO
            or page.page != 1
            or page.total < len(page.records)
            or page.total > 100_000
        ):
            raise ValueError("workspace storage governance query invalid")
        workspaces = self.__data.repository("Workspace")
        result = []
        for row in page.records:
            task = _record(row)
            workspace = workspaces.get(key=RecordKey(str(task["workspace_id"])))
            if workspace is None:
                result.append({"task": task, "workspace": None})
            else:
                result.append({"task": task, "workspace": _record(workspace)})
        return tuple(result)

    def ready_recovery(self, *, now: datetime, limit: int) -> tuple[dict[str, object], ...]:
        """根据 Agent 最新计量判断受限会话是否可安全释放原卷。"""
        page = self.__data.repository("Workspace").list(DataQuery(filters=(
            DataFilter("state", "in", ("running", "idle")),
            DataFilter("storage_recovery_mode", "eq", True),
            DataFilter("deleted_at", "is_null", True),
        ), ordering=(DataSort("id"),), page=1, page_size=limit))
        if type(page) is not PageDTO or page.total < len(page.records):
            raise ValueError("workspace recovery query invalid")
        result = []
        for row in page.records:
            workspace = _record(row)
            if self._under_recovery_limits(self.__data, workspace, now):
                result.append(workspace)
        return tuple(result)

    @staticmethod
    def _under_recovery_limits(data, workspace, now):
        """判断受限会话能否安全释放原卷（按最新计量校验恢复限额）。"""
        target = workspace.get("desired_disk_bytes")
        logical = workspace.get("storage_logical_bytes")
        inodes = workspace.get("storage_inodes")
        if (type(target) is not int or target < 1 or type(logical) is not int or logical >= target
                or type(inodes) is not int or not usage_is_fresh(parse_datetime_value(workspace.get("storage_measured_at")), now=now)):
            return False
        reservations = data.repository("WorkspaceReservation").list(DataQuery(filters=(
            DataFilter("workspace_id", "eq", workspace["id"]),), page_size=2))
        if reservations.total != 1 or len(reservations.records) != 1:
            return False
        inode_limit = reservations.records[0].fields.get("disk_inodes")
        old_limit = reservations.records[0].fields.get("disk_bytes")
        operation_id = reservations.records[0].fields.get("operation_id")
        if operation_id:
            operation = data.repository("WorkspaceOperation").get(key=RecordKey(operation_id))
            if operation is not None:
                request = operation.fields.get("request_json") or {}
                if request.get("storage_quota_metric") == "referenced_bytes":
                    from ..storage import referenced_usage_matches_backend
                    referenced = workspace.get("storage_physical_bytes")
                    if (type(referenced) is not int or referenced < 0 or not referenced_usage_matches_backend(
                            parse_datetime_value(workspace.get("storage_measured_at")), request.get("storage_backend_verified_at"))):
                        return False
                    logical = max(logical, referenced)
                    if logical >= target:
                        return False
                baseline = request.get("recovery_minimum_decrease_from")
                if type(baseline) is int and logical >= baseline:
                    return False
        if type(inode_limit) is int and type(old_limit) is int and inodes < inode_limit and logical < old_limit:
            return True
        return False

    @staticmethod
    def _probe_identity(tx, workspace):
        """推导恢复探测身份：校验工作区、绑定、启动操作与预留一致。"""
        workspace_id = workspace["id"]
        if (workspace.get("state") not in {"running", "idle"}
                or workspace.get("desired_state") != "running"
                or workspace.get("storage_recovery_mode") is not True
                or workspace.get("deleted_at") is not None):
            return None
        bindings = tx.repository("WorkspaceRuntimeBinding").list(DataQuery(filters=(
            DataFilter("workspace_id", "eq", workspace_id),), page_size=2))
        if bindings.total != 1 or len(bindings.records) != 1:
            return None
        binding = bindings.records[0].fields
        generation = workspace.get("storage_usage_generation")
        placement = binding.get("placement_version")
        lease = binding.get("lease_id")
        operation_id = binding.get("runtime_operation_id")
        if (binding.get("runtime_state") != "active" or not lease or not operation_id or not binding.get("placement_id")
                or binding.get("pool_id") != workspace.get("runtime_pool_id")
                or type(generation) is not int or generation < 1
                or type(placement) is not int or placement < 1):
            return None
        operation = tx.repository("WorkspaceOperation").get(key=RecordKey(operation_id))
        if (operation is None or operation.fields.get("workspace_id") != workspace_id
                or operation.fields.get("kind") != "start" or operation.fields.get("state") != "succeeded"
                or not isinstance(operation.fields.get("request_json"), dict)
                or operation.fields["request_json"].get("storage_recovery") is not True
                or parse_datetime_value(operation.fields.get("completed_at")) is None
                or parse_datetime_value(operation.fields.get("completed_at")) != parse_datetime_value(workspace.get("last_started_at"))):
            return None
        reservations = tx.repository("WorkspaceReservation").list(DataQuery(filters=(
            DataFilter("workspace_id", "eq", workspace_id),), page_size=2))
        if (reservations.total != 1 or len(reservations.records) != 1
                or reservations.records[0].fields.get("operation_id") != operation_id
                or reservations.records[0].fields.get("pool_id") != binding.get("pool_id")
                or reservations.records[0].fields.get("released_at") is not None
                or reservations.records[0].fields.get("state") != "reserved"):
            return None
        return {"workspace_id": workspace_id, "lease_id": str(lease),
                "start_operation_id": str(operation_id), "placement_version": placement,
                "generation": generation}

    def recovery_probe_identity(self, *, workspace_id: str) -> dict[str, object] | None:
        """只有已提交的活跃恢复启动才能安排定向探测。"""
        with self.__data.transaction() as tx:
            row = tx.repository("Workspace").get(key=RecordKey(workspace_id))
            return None if row is None else self._probe_identity(tx, _record(row))

    def ready_recovery_for(self, *, probe: dict[str, object], now: datetime) -> dict[str, object] | None:
        """校验精确触发血缘与已提交样本，再执行相同的周期限额判断。"""
        workspace_id = str(probe["workspace_id"])
        with self.__data.transaction() as tx:
            record = tx.repository("Workspace").get(key=RecordKey(workspace_id))
            if record is None:
                return None
            workspace = _record(record)
            if self._probe_identity(tx, workspace) != probe:
                return None
            start = tx.repository("WorkspaceOperation").get(key=RecordKey(str(probe["start_operation_id"])))
            if start is None:
                return None
            started = parse_datetime_value(start.fields.get("started_at"))
            measured = parse_datetime_value(workspace.get("storage_measured_at"))
            if started is None or measured is None or measured < started:
                return None
            usage = tx.repository("WorkspaceStorageUsage").list(DataQuery(filters=(
                DataFilter("workspace_id", "eq", workspace_id),
                DataFilter("generation", "eq", probe["generation"])), page_size=2))
            if usage.total != 1 or len(usage.records) != 1:
                return None
            facts = usage.records[0].fields
            if (facts.get("source") != "runtime_agent" or parse_datetime_value(facts.get("measured_at")) != measured
                    or (created := parse_datetime_value(facts.get("created_at"))) is None or created < started
                    or any(facts.get(k) != workspace.get("storage_" + k)
                           for k in ("logical_bytes", "physical_bytes", "inodes"))):
                return None
            return workspace if self._under_recovery_limits(tx, workspace, now) else None

    def mark_notified(
        self, *, task_id: str, expected_version: int, now: datetime
    ) -> dict[str, object]:
        """将任务标记为已通知并推迟下次可用时间。"""
        return self._update(
            task_id=task_id,
            expected_version=expected_version,
            changes={
                "state": "notified",
                "notification_sent_at": now,
                "available_at": now + timedelta(minutes=5),
                "last_error": "",
            },
        )

    def mark_stopping(
        self, *, task_id: str, expected_version: int, now: datetime
    ) -> dict[str, object]:
        """将任务标记为停止中并记录停止请求时间。"""
        return self._update(
            task_id=task_id,
            expected_version=expected_version,
            changes={
                "state": "stopping",
                "stop_requested_at": now,
                "last_error": "",
            },
        )

    def mark_resolved(
        self, *, task_id: str, expected_version: int, now: datetime
    ) -> dict[str, object]:
        """将任务标记为已解决并记录解决时间。"""
        return self._update(
            task_id=task_id,
            expected_version=expected_version,
            changes={
                "state": "resolved",
                "resolved_at": now,
                "last_error": "",
            },
        )

    def mark_failed(
        self,
        *,
        task_id: str,
        expected_version: int,
        attempts: int,
        now: datetime,
        error: str,
    ) -> dict[str, object]:
        """将任务标记为失败，递增尝试数并按指数退避安排重试。"""
        if type(attempts) is not int or attempts < 0:
            raise ValueError("storage governance attempts invalid")
        delay = min(3600, 2 ** min(attempts + 1, 10))
        return self._update(
            task_id=task_id,
            expected_version=expected_version,
            changes={
                "state": "failed",
                "attempts": attempts + 1,
                "available_at": now + timedelta(seconds=delay),
                "last_error": " ".join(str(error).split())[:500],
            },
        )

    def _update(
        self,
        *,
        task_id: str,
        expected_version: int,
        changes: dict[str, object],
    ) -> dict[str, object]:
        """以乐观锁更新任务（校验版本一致后写入变更）。"""
        with self.__data.transaction() as transaction:
            repository = transaction.repository("WorkspaceStorageGovernanceTask")
            task = repository.get(key=RecordKey(task_id))
            if task is None:
                raise LookupError("workspace storage governance task unavailable")
            if _version(task, "storage governance") != expected_version:
                raise ValueError("workspace storage governance version differs")
            updated = repository.update(
                task.key,
                UpdateRecord(changes),
                expected_version=expected_version,
            )
            return _record(updated)


__all__ = ["WorkspaceStorageGovernanceRepository"]
