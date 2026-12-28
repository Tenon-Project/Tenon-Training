"""任务时间线与失败诊断读模型的声明式持久化。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Mapping

from src.plugin_sdk.data import (
    CreateRecord, DataFilter, DataPredicate, DataQuery, DataSort, NamedQueryRequest, PageDTO, RecordKey, UpdateRecord,
)

from ..exceptions import NotFound
from ..timeline_visibility import PROJECTION_EVENT_TYPES, ordinary_technical_outbox


_JOB_FIELDS = (
    "experiment_id", "project_id", "submitted_by_user_id", "state", "submitted_at",
    "started_at", "state_changed_at", "finished_at", "actual_gpu_hours", "exit_code",
    "max_runtime_seconds", "runner_kind", "runner_exec_handle", "assigned_node_uuids_json",
)
_EVENT_FIELDS = ("event_type", "payload_json", "created_at", "published", "failure_count", "dead_lettered_at")
_LOG_FIELDS = ("job_id", "seq", "level", "object_key", "byte_size", "lines_count", "created_at")
_TIMELINE_FIELDS = (
    "job_id", "project_id", "experiment_id", "phase", "label", "status", "started_at",
    "ended_at", "duration_seconds", "actor", "error_code", "error_summary",
    "audit_event_id", "event_type", "source", "source_key", "created_at", "updated_at",
    "version",
)
_DIAG_FIELDS = (
    "job_id", "project_id", "code", "title", "severity", "summary", "suggestion",
    "requires_approval", "source", "first_detected_at", "last_detected_at", "resolved_at",
    "version", "idempotency_key",
)

@dataclass(frozen=True, slots=True)
class DiagnosisCount:
    """按任务与严重级别聚合的未解决诊断计数。"""

    job_id: str
    project_id: str
    severity: str
    count: int


def _time(value):
    """将 Host 返回的时间值解析为 datetime；空值返回 None。"""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


@dataclass(frozen=True, slots=True)
class TimelineJob:
    """时间线视图所需的最小任务字段集合。"""

    id: str
    experiment_id: str | None
    project_id: str
    submitted_by_user_id: int
    state: str
    submitted_at: datetime
    started_at: datetime | None
    state_changed_at: datetime | None
    finished_at: datetime | None
    actual_gpu_hours: object
    exit_code: int | None
    max_runtime_seconds: int
    runner_kind: str
    runner_exec_handle: str
    assigned_node_uuids_json: tuple[str, ...]

    @classmethod
    def from_dto(cls, value):
        """从 Host 返回的 RecordDTO 构造时间线任务视图。"""
        fields = value.fields
        return cls(
            id=str(value.key.id),
            experiment_id=None if fields["experiment_id"] in (None, "") else str(fields["experiment_id"]),
            project_id=str(fields["project_id"]),
            submitted_by_user_id=int(fields["submitted_by_user_id"]), state=str(fields["state"]),
            submitted_at=_time(fields["submitted_at"]), started_at=_time(fields["started_at"]),
            state_changed_at=_time(fields["state_changed_at"]), finished_at=_time(fields["finished_at"]),
            actual_gpu_hours=fields["actual_gpu_hours"],
            exit_code=None if fields["exit_code"] is None else int(fields["exit_code"]),
            max_runtime_seconds=int(fields["max_runtime_seconds"] or 0),
            runner_kind=str(fields["runner_kind"] or ""),
            runner_exec_handle=str(fields["runner_exec_handle"] or ""),
            assigned_node_uuids_json=tuple(str(item) for item in fields["assigned_node_uuids_json"]),
        )


@dataclass(frozen=True, slots=True)
class TimelineOutboxEvent:
    """时间线展示用的 outbox 事件读模型。"""

    id: str
    event_type: str
    payload_json: Mapping[str, object]
    created_at: datetime
    published: bool = False
    failure_count: int = 0
    dead_lettered_at: datetime | None = None

    @classmethod
    def from_dto(cls, value):
        """从 Host 返回的 RecordDTO 构造 outbox 事件读模型。"""
        return cls(
            id=str(value.key.id), event_type=str(value.fields["event_type"]),
            payload_json=dict(value.fields["payload_json"]),
            created_at=_time(value.fields["created_at"]),
            published=bool(value.fields["published"]), failure_count=int(value.fields["failure_count"]),
            dead_lettered_at=_time(value.fields["dead_lettered_at"]),
        )


@dataclass(frozen=True, slots=True)
class TimelineLogChunk:
    """任务日志分块读模型，含对象 key 与行数字节数。"""

    id: str
    job_id: str
    seq: int
    level: str
    object_key: str
    byte_size: int
    lines_count: int
    created_at: datetime

    @classmethod
    def from_dto(cls, value):
        """从 Host 返回的 RecordDTO 构造日志分块读模型。"""
        fields = value.fields
        return cls(
            id=str(value.key.id), job_id=str(fields["job_id"]), seq=int(fields["seq"]),
            level=str(fields["level"]), object_key=str(fields["object_key"]),
            byte_size=int(fields["byte_size"] or 0), lines_count=int(fields["lines_count"] or 0),
            created_at=_time(fields["created_at"]),
        )


@dataclass(frozen=True, slots=True)
class DiagnosisRecord:
    """失败诊断记录，含检测时间、解决时间与审批标记。"""

    id: str
    job_id: str
    project_id: str
    code: str
    title: str
    severity: str
    summary: str
    suggestion: str
    requires_approval: bool
    source: str
    first_detected_at: datetime
    last_detected_at: datetime
    resolved_at: datetime | None
    version: int

    @classmethod
    def from_dto(cls, value):
        """从 Host 返回的 RecordDTO 构造诊断记录。"""
        fields = value.fields
        return cls(
            id=str(value.key.id), job_id=str(fields["job_id"]), project_id=str(fields["project_id"]),
            code=str(fields["code"]), title=str(fields["title"]), severity=str(fields["severity"]),
            summary=str(fields["summary"]), suggestion=str(fields["suggestion"]),
            requires_approval=bool(fields["requires_approval"]), source=str(fields["source"]),
            first_detected_at=_time(fields["first_detected_at"]),
            last_detected_at=_time(fields["last_detected_at"]),
            resolved_at=_time(fields["resolved_at"]), version=value.version,
        )


class JobObservabilityRepository:
    """任务可观测性仓储：时间线、日志、事件与失败诊断的读写。"""

    __slots__ = ("__data",)

    def __init__(self, data) -> None:
        """保存数据客户端。"""
        self.__data = data

    def job(self, job_id: str) -> TimelineJob | None:
        """按主键读取任务时间线视图；不存在返回 None。"""
        value = self.__data.repository("TrainingJob").get(key=RecordKey(job_id), select=_JOB_FIELDS)
        return None if value is None else TimelineJob.from_dto(value)

    def events(self, job_id: str, *, event_type: str | None = None, limit: int = 500):
        """读取任务相关 outbox 事件；未指定类型时排除投影事件与常规技术事件。"""
        filters = [DataFilter("aggregate_id", "eq", job_id)]
        predicate = None
        if event_type:
            filters.append(DataFilter("event_type", "eq", event_type))
        else:
            predicate = DataPredicate.all_of(
                DataPredicate.negate(DataFilter("event_type", "in", PROJECTION_EVENT_TYPES)),
                DataPredicate.negate(ordinary_technical_outbox()),
            )
        ordering = (
            (DataSort("created_at", "desc"), DataSort("id", "desc"))
            if event_type
            else (DataSort("created_at"), DataSort("id"))
        )
        page = self.__data.repository("JobOutboxEvent").list(DataQuery(
            filters=tuple(filters), predicate=predicate,
            ordering=ordering,
            page_size=limit, select=_EVENT_FIELDS,
        ))
        return tuple(TimelineOutboxEvent.from_dto(item) for item in page.records)

    def event_page(self, job_id: str, project_id: str, *, technical: bool, limit: int, page: int = 1):
        """分页读取任务事件：technical 决定只看技术事件还是只看业务事件。"""
        normal = ordinary_technical_outbox()
        predicate = normal if technical else DataPredicate.all_of(
            DataPredicate.negate(DataFilter("event_type", "in", PROJECTION_EVENT_TYPES)),
            DataPredicate.negate(normal),
        )
        result = self.__data.repository("JobOutboxEvent").list(DataQuery(
            filters=(DataFilter("aggregate_id", "eq", job_id), DataFilter("project_id", "eq", project_id)),
            predicate=predicate, ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
            page=page, page_size=limit, select=_EVENT_FIELDS,
        ))
        return tuple(TimelineOutboxEvent.from_dto(item) for item in reversed(result.records)), result.total

    def log_count(self, job_id: str) -> int:
        """统计任务日志分块总数。"""
        page = self.__data.repository("TrainingJobLogChunk").list(DataQuery(
            filters=(DataFilter("job_id", "eq", job_id),), page_size=1, select=("seq",),
        ))
        return page.total

    def logs(self, job_id: str, *, limit: int = 4):
        """取最新若干日志分块，按时间正序返回。"""
        page = self.__data.repository("TrainingJobLogChunk").list(DataQuery(
            filters=(DataFilter("job_id", "eq", job_id),),
            ordering=(DataSort("created_at", "desc"), DataSort("seq", "desc")), page_size=limit,
            select=_LOG_FIELDS,
        ))
        return tuple(TimelineLogChunk.from_dto(item) for item in reversed(page.records))

    @staticmethod
    def _one(repository, filters, fields):
        """读取满足过滤条件的第一条记录；无命中返回 None。"""
        page = repository.list(DataQuery(filters=tuple(filters), page_size=1, select=fields))
        return page.records[0] if page.records else None

    def persist_timeline(self, job: TimelineJob, items: tuple[dict[str, object], ...]):
        """按 source_key 幂等落盘时间线事件：新建或仅更新有差异的字段。"""
        created = updated = 0
        repository = self.__data.repository("TrainingJobTimelineEvent")
        for values in items:
            source_key = str(values.pop("source_key"))
            current = self._one(repository, (DataFilter("source_key", "eq", source_key),), _TIMELINE_FIELDS)
            if current is None:
                result = repository.create(
                    CreateRecord(values), idempotency_key=source_key, select=_TIMELINE_FIELDS,
                )
                created += int(bool(result.created))
                continue
            changes = {
                key: value for key, value in values.items()
                if current.fields.get(key) != value
            }
            if changes:
                repository.update(
                    RecordKey(current.key.id), UpdateRecord(changes),
                    expected_version=current.version, select=_TIMELINE_FIELDS,
                )
                updated += 1
        return {"created": created, "updated": updated}

    def persist_diagnostics(
        self,
        job: TimelineJob,
        items: tuple[dict[str, object], ...],
        *,
        now: datetime,
        preserve_codes: frozenset[str] = frozenset(),
    ):
        """事务内按 code 幂等落盘诊断，并把本轮未出现的旧诊断标记为已解决。

        Args:
            job: 目标任务的视图记录。
            items: 本轮诊断条目。
            now: 判定解决的时间。
            preserve_codes: 需保留不解决的 code 集合。

        Returns:
            含 created/updated/resolved 计数与本轮 code 列表的字典。
        """
        created = updated = resolved = 0
        codes = []
        with self.__data.transaction() as transaction:
            repository = transaction.repository("TrainingFailureDiagnosis")
            for values in items:
                code = str(values["code"])
                codes.append(code)
                current = self._one(repository, (
                    DataFilter("job_id", "eq", job.id), DataFilter("code", "eq", code),
                ), _DIAG_FIELDS)
                if current is None:
                    result = repository.create(
                        CreateRecord(values), idempotency_key=f"diagnosis:{job.id}:{code}",
                        select=_DIAG_FIELDS,
                    )
                    created += int(bool(result.created))
                    continue
                changes = {
                    key: value for key, value in values.items()
                    if current.fields.get(key) != value
                }
                if changes:
                    repository.update(
                        RecordKey(current.key.id), UpdateRecord(changes),
                        expected_version=current.version, select=_DIAG_FIELDS,
                    )
                    updated += 1
            active = repository.list(DataQuery(
                filters=(DataFilter("job_id", "eq", job.id), DataFilter("resolved_at", "is_null", True)),
                page_size=500, select=_DIAG_FIELDS,
            ))
            for value in active.records:
                code = str(value.fields["code"])
                if code in codes or code in preserve_codes:
                    continue
                if code == "dispatch_uncertain" and str(job.state or "") in {"allocating", "dispatching"}:
                    continue
                repository.update(
                    RecordKey(value.key.id), UpdateRecord({"resolved_at": now}),
                    expected_version=value.version, select=_DIAG_FIELDS,
                )
                resolved += 1
        return {"created": created, "updated": updated, "resolved": resolved, "codes": codes}

    def upsert_dispatch_uncertain_diagnosis(
        self,
        *,
        job_id: str,
        project_id: str,
        summary: str,
        suggestion: str,
    ) -> None:
        """为派发进入 uncertain 状态的任务幂等写入或刷新持久化诊断，不改动任务版本。"""
        code = "dispatch_uncertain"
        values = {
            "job_id": str(job_id),
            "code": code,
            "project_id": str(project_id),
            "title": "派发状态不确定",
            "severity": "warning",
            "summary": str(summary or "")[:1000],
            "suggestion": str(suggestion or "")[:1000],
            "requires_approval": False,
            "source": "dispatch",
            "resolved_at": None,
        }
        with self.__data.transaction() as transaction:
            repository = transaction.repository("TrainingFailureDiagnosis")
            current = self._one(repository, (
                DataFilter("job_id", "eq", str(job_id)), DataFilter("code", "eq", code),
            ), _DIAG_FIELDS)
            if current is None:
                repository.create(
                    CreateRecord(values),
                    idempotency_key=f"diagnosis:{job_id}:{code}",
                    select=_DIAG_FIELDS,
                )
                return
            changes = {
                key: value for key, value in values.items()
                if current.fields.get(key) != value
            }
            if changes:
                repository.update(
                    RecordKey(current.key.id),
                    UpdateRecord(changes),
                    expected_version=current.version,
                    select=_DIAG_FIELDS,
                )

    def resolve_dispatch_uncertain_diagnosis(self, job_id: str, *, now: datetime) -> None:
        """在管理员重置 uncertain 派发后标记对应诊断为已解决。"""
        with self.__data.transaction() as transaction:
            repository = transaction.repository("TrainingFailureDiagnosis")
            current = self._one(repository, (
                DataFilter("job_id", "eq", str(job_id)),
                DataFilter("code", "eq", "dispatch_uncertain"),
                DataFilter("resolved_at", "is_null", True),
            ), _DIAG_FIELDS)
            if current is None:
                return
            repository.update(
                RecordKey(current.key.id),
                UpdateRecord({"resolved_at": now}),
                expected_version=current.version,
                select=_DIAG_FIELDS,
            )

    def diagnosis_counts(self, job_ids: tuple[str, ...]) -> tuple[DiagnosisCount, ...]:
        """经命名聚合统计各任务未解决诊断数（按严重级别分组）。"""
        if not job_ids:
            return ()
        page = self.__data.repository("TrainingFailureDiagnosis").query_named(NamedQueryRequest(
            name="job_diagnosis_count_by_scope",
            filters=DataPredicate.all_of(
                DataFilter("job_id", "in", job_ids),
                DataFilter("resolved_at", "is_null", True),
            ),
        ))
        if not isinstance(page, PageDTO):
            raise ValueError("Invalid diagnosis count response")
        groups = []
        for record in page.records:
            count = record.fields["value"]
            if type(count) is not int or count < 0:
                raise ValueError("Invalid diagnosis count")
            groups.append(DiagnosisCount(
                job_id=str(record.fields["job_id"]), project_id=str(record.fields["project_id"]),
                severity=str(record.fields["severity"]), count=count,
            ))
        return tuple(groups)

    def diagnoses(
        self,
        job_id: str,
        *,
        code: str | None = None,
        include_resolved: bool = False,
    ):
        """读取任务诊断列表，可按 code 过滤、可选包含已解决项。"""
        filters = [DataFilter("job_id", "eq", job_id)]
        if not include_resolved:
            filters.append(DataFilter("resolved_at", "is_null", True))
        if code:
            filters.append(DataFilter("code", "eq", code))
        page = self.__data.repository("TrainingFailureDiagnosis").list(DataQuery(
            filters=tuple(filters), ordering=(DataSort("severity", "desc"), DataSort("code")),
            page_size=500, select=_DIAG_FIELDS,
        ))
        return tuple(DiagnosisRecord.from_dto(item) for item in page.records)

    def diagnosis(self, job_id: str, code: str) -> DiagnosisRecord | None:
        """按任务与诊断 code 读取单条诊断；不存在返回 None。"""
        value = self._one(self.__data.repository("TrainingFailureDiagnosis"), (
            DataFilter("job_id", "eq", job_id), DataFilter("code", "eq", code),
        ), _DIAG_FIELDS)
        return None if value is None else DiagnosisRecord.from_dto(value)

    def resolve(self, job: TimelineJob, code: str, *, now: datetime, payload: dict[str, object]):
        """标记诊断为已解决并写入解决事件 outbox。

        Returns:
            (诊断记录, 是否本次实际标记) 元组；已解决时返回 (原记录, False)。

        Raises:
            NotFound: 诊断不存在。
        """
        with self.__data.transaction() as transaction:
            diagnoses = transaction.repository("TrainingFailureDiagnosis")
            value = self._one(diagnoses, (
                DataFilter("job_id", "eq", job.id), DataFilter("project_id", "eq", job.project_id),
                DataFilter("code", "eq", code),
            ), _DIAG_FIELDS)
            if value is None:
                raise NotFound("诊断不存在")
            current = DiagnosisRecord.from_dto(value)
            if current.resolved_at is not None:
                return current, False
            updated = diagnoses.update(
                RecordKey(current.id), UpdateRecord({"resolved_at": now}),
                expected_version=current.version, select=_DIAG_FIELDS,
            )
            result = DiagnosisRecord.from_dto(updated)
            self._create_outbox(transaction, job, "training.job.diagnosis.resolved", payload)
            return result, True

    @staticmethod
    def _create_outbox(data, job: TimelineJob, event_type: str, payload: dict[str, object]):
        """写入可观测性 outbox 事件，幂等键由任务、事件类型与载荷摘要派生。"""
        return data.repository("JobOutboxEvent").create(CreateRecord({
            "aggregate_id": job.id, "project_id": job.project_id,
            "event_type": event_type, "payload_json": payload, "published": False,
        }), idempotency_key=(
            "observability:" + hashlib.sha256(
                (
                    f"{job.id}:{event_type}:"
                    + json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
                ).encode(),
            ).hexdigest()
        ))

    def create_outbox(self, job: TimelineJob, event_type: str, payload: dict[str, object]):
        """在非事务上下文中写入可观测性 outbox 事件。"""
        return self._create_outbox(self.__data, job, event_type, payload)


__all__ = (
    "DiagnosisRecord", "JobObservabilityRepository", "TimelineJob", "TimelineLogChunk",
    "TimelineOutboxEvent",
)
