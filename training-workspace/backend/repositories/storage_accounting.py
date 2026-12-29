"""工作区存储核算仓储：卷用量事实读取与存储 outbox 的认领、交付与失败处理。"""
from __future__ import annotations

from dataclasses import dataclass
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
from src.plugin_sdk.errors import PluginConflictError


def _version(value: RecordDTO, field: str) -> int:
    """校验并返回记录版本号（须为正整数）。"""
    if type(value.version) is not int or value.version < 1:
        raise ValueError(f"{field} version 无效")
    return value.version


def _one(repository, *filters: DataFilter) -> RecordDTO | None:
    """查询唯一记录，响应无效抛异常，不存在返回 None。"""
    page = repository.list(DataQuery(
        filters=tuple(filters),
        ordering=(DataSort("id"),),
        page=1,
        page_size=1,
    ))
    if type(page) is not PageDTO or page.total != len(page.records) or page.total > 1:
        raise ValueError("workspace storage accounting 单项响应无效")
    return page.records[0] if page.records else None


@dataclass(frozen=True, slots=True)
class WorkspaceStorageVolumeFacts:
    """工作区卷存储核算事实快照（用量、配额状态与远程标识）。"""
    workspace_id: str
    project_id: str
    owner_user_id: int
    logical_bytes: int
    physical_bytes: int
    inodes: int
    generation: int
    measured_at: datetime | None
    status: str
    disk_bytes: int
    disk_inodes: int
    reservation_id: str | None
    allocation_id: str | None


@dataclass(frozen=True, slots=True)
class WorkspaceStorageOutboxClaim:
    """存储 outbox 认领记录（id、版本、事件类型与载荷）。"""
    id: str
    version: int
    event_kind: str
    payload: Mapping[str, object]


class WorkspaceStorageAccountingRepository:
    """工作区存储核算仓储：卷用量事实读取与存储 outbox 的认领、交付与失败处理。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """初始化仓储：校验并注入数据客户端。"""
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    def volume_facts(
        self,
        *,
        workspace_id: str,
        project_id: str | None = None,
    ) -> WorkspaceStorageVolumeFacts | None:
        """读取工作区卷存储核算事实（校验归属与字段合法性）。"""
        workspace = self.__data.repository("Workspace").get(
            key=RecordKey(workspace_id)
        )
        if (
            workspace is None
            or workspace.fields.get("deleted_at") is not None
            or (
                project_id is not None
                and workspace.fields.get("project_id") != project_id
            )
        ):
            return None
        reservation = _one(
            self.__data.repository("WorkspaceReservation"),
            DataFilter("workspace_id", "eq", workspace_id),
        )
        if reservation is None:
            raise ValueError("workspace storage reservation is unavailable")
        fields = workspace.fields
        reserved = reservation.fields
        integers = {
            "owner_user_id": fields.get("owner_user_id"),
            "logical_bytes": fields.get("storage_logical_bytes"),
            "physical_bytes": fields.get("storage_physical_bytes"),
            "inodes": fields.get("storage_inodes"),
            "generation": fields.get("storage_usage_generation"),
            "disk_bytes": reserved.get("disk_bytes"),
            "disk_inodes": reserved.get("disk_inodes"),
        }
        if any(
            type(value) is not int or value < (1 if name in {
                "owner_user_id", "disk_bytes", "disk_inodes"
            } else 0)
            for name, value in integers.items()
        ):
            raise ValueError("workspace storage accounting facts are invalid")
        raw_measured_at = fields.get("storage_measured_at")
        measured_at = parse_datetime_value(raw_measured_at)
        if raw_measured_at is not None and measured_at is None:
            raise ValueError("workspace storage measured_at is invalid")
        status = fields.get("storage_status")
        if status not in {"unknown", "within_limit", "warning", "over_limit"}:
            raise ValueError("workspace storage status is invalid")
        reservation_id = reserved.get("storage_reservation_id")
        allocation_id = reserved.get("storage_allocation_id")
        for value in (reservation_id, allocation_id):
            if value is not None and type(value) is not str:
                raise ValueError("workspace storage remote identity is invalid")
        return WorkspaceStorageVolumeFacts(
            workspace_id=workspace_id,
            project_id=str(fields.get("project_id")),
            owner_user_id=integers["owner_user_id"],
            logical_bytes=integers["logical_bytes"],
            physical_bytes=integers["physical_bytes"],
            inodes=integers["inodes"],
            generation=integers["generation"],
            measured_at=measured_at,
            status=str(status),
            disk_bytes=integers["disk_bytes"],
            disk_inodes=integers["disk_inodes"],
            reservation_id=reservation_id,
            allocation_id=allocation_id,
        )

    def enqueue_release(
        self,
        *,
        workspace_id: str,
        payload: Mapping[str, object],
        idempotency_key: str,
        now: datetime,
    ) -> None:
        """入队一条预留释放 outbox 事件（幂等键去重）。"""
        self.__data.repository("WorkspaceStorageAccountingOutbox").create(
            CreateRecord({
                "workspace_id": workspace_id,
                "event_kind": "reservation_release",
                "generation": 0,
                "payload_json": dict(payload),
                "state": "pending",
                "attempts": 0,
                "available_at": now,
                "lease_expires_at": None,
                "delivered_at": None,
                "last_error": "",
            }),
            idempotency_key=idempotency_key,
        )

    def claim(self, *, now: datetime) -> WorkspaceStorageOutboxClaim | None:
        """认领一条可投递的 outbox 记录（并发冲突时返回 None）。"""
        try:
            return self._claim_next(now=now)
        except PluginConflictError:
            # An exact recovery consumer may concurrently claim the same ready row.
            return None

    def _claim_next(self, *, now: datetime) -> WorkspaceStorageOutboxClaim | None:
        """认领下一条 outbox：按可用时间排序，已删除工作区优先终态回执。"""
        with self.__data.transaction() as transaction:
            repository = transaction.repository("WorkspaceStorageAccountingOutbox")
            page = repository.list(DataQuery(
                filters=(
                    DataFilter("state", "in", ("pending", "failed", "processing")),
                    DataFilter("available_at", "lte", now),
                ),
                ordering=(DataSort("available_at"), DataSort("created_at"), DataSort("id")),
                page=1,
                page_size=1,
            ))
            if type(page) is not PageDTO or page.total < len(page.records):
                raise ValueError("workspace storage outbox query response is invalid")
            if not page.records:
                return None
            record = page.records[0]
            if record.fields.get("event_kind") == "reservation_release":
                wid = record.fields.get("workspace_id")
                workspace = transaction.repository("Workspace").get(key=RecordKey(wid))
                if workspace is not None and workspace.fields.get("state") == "deleted":
                    terminal = _one(repository, DataFilter("workspace_id", "eq", wid),
                                    DataFilter("event_kind", "eq", "usage_publish"),
                                    DataFilter("generation", "eq", workspace.fields.get("storage_usage_generation")))
                    if (terminal is not None and isinstance(terminal.fields.get("payload_json"), Mapping)
                            and "deletion_receipt" in terminal.fields["payload_json"]
                            and terminal.fields.get("state") != "delivered"):
                        available = parse_datetime_value(terminal.fields.get("available_at"))
                        if available is not None and available <= now and terminal.fields.get("state") in {"pending", "failed", "processing"}:
                            record = terminal
                        else:
                            repository.update(record.key, UpdateRecord({"available_at": now + timedelta(seconds=3)}),
                                              expected_version=_version(record, "storage outbox"))
                            return None
            return self._claim_record(repository, record, now=now)

    def claim_generation(self, *, workspace_id: str, generation: int, outbox_id: str,
                         expected_version: int, workspace_version: int, now: datetime) -> WorkspaceStorageOutboxClaim | None:
        """认领单条先前已校验的当前恢复用量回执，绝不认领释放/删除工作。"""
        try:
            with self.__data.transaction() as transaction:
                workspace = transaction.repository("Workspace").get(key=RecordKey(workspace_id))
                if (workspace is None or workspace.version != workspace_version or workspace.fields.get("deleted_at") is not None
                        or workspace.fields.get("state") != "stopped"
                        or workspace.fields.get("desired_state") != "stopped"
                        or workspace.fields.get("storage_usage_generation") != generation):
                    return None
                repository = transaction.repository("WorkspaceStorageAccountingOutbox")
                record = repository.get(key=RecordKey(outbox_id))
                if record is None or record.version != expected_version:
                    return None
                fields = record.fields
                available = parse_datetime_value(fields.get("available_at"))
                payload = fields.get("payload_json")
                lease_expiry = parse_datetime_value(fields.get("lease_expires_at"))
                if (fields.get("workspace_id") != workspace_id or fields.get("generation") != generation
                        or fields.get("event_kind") != "usage_publish"
                        or fields.get("state") not in {"pending", "failed", "processing"}
                        or available is None or available > now
                        or (fields.get("state") == "processing" and (lease_expiry is None or lease_expiry > now))
                        or not isinstance(payload, Mapping) or "deletion_receipt" in payload):
                    return None
                return self._claim_record(repository, record, now=now)
        except PluginConflictError:
            # The periodic consumer or a newer claimant already won the CAS.
            return None

    @staticmethod
    def _claim_record(repository, record, *, now: datetime) -> WorkspaceStorageOutboxClaim:
        """认领单条 outbox 记录：校验字段、置 processing 与租约并递增尝试数。"""
        attempts = record.fields.get("attempts")
        payload = record.fields.get("payload_json")
        event_kind = record.fields.get("event_kind")
        if (
            type(attempts) is not int
            or attempts < 0
            or not isinstance(payload, Mapping)
            or event_kind not in {"usage_publish", "reservation_release"}
        ):
            raise ValueError("workspace storage outbox record is invalid")
        lease_expires_at = now + timedelta(seconds=60)
        claimed = repository.update(
            record.key,
            UpdateRecord({
                "state": "processing",
                "attempts": attempts + 1,
                "available_at": lease_expires_at,
                "lease_expires_at": lease_expires_at,
                "last_error": "",
            }),
            expected_version=_version(record, "storage outbox"),
        )
        return WorkspaceStorageOutboxClaim(
            id=str(claimed.key.id),
            version=_version(claimed, "storage outbox"),
            event_kind=str(event_kind),
            payload=dict(payload),
        )

    def complete(
        self,
        claim: WorkspaceStorageOutboxClaim,
        *,
        now: datetime,
    ) -> bool:
        """将认领标记为已交付（版本不符或冲突返回 False）。"""
        if type(claim) is not WorkspaceStorageOutboxClaim:
            raise TypeError("claim must be WorkspaceStorageOutboxClaim")
        try:
            with self.__data.transaction() as transaction:
                repository = transaction.repository("WorkspaceStorageAccountingOutbox")
                record = repository.get(key=RecordKey(claim.id))
                if (record is None or record.version != claim.version
                        or record.fields.get("state") != "processing"):
                    return False
                repository.update(
                    record.key,
                    UpdateRecord({
                        "state": "delivered",
                        "delivered_at": now,
                        "lease_expires_at": None,
                        "available_at": now,
                        "last_error": "",
                    }),
                    expected_version=claim.version,
                )
                return True
        except PluginConflictError:
            return False

    def fail(
        self,
        claim: WorkspaceStorageOutboxClaim,
        *,
        now: datetime,
        error_message: str,
    ) -> bool:
        """将认领标记为失败并按指数退避安排重试（版本不符或冲突返回 False）。"""
        if type(claim) is not WorkspaceStorageOutboxClaim:
            raise TypeError("claim must be WorkspaceStorageOutboxClaim")
        message = str(error_message or "storage accounting delivery failed")[:500]
        try:
            with self.__data.transaction() as transaction:
                repository = transaction.repository("WorkspaceStorageAccountingOutbox")
                record = repository.get(key=RecordKey(claim.id))
                if (record is None or record.version != claim.version
                        or record.fields.get("state") != "processing"):
                    return False
                attempts = record.fields.get("attempts")
                if type(attempts) is not int or attempts < 1:
                    raise ValueError("workspace storage outbox attempts are invalid")
                retry_seconds = min(300, 2 ** min(attempts, 8))
                repository.update(
                    record.key,
                    UpdateRecord({
                        "state": "failed",
                        "available_at": now + timedelta(seconds=retry_seconds),
                        "lease_expires_at": None,
                        "last_error": message,
                    }),
                    expected_version=claim.version,
                )
                return True
        except PluginConflictError:
            return False



__all__ = [
    "WorkspaceStorageAccountingRepository",
    "WorkspaceStorageOutboxClaim",
    "WorkspaceStorageVolumeFacts",
]
