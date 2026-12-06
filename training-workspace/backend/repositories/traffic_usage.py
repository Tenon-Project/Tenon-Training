from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Mapping
from uuid import UUID

from src.plugin_sdk.data import CreateRecord, DataClient, DataFilter, DataQuery, DataSort, PageDTO, RecordDTO


def _uuid(value: object, field: str) -> str:
    if type(value) is not str:
        raise ValueError(f"{field} 无效")
    try:
        normalized = str(UUID(value))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError(f"{field} 无效") from exc
    if normalized != value:
        raise ValueError(f"{field} 无效")
    return normalized


@dataclass(frozen=True)
class WorkspaceTrafficIdentity:
    workspace_id: str
    project_id: str
    owner_user_id: int
    pool_id: str

    @classmethod
    def from_dto(cls, value: object) -> "WorkspaceTrafficIdentity":
        if type(value) is not RecordDTO or value.created or value.relations:
            raise ValueError("traffic workspace 响应无效")
        fields = value.fields
        if fields.get("deleted_at") is not None:
            raise ValueError("traffic workspace 已删除")
        owner = fields.get("owner_user_id")
        if type(owner) is not int or owner < 1:
            raise ValueError("traffic workspace owner 无效")
        return cls(
            workspace_id=_uuid(value.key.id, "workspace_id"),
            project_id=_uuid(fields.get("project_id"), "project_id"),
            owner_user_id=owner,
            pool_id=_uuid(fields.get("runtime_pool_id"), "pool_id"),
        )


@dataclass(frozen=True)
class WorkspaceTrafficUsageRecord:
    id: str
    idempotency_key: str
    fields: Mapping[str, object]
    created: bool

    @classmethod
    def from_dto(cls, value: object) -> "WorkspaceTrafficUsageRecord":
        if type(value) is not RecordDTO or value.relations:
            raise ValueError("traffic usage 响应无效")
        key = value.fields.get("idempotency_key")
        if type(key) is not str or not key.startswith("traffic-usage:") or len(key) > 160:
            raise ValueError("traffic usage idempotency 响应无效")
        return cls(
            id=_uuid(value.key.id, "usage_id"),
            idempotency_key=key,
            fields=MappingProxyType(dict(value.fields)),
            created=value.created,
        )


class WorkspaceTrafficUsageRepository:
    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    def ingest(
        self,
        *,
        workspace_id: object,
        nonce: object,
        values: Mapping[str, object],
    ) -> tuple[WorkspaceTrafficIdentity, WorkspaceTrafficUsageRecord]:
        normalized_workspace_id = _uuid(workspace_id, "workspace_id")
        normalized_nonce = _uuid(nonce, "nonce")
        if type(values) is not dict:
            raise TypeError("traffic usage values 必须是精确 dict")
        idempotency_key = f"traffic-usage:{normalized_nonce}"
        with self.__data.transaction() as transaction:
            workspace_page = transaction.repository("Workspace").list(DataQuery(
                filters=(
                    DataFilter("id", "eq", normalized_workspace_id),
                    DataFilter("deleted_at", "is_null", True),
                ),
                ordering=(DataSort("id"),),
                page=1,
                page_size=1,
            ))
            workspace_dto = _single(workspace_page, "traffic workspace")
            if workspace_dto is None:
                raise ValueError("traffic workspace is unavailable")
            workspace = WorkspaceTrafficIdentity.from_dto(workspace_dto)
            expected = {
                "workspace_id": workspace.workspace_id,
                "project_id": workspace.project_id,
                "owner_user_id": workspace.owner_user_id,
                "pool_id": workspace.pool_id,
                **values,
            }
            usages = transaction.repository("WorkspaceTrafficUsage")
            existing_dto = _single(usages.list(DataQuery(
                filters=(DataFilter("idempotency_key", "eq", idempotency_key),),
                ordering=(DataSort("id"),),
                page=1,
                page_size=1,
            )), "traffic usage")
            if existing_dto is None:
                usage = WorkspaceTrafficUsageRecord.from_dto(usages.create(
                    CreateRecord(expected),
                    idempotency_key=idempotency_key,
                ))
            else:
                usage = WorkspaceTrafficUsageRecord.from_dto(existing_dto)
            for field, expected_value in expected.items():
                if usage.fields.get(field) != expected_value:
                    raise ValueError("traffic usage idempotency payload differs")
            if usage.idempotency_key != idempotency_key:
                raise ValueError("traffic usage idempotency identity differs")
            return workspace, usage


def _single(value: object, field: str) -> RecordDTO | None:
    if (
        type(value) is not PageDTO
        or value.total not in {0, 1}
        or len(value.records) != value.total
        or value.page != 1
        or value.page_size != 1
    ):
        raise ValueError(f"{field} 查询响应无效")
    return value.records[0] if value.records else None


__all__ = ("WorkspaceTrafficIdentity", "WorkspaceTrafficUsageRecord", "WorkspaceTrafficUsageRepository")
