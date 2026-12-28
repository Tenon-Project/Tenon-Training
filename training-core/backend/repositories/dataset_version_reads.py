"""训练 DatasetVersion 的 SDK V3 项目范围只读仓储。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from src.plugin_sdk.data import DataFilter, DataQuery, RecordDTO

from ..uuid_identifiers import canonical_uuid_text


_MAX_IDENTIFIER_LENGTH = 64
_MAX_BATCH_SIZE = 500


def _identifier(value: object, *, field: str) -> str:
    """校验并归一标识文本为规范 UUID。

    Raises:
        ValueError: 文本为空、超长或不是规范 UUID。
    """
    text = str(value or "").strip()
    if not text or len(text) > _MAX_IDENTIFIER_LENGTH:
        raise ValueError(f"{field} 无效")
    return canonical_uuid_text(text)


def _identifiers(values: tuple[object, ...] | list[object]) -> tuple[str, ...]:
    """批量校验数据集版本 ID，去重并保持原顺序。

    Raises:
        TypeError: 入参不是数组。
        ValueError: 去重后为空或超过批量上限。
    """
    if isinstance(values, str) or not isinstance(values, (tuple, list)):
        raise TypeError("dataset_version_ids 必须是数组")
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        identifier = _identifier(value, field="dataset_version_id")
        if identifier not in seen:
            seen.add(identifier)
            result.append(identifier)
    if not result or len(result) > _MAX_BATCH_SIZE:
        raise ValueError("dataset_version_ids 数量无效")
    return tuple(result)


def _timestamp(value: object) -> str | None:
    """把时间字段归一为 ISO 文本，空值归一为 None。"""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


@dataclass(frozen=True)
class DatasetVersionReadRecord:
    """数据集版本的只读视图。

    Attributes:
        id: 版本 ID。
        dataset_id: 所属数据集 ID。
        project_id: 所属项目 ID。
        version: 版本号文本。
        content_hash: 内容哈希。
        manifest_object_key: 清单对象键。
        total_size_bytes: 总字节数。
        source_uri: 外部来源地址，未设置时为 None。
        branch_id: 所属分支 ID。
        parent_version_id: 父版本 ID。
        created_by_id: 创建者用户 ID。
        created_at: 创建时间 ISO 文本。
    """

    id: str
    dataset_id: str
    project_id: str
    version: str
    content_hash: str
    manifest_object_key: str
    total_size_bytes: int
    source_uri: str | None
    branch_id: str
    parent_version_id: str
    created_by_id: int
    created_at: str | None

    @classmethod
    def from_dto(cls, record: RecordDTO) -> "DatasetVersionReadRecord":
        """从宿主数据记录构造只读视图。"""
        fields = record.fields
        source_uri = fields.get("source_uri")
        return cls(
            id=str(record.key.id),
            dataset_id=str(fields["dataset_id"]),
            project_id=str(fields["project_id"]),
            version=str(fields["version"]),
            content_hash=str(fields["content_hash"]),
            manifest_object_key=str(fields.get("manifest_object_key") or ""),
            total_size_bytes=int(fields.get("total_size_bytes") or 0),
            source_uri=str(source_uri) if source_uri not in (None, "") else None,
            branch_id=str(fields.get("branch_id") or ""),
            parent_version_id=str(fields.get("parent_version_id") or ""),
            created_by_id=int(fields["created_by_id"]),
            created_at=_timestamp(fields.get("created_at")),
        )


class DatasetVersionReadRepository:
    """固定读取输入数据集版本，并拒绝跨项目版本标识。"""

    __slots__ = ("__data",)

    def __init__(self, data):
        """绑定插件声明式数据客户端。"""
        self.__data = data

    def get_for_project(
        self,
        project_id: object,
        dataset_version_id: object,
    ) -> DatasetVersionReadRecord | None:
        """在项目范围内按 ID 读取单个数据集版本。

        Returns:
            匹配的版本记录；不存在时返回 ``None``。
        """
        page = self.__data.repository("DatasetVersion").list(DataQuery(
            filters=(
                DataFilter("project_id", "eq", _identifier(project_id, field="project_id")),
                DataFilter("id", "eq", _identifier(dataset_version_id, field="dataset_version_id")),
            ),
            page_size=1,
        ))
        return DatasetVersionReadRecord.from_dto(page.records[0]) if page.records else None

    def get(self, dataset_version_id: object) -> DatasetVersionReadRecord | None:
        """不限项目按 ID 读取单个数据集版本，供内部已授权链路使用。

        Returns:
            匹配的版本记录；不存在时返回 ``None``。

        Raises:
            ValueError: Host 响应形状不一致。
        """
        page = self.__data.repository("DatasetVersion").list(DataQuery(
            filters=(
                DataFilter("id", "eq", _identifier(dataset_version_id, field="dataset_version_id")),
            ),
            page_size=1,
        ))
        if page.total not in {0, 1} or len(page.records) != page.total:
            raise ValueError("数据集版本详情响应无效")
        return DatasetVersionReadRecord.from_dto(page.records[0]) if page.records else None

    def require_for_project(
        self,
        project_id: object,
        dataset_version_ids: tuple[object, ...] | list[object],
    ) -> tuple[DatasetVersionReadRecord, ...]:
        """批量读取项目内的数据集版本，结果顺序与入参一致。

        Args:
            project_id: 项目 ID，用于跨项目拒绝。
            dataset_version_ids: 待读取的版本 ID 集合。

        Returns:
            与入参顺序一致的版本记录元组。

        Raises:
            PermissionError: 存在不属于当前项目或不存在的版本 ID。
        """
        normalized_project_id = _identifier(project_id, field="project_id")
        normalized_version_ids = _identifiers(dataset_version_ids)
        page = self.__data.repository("DatasetVersion").list(DataQuery(
            filters=(
                DataFilter("project_id", "eq", normalized_project_id),
                DataFilter("id", "in", normalized_version_ids),
            ),
            page_size=len(normalized_version_ids),
        ))
        records = tuple(DatasetVersionReadRecord.from_dto(record) for record in page.records)
        by_id = {record.id: record for record in records}
        if set(by_id) != set(normalized_version_ids):
            raise PermissionError("数据集版本不存在或不属于当前项目")
        return tuple(by_id[version_id] for version_id in normalized_version_ids)


__all__ = ("DatasetVersionReadRecord", "DatasetVersionReadRepository")
