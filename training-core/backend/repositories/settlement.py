"""Atomic declared-data budget settlement for TrainingJob."""

from __future__ import annotations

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
    "failure_type", "failure_reason", "exit_code", "finished_at", "version",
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
_CANCEL_EVENT_TYPES = ("training.job.cancel_requested", "training.job.cancelled")
_GPU_HOUR_QUANTUM = Decimal("0.000001")


def _decimal(value: object, *, field: str) -> Decimal:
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
    if type(page) is not PageDTO or page.total not in {0, 1} or len(page.records) != page.total:
        raise ValueError(f"{label} Host 响应无效")
    return page.records[0] if page.records else None


def _record(record: object, fields: frozenset[str], *, label: str) -> RecordDTO:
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
    result: BudgetSettleResult
    event_ids: tuple[str, ...]
    replayed: bool


class SettlementUnitOfWork:
    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    @staticmethod
    def _job(repository, job_id: str) -> RecordDTO:
        value = repository.get(key=RecordKey(job_id), select=tuple(sorted(_JOB_FIELDS)))
        if value is None:
            raise NotFound("训练任务不存在")
        return _record(value, _JOB_FIELDS, label="TrainingJob settlement")

    @staticmethod
    def _has_cancel_intent(repository, job_id: str) -> bool:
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
        actual = _decimal(job.fields["actual_gpu_hours"], field="actual_gpu_hours")
        reserved = _decimal(job.fields["reserved_gpu_hours"], field="reserved_gpu_hours")
        return BudgetSettleResult(
            job_id=str(job.key.id), settled=True,
            refund_amount=max(reserved - actual, Decimal("0")),
            charge_amount=actual, final_state=final_state or str(job.fields["state"]),
            actual_gpu_hours=actual, over_commit_cleared=False,
        )

    @staticmethod
    def _latest_attempt(repository, job_id: str) -> RecordDTO | None:
        page = repository.list(DataQuery(
            filters=(DataFilter("job_id", "eq", job_id),),
            ordering=(DataSort("attempt_no", "desc"),), page_size=1,
            select=tuple(sorted(_ATTEMPT_FIELDS)),
        ))
        if (
            type(page) is not PageDTO
            or len(page.records) not in {0, 1}
            or page.total < len(page.records)
            or (page.total == 0) != (len(page.records) == 0)
        ):
            raise ValueError("TrainingJobAttempt settlement Host 响应无效")
        value = page.records[0] if page.records else None
        return None if value is None else _record(value, _ATTEMPT_FIELDS, label="TrainingJobAttempt settlement")

    @classmethod
    def _sync_attempt(
        cls, repository, job_id: str, *, outcome: str, now: datetime,
        failure_type: str, failure_reason: str, exit_code: object,
    ) -> None:
        attempt = cls._latest_attempt(repository, job_id)
        if attempt is None:
            return
        values = {
            "state": outcome,
            "failure_type": "" if outcome == JobState.CANCELLED else failure_type,
            "failure_reason": "" if outcome == JobState.CANCELLED else failure_reason,
            "exit_code": exit_code,
            "finished_at": attempt.fields["finished_at"] or now,
        }
        repository.update(
            RecordKey(attempt.key.id), UpdateRecord(values),
            expected_version=attempt.version, select=tuple(sorted(_ATTEMPT_FIELDS)),
        )

    @staticmethod
    def _event(repository, *, job_id: str, project_id: str, event_type: str,
               payload: dict[str, object], idempotency_key: str) -> tuple[str, bool]:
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
        scope = self.__data.transaction() if transaction is None else nullcontext(transaction)
        with scope as transaction:
            jobs = transaction.repository("TrainingJob")
            outboxes = transaction.repository("JobOutboxEvent")
            job = self._job(jobs, job_id)
            cancel_intent = outcome == JobState.FAILED and self._has_cancel_intent(outboxes, job_id)
            effective = JobState.CANCELLED if cancel_intent else outcome
            if job.fields["actual_gpu_hours"] is not None:
                event_ids: list[str] = []
                if cancel_intent and job.fields["state"] != JobState.CANCELLED:
                    corrected = jobs.update(
                        RecordKey(job_id), UpdateRecord({
                            "state": JobState.CANCELLED, "failure_type": "", "failure_reason": "",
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
                return SettlementCommit(self._existing(job, final_state=effective), tuple(event_ids), True)

            reserved = _decimal(job.fields["reserved_gpu_hours"], field="reserved_gpu_hours")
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
            clear_over_commit = bool(project.fields["over_committed"]) and new_project_reserved <= project_total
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
            if pool is not None:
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
            failure_type = "" if effective == JobState.CANCELLED else str(job.fields["failure_type"] or "")
            failure_reason = "" if effective == JobState.CANCELLED else str(job.fields["failure_reason"] or "")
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
                exit_code=updated.fields["exit_code"],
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
