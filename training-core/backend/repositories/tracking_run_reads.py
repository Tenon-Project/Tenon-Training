"""训练 TrackingRun 的 SDK V3 项目范围只读仓储。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime

from src.plugin_sdk.data import DataFilter, DataQuery, DataSort, PageDTO, RecordDTO

from ..uuid_identifiers import canonical_uuid_text
from .run_presentation import project_run_presentations


_MAX_IDENTIFIER_LENGTH = 64
_MAX_BATCH_SIZE = 30
_MAX_PAGE_SIZE = 200


def _identifier(value: object, *, field: str) -> str:
    """校验标识符并归一为规范 UUID 文本形式。"""
    text = str(value or "").strip()
    if not text or len(text) > _MAX_IDENTIFIER_LENGTH:
        raise ValueError(f"{field} 无效")
    # DTO 主键以规范形式（小写带连字符）返回，归一后再做集合比较，
    # 避免无连字符/大写输入被误判为“不属于当前项目”。
    return canonical_uuid_text(text)


def _identifiers(values: tuple[object, ...] | list[object]) -> tuple[str, ...]:
    """校验并去重 run_id 数组；数量必须为正且不超过批量上限。"""
    if isinstance(values, str) or not isinstance(values, (tuple, list)):
        raise TypeError("run_ids 必须是数组")
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        identifier = _identifier(value, field="run_id")
        if identifier not in seen:
            seen.add(identifier)
            result.append(identifier)
    if not result or len(result) > _MAX_BATCH_SIZE:
        raise ValueError("run_ids 数量无效")
    return tuple(result)


def _timestamp(value: object) -> str | None:
    """把时间值规范化为 ISO 文本；空值返回 None。"""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


@dataclass(frozen=True)
class TrackingRunReadRecord:
    """TrackingRun 只读记录：核心字段加可选的展示标签。"""

    id: str
    project_id: str
    experiment_id: str
    job_id: str | None
    attempt_id: str | None
    name: str
    status: str
    source: str
    framework: str
    started_at: str | None
    ended_at: str | None
    created_at: str | None
    updated_at: str | None
    display_name: str = ""
    job_name: str = ""
    attempt_no: int | None = None

    @classmethod
    def from_dto(cls, record: RecordDTO) -> "TrackingRunReadRecord":
        """从 Host 返回的 RecordDTO 构造运行记录；空 job/attempt 归一为 None。"""
        fields = record.fields
        job_id = fields.get("job_id")
        attempt_id = fields.get("attempt_id")
        return cls(
            id=str(record.key.id),
            project_id=str(fields["project_id"]),
            experiment_id=str(fields["experiment_id"]),
            job_id=str(job_id) if job_id not in (None, "") else None,
            attempt_id=str(attempt_id) if attempt_id not in (None, "") else None,
            name=str(fields.get("name") or ""),
            status=str(fields.get("status") or ""),
            source=str(fields.get("source") or ""),
            framework=str(fields.get("framework") or ""),
            started_at=_timestamp(fields.get("started_at")),
            ended_at=_timestamp(fields.get("ended_at")),
            created_at=_timestamp(fields.get("created_at")),
            updated_at=_timestamp(fields.get("updated_at")),
        )


@dataclass(frozen=True)
class TrackingRunReadPage:
    """TrackingRun 只读分页结果。"""

    records: tuple[TrackingRunReadRecord, ...]
    total: int
    page: int
    page_size: int

    @classmethod
    def from_dto(cls, page: PageDTO) -> "TrackingRunReadPage":
        """从 Host 分页响应构造只读分页结果。"""
        return cls(
            records=tuple(TrackingRunReadRecord.from_dto(record) for record in page.records),
            total=int(page.total),
            page=int(page.page),
            page_size=int(page.page_size),
        )


class TrackingRunReadRepository:
    """固定批量校验 TrackingRun 所属项目，供运行对比等迁移服务复用。"""

    __slots__ = ("__data",)

    def __init__(self, data):
        """保存 DataClient 句柄。"""
        self.__data = data

    def _present(self, records: tuple[TrackingRunReadRecord, ...]) -> tuple[TrackingRunReadRecord, ...]:
        """为运行记录回填展示名、任务名与重试序号标签。"""
        labels = project_run_presentations(self.__data, [asdict(record) for record in records])
        return tuple(replace(record, **labels[record.id]) for record in records)

    def list_for_project(
        self,
        project_id: object,
        *,
        page: int = 1,
        page_size: int = 50,
    ) -> TrackingRunReadPage:
        """分页读取项目内运行列表，按创建时间倒序并回填展示标签。"""
        normalized_project_id = _identifier(project_id, field="project_id")
        normalized_page = int(page)
        normalized_page_size = int(page_size)
        if normalized_page < 1 or not 1 <= normalized_page_size <= _MAX_PAGE_SIZE:
            raise ValueError("分页参数无效")
        result = self.__data.repository("TrackingRun").list(DataQuery(
            filters=(DataFilter("project_id", "eq", normalized_project_id),),
            ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
            page=normalized_page,
            page_size=normalized_page_size,
        ))
        page_value = TrackingRunReadPage.from_dto(result)
        return replace(page_value, records=self._present(page_value.records))

    def get_for_project(
        self,
        project_id: object,
        run_id: object,
    ) -> TrackingRunReadRecord | None:
        """在项目范围内按 ID 读取运行记录；不存在返回 None。"""
        result = self.__data.repository("TrackingRun").list(DataQuery(
            filters=(
                DataFilter("project_id", "eq", _identifier(project_id, field="project_id")),
                DataFilter("id", "eq", _identifier(run_id, field="run_id")),
            ),
            page_size=1,
        ))
        return self._present((TrackingRunReadRecord.from_dto(result.records[0]),))[0] if result.records else None

    def require_for_project(
        self,
        project_id: object,
        run_ids: tuple[object, ...] | list[object],
    ) -> tuple[TrackingRunReadRecord, ...]:
        """批量校验 run_ids 全部属于项目；任一缺失或不匹配抛 PermissionError。"""
        normalized_project_id = _identifier(project_id, field="project_id")
        normalized_run_ids = _identifiers(run_ids)
        page = self.__data.repository("TrackingRun").list(DataQuery(
            filters=(
                DataFilter("project_id", "eq", normalized_project_id),
                DataFilter("id", "in", normalized_run_ids),
            ),
            page_size=len(normalized_run_ids),
        ))
        records = tuple(TrackingRunReadRecord.from_dto(record) for record in page.records)
        by_id = {record.id: record for record in records}
        if set(by_id) != set(normalized_run_ids):
            raise PermissionError("运行记录不存在或不属于当前项目")
        return self._present(tuple(by_id[run_id] for run_id in normalized_run_ids))


__all__ = (
    "TrackingRunReadPage",
    "TrackingRunReadRecord",
    "TrackingRunReadRepository",
)
