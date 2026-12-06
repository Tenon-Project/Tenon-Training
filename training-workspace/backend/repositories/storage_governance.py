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
