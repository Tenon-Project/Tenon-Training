"""数据集治理与血缘事实的声明式持久化仓储。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from typing import Mapping

from src.plugin_sdk.data import (
    CreateRecord, DataFilter, DataQuery, RecordKey, UpdateRecord,
)


FIELDS = {
    "DatasetProfile": (
        "dataset_version_id", "project_id", "profile_hash", "summary_json",
        "schema_summary_json", "columns_json", "status", "error_message",
        "created_by_id", "created_at", "version", "idempotency_key",
    ),
    "DatasetSchema": (
        "dataset_version_id", "project_id", "schema_hash", "fields_json", "inferred",
        "source_profile_id", "created_by_id", "created_at", "version", "idempotency_key",
    ),
    "DatasetQualityRule": (
        "dataset_id", "project_id", "name", "rule_type", "scope", "config_json",
        "severity", "enabled", "created_by_id", "created_at", "updated_at", "version",
        "idempotency_key",
    ),
    "DatasetQualityResult": (
        "rule_id", "dataset_version_id", "project_id", "passed", "actual_value",
        "expected_value", "message", "check_hash", "checked_at", "version",
        "idempotency_key",
    ),
    "DatasetSlice": (
        "dataset_version_id", "project_id", "name", "description", "filter_expr",
        "sample_count", "content_hash", "created_by_id", "created_at", "version",
        "idempotency_key",
    ),
    "TrainingLineageEdge": (
        "project_id", "source_type", "source_id", "target_type", "target_id",
        "edge_type", "metadata_json", "created_at", "version", "idempotency_key",
    ),
}


def stable_key(prefix: str, *values: object) -> str:
    """按取值摘要派生稳定幂等键。"""
    digest = hashlib.sha256("\0".join(str(value) for value in values).encode()).hexdigest()
    return f"{prefix}:{digest}"


def _time(value: object) -> datetime | None:
    """把时间字段归一为 datetime，空值归一为 None。"""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _mapping(value: object) -> Mapping[str, object]:
    """把 Host 返回的 JSON 对象归一为普通字典。

    Raises:
        ValueError: 值不是映射。
    """
    if not isinstance(value, Mapping):
        raise ValueError("Governance Host JSON 对象无效")
    return dict(value)


def _tuple(value: object) -> tuple[object, ...]:
    """把 Host 返回的 JSON 列表归一为元组。

    Raises:
        ValueError: 值不是列表或元组。
    """
    if not isinstance(value, (list, tuple)):
        raise ValueError("Governance Host JSON 列表无效")
    return tuple(value)


@dataclass(frozen=True, slots=True)
class GovernanceRecord:
    """治理与血缘记录的统一只读视图。

    各治理模型字段并集于此，按 ``model`` 区分实际使用的字段子集。
    """

    model: str
    id: str
    project_id: str = ""
    dataset_id: str = ""
    dataset_version_id: str = ""
    profile_hash: str = ""
    summary_json: Mapping[str, object] | None = None
    schema_summary_json: Mapping[str, object] | None = None
    columns_json: tuple[object, ...] = ()
    status: str = ""
    error_message: str = ""
    schema_hash: str = ""
    fields_json: tuple[object, ...] = ()
    inferred: bool = False
    source_profile_id: str | None = None
    name: str = ""
    rule_type: str = ""
    scope: str = ""
    config_json: Mapping[str, object] | None = None
    severity: str = ""
    enabled: bool = False
    rule_id: str = ""
    passed: bool = False
    actual_value: str = ""
    expected_value: str = ""
    message: str = ""
    check_hash: str = ""
    description: str = ""
    filter_expr: str = ""
    sample_count: int = 0
    content_hash: str = ""
    source_type: str = ""
    source_id: str = ""
    target_type: str = ""
    target_id: str = ""
    edge_type: str = ""
    metadata_json: Mapping[str, object] | None = None
    created_by_id: int = 0
    created_at: datetime | None = None
    updated_at: datetime | None = None
    checked_at: datetime | None = None
    version: int = 0
    idempotency_key: str = ""
    created: bool = False

    @classmethod
    def from_dto(cls, model: str, value) -> "GovernanceRecord":
        """从宿主数据记录构造统一视图，校验字段集与并发版本。

        Raises:
            ValueError: 字段集与模型声明不符或并发版本不一致。
        """
        fields = value.fields
        if set(fields) != set(FIELDS[model]):
            raise ValueError(f"{model} Host 返回字段无效")
        version = int(fields.get("version") or 0)
        if type(value.version) is not int or value.version != version:
            raise ValueError(f"{model} Host 并发版本无效")
        source_profile_id = fields.get("source_profile_id")
        return cls(
            model=model, id=str(value.key.id), project_id=str(fields.get("project_id") or ""),
            dataset_id=str(fields.get("dataset_id") or ""),
            dataset_version_id=str(fields.get("dataset_version_id") or ""),
            profile_hash=str(fields.get("profile_hash") or ""),
            summary_json=_mapping(fields.get("summary_json") or {}),
            schema_summary_json=_mapping(fields.get("schema_summary_json") or {}),
            columns_json=_tuple(fields.get("columns_json") or []),
            status=str(fields.get("status") or ""),
            error_message=str(fields.get("error_message") or ""),
            schema_hash=str(fields.get("schema_hash") or ""),
            fields_json=_tuple(fields.get("fields_json") or []),
            inferred=bool(fields.get("inferred")),
            source_profile_id=(
                None if source_profile_id in (None, "") else str(source_profile_id)
            ),
            name=str(fields.get("name") or ""), rule_type=str(fields.get("rule_type") or ""),
            scope=str(fields.get("scope") or ""),
            config_json=_mapping(fields.get("config_json") or {}),
            severity=str(fields.get("severity") or ""), enabled=bool(fields.get("enabled")),
            rule_id=str(fields.get("rule_id") or ""), passed=bool(fields.get("passed")),
            actual_value=str(fields.get("actual_value") or ""),
            expected_value=str(fields.get("expected_value") or ""),
            message=str(fields.get("message") or ""),
            check_hash=str(fields.get("check_hash") or ""),
            description=str(fields.get("description") or ""),
            filter_expr=str(fields.get("filter_expr") or ""),
            sample_count=int(fields.get("sample_count") or 0),
            content_hash=str(fields.get("content_hash") or ""),
            source_type=str(fields.get("source_type") or ""),
            source_id=str(fields.get("source_id") or ""),
            target_type=str(fields.get("target_type") or ""),
            target_id=str(fields.get("target_id") or ""),
            edge_type=str(fields.get("edge_type") or ""),
            metadata_json=_mapping(fields.get("metadata_json") or {}),
            created_by_id=int(fields.get("created_by_id") or 0),
            created_at=_time(fields.get("created_at")), updated_at=_time(fields.get("updated_at")),
            checked_at=_time(fields.get("checked_at")), version=version,
            idempotency_key=str(fields.get("idempotency_key") or ""),
            created=bool(value.created),
        )


class GovernanceRepository:
    """治理与血缘记录的通用声明式读写仓储。"""

    __slots__ = ("data",)

    def __init__(self, data) -> None:
        """绑定插件声明式数据客户端。"""
        self.data = data

    def first(self, model: str, filters=(), *, ordering=()) -> GovernanceRecord | None:
        """按过滤条件读取首条记录。

        Returns:
            首条记录；无匹配时返回 ``None``。
        """
        page = self.data.repository(model).list(DataQuery(
            filters=tuple(filters), ordering=tuple(ordering), page_size=1,
            select=FIELDS[model],
        ))
        return GovernanceRecord.from_dto(model, page.records[0]) if page.records else None

    def get(self, model: str, record_id: str) -> GovernanceRecord | None:
        """按 ID 读取单条记录。"""
        return self.first(model, (DataFilter("id", "eq", record_id),))

    def all(self, model: str, filters=(), *, ordering=(), maximum=10_000):
        """分页读取全部匹配记录，受总量上限约束。

        Returns:
            记录元组。

        Raises:
            ValueError: 超过 ``maximum`` 上限。
        """
        records = []
        page_number = 1
        while True:
            page_size = min(500, maximum - len(records))
            if page_size <= 0:
                raise ValueError(f"{model} 声明查询超过上限")
            page = self.data.repository(model).list(DataQuery(
                filters=tuple(filters), ordering=tuple(ordering), page=page_number,
                page_size=page_size, select=FIELDS[model],
            ))
            records.extend(GovernanceRecord.from_dto(model, value) for value in page.records)
            if len(records) >= page.total:
                return tuple(records)
            if len(records) >= maximum:
                raise ValueError(f"{model} 声明查询超过上限")
            page_number += 1

    def create(self, model: str, values: Mapping[str, object], *, write_key: str):
        """按幂等键创建记录。"""
        value = self.data.repository(model).create(
            CreateRecord(dict(values)), idempotency_key=write_key, select=FIELDS[model],
        )
        return GovernanceRecord.from_dto(model, value)

    def update(self, current: GovernanceRecord, changes: Mapping[str, object]):
        """按乐观锁版本号更新记录。"""
        value = self.data.repository(current.model).update(
            RecordKey(current.id), UpdateRecord(dict(changes)),
            expected_version=current.version, select=FIELDS[current.model],
        )
        return GovernanceRecord.from_dto(current.model, value)

    def delete(self, current: GovernanceRecord) -> None:
        """按乐观锁版本号删除记录。"""
        self.data.repository(current.model).delete(
            RecordKey(current.id), expected_version=current.version,
        )


__all__ = ("GovernanceRecord", "GovernanceRepository", "stable_key")
