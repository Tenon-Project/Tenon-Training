"""TrainingJob 自动重试决策的声明式数据仓储。"""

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
    """把时间字段解析为带时区的 datetime。

    Args:
        value: 原始时间取值。
        field: 字段名，用于错误信息。
        optional: 取值为空时是否允许返回 ``None``。

    Returns:
        带时区的 ``datetime``；``optional`` 为真且取值为空时返回 ``None``。

    Raises:
        ValueError: 无法解析，或缺少时区信息。
    """
    if value in (None, "") and optional:
        return None
    parsed = parse_datetime_value(value)
    if parsed is None or parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field} 必须是带时区时间")
    return parsed


@dataclass(frozen=True, slots=True)
class AutoRetryJob:
    """自动重试决策所需的任务只读快照。

    Attributes:
        id: 任务 ID。
        project_id: 所属项目 ID。
        submitted_by_user_id: 提交人用户 ID。
        state: 任务状态。
        retry_attempt: 当前重试序号。
        enabled: 是否开启自动重试。
        max_attempts: 最大重试次数。
        backoff_seconds: 退避秒数。
        failure_types: 允许触发重试的失败类型。
        exhausted_at: 重试耗尽时间。
        handled_at: 已被自动重试流程处理的时间。
        failure_type: 本次失败类型。
        failure_reason: 本次失败原因。
        actual_gpu_hours: 实际 GPU 时。
        exit_code: 退出码。
        state_changed_at: 状态变更时间。
        finished_at: 结束时间。
        submitted_at: 提交时间。
        version: 乐观锁版本号。
    """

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
        """从宿主数据记录构造任务快照，逐字段校验类型与取值范围。

        Raises:
            ValueError: 记录类型、字段集、版本号、失败类型、数值字段、状态、
                退出码或时间字段非法。
        """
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
    """自动重试仓储：扫描候选任务并原子登记处理结果与耗尽事件。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """绑定插件声明式数据客户端。

        Raises:
            TypeError: 传入的不是精确的 ``DataClient``。
        """
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    @staticmethod
    def _job_query(job_id: str) -> DataQuery:
        """构造按 ID 精确读取单个任务的查询。"""
        return DataQuery(
            filters=(DataFilter("id", "eq", str(job_id)),),
            page_size=1,
            select=tuple(sorted(_FIELDS)),
        )

    def get(self, job_id: str) -> AutoRetryJob | None:
        """按 ID 读取任务快照。

        Returns:
            任务快照；不存在时返回 ``None``。

        Raises:
            ValueError: 分页响应形状非法。
        """
        page = self.__data.repository("TrainingJob").list(self._job_query(job_id))
        if type(page) is not PageDTO or page.total not in {0, 1} or len(page.records) != page.total:
            raise ValueError("自动重试 job 查询响应无效")
        return AutoRetryJob.from_dto(page.records[0]) if page.records else None

    def list_candidates(self, *, limit: int) -> tuple[AutoRetryJob, ...]:
        """扫描待自动重试的终态任务候选。

        候选条件：处于终态、开启自动重试、已结算实际 GPU 时、未耗尽且未处理。

        Args:
            limit: 单轮扫描上限，必须在 1 到 500 之间。

        Returns:
            候选任务元组，按状态变更时间等字段升序。

        Raises:
            ValueError: 上限越界或分页响应形状非法。
        """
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
        """查找指定序号的重试派生任务是否已存在。

        Args:
            source_job_id: 原任务 ID。
            next_attempt: 即将使用的重试序号。

        Returns:
            派生任务 ID；不存在时返回 ``None``。

        Raises:
            ValueError: 分页响应形状非法。
        """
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
        """带版本号标记任务已被自动重试流程处理。

        Args:
            job: 任务快照，版本号必须与库内一致。
            now: 处理时间。

        Returns:
            本次是否实际写入；任务已不存在或已被处理时返回 ``False``。
        """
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
        """标记重试次数耗尽并写入幂等的耗尽 Outbox 事件。

        Args:
            job: 任务快照。
            now: 耗尽时间。

        Returns:
            本次是否实际写入；任务已不存在、已耗尽或已处理时返回 ``False``。
        """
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
        """登记已创建的重试派生任务：标记源任务已处理并写入创建事件。

        Args:
            job: 源任务快照。
            retry_job_id: 新建的重试任务 ID。
            next_attempt: 本次重试序号，参与事件幂等键。
            failure_type: 触发重试的失败类型。
            now: 处理时间。

        Returns:
            本次是否实际写入；源任务已不存在或已被处理时返回 ``False``。
        """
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
