"""实验报告的 SDK V3 声明式数据仓储。

该仓储是训练核心从动态 ORM 迁移到 ``ctx.data`` 的目标实现。它只描述当前
实验报告流程实际需要的项目内读取、固定计数、幂等创建和 CAS 删除操作；不向
调用方泄露模型、查询集、表达式或事务对象。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any, Mapping

from src.plugin_sdk.data import (
    CreateRecord,
    DataFilter,
    DataPredicate,
    DataQuery,
    DataSort,
    NamedQueryRequest,
    PageDTO,
    RecordDTO,
    RecordKey,
    ScalarResultDTO,
)


_MAX_TITLE_LENGTH = 200
_MAX_OBJECT_KEY_LENGTH = 500
_MAX_PAGE_SIZE = 200
_MAX_REPORTS_PER_PROJECT = 500
_COUNT_QUERY_NAME = "reports_by_project_count"


def _required_text(value: object, *, field: str, maximum: int) -> str:
    """校验必填文本字段：去空白、非空且长度受限。"""
    text = str(value or "").strip()
    if not text or len(text) > maximum:
        raise ValueError(f"{field} 无效")
    return text


def _optional_text(value: object, *, field: str, maximum: int) -> str:
    """校验可选文本字段：允许为空，但长度受限。"""
    text = str(value or "").strip()
    if len(text) > maximum:
        raise ValueError(f"{field} 过长")
    return text


def _json_object(value: Mapping[str, Any]) -> dict[str, Any]:
    """将 Mapping 深拷贝为规范 JSON 对象，非法内容抛 ValueError。"""
    if not isinstance(value, Mapping):
        raise TypeError("snapshot 必须是对象")
    try:
        normalized = json.loads(json.dumps(dict(value), ensure_ascii=False, sort_keys=True))
    except (TypeError, ValueError) as exc:
        raise ValueError("snapshot 必须是 JSON 对象") from exc
    if not isinstance(normalized, dict):
        raise ValueError("snapshot 必须是 JSON 对象")
    return normalized


def _timestamp(value: object) -> str | None:
    """将 Host 返回的时间值归一化为 ISO 字符串；空值返回 None。"""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


@dataclass(slots=True)
class ExperimentReportDraft:
    """创建实验报告时写入的、已经过类型校验的数据。"""

    project_id: str
    title: str
    snapshot: Mapping[str, Any]
    created_by_user_id: int
    experiment_id: str = ""
    object_key: str = ""
    report_format: str = "markdown"

    def __post_init__(self):
        """对草稿字段做类型、长度与格式校验并归一化写回。"""
        project_id = _required_text(self.project_id, field="project_id", maximum=64)
        title = _required_text(self.title, field="title", maximum=_MAX_TITLE_LENGTH)
        experiment_id = _optional_text(self.experiment_id, field="experiment_id", maximum=64)
        object_key = _optional_text(self.object_key, field="object_key", maximum=_MAX_OBJECT_KEY_LENGTH)
        report_format = _required_text(self.report_format, field="report_format", maximum=20)
        if report_format != "markdown":
            raise ValueError("report_format 不受支持")
        if isinstance(self.created_by_user_id, bool):
            raise ValueError("created_by_user_id 无效")
        try:
            created_by_user_id = int(self.created_by_user_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("created_by_user_id 无效") from exc
        if created_by_user_id <= 0:
            raise ValueError("created_by_user_id 无效")
        self.project_id = project_id
        self.title = title
        self.experiment_id = experiment_id
        self.object_key = object_key
        self.report_format = report_format
        self.created_by_user_id = created_by_user_id
        snapshot = _json_object(self.snapshot)
        if "markdown" not in snapshot or not isinstance(snapshot["markdown"], str):
            raise ValueError("snapshot.markdown 必须是字符串")
        self.snapshot = MappingProxyType(snapshot)


@dataclass(frozen=True)
class ExperimentReportRecord:
    """不包含 ORM 实例的实验报告读模型。"""

    id: str
    project_id: str
    experiment_id: str | None
    title: str
    report_format: str
    snapshot: Mapping[str, Any]
    object_key: str
    size_bytes: int
    created_by_user_id: int
    created_at: str | None
    updated_at: str | None
    version: int
    created: bool

    @classmethod
    def from_dto(cls, record: RecordDTO) -> "ExperimentReportRecord":
        """从 Host 返回的 RecordDTO 构造实验报告记录，校验快照与并发版本。"""
        if record.version is None:
            raise ValueError("实验报告缺少并发版本")
        fields = record.fields
        snapshot = fields.get("snapshot_json")
        if not isinstance(snapshot, Mapping):
            raise ValueError("实验报告快照格式无效")
        experiment_id = fields.get("experiment_id")
        return cls(
            id=str(record.key.id),
            project_id=str(fields["project_id"]),
            experiment_id=str(experiment_id) if experiment_id not in (None, "") else None,
            title=str(fields["title"]),
            report_format=str(fields["format"]),
            snapshot=MappingProxyType(_json_object(snapshot)),
            object_key=str(fields.get("object_key") or ""),
            size_bytes=int(fields["size_bytes"]),
            created_by_user_id=int(fields["created_by_user_id"]),
            created_at=_timestamp(fields.get("created_at")),
            updated_at=_timestamp(fields.get("updated_at")),
            version=int(record.version),
            created=record.created,
        )


@dataclass(frozen=True)
class ExperimentReportPage:
    """实验报告的分页结果。"""

    records: tuple[ExperimentReportRecord, ...]
    total: int
    page: int
    page_size: int

    @classmethod
    def from_dto(cls, page: PageDTO) -> "ExperimentReportPage":
        """从 Host 返回的 PageDTO 构造分页结果。"""
        return cls(
            records=tuple(ExperimentReportRecord.from_dto(record) for record in page.records),
            total=int(page.total),
            page=int(page.page),
            page_size=int(page.page_size),
        )


@dataclass(frozen=True)
class ExperimentReportSummary:
    """实验报告目录条目，不含快照正文。"""

    id: str
    project_id: str
    experiment_id: str | None
    title: str
    report_format: str
    size_bytes: int
    created_by_user_id: int
    created_at: str | None
    updated_at: str | None

    @classmethod
    def from_dto(cls, record: RecordDTO) -> "ExperimentReportSummary":
        """从 Host 返回的 RecordDTO 构造目录条目。"""
        fields = record.fields
        experiment_id = fields.get("experiment_id")
        return cls(
            id=str(record.key.id), project_id=str(fields["project_id"]),
            experiment_id=str(experiment_id) if experiment_id not in (None, "") else None,
            title=str(fields["title"]), report_format=str(fields["format"]),
            size_bytes=int(fields["size_bytes"]), created_by_user_id=int(fields["created_by_user_id"]),
            created_at=_timestamp(fields.get("created_at")), updated_at=_timestamp(fields.get("updated_at")),
        )


@dataclass(frozen=True)
class ExperimentReportCatalog:
    """实验报告目录的分页结果。"""

    records: tuple[ExperimentReportSummary, ...]
    total: int
    page: int
    page_size: int


class ExperimentReportRepository:
    """实验报告流程所需的固定 V3 数据操作集合。"""

    __slots__ = ("__data",)

    def __init__(self, data):
        """保存宿主数据网关引用，供后续仓储查询使用。"""
        self.__data = data

    def _repository(self, transaction=None):
        """返回实验报告数据仓储句柄；传入事务时使用事务内仓储。"""
        data = transaction or self.__data
        return data.repository("ExperimentReport")

    @staticmethod
    def _project_filters(project_id: str, *, experiment_id: str | None = None, report_id: str | None = None):
        """构造项目范围过滤条件，可选附加实验与报告 ID 过滤。"""
        filters = [DataFilter("project_id", "eq", _required_text(project_id, field="project_id", maximum=64))]
        if experiment_id is not None:
            filters.append(DataFilter("experiment_id", "eq", _required_text(experiment_id, field="experiment_id", maximum=64)))
        if report_id is not None:
            filters.append(DataFilter("id", "eq", _required_text(report_id, field="report_id", maximum=64)))
        return tuple(filters)

    def create(self, draft: ExperimentReportDraft, *, idempotency_key: str) -> ExperimentReportRecord:
        """在同一数据事务中幂等创建实验报告，并执行项目报告数量门禁。"""

        if not isinstance(draft, ExperimentReportDraft):
            raise TypeError("draft 必须是 ExperimentReportDraft")
        key = _required_text(idempotency_key, field="idempotency_key", maximum=128)
        snapshot = _json_object(draft.snapshot)
        size_bytes = len(snapshot["markdown"].encode("utf-8"))
        values = {
            "project_id": draft.project_id,
            "experiment_id": draft.experiment_id or None,
            "title": draft.title,
            "format": draft.report_format,
            "snapshot_json": snapshot,
            "object_key": draft.object_key,
            "size_bytes": size_bytes,
            "created_by_user_id": draft.created_by_user_id,
        }
        data = self.__data
        with data.transaction() as transaction:
            from ..services.job_deletion import touch_project_scope
            touch_project_scope(transaction, project_id=draft.project_id, experiment_id=draft.experiment_id)
            record = self._repository(transaction).create(CreateRecord(values), idempotency_key=key)
            if not record.created:
                return ExperimentReportRecord.from_dto(record)
            if self._count_for_project(draft.project_id, transaction=transaction) > _MAX_REPORTS_PER_PROJECT:
                raise ValueError("实验报告数量已达上限")
        return ExperimentReportRecord.from_dto(record)

    def list_for_project(
        self,
        project_id: str,
        *,
        experiment_id: str | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> ExperimentReportPage:
        """按创建时间倒序分页列出项目内实验报告。

        Args:
            project_id: 项目 ID。
            experiment_id: 可选，限定某实验下的报告。
            page: 页码。
            page_size: 每页大小，上限 200。

        Returns:
            分页的实验报告结果。

        Raises:
            ValueError: page_size 超出范围。
        """
        result_page_size = int(page_size)
        if not 1 <= result_page_size <= _MAX_PAGE_SIZE:
            raise ValueError("page_size 无效")
        result = self._repository().list(DataQuery(
            filters=self._project_filters(project_id, experiment_id=experiment_id),
            ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
            page=int(page),
            page_size=result_page_size,
        ))
        return ExperimentReportPage.from_dto(result)

    def get_for_project(self, project_id: str, report_id: str) -> ExperimentReportRecord | None:
        """在项目范围内读取单个实验报告；不存在或越权时返回 None。"""
        result = self._repository().list(DataQuery(
            filters=self._project_filters(project_id, report_id=report_id),
            page_size=1,
        ))
        return ExperimentReportRecord.from_dto(result.records[0]) if result.records else None

    def catalog_for_project(self, project_id: str, *, experiment_id: str | None = None, page: int = 1, page_size: int = 200) -> ExperimentReportCatalog:
        """分页返回项目内实验报告目录（不含快照正文的轻量摘要）。"""
        if not 1 <= page_size <= _MAX_PAGE_SIZE or not 1 <= page <= _MAX_REPORTS_PER_PROJECT:
            raise ValueError("报告目录分页无效")
        result = self._repository().list(DataQuery(
            filters=self._project_filters(project_id, experiment_id=experiment_id),
            ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
            page=page, page_size=page_size,
            select=("project_id", "experiment_id", "title", "format", "size_bytes", "created_by_user_id", "created_at", "updated_at"),
        ))
        return ExperimentReportCatalog(
            records=tuple(ExperimentReportSummary.from_dto(record) for record in result.records),
            total=result.total, page=result.page, page_size=result.page_size,
        )

    def get_by_idempotency_key(
        self,
        project_id: str,
        idempotency_key: str,
    ) -> ExperimentReportRecord | None:
        """按幂等键在项目内查询已创建的实验报告，用于重放去重。"""
        key = _required_text(idempotency_key, field="idempotency_key", maximum=128)
        result = self._repository().list(DataQuery(
            filters=(
                DataFilter(
                    "project_id", "eq",
                    _required_text(project_id, field="project_id", maximum=64),
                ),
                DataFilter("idempotency_key", "eq", key),
            ),
            page_size=1,
        ))
        if result.total not in {0, 1} or len(result.records) != result.total:
            raise ValueError("实验报告幂等查询响应无效")
        return ExperimentReportRecord.from_dto(result.records[0]) if result.records else None

    def _count_for_project(self, project_id: str, *, transaction=None) -> int:
        """经命名聚合查询项目内报告数量，校验返回标量有效。"""
        filters = DataPredicate.all_of(
            DataFilter("project_id", "eq", _required_text(project_id, field="project_id", maximum=64)),
        )
        result = self._repository(transaction).query_named(NamedQueryRequest(
            name=_COUNT_QUERY_NAME,
            filters=filters,
        ))
        if not isinstance(result, ScalarResultDTO) or result.name != _COUNT_QUERY_NAME:
            raise ValueError("实验报告计数查询返回无效")
        if isinstance(result.value, bool) or not isinstance(result.value, int) or result.value < 0:
            raise ValueError("实验报告计数查询返回无效")
        return result.value

    def count_for_project(self, project_id: str) -> int:
        """返回项目内实验报告总数。"""
        return self._count_for_project(project_id)

    def delete_for_project(self, project_id: str, report_id: str) -> bool:
        """按并发版本号 CAS 删除项目内报告；报告不存在时返回 False。

        Returns:
            True 表示已删除，False 表示目标不存在。
        """
        record = self.get_for_project(project_id, report_id)
        if record is None:
            return False
        data = self.__data
        with data.transaction() as transaction:
            self._repository(transaction).delete(
                RecordKey(record.id),
                expected_version=record.version,
            )
        return True


__all__ = (
    "ExperimentReportCatalog",
    "ExperimentReportSummary",
    "ExperimentReportDraft",
    "ExperimentReportPage",
    "ExperimentReportRecord",
    "ExperimentReportRepository",
)
