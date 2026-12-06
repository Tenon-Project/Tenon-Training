"""Declared-data repository for automatic TrainingJob retry decisions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from src.plugin_sdk.data import (
    CreateRecord,
    DataClient,
    DataFilter,
    DataQuery,
    DataSort,
    PageDTO,
    RecordDTO,
    RecordKey,
    UpdateRecord,
)
from src.plugin_sdk.time import parse_datetime_value


_FIELDS = frozenset({
    "project_id", "submitted_by_user_id", "state", "retry_attempt",
    "auto_retry_enabled", "auto_retry_max_attempts", "auto_retry_backoff_seconds",
    "auto_retry_failure_types_json", "auto_retry_exhausted_at", "failure_type",
    "failure_reason", "actual_gpu_hours", "exit_code", "state_changed_at",
    "finished_at", "submitted_at", "auto_retry_handled_at",
})
_TERMINAL = ("failed", "preempted")


def _time(value: object, *, field: str, optional: bool = True) -> datetime | None:
    if value in (None, "") and optional:
        return None
    parsed = parse_datetime_value(value)
    if parsed is None or parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field} 必须是带时区时间")
    return parsed


@dataclass(frozen=True, slots=True)
class AutoRetryJob:
    id: str
    project_id: str
    submitted_by_user_id: int
    state: str
    retry_attempt: int
    enabled: bool
    max_attempts: int
    backoff_seconds: int
    failure_types: tuple[str, ...]
    exhausted_at: datetime | None
    handled_at: datetime | None
    failure_type: str
    failure_reason: str
    actual_gpu_hours: str | None
    exit_code: int | None
    state_changed_at: datetime | None
    finished_at: datetime | None
    submitted_at: datetime
    version: int

    @classmethod
    def from_dto(cls, value: object) -> "AutoRetryJob":
        if type(value) is not RecordDTO or value.relations or set(value.fields) != _FIELDS:
            raise ValueError("自动重试 job 返回字段无效")
        if type(value.version) is not int or value.version < 0:
            raise ValueError("自动重试 job 缺少并发版本")
        fields = value.fields
        failure_types = fields["auto_retry_failure_types_json"]
        if type(failure_types) is not list or any(type(item) is not str for item in failure_types):
            raise ValueError("自动重试 failure types 无效")
        user_id = fields["submitted_by_user_id"]
        integer_fields = (
            fields["retry_attempt"], fields["auto_retry_max_attempts"],
            fields["auto_retry_backoff_seconds"],
        )
        if type(user_id) is not int or user_id < 1 or any(type(item) is not int or item < 0 for item in integer_fields):
            raise ValueError("自动重试 job 数值字段无效")
        state = fields["state"]
        if type(state) is not str:
            raise ValueError("自动重试 job 状态无效")
        exit_code = fields["exit_code"]
        if exit_code is not None and type(exit_code) is not int:
            raise ValueError("自动重试 exit_code 无效")
        actual = fields["actual_gpu_hours"]
        return cls(
            id=str(value.key.id),
            project_id=str(fields["project_id"]),
            submitted_by_user_id=user_id,
            state=state,
            retry_attempt=integer_fields[0],
            enabled=fields["auto_retry_enabled"] is True,
            max_attempts=integer_fields[1],
            backoff_seconds=integer_fields[2],
            failure_types=tuple(failure_types),
            exhausted_at=_time(fields["auto_retry_exhausted_at"], field="auto_retry_exhausted_at"),
            handled_at=_time(fields["auto_retry_handled_at"], field="auto_retry_handled_at"),
            failure_type=str(fields["failure_type"] or ""),
            failure_reason=str(fields["failure_reason"] or ""),
            actual_gpu_hours=str(actual) if actual is not None else None,
            exit_code=exit_code,
            state_changed_at=_time(fields["state_changed_at"], field="state_changed_at"),
            finished_at=_time(fields["finished_at"], field="finished_at"),
            submitted_at=_time(fields["submitted_at"], field="submitted_at", optional=False),
            version=value.version,
        )


class AutoRetryRepository:
    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    @staticmethod
    def _job_query(job_id: str) -> DataQuery:
        return DataQuery(
            filters=(DataFilter("id", "eq", str(job_id)),),
            page_size=1,
            select=tuple(sorted(_FIELDS)),
        )

    def get(self, job_id: str) -> AutoRetryJob | None:
        page = self.__data.repository("TrainingJob").list(self._job_query(job_id))
        if type(page) is not PageDTO or page.total not in {0, 1} or len(page.records) != page.total:
            raise ValueError("自动重试 job 查询响应无效")
        return AutoRetryJob.from_dto(page.records[0]) if page.records else None

    def list_candidates(self, *, limit: int) -> tuple[AutoRetryJob, ...]:
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("自动重试扫描上限必须在 1 到 500 之间")
        page = self.__data.repository("TrainingJob").list(DataQuery(
            filters=(
                DataFilter("state", "in", _TERMINAL),
                DataFilter("auto_retry_enabled", "eq", True),
                DataFilter("actual_gpu_hours", "is_null", False),
                DataFilter("auto_retry_exhausted_at", "is_null", True),
                DataFilter("auto_retry_handled_at", "is_null", True),
            ),
            ordering=(
                DataSort("state_changed_at"), DataSort("finished_at"),
                DataSort("submitted_at"), DataSort("id"),
            ),
            page_size=limit,
            select=tuple(sorted(_FIELDS)),
        ))
        if (
            type(page) is not PageDTO
            or page.total < len(page.records)
            or len(page.records) > limit
        ):
            raise ValueError("自动重试候选分页响应无效")
        return tuple(AutoRetryJob.from_dto(item) for item in page.records)

    def find_retry(self, source_job_id: str, *, next_attempt: int) -> str | None:
        page = self.__data.repository("TrainingJob").list(DataQuery(
            filters=(
                DataFilter("derived_from_job_id", "eq", source_job_id),
                DataFilter("lineage_kind", "eq", "retry"),
                DataFilter("retry_attempt", "eq", next_attempt),
            ),
            page_size=1,
            select=("state",),
        ))
        if type(page) is not PageDTO or page.total not in {0, 1} or len(page.records) != page.total:
            raise ValueError("自动重试派生任务响应无效")
        return str(page.records[0].key.id) if page.records else None

    def mark_handled(self, job: AutoRetryJob, *, now: datetime) -> bool:
        with self.__data.transaction() as transaction:
            jobs = transaction.repository("TrainingJob")
            page = jobs.list(self._job_query(job.id))
            if not page.records:
                return False
            current = AutoRetryJob.from_dto(page.records[0])
            if current.handled_at is not None:
                return False
            jobs.update(
                RecordKey(current.id),
                UpdateRecord({"auto_retry_handled_at": now}),
                expected_version=current.version,
                select=("auto_retry_handled_at",),
            )
        return True

    def mark_exhausted(self, job: AutoRetryJob, *, now: datetime) -> bool:
        with self.__data.transaction() as transaction:
            jobs = transaction.repository("TrainingJob")
            page = jobs.list(self._job_query(job.id))
            if not page.records:
                return False
            current = AutoRetryJob.from_dto(page.records[0])
            if current.exhausted_at is not None or current.handled_at is not None:
                return False
            jobs.update(
                RecordKey(current.id),
                UpdateRecord({
                    "auto_retry_exhausted_at": now,
                    "auto_retry_handled_at": now,
                }),
                expected_version=current.version,
                select=("auto_retry_exhausted_at", "auto_retry_handled_at"),
            )
            transaction.repository("JobOutboxEvent").create(CreateRecord({
                "aggregate_id": current.id,
                "project_id": current.project_id,
                "event_type": "training.job.auto_retry_exhausted",
                "payload_json": {
                    "job_id": current.id,
                    "project_id": current.project_id,
                    "retry_attempt": current.retry_attempt,
                    "max_attempts": current.max_attempts,
                    "failure_type": current.failure_type,
                },
                "published": False,
            }), idempotency_key=f"auto-retry-exhausted:{current.id}", select=("event_type",))
        return True

    def record_retry_created(
        self,
        job: AutoRetryJob,
        *,
        retry_job_id: str,
        next_attempt: int,
        failure_type: str,
        now: datetime,
    ) -> bool:
        with self.__data.transaction() as transaction:
            jobs = transaction.repository("TrainingJob")
            page = jobs.list(self._job_query(job.id))
            if not page.records:
                return False
            current = AutoRetryJob.from_dto(page.records[0])
            if current.handled_at is not None:
                return False
            jobs.update(
                RecordKey(current.id),
                UpdateRecord({"auto_retry_handled_at": now}),
                expected_version=current.version,
                select=("auto_retry_handled_at",),
            )
            transaction.repository("JobOutboxEvent").create(CreateRecord({
                "aggregate_id": current.id,
                "project_id": current.project_id,
                "event_type": "training.job.auto_retry_created",
                "payload_json": {
                    "job_id": current.id,
                    "retry_job_id": retry_job_id,
                    "project_id": current.project_id,
                    "retry_attempt": next_attempt,
                    "failure_type": failure_type,
                },
                "published": False,
            }), idempotency_key=f"auto-retry-created:{current.id}:{next_attempt}", select=("event_type",))
        return True


__all__ = ("AutoRetryJob", "AutoRetryRepository")
