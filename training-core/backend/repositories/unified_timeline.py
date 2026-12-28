"""统一训练时间线事件的声明式数据仓储。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Mapping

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
    RecordKey,
    ScalarResultDTO,
)
from src.plugin_sdk.errors import PluginConflictError
from ..timeline_visibility import ordinary_technical_outbox, ordinary_technical_unified
from ..exceptions import IDORError


@dataclass(frozen=True)
class UnifiedTimelineRecord:
    """统一时间线事件记录：来源、类型、状态与负载。"""

    id: str
    run_id: str | None
    job_id: str | None
    project_id: str
    experiment_id: str | None
    source: str
    event_type: str
    label: str
    status: str
    step: int | None
    node_uuid: str
    rank: int | None
    wall_time: datetime | None
    actor: str
    summary: str
    payload: Mapping[str, object]
    source_key: str
    created_at: datetime | None
    created: bool = False

    @classmethod
    def from_dto(cls, record: RecordDTO) -> "UnifiedTimelineRecord":
        """从 Host 返回的 RecordDTO 构造时间线记录；payload 必须是对象。"""
        fields = record.fields
        payload = fields.get("payload_json")
        if not isinstance(payload, Mapping):
            raise ValueError("统一时间线 payload 无效")
        return cls(
            id=str(record.key.id),
            run_id=_optional_id(fields.get("run_id")),
            job_id=_optional_id(fields.get("job_id")),
            project_id=str(fields["project_id"]),
            experiment_id=_optional_id(fields.get("experiment_id")),
            source=str(fields["source"]), event_type=str(fields["event_type"]),
            label=str(fields.get("label") or ""), status=str(fields["status"]),
            step=_optional_int(fields.get("step")), node_uuid=str(fields.get("node_uuid") or ""),
            rank=_optional_int(fields.get("rank")), wall_time=_datetime(fields.get("wall_time")),
            actor=str(fields.get("actor") or ""), summary=str(fields.get("summary") or ""),
            payload=dict(payload), source_key=str(fields["source_key"]),
            created_at=_datetime(fields.get("created_at")), created=record.created,
        )


@dataclass(frozen=True)
class TimelinePage:
    """统一时间线分页结果。"""

    records: tuple[UnifiedTimelineRecord, ...]
    total: int


@dataclass(frozen=True)
class TimelineSummary:
    """统一时间线摘要：总数、按来源/状态分组、节点与秩及时间范围。"""

    total: int
    by_source: Mapping[str, int]
    by_status: Mapping[str, int]
    node_uuids: tuple[str, ...]
    ranks: tuple[int, ...]
    first_wall_time: datetime | None
    last_wall_time: datetime | None


@dataclass(frozen=True)
class OutboxTimelineRecord:
    """Outbox 事件投影记录：用于任务级时间线的领域事件。"""

    id: str
    event_type: str
    payload: Mapping[str, object]
    created_at: datetime | None
    failure_count: int = 0
    dead_lettered_at: datetime | None = None
    published: bool = False


def _optional_id(value: object) -> str | None:
    """把空值（None 或空串）规范化为 None，其余转为字符串。"""
    return None if value in (None, "") else str(value)


def _optional_int(value: object) -> int | None:
    """把 None 规范化为 None，其余转为 int。"""
    return None if value is None else int(value)


def _datetime(value: object) -> datetime | None:
    """把时间值解析为 datetime；空值返回 None，字符串支持 Z 后缀。"""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _grouped(page: PageDTO, field: str) -> dict[object, int]:
    """把分组计数分页响应聚合为 键到计数 的映射；计数类型非法抛错。"""
    result: dict[object, int] = {}
    for record in page.records:
        key = record.fields.get(field)
        value = record.fields.get("value")
        if key is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("统一时间线分组摘要无效")
        result[key] = value
    return result


class UnifiedTimelineRepository:
    """统一时间线仓储：幂等创建、按来源键读取、作用域判定与摘要统计。"""

    __slots__ = ("__data",)

    def __init__(self, data):
        """保存 DataClient 句柄。"""
        self.__data = data

    def create(self, values: Mapping[str, object], *, source_key: str) -> UnifiedTimelineRecord:
        """以 source_key 幂等创建时间线事件；已存在或冲突时返回既有记录。"""
        existing = self.get_by_source_key(source_key)
        if existing is not None:
            return existing
        payload = dict(values)
        payload.pop("source_key", None)
        try:
            record = self.__data.repository("TrainingUnifiedTimelineEvent").create(
                CreateRecord(payload), idempotency_key=source_key,
            )
        except PluginConflictError:
            existing = self.get_by_source_key(source_key)
            if existing is None:
                raise
            return existing
        return UnifiedTimelineRecord.from_dto(record)

    def get_by_source_key(self, source_key: str) -> UnifiedTimelineRecord | None:
        """按来源键读取时间线事件；不存在返回 None。"""
        page = self.__data.repository("TrainingUnifiedTimelineEvent").list(DataQuery(
            filters=(DataFilter("source_key", "eq", source_key),), page_size=1,
        ))
        return UnifiedTimelineRecord.from_dto(page.records[0]) if page.records else None

    def run_scope(self, project_id: str, run_id: str, *, job_id: str | None = None,
                  experiment_id: str | None = None) -> DataPredicate:
        """构造运行级时间线可见性谓词：校验 run/job/attempt 归属并限定作用域。"""
        run = self.__data.repository('TrackingRun').get(key=RecordKey(run_id),
            select=('project_id', 'experiment_id', 'job_id', 'attempt_id'))
        if run is None or str(run.fields['project_id']) != project_id:
            raise IDORError('运行记录不属于当前项目')
        run_exp = str(run.fields['experiment_id'])
        run_job = _optional_id(run.fields['job_id'])
        run_attempt = _optional_id(run.fields['attempt_id'])
        if (job_id is not None and job_id != run_job or experiment_id is not None and experiment_id != run_exp):
            raise IDORError('运行记录与任务或实验不匹配')
        exp_scope = DataPredicate.any_of(DataFilter('experiment_id', 'eq', run_exp), DataFilter('experiment_id', 'is_null', True))
        job_scope = DataFilter('job_id', 'is_null', True)
        if run_job:
            job_scope = DataPredicate.any_of(DataFilter('job_id', 'eq', run_job), job_scope)
        exact = DataPredicate.all_of(DataFilter('run_id', 'eq', run_id), exp_scope, job_scope)
        if not run_job:
            if run_attempt:
                raise IDORError('运行记录的尝试缺少关联任务')
            return exact
        job = self.__data.repository('TrainingJob').get(key=RecordKey(run_job), select=('project_id', 'experiment_id'))
        if job is None or str(job.fields['project_id']) != project_id or str(job.fields['experiment_id']) != run_exp:
            raise IDORError('运行记录关联任务身份不匹配')
        attempt_repo = self.__data.repository('TrainingJobAttempt')
        if run_attempt:
            attempt = attempt_repo.get(key=RecordKey(run_attempt), select=('job_id', 'project_id', 'experiment_id'))
            if (attempt is None or str(attempt.fields['job_id']) != run_job
                    or str(attempt.fields['project_id']) != project_id or str(attempt.fields['experiment_id']) != run_exp):
                raise IDORError('运行记录关联尝试身份不匹配')
        attempts = attempt_repo.list(DataQuery(filters=(DataFilter('job_id', 'eq', run_job),),
            page_size=2, select=('job_id', 'project_id', 'experiment_id')))
        # 没有 run/attempt 身份的任务级事件，仅当任务只有一次真实尝试
        # （或是无尝试的历史任务）时才可归属到本运行。
        if attempts.total > 1:
            return exact
        if attempts.total == 1:
            attempt = attempts.records[0]
            if (str(attempt.fields['job_id']) != run_job or str(attempt.fields['project_id']) != project_id
                    or str(attempt.fields['experiment_id']) != run_exp
                    or run_attempt is not None and str(attempt.key.id) != run_attempt):
                raise IDORError('运行记录关联尝试身份不匹配')
        elif run_attempt:
            raise IDORError('运行记录关联尝试不存在')
        return DataPredicate.any_of(exact, DataPredicate.all_of(
            DataFilter('run_id', 'is_null', True), DataFilter('job_id', 'eq', run_job), exp_scope,
        ))

    @staticmethod
    def filters(
        project_id: str, *, run_id: str | None = None, job_id: str | None = None,
        experiment_id: str | None = None, source: str | None = None,
        event_type: str | None = None, status: str | None = None,
        node_uuid: str | None = None, rank: int | None = None,
        cursor_wall_time: datetime | None = None,
    ) -> tuple[DataFilter, ...]:
        """构造时间线过滤条件；wall_time 游标按大于比较实现增量拉取。"""
        result = [DataFilter("project_id", "eq", project_id)]
        for field, value in (
            ("run_id", run_id), ("job_id", job_id), ("experiment_id", experiment_id),
            ("source", source), ("event_type", event_type), ("status", status),
            ("node_uuid", node_uuid), ("rank", rank),
        ):
            if value is not None:
                result.append(DataFilter(field, "eq", value))
        if cursor_wall_time is not None:
            result.append(DataFilter("wall_time", "gt", cursor_wall_time))
        return tuple(result)

    def list(self, filters: tuple[DataFilter, ...], *, limit: int,
             scope: DataPredicate | None = None, after: DataPredicate | None = None) -> TimelinePage:
        """按过滤与可见性谓词读取时间线事件页，按挂钟时间升序。"""
        visible = DataPredicate.negate(ordinary_technical_unified())
        predicate = DataPredicate.all_of(*(item for item in (visible, scope, after) if item is not None))
        page = self.__data.repository("TrainingUnifiedTimelineEvent").list(DataQuery(
            filters=filters,
            predicate=predicate,
            ordering=(DataSort("wall_time", "asc"), DataSort("created_at", "asc"), DataSort("id", "asc")),
            page=1, page_size=limit,
        ))
        return TimelinePage(tuple(UnifiedTimelineRecord.from_dto(item) for item in page.records), page.total)

    def summary(self, filters: tuple[DataFilter, ...], *, scope: DataPredicate | None = None) -> TimelineSummary:
        """聚合时间线摘要：总数、来源/状态/节点/秩分组与挂钟时间范围。"""
        repository = self.__data.repository("TrainingUnifiedTimelineEvent")
        predicate = DataPredicate.all_of(*filters, DataPredicate.negate(ordinary_technical_unified()),
                                         *((scope,) if scope is not None else ()))

        def query(name: str):
            """按命名查询执行统一时间线聚合请求。"""
            return repository.query_named(NamedQueryRequest(name=name, filters=predicate))

        total = query("timeline_count")
        sources = query("timeline_count_by_source")
        statuses = query("timeline_count_by_status")
        nodes = query("timeline_count_by_node")
        ranks = query("timeline_count_by_rank")
        first = query("timeline_min_wall_time")
        last = query("timeline_max_wall_time")
        if not all(isinstance(item, ScalarResultDTO) for item in (total, first, last)):
            raise ValueError("统一时间线标量摘要无效")
        if not all(isinstance(item, PageDTO) for item in (sources, statuses, nodes, ranks)):
            raise ValueError("统一时间线分组摘要无效")
        node_counts = _grouped(nodes, "node_uuid")
        rank_counts = _grouped(ranks, "rank")
        return TimelineSummary(
            total=int(total.value or 0),
            by_source={str(key): value for key, value in _grouped(sources, "source").items()},
            by_status={str(key): value for key, value in _grouped(statuses, "status").items()},
            node_uuids=tuple(sorted(str(key) for key in node_counts if str(key))),
            ranks=tuple(sorted(int(key) for key in rank_counts if key is not None)),
            first_wall_time=_datetime(first.value), last_wall_time=_datetime(last.value),
        )

    def list_outbox(
        self, *, job_id: str, project_id: str, event_id: str | None, limit: int,
        excluded_event_types: tuple[str, ...],
    ) -> tuple[OutboxTimelineRecord, ...]:
        """读取任务级 outbox 事件投影；排除指定类型与技术性事件。"""
        filters = [
            DataFilter("aggregate_id", "eq", job_id),
            DataFilter("project_id", "eq", project_id),
        ]
        if event_id:
            filters.append(DataFilter("id", "eq", event_id))
        page = self.__data.repository("JobOutboxEvent").list(DataQuery(
            filters=tuple(filters),
            predicate=DataPredicate.all_of(
                DataPredicate.negate(DataFilter("event_type", "in", excluded_event_types)),
                DataPredicate.negate(ordinary_technical_outbox()),
            ),
            ordering=(DataSort("created_at", "asc"), DataSort("id", "asc")),
            page=1, page_size=limit,
        ))
        result = []
        for record in page.records:
            payload = record.fields.get("payload_json")
            if not isinstance(payload, Mapping):
                raise ValueError("Outbox payload 无效")
            result.append(OutboxTimelineRecord(
                id=str(record.key.id), event_type=str(record.fields["event_type"]),
                payload=dict(payload), created_at=_datetime(record.fields.get("created_at")),
                failure_count=int(record.fields.get("failure_count") or 0),
                dead_lettered_at=_datetime(record.fields.get("dead_lettered_at")),
                published=bool(record.fields.get("published")),
            ))
        return tuple(result)


__all__ = (
    "OutboxTimelineRecord", "TimelinePage", "TimelineSummary",
    "UnifiedTimelineRecord", "UnifiedTimelineRepository",
)
