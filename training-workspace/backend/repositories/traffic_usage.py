"""工作区流量用量入库仓储：以 nonce 派生幂等键，保证重复上报不产生第二条记录。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Mapping
from uuid import UUID

from src.plugin_sdk.data import CreateRecord, DataClient, DataFilter, DataQuery, DataSort, PageDTO, RecordDTO


def _uuid(value: object, field: str) -> str:
    """校验并规范化 UUID 字符串，非法取值抛出带字段名的错误。"""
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
    """流量上报所绑定工作区的身份快照，含归属用户与所属运行时池。"""

    workspace_id: str
    project_id: str
    owner_user_id: int
    pool_id: str

    @classmethod
    def from_dto(cls, value: object) -> "WorkspaceTrafficIdentity":
        """从数据客户端返回的记录构造工作区身份快照。

        Args:
            value: Workspace 仓储返回的记录 DTO。

        Returns:
            冻结的工作区身份快照。

        Raises:
            ValueError: 响应类型不符、记录已删除或归属字段非法时抛出。
        """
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
    """一条流量用量记录，字段以只读映射暴露并标注是否为本次新建。"""

    id: str
    idempotency_key: str
    fields: Mapping[str, object]
    created: bool

    @classmethod
    def from_dto(cls, value: object) -> "WorkspaceTrafficUsageRecord":
        """从记录 DTO 构造用量记录，校验幂等键形状后冻结字段映射。

        Args:
            value: WorkspaceTrafficUsage 仓储返回的记录 DTO。

        Returns:
            冻结的用量记录。

        Raises:
            ValueError: 响应类型不符、含关联数据或幂等键非法时抛出。
        """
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
    """流量用量入库仓储，保证同一 nonce 的上报幂等且载荷一致。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """绑定数据客户端，类型不符立即拒绝。"""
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
        """在单事务内校验工作区并按幂等键落库一条用量记录。

        Args:
            workspace_id: 目标工作区标识。
            nonce: 上报一次性随机标识，用于派生幂等键。
            values: 用量字段集合，将并入期望载荷做一致性比对。

        Returns:
            二元组：工作区身份快照与用量记录。

        Raises:
            TypeError: 标识类型或 values 类型非法时抛出。
            ValueError: 工作区不可用、幂等命中但载荷不一致时抛出。
        """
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
    """断言分页响应恰为单页单条形态，返回其中记录或 None。"""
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
