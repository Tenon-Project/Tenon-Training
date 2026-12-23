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
    if type(value.version) is not int or value.version < 1:
        raise ValueError(f"{field} version invalid")
    return value.version


def _record(value: RecordDTO) -> dict[str, object]:
    if type(value) is not RecordDTO or value.relations:
        raise ValueError("workspace storage governance response invalid")
    result = dict(value.fields)
    result["id"] = str(value.key.id)
    result["version"] = _version(value, "storage governance")
    return result


class WorkspaceStorageGovernanceRepository:
    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        if type(data) is not DataClient:
            raise TypeError("data must be an exact DataClient")
        self.__data = data

    def candidates(
        self, *, now: datetime, limit: int
    ) -> tuple[dict[str, object], ...]:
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
            target = workspace.get("desired_disk_bytes")
            logical = workspace.get("storage_logical_bytes")
            inodes = workspace.get("storage_inodes")
            if (type(target) is not int or target < 1 or type(logical) is not int or logical >= target
                    or type(inodes) is not int or not usage_is_fresh(parse_datetime_value(workspace.get("storage_measured_at")), now=now)):
                continue
            reservations = self.__data.repository("WorkspaceReservation").list(DataQuery(filters=(
                DataFilter("workspace_id", "eq", workspace["id"]),), page_size=2))
            if reservations.total != 1 or len(reservations.records) != 1:
                continue
            inode_limit = reservations.records[0].fields.get("disk_inodes")
            old_limit = reservations.records[0].fields.get("disk_bytes")
            operation_id = reservations.records[0].fields.get("operation_id")
            if operation_id:
                operation = self.__data.repository("WorkspaceOperation").get(key=RecordKey(operation_id))
                if operation is not None:
                    request = operation.fields.get("request_json") or {}
                    if request.get("storage_quota_metric") == "referenced_bytes":
                        from ..storage import referenced_usage_matches_backend
                        referenced = workspace.get("storage_physical_bytes")
                        if (type(referenced) is not int or referenced < 0 or not referenced_usage_matches_backend(
                                parse_datetime_value(workspace.get("storage_measured_at")), request.get("storage_backend_verified_at"))):
                            continue
                        logical = max(logical, referenced)
                        if logical >= target:
                            continue
                    baseline = request.get("recovery_minimum_decrease_from")
                    if type(baseline) is int and logical >= baseline:
                        continue
            if type(inode_limit) is int and type(old_limit) is int and inodes < inode_limit and logical < old_limit:
                result.append(workspace)
        return tuple(result)

    def mark_notified(
        self, *, task_id: str, expected_version: int, now: datetime
    ) -> dict[str, object]:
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
