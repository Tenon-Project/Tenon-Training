"""训练任务预算结算的原子声明式数据写入。"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN

from src.plugin_sdk.data import (
    CreateRecord,
    DataClient,
    DataFilter,
    DataQuery,
    DataSort,
    DataTransaction,
    PageDTO,
    RecordDTO,
    RecordKey,
    UpdateRecord,
)
from src.plugin_sdk.errors import PluginConflictError

from ..dtos import BudgetSettleResult
from ..exceptions import InvalidStateTransition, NotFound, ValidationError
from ..models import JobState


ALLOWED_TERMINAL_OUTCOMES = frozenset({
    JobState.COMPLETED, JobState.FAILED, JobState.CANCELLED, JobState.PREEMPTED,
})
_JOB_FIELDS = frozenset({
    "project_id", "state", "reserved_gpu_hours", "actual_gpu_hours", "entrypoint",
    "failure_type", "failure_reason", "exit_code", "finished_at", "version", "gpu_request_json",
    "assigned_gpu_alloc_ids_json",
})
_PROJECT_FIELDS = frozenset({
    "budget_source_user_id", "pool_total_gpu_hours", "pool_used_gpu_hours",
    "pool_reserved_gpu_hours", "over_committed", "version",
})
_POOL_FIELDS = frozenset({"user_id", "used_this_cycle", "reserved_this_cycle", "version"})
_ATTEMPT_FIELDS = frozenset({
    "job_id", "attempt_no", "state", "failure_type", "failure_reason", "exit_code",
    "finished_at", "version",
})
_CPU_ATTEMPT_FIELDS = _ATTEMPT_FIELDS | {"assigned_gpu_alloc_ids_json", "artifact_delivery_json"}
_CANCEL_EVENT_TYPES = ("training.job.cancel_requested", "training.job.cancelled")
_GPU_HOUR_QUANTUM = Decimal("0.000001")


def _decimal(value: object, *, field: str) -> Decimal:
    """把 GPU 时长解析为量化到微小时的有限非负 Decimal；非法抛 ValidationError。"""
    if isinstance(value, bool):
        raise ValidationError(f"{field} 必须是非负数字")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValidationError(f"{field} 必须是非负数字") from exc
    if not result.is_finite() or result < 0:
        raise ValidationError(f"{field} 必须是非负数字")
    try:
        return result.quantize(_GPU_HOUR_QUANTUM, rounding=ROUND_HALF_EVEN)
    except InvalidOperation as exc:
        raise ValidationError(f"{field} 超出允许精度或范围") from exc


def _one(page: object, *, label: str) -> RecordDTO | None:
    """校验单行响应形状并返回记录；无命中返回 None。"""
    if type(page) is not PageDTO or page.total not in {0, 1} or len(page.records) != page.total:
        raise ValueError(f"{label} Host 响应无效")
    return page.records[0] if page.records else None


def _record(record: object, fields: frozenset[str], *, label: str) -> RecordDTO:
    """校验记录字段集与并发版本一致。"""
    if (
        type(record) is not RecordDTO
        or record.relations
        or set(record.fields) != fields
        or type(record.version) is not int
        or record.fields["version"] != record.version
    ):
        raise ValueError(f"{label} Host 返回字段无效")
    return record


@dataclass(frozen=True, slots=True)
class SettlementCommit:
    """结算提交结果：结算结论、写入的事件 id 与是否重放。"""

    result: BudgetSettleResult
    event_ids: tuple[str, ...]
    replayed: bool


class SettlementUnitOfWork:
    """预算结算工作单元：任务、项目与用户池额度的同事务 CAS 结算。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """要求传入精确类型的 DataClient，防止误用鸭子类型对象。"""
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    @staticmethod
    def _job(repository, job_id: str) -> RecordDTO:
        """按主键读取任务结算字段；任务不存在抛 NotFound。"""
        value = repository.get(key=RecordKey(job_id), select=tuple(sorted(_JOB_FIELDS)))
        if value is None:
            raise NotFound("训练任务不存在")
        return _record(value, _JOB_FIELDS, label="TrainingJob settlement")

    @staticmethod
    def _has_cancel_intent(repository, job_id: str) -> bool:
        """判断任务是否已有取消请求/已取消意图事件。"""
        page = repository.list(DataQuery(
            filters=(
                DataFilter("aggregate_id", "eq", job_id),
                DataFilter("event_type", "in", _CANCEL_EVENT_TYPES),
            ),
            page_size=1,
            select=("event_type",),
        ))
        if type(page) is not PageDTO or len(page.records) > 1 or page.total < len(page.records):
            raise ValueError("JobOutboxEvent cancel intent Host 响应无效")
        return page.total > 0

    @staticmethod
    def _existing(job: RecordDTO, *, final_state: str | None = None) -> BudgetSettleResult:
        """基于已结算任务记录构造结算结论（幂等重放路径）。"""
        actual = _decimal(job.fields["actual_gpu_hours"], field="actual_gpu_hours")
        reserved = _decimal(job.fields["reserved_gpu_hours"], field="reserved_gpu_hours")
        return BudgetSettleResult(
            job_id=str(job.key.id), settled=True,
            refund_amount=max(reserved - actual, Decimal("0")),
            charge_amount=actual, final_state=final_state or str(job.fields["state"]),
            actual_gpu_hours=actual, over_commit_cleared=False,
        )

    @staticmethod
    def _latest_attempt(repository, job_id: str, *, include_gpu_evidence: bool = False) -> RecordDTO | None:
        """读取任务最新一次尝试记录；不存在返回 None。"""
        fields = _CPU_ATTEMPT_FIELDS if include_gpu_evidence else _ATTEMPT_FIELDS
        page = repository.list(DataQuery(
            filters=(DataFilter("job_id", "eq", job_id),),
            ordering=(DataSort("attempt_no", "desc"),), page_size=1,
            select=tuple(sorted(fields)),
        ))
        if (
            type(page) is not PageDTO
            or len(page.records) not in {0, 1}
            or page.total < len(page.records)
            or (page.total == 0) != (len(page.records) == 0)
        ):
            raise ValueError("TrainingJobAttempt settlement Host 响应无效")
        value = page.records[0] if page.records else None
        return None if value is None else _record(value, fields, label="TrainingJobAttempt settlement")

    @classmethod
    def _sync_attempt(
        cls, repository, job_id: str, *, outcome: str, now: datetime,
        failure_type: str, failure_reason: str, exit_code: object,
        attempt: RecordDTO | None | object = ...,
    ) -> None:
        """把最新尝试记录的终态、失败信息与完成时间同步为结算结论。"""
        if attempt is ...:
            attempt = cls._latest_attempt(repository, job_id)
        if attempt is None:
            return
        values = {
            "state": outcome,
            "failure_type": failure_type,
            "failure_reason": failure_reason,
            "exit_code": exit_code,
            "finished_at": attempt.fields["finished_at"] or now,
        }
        repository.update(
            RecordKey(attempt.key.id), UpdateRecord(values),
            expected_version=attempt.version, select=tuple(sorted(_ATTEMPT_FIELDS)),
        )

    @classmethod
    def _sync_tracking_runs(
        cls, repository, job_id: str, *, outcome: str, now: datetime,
        cancel_corrected: bool = False,
    ) -> None:
        """分页同步任务关联 TrackingRun 的状态与结束时间，与任务终态对齐。"""
        target_status = {
            JobState.COMPLETED: "finished",
            JobState.FAILED: "failed",
            JobState.CANCELLED: "cancelled",
            JobState.PREEMPTED: "killed",
        }.get(outcome)
        if not target_status:
            return
        allowed_from = ("running", "failed") if cancel_corrected else ("running",)
        page_no = 1
        while True:
            page = repository.list(DataQuery(
                filters=(DataFilter("job_id", "eq", job_id),),
                ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
                page=page_no,
                page_size=50,
                select=("status", "ended_at", "version"),
            ))
            if not page.records:
                break
            for record in page.records:
                if str(record.fields.get("status") or "") not in allowed_from:
                    continue
                repository.update(
                    RecordKey(record.key.id),
                    UpdateRecord({
                        "status": target_status,
                        "ended_at": record.fields.get("ended_at") or now,
                    }),
                    expected_version=record.version,
                    select=("status", "ended_at", "version"),
                )
            if len(page.records) < 50:
                break
            page_no += 1

    @staticmethod
    def _event(repository, *, job_id: str, project_id: str, event_type: str,
               payload: dict[str, object], idempotency_key: str) -> tuple[str, bool]:
        """幂等写入结算领域事件；返回事件 id 与是否新建。"""
        event = repository.create(CreateRecord({
            "aggregate_id": job_id, "project_id": project_id, "event_type": event_type,
            "payload_json": payload, "published": False,
        }), idempotency_key=idempotency_key, select=("event_type",))
        if type(event) is not RecordDTO or set(event.fields) != {"event_type"}:
            raise ValueError("JobOutboxEvent settlement Host 响应无效")
        return str(event.key.id), bool(event.created)

    def settle(
        self, *, job_id: str, actual_gpu_hours: object, outcome: str,
        actor_user_id: int, caller_plugin_id: str, now: datetime,
        transaction: DataTransaction | None = None,
    ) -> SettlementCommit:
        """结算任务的 GPU 预算：校验入参后执行结算，并发冲突时按幂等重放处理。

        Args:
            job_id: 任务 ID。
            actual_gpu_hours: 实际消耗的 GPU 小时数。
            outcome: 终态结论，必须属于 ALLOWED_TERMINAL_OUTCOMES。
            actor_user_id: 发起结算的用户 ID。
            caller_plugin_id: 调用方插件 ID。
            now: 结算时间（必须含时区）。
            transaction: 可选的既有事务；冲突时不再重试。

        Returns:
            结算提交结果；重放时 event_ids 为空。

        Raises:
            InvalidStateTransition: 终态结论非法。
            ValidationError: 入参或额度校验失败。
            NotFound: 任务或项目不存在。
            PluginConflictError: 并发 CAS 冲突且无既有事务。
        """
        if outcome not in ALLOWED_TERMINAL_OUTCOMES:
            raise InvalidStateTransition(current="?", requested=outcome)
        if type(actor_user_id) is not int or actor_user_id < 0:
            raise ValidationError("actor_user_id 无效")
        if type(now) is not datetime or now.tzinfo is None:
            raise ValidationError("结算时间必须包含时区")
        if type(caller_plugin_id) is not str or not caller_plugin_id:
            raise ValidationError("caller_plugin_id 无效")
        actual = _decimal(actual_gpu_hours, field="actual_gpu_hours")
        try:
            return self._settle_once(
                job_id=job_id, actual=actual, outcome=outcome, actor_user_id=actor_user_id,
                caller_plugin_id=caller_plugin_id, now=now, transaction=transaction,
            )
        except PluginConflictError:
            if transaction is not None:
                raise
            current = self._job(self.__data.repository("TrainingJob"), job_id)
            if current.fields["actual_gpu_hours"] is not None:
                return SettlementCommit(self._existing(current), (), True)
            raise

    def _settle_once(
        self, *, job_id: str, actual: Decimal, outcome: str, actor_user_id: int,
        caller_plugin_id: str, now: datetime,
        transaction: DataTransaction | None = None,
    ) -> SettlementCommit:
        """单次结算：取分配守护锁，处理取消纠正，按 CAS 结算任务/项目/用户池。"""
        scope = self.__data.transaction() if transaction is None else nullcontext(transaction)
        with scope as transaction:
            from ..scheduler.repositories import SchedulerDataRepository
            SchedulerDataRepository(self.__data)._acquire_job_allocation_guard(transaction, job_id)
            jobs = transaction.repository("TrainingJob")
            outboxes = transaction.repository("JobOutboxEvent")
            job = self._job(jobs, job_id)
            from .cancellation_fence import pending_fence, require_cleanup
            if pending_fence(transaction, job_id) is not None:
                require_cleanup(transaction, job_id)
                outcome = JobState.CANCELLED
            cancel_intent = outcome == JobState.FAILED and self._has_cancel_intent(outboxes, job_id)
            effective = JobState.CANCELLED if cancel_intent else outcome
            if job.fields["actual_gpu_hours"] is not None:
                event_ids: list[str] = []
                if cancel_intent and job.fields["state"] != JobState.CANCELLED:
                    corrected = jobs.update(
                        RecordKey(job_id), UpdateRecord({
                            "state": JobState.CANCELLED, "failure_type": "user_cancelled",
                            "failure_reason": "用户已取消训练任务",
                            "finished_at": job.fields["finished_at"] or now,
                        }), expected_version=job.version, select=tuple(sorted(_JOB_FIELDS)),
                    )
                    job = _record(corrected, _JOB_FIELDS, label="TrainingJob settlement correction")
                    event_id, created = self._event(
                        outboxes, job_id=job_id, project_id=str(job.fields["project_id"]),
                        event_type="training.job.state_changed",
                        payload={
                            "job_id": job_id, "project_id": str(job.fields["project_id"]),
                            "new_state": JobState.CANCELLED,
                            "reason": "cancel_request_precedes_runner_failure",
                            "actor_user_id": actor_user_id, "caller_plugin_id": caller_plugin_id,
                        }, idempotency_key=f"settlement-cancel-correction:{job_id}",
                    )
                    if created:
                        event_ids.append(event_id)
                self._sync_attempt(
                    transaction.repository("TrainingJobAttempt"), job_id, outcome=effective, now=now,
                    failure_type=str(job.fields["failure_type"] or ""),
                    failure_reason=str(job.fields["failure_reason"] or ""),
                    exit_code=job.fields["exit_code"],
                )
                self._sync_tracking_runs(
                    transaction.repository("TrackingRun"), job_id, outcome=effective, now=now,
                    cancel_corrected=cancel_intent,
                )
                return SettlementCommit(self._existing(job, final_state=effective), tuple(event_ids), True)

            reserved = _decimal(job.fields["reserved_gpu_hours"], field="reserved_gpu_hours")
            gpu_request = job.fields["gpu_request_json"]
            is_cpu_task = isinstance(gpu_request, Mapping) and gpu_request.get("kind") == "cpu"
            latest_attempt = ...
            if is_cpu_task:
                latest_attempt = self._latest_attempt(
                    transaction.repository("TrainingJobAttempt"), job_id, include_gpu_evidence=True,
                )
                delivery = latest_attempt.fields["artifact_delivery_json"] if latest_attempt else None
                reliable = delivery.get("reliable_exit") if isinstance(delivery, Mapping) else None
                reliable_gpu = bool(reliable) and (
                    not isinstance(reliable, Mapping) or bool(reliable.get("allocation_ids"))
                    or ("actual_gpu_hours" in reliable
                        and _decimal(reliable["actual_gpu_hours"], field="reliable actual_gpu_hours") != 0)
                )
                allocation = transaction.repository("GpuAllocation").list(DataQuery(
                    filters=(DataFilter("job_id", "eq", job_id),), page_size=1, select=("job_id",),
                ))
                if (type(allocation) is not PageDTO or len(allocation.records) > 1
                        or allocation.total < len(allocation.records)
                        or (allocation.total == 0) != (len(allocation.records) == 0)):
                    raise ValueError("GpuAllocation settlement Host 响应无效")
                if (reserved or job.fields["assigned_gpu_alloc_ids_json"] or allocation.total or reliable_gpu
                        or (latest_attempt and latest_attempt.fields["assigned_gpu_alloc_ids_json"])):
                    raise ValidationError("CPU 任务存在 GPU 分配或计费证据，请先核实资源与任务类型")
                actual = Decimal("0")
            project_id = str(job.fields["project_id"])
            projects = transaction.repository("Project")
            project = _one(projects.list(DataQuery(
                filters=(DataFilter("id", "eq", project_id),), page_size=1,
                select=tuple(sorted(_PROJECT_FIELDS)),
            )), label="Project settlement")
            if project is None:
                raise NotFound("项目不存在")
            project = _record(project, _PROJECT_FIELDS, label="Project settlement")
            project_reserved = _decimal(project.fields["pool_reserved_gpu_hours"], field="pool_reserved_gpu_hours")
            if reserved > project_reserved:
                raise ValidationError("项目预留额度小于任务结算额度")
            new_project_reserved = project_reserved - reserved
            project_total = _decimal(project.fields["pool_total_gpu_hours"], field="pool_total_gpu_hours")
            budget_changed = not is_cpu_task or reserved > 0 or actual > 0
            clear_over_commit = budget_changed and bool(project.fields["over_committed"]) and new_project_reserved <= project_total
            if budget_changed:
                projects.update(
                    RecordKey(project_id), UpdateRecord({
                        "pool_reserved_gpu_hours": new_project_reserved,
                        "pool_used_gpu_hours": _decimal(project.fields["pool_used_gpu_hours"], field="pool_used_gpu_hours") + actual,
                        "over_committed": False if clear_over_commit else bool(project.fields["over_committed"]),
                    }), expected_version=project.version, select=tuple(sorted(_PROJECT_FIELDS)),
                )

            pools = transaction.repository("UserResourcePool")
            pool = _one(pools.list(DataQuery(
                filters=(DataFilter("user_id", "eq", project.fields["budget_source_user_id"]),),
                page_size=1, select=tuple(sorted(_POOL_FIELDS)),
            )), label="UserResourcePool settlement")
            if pool is not None and budget_changed:
                pool = _record(pool, _POOL_FIELDS, label="UserResourcePool settlement")
                pool_reserved = _decimal(pool.fields["reserved_this_cycle"], field="reserved_this_cycle")
                if reserved > pool_reserved:
                    raise ValidationError("用户预留额度小于任务结算额度")
                pools.update(
                    RecordKey(pool.key.id), UpdateRecord({
                        "reserved_this_cycle": pool_reserved - reserved,
                        "used_this_cycle": _decimal(pool.fields["used_this_cycle"], field="used_this_cycle") + actual,
                    }), expected_version=pool.version, select=tuple(sorted(_POOL_FIELDS)),
                )

            old_state = str(job.fields["state"])
            failure_type = str(job.fields["failure_type"] or "")
            failure_reason = str(job.fields["failure_reason"] or "")
            if effective == JobState.CANCELLED:
                by_user = cancel_intent or failure_type == "user_cancelled"
                failure_type = "user_cancelled" if by_user else ""
                failure_reason = "用户已取消训练任务" if by_user else ""
            updated = jobs.update(
                RecordKey(job_id), UpdateRecord({
                    "actual_gpu_hours": actual, "state": effective,
                    "failure_type": failure_type, "failure_reason": failure_reason,
                    "finished_at": job.fields["finished_at"] or now,
                }), expected_version=job.version, select=tuple(sorted(_JOB_FIELDS)),
            )
            updated = _record(updated, _JOB_FIELDS, label="TrainingJob settlement update")
            self._sync_attempt(
                transaction.repository("TrainingJobAttempt"), job_id, outcome=effective, now=now,
                failure_type=failure_type, failure_reason=failure_reason,
                exit_code=updated.fields["exit_code"], attempt=latest_attempt,
            )
            self._sync_tracking_runs(
                transaction.repository("TrackingRun"), job_id, outcome=effective, now=now,
                cancel_corrected=cancel_intent,
            )

            refund = max(reserved - actual, Decimal("0"))
            event_ids: list[str] = []
            if cancel_intent and old_state != effective:
                event_id, created = self._event(
                    outboxes, job_id=job_id, project_id=project_id,
                    event_type="training.job.state_changed",
                    payload={
                        "job_id": job_id, "project_id": project_id, "old_state": old_state,
                        "new_state": effective, "reason": "cancel_request_precedes_runner_failure",
                        "actor_user_id": actor_user_id, "caller_plugin_id": caller_plugin_id,
                    }, idempotency_key=f"settlement-cancel-correction:{job_id}",
                )
                if created:
                    event_ids.append(event_id)
            event_id, created = self._event(
                outboxes, job_id=job_id, project_id=project_id,
                event_type="training.job.settled",
                payload={
                    "job_id": job_id, "job_name": str(job.fields["entrypoint"] or "").strip() or "未命名任务",
                    "project_id": project_id, "reserved_gpu_hours": str(reserved),
                    "actual_gpu_hours": str(actual), "refund_amount": str(refund),
                    "charge_amount": str(actual), "final_state": effective,
                    "over_commit_cleared": clear_over_commit,
                    "actor_user_id": actor_user_id, "caller_plugin_id": caller_plugin_id,
                }, idempotency_key=f"settled:{job_id}",
            )
            if created:
                event_ids.append(event_id)
            if clear_over_commit:
                event_id, created = self._event(
                    outboxes, job_id=project_id, project_id=project_id,
                    event_type="training.project.over_commit_cleared",
                    payload={"project_id": project_id, "pool_total_gpu_hours": str(project_total)},
                    idempotency_key=f"over-commit-cleared:{project_id}:{job_id}",
                )
                if created:
                    event_ids.append(event_id)
            return SettlementCommit(
                BudgetSettleResult(
                    job_id=job_id, settled=True, refund_amount=refund, charge_amount=actual,
                    final_state=effective, actual_gpu_hours=actual,
                    over_commit_cleared=clear_over_commit,
                ), tuple(event_ids), False,
            )


__all__ = ("ALLOWED_TERMINAL_OUTCOMES", "SettlementCommit", "SettlementUnitOfWork")
