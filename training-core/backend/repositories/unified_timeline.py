"""Declared-data repository for unified training timeline events."""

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
    ScalarResultDTO,
)
from src.plugin_sdk.errors import PluginConflictError


@dataclass(frozen=True)
class UnifiedTimelineRecord:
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
    records: tuple[UnifiedTimelineRecord, ...]
    total: int


@dataclass(frozen=True)
class TimelineSummary:
    total: int
    by_source: Mapping[str, int]
    by_status: Mapping[str, int]
    node_uuids: tuple[str, ...]
    ranks: tuple[int, ...]
    first_wall_time: datetime | None
    last_wall_time: datetime | None


@dataclass(frozen=True)
class OutboxTimelineRecord:
    id: str
    event_type: str
    payload: Mapping[str, object]
    created_at: datetime | None


def _optional_id(value: object) -> str | None:
    return None if value in (None, "") else str(value)


def _optional_int(value: object) -> int | None:
    return None if value is None else int(value)


def _datetime(value: object) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _grouped(page: PageDTO, field: str) -> dict[object, int]:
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
    __slots__ = ("__data",)

    def __init__(self, data):
        self.__data = data

    def create(self, values: Mapping[str, object], *, source_key: str) -> UnifiedTimelineRecord:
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
        page = self.__data.repository("TrainingUnifiedTimelineEvent").list(DataQuery(
            filters=(DataFilter("source_key", "eq", source_key),), page_size=1,
        ))
        return UnifiedTimelineRecord.from_dto(page.records[0]) if page.records else None

    @staticmethod
    def filters(
        project_id: str, *, run_id: str | None = None, job_id: str | None = None,
        experiment_id: str | None = None, source: str | None = None,
        event_type: str | None = None, status: str | None = None,
        node_uuid: str | None = None, rank: int | None = None,
        cursor_wall_time: datetime | None = None,
    ) -> tuple[DataFilter, ...]:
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

    def list(self, filters: tuple[DataFilter, ...], *, limit: int) -> TimelinePage:
        page = self.__data.repository("TrainingUnifiedTimelineEvent").list(DataQuery(
            filters=filters,
            ordering=(DataSort("wall_time", "asc"), DataSort("created_at", "asc"), DataSort("id", "asc")),
            page=1, page_size=limit,
        ))
        return TimelinePage(tuple(UnifiedTimelineRecord.from_dto(item) for item in page.records), page.total)

    def summary(self, filters: tuple[DataFilter, ...]) -> TimelineSummary:
        repository = self.__data.repository("TrainingUnifiedTimelineEvent")
        predicate = DataPredicate.all_of(*filters)

        def query(name: str):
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
        filters = [
            DataFilter("aggregate_id", "eq", job_id),
            DataFilter("project_id", "eq", project_id),
        ]
        if event_id:
            filters.append(DataFilter("id", "eq", event_id))
        page = self.__data.repository("JobOutboxEvent").list(DataQuery(
            filters=tuple(filters),
            predicate=DataPredicate.negate(DataFilter("event_type", "in", excluded_event_types)),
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
            ))
        return tuple(result)


__all__ = (
    "OutboxTimelineRecord", "TimelinePage", "TimelineSummary",
    "UnifiedTimelineRecord", "UnifiedTimelineRepository",
)
