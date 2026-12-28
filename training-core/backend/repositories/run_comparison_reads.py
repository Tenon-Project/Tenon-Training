"""运行对比所需的 SDK V3 项目范围只读仓储。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Callable, TypeVar

from src.plugin_sdk.data import DataFilter, DataQuery, DataSort, PageDTO, RecordDTO

from ..uuid_identifiers import canonical_uuid_text


_MAX_IDENTIFIER_LENGTH = 64
_MAX_NAME_LENGTH = 160
_MAX_RUNS = 30
_MAX_PAGE_SIZE = 500
_MAX_METRIC_ROWS = 12_000
_MAX_PARAM_ROWS = 1_000
_MAX_TAG_ROWS = 1_000
_MAX_PARAM_VALUE_BYTES = 64 * 1024
_MAX_PARAM_TOTAL_BYTES = 512 * 1024


def _identifier(value: object, *, field: str) -> str:
    """校验标识符并统一为规范 UUID 文本形式，保证与记录 DTO 比较一致。"""
    text = str(value or "").strip()
    if not text or len(text) > _MAX_IDENTIFIER_LENGTH:
        raise ValueError(f"{field} 无效")
    # 过滤值经数据仓储 to_python 归一，这里统一规范形式以保持与
    # 记录 DTO（规范形式 run_id）的字符串比较一致。
    return canonical_uuid_text(text)


def _run_ids(values: tuple[object, ...] | list[object]) -> tuple[str, ...]:
    """校验并去重 run_id 数组；数量必须为正且不超过对比上限。"""
    if isinstance(values, str) or not isinstance(values, (tuple, list)):
        raise TypeError("run_ids 必须是数组")
    normalized: list[str] = []
    seen: set[str] = set()
    for value in values:
        run_id = _identifier(value, field="run_id")
        if run_id not in seen:
            seen.add(run_id)
            normalized.append(run_id)
    if not normalized or len(normalized) > _MAX_RUNS:
        raise ValueError("run_ids 数量无效")
    return tuple(normalized)


def _names(
    values: tuple[object, ...] | list[object] | None,
    *,
    field: str,
    maximum_items: int,
) -> tuple[str, ...] | None:
    """校验并去重名称数组；None 表示不过滤，空结果返回 None。"""
    if values is None:
        return None
    if isinstance(values, str) or not isinstance(values, (tuple, list)):
        raise TypeError(f"{field} 必须是数组")
    normalized: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = str(value or "").strip()
        if not text or len(text) > _MAX_NAME_LENGTH:
            raise ValueError(f"{field} 无效")
        if text not in seen:
            seen.add(text)
            normalized.append(text)
    if len(normalized) > maximum_items:
        raise ValueError(f"{field} 数量超过上限")
    return tuple(normalized) or None


def _page_size(value: object) -> int:
    """校验页大小为 1 到 500 的整数。"""
    if type(value) is not int or not 1 <= value <= _MAX_PAGE_SIZE:
        raise ValueError("page_size 必须在 1 到 500 之间")
    return value


def _timestamp(value: object) -> str | None:
    """把时间值规范化为 ISO 文本；空值返回 None。"""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


@dataclass(frozen=True)
class MetricSampleReadRecord:
    """指标样本只读记录：数值以 Decimal 文本保留精度。"""

    id: str
    run_id: str
    name: str
    step: int
    value: str
    wall_time: str | None
    created_at: str

    @classmethod
    def from_dto(cls, record: RecordDTO) -> "MetricSampleReadRecord":
        """从 RecordDTO 构造指标样本；缺少数值或创建时间抛错。"""
        fields = record.fields
        value = fields.get("value_decimal")
        if value is None:
            raise ValueError("指标样本缺少数值")
        created_at = _timestamp(fields.get("created_at"))
        if created_at is None:
            raise ValueError("指标样本缺少创建时间")
        return cls(
            id=str(record.key.id),
            run_id=str(fields["run_id"]),
            name=str(fields["name"]),
            step=int(fields.get("step") or 0),
            value=str(value),
            wall_time=_timestamp(fields.get("wall_time")),
            created_at=created_at,
        )


@dataclass(frozen=True)
class ParamReadRecord:
    """训练参数只读记录：值限制单条 UTF-8 字节数。"""

    run_id: str
    key: str
    value: str

    @classmethod
    def from_dto(cls, record: RecordDTO) -> "ParamReadRecord":
        """从 RecordDTO 构造参数记录；值字节超限抛错。"""
        fields = record.fields
        value = str(fields.get("value_text") or "")
        value_bytes = len(value.encode("utf-8"))
        if value_bytes > _MAX_PARAM_VALUE_BYTES:
            raise ValueError(f"参数值 UTF-8 字节数超过上限 {_MAX_PARAM_VALUE_BYTES}")
        return cls(
            run_id=str(fields["run_id"]),
            key=str(fields["key"]),
            value=value,
        )


@dataclass(frozen=True)
class TagReadRecord:
    """训练标签只读记录。"""

    run_id: str
    key: str
    value: str

    @classmethod
    def from_dto(cls, record: RecordDTO) -> "TagReadRecord":
        """从 RecordDTO 构造标签记录。"""
        fields = record.fields
        return cls(
            run_id=str(fields["run_id"]),
            key=str(fields["key"]),
            value=str(fields.get("value_text") or ""),
        )


_Record = TypeVar("_Record")


class RunComparisonReadRepository:
    """按固定查询读取运行指标、参数和标签，不暴露宿主数据对象。"""

    __slots__ = ("__data",)

    def __init__(self, data):
        """保存 DataClient 句柄。"""
        self.__data = data

    def _list_all(
        self,
        repository_name: str,
        *,
        filters: tuple[DataFilter, ...],
        ordering: tuple[DataSort, ...],
        page_size: object,
        maximum_rows: int,
        quota_label: str,
        convert: Callable[[RecordDTO], _Record],
        payload_bytes: Callable[[_Record], int] | None = None,
        maximum_payload_bytes: int | None = None,
        payload_quota_label: str | None = None,
    ) -> tuple[_Record, ...]:
        """按固定过滤与排序分页读取全部记录，带行数/字节配额与去重校验。

        Args:
            repository_name: 数据仓储模型名。
            filters: 过滤条件。
            ordering: 排序条件。
            page_size: 每页大小。
            maximum_rows: 行数配额上限。
            quota_label: 配额标签，用于错误信息。
            convert: RecordDTO 到只读记录的转换器。
            payload_bytes: 可选的记录字节计数函数。
            maximum_payload_bytes: 可选的累计字节配额上限。
            payload_quota_label: 字节配额错误标签。

        Returns:
            全部记录的只读元组。

        Raises:
            ValueError: 行数或累计字节超过配额。
            RuntimeError: 分页期间总数变化、出现重复记录或提前结束。
        """
        bounded_page_size = _page_size(page_size)
        repository = self.__data.repository(repository_name)
        page_number = 1
        expected_total: int | None = None
        records: list[_Record] = []
        seen_record_ids: set[str] = set()
        total_payload_bytes = 0
        while True:
            page = repository.list(DataQuery(
                filters=filters,
                ordering=ordering,
                page=page_number,
                page_size=bounded_page_size,
            ))
            if not isinstance(page, PageDTO):
                raise ValueError(f"{quota_label}分页响应无效")
            if expected_total is None:
                expected_total = page.total
                if expected_total > maximum_rows:
                    raise ValueError(f"{quota_label}行数超过上限 {maximum_rows}")
            elif page.total != expected_total:
                raise RuntimeError(f"{quota_label}分页期间总行数发生变化")
            for record in page.records:
                record_id = str(record.key.id)
                if record_id in seen_record_ids:
                    raise RuntimeError(f"{quota_label}分页包含重复记录")
                seen_record_ids.add(record_id)
                converted = convert(record)
                if payload_bytes is not None:
                    total_payload_bytes += payload_bytes(converted)
                    if maximum_payload_bytes is not None and total_payload_bytes > maximum_payload_bytes:
                        payload_label = payload_quota_label or quota_label
                        raise ValueError(
                            f"{payload_label}值累计 UTF-8 字节数超过上限 {maximum_payload_bytes}"
                        )
                records.append(converted)
            if len(records) >= expected_total:
                if len(records) != expected_total:
                    raise RuntimeError(f"{quota_label}分页响应行数无效")
                return tuple(records)
            if not page.records:
                raise RuntimeError(f"{quota_label}分页提前结束")
            page_number += 1

    def list_metric_samples(
        self,
        project_id: object,
        run_ids: tuple[object, ...] | list[object],
        *,
        metric_names: tuple[object, ...] | list[object] | None = None,
        page_size: int = _MAX_PAGE_SIZE,
    ) -> tuple[MetricSampleReadRecord, ...]:
        """读取运行指标样本，可按指标名过滤，只返回带数值的样本。"""
        normalized_names = _names(metric_names, field="metric_names", maximum_items=30)
        filters = [
            DataFilter("project_id", "eq", _identifier(project_id, field="project_id")),
            DataFilter("run_id", "in", _run_ids(run_ids)),
            DataFilter("value_decimal", "is_null", False),
        ]
        if normalized_names is not None:
            filters.append(DataFilter("name", "in", normalized_names))
        return self._list_all(
            "TrackingMetricSample",
            filters=tuple(filters),
            ordering=(
                DataSort("run_id", "asc"),
                DataSort("name", "asc"),
                DataSort("step", "asc"),
                DataSort("created_at", "asc"),
                DataSort("id", "asc"),
            ),
            page_size=page_size,
            maximum_rows=_MAX_METRIC_ROWS,
            quota_label="指标样本记录",
            convert=MetricSampleReadRecord.from_dto,
        )

    def list_params(
        self,
        project_id: object,
        run_ids: tuple[object, ...] | list[object],
        *,
        param_keys: tuple[object, ...] | list[object] | None = None,
        page_size: int = _MAX_PAGE_SIZE,
    ) -> tuple[ParamReadRecord, ...]:
        """读取运行参数，可按键过滤，附带参数值累计字节配额。"""
        normalized_keys = _names(param_keys, field="param_keys", maximum_items=50)
        filters = [
            DataFilter("project_id", "eq", _identifier(project_id, field="project_id")),
            DataFilter("run_id", "in", _run_ids(run_ids)),
        ]
        if normalized_keys is not None:
            filters.append(DataFilter("key", "in", normalized_keys))
        return self._list_all(
            "TrackingParam",
            filters=tuple(filters),
            ordering=(DataSort("run_id", "asc"), DataSort("key", "asc"), DataSort("id", "asc")),
            page_size=page_size,
            maximum_rows=_MAX_PARAM_ROWS,
            quota_label="参数记录",
            convert=ParamReadRecord.from_dto,
            payload_bytes=lambda record: len(record.value.encode("utf-8")),
            maximum_payload_bytes=_MAX_PARAM_TOTAL_BYTES,
            payload_quota_label="参数",
        )

    def list_tags(
        self,
        project_id: object,
        run_ids: tuple[object, ...] | list[object],
        *,
        page_size: int = _MAX_PAGE_SIZE,
    ) -> tuple[TagReadRecord, ...]:
        """读取运行标签，按运行与键排序。"""
        return self._list_all(
            "TrackingTag",
            filters=(
                DataFilter("project_id", "eq", _identifier(project_id, field="project_id")),
                DataFilter("run_id", "in", _run_ids(run_ids)),
            ),
            ordering=(DataSort("run_id", "asc"), DataSort("key", "asc"), DataSort("id", "asc")),
            page_size=page_size,
            maximum_rows=_MAX_TAG_ROWS,
            quota_label="标签记录",
            convert=TagReadRecord.from_dto,
        )


__all__ = (
    "MetricSampleReadRecord",
    "ParamReadRecord",
    "RunComparisonReadRepository",
    "TagReadRecord",
)
