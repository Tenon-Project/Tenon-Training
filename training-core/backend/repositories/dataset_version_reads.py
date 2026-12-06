"""训练 DatasetVersion 的 SDK V3 项目范围只读仓储。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from src.plugin_sdk.data import DataFilter, DataQuery, RecordDTO

from ..uuid_identifiers import canonical_uuid_text


_MAX_IDENTIFIER_LENGTH = 64
_MAX_BATCH_SIZE = 500


def _identifier(value: object, *, field: str) -> str:
    text = str(value or "").strip()
    if not text or len(text) > _MAX_IDENTIFIER_LENGTH:
        raise ValueError(f"{field} 无效")
    return canonical_uuid_text(text)


def _identifiers(values: tuple[object, ...] | list[object]) -> tuple[str, ...]:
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
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


@dataclass(frozen=True)
class DatasetVersionReadRecord:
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
        self.__data = data

    def get_for_project(
        self,
        project_id: object,
        dataset_version_id: object,
    ) -> DatasetVersionReadRecord | None:
        page = self.__data.repository("DatasetVersion").list(DataQuery(
            filters=(
                DataFilter("project_id", "eq", _identifier(project_id, field="project_id")),
                DataFilter("id", "eq", _identifier(dataset_version_id, field="dataset_version_id")),
            ),
            page_size=1,
        ))
        return DatasetVersionReadRecord.from_dto(page.records[0]) if page.records else None

    def get(self, dataset_version_id: object) -> DatasetVersionReadRecord | None:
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
