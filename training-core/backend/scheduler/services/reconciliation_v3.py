"""终态训练任务的声明式队列与 GPU 分配恢复用例。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from ..repositories import AllocationLeakRecoveryResult, SchedulerDataRepository


TERMINAL_JOB_STATES = frozenset({"completed", "failed", "cancelled", "preempted"})
JOB_STATES = frozenset({
    "queued",
    "allocating",
    "dispatching",
    "running",
    "completed",
    "failed",
    "cancelled",
    "preempted",
    "pending_approval",
    "blocked_no_runner",
    "pending_approval_unavailable",
})


def _strict_identity(value: object, *, field_name: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > 128
        or any(character.isspace() for character in value)
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise ValueError(f"{field_name} 无效")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} 必须是有效 UTF-8 文本") from exc
    return value


def _strict_count(value: object, *, field_name: str, maximum: int = 500) -> int:
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or not 0 <= value <= maximum
    ):
        raise ValueError(f"{field_name} 无效")
    return value


@dataclass(frozen=True)
class TerminalJobState:
    """training-core resolver 返回的最小任务身份与状态。"""

    job_id: str
    state: str

    def __post_init__(self) -> None:
        _strict_identity(self.job_id, field_name="job_id")
        if not isinstance(self.state, str) or self.state not in JOB_STATES:
            raise ValueError("训练任务状态无效")


@dataclass(frozen=True)
class TerminalJobRecoveryIntent:
    """事务提交后可安全发布的恢复事件意图。"""

    job_id: str
    reason: str
    released_allocations: int
    queue_completed: bool

    def __post_init__(self) -> None:
        _strict_identity(self.job_id, field_name="job_id")
        if not isinstance(self.reason, str):
            raise ValueError("恢复原因无效")
        if self.reason == "missing_job":
            pass
        elif self.reason.startswith("terminal_job:"):
            state = self.reason.removeprefix("terminal_job:")
            if state not in TERMINAL_JOB_STATES:
                raise ValueError("恢复原因无效")
        else:
            raise ValueError("恢复原因无效")
        _strict_count(
            self.released_allocations,
            field_name="released_allocations",
            maximum=5_000,
        )
        if not isinstance(self.queue_completed, bool):
            raise ValueError("queue_completed 必须是布尔值")
        if self.released_allocations == 0 and not self.queue_completed:
            raise ValueError("空恢复结果不得生成意图")


@dataclass(frozen=True)
class TerminalJobReconciliationResult:
    scanned: int
    orphaned: int
    recovered: int
    errors: int
    recovery_intents: tuple[TerminalJobRecoveryIntent, ...]

    def __post_init__(self) -> None:
        scanned = _strict_count(self.scanned, field_name="scanned")
        orphaned = _strict_count(self.orphaned, field_name="orphaned")
        recovered = _strict_count(self.recovered, field_name="recovered")
        errors = _strict_count(self.errors, field_name="errors")
        if (
            orphaned > scanned
            or recovered > orphaned
            or errors > scanned
            or recovered + errors > scanned
        ):
            raise ValueError("恢复汇总计数无效")
        if not isinstance(self.recovery_intents, tuple) or any(
            type(intent) is not TerminalJobRecoveryIntent
            for intent in self.recovery_intents
        ):
            raise ValueError("恢复意图集合无效")
        if len(self.recovery_intents) != recovered or len({
            intent.job_id for intent in self.recovery_intents
        }) != len(self.recovery_intents):
            raise ValueError("恢复意图计数或身份无效")


def reconcile_terminal_jobs(
    repository: SchedulerDataRepository,
    *,
    resolve_job_state: Callable[[str], TerminalJobState | None],
    limit: int = 200,
    dry_run: bool = False,
) -> TerminalJobReconciliationResult:
    """恢复终态或已丢失训练任务遗留的队列与 GPU 分配。

    ``resolve_job_state`` 是事务外的跨插件查询；它只能返回已校验的冻结 DTO
    或 ``None``（任务不存在）。恢复数据时统一委托仓储的原子操作，调用方在
    函数成功返回后再依据 ``recovery_intents`` 发布审计、事件或实时通知。
    """
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
        raise ValueError("恢复扫描条目上限无效")
    if not isinstance(dry_run, bool):
        raise ValueError("dry_run 必须为布尔值")

    candidate_job_ids = _validated_candidate_job_ids(
        repository.list_active_gpu_allocation_job_ids(limit=limit),
        limit=limit,
    )
    orphaned = recovered = errors = 0
    intents: list[TerminalJobRecoveryIntent] = []

    for job_id in candidate_job_ids:
        try:
            resolved = resolve_job_state(job_id)
            if resolved is None:
                state = None
            elif type(resolved) is not TerminalJobState or resolved.job_id != job_id:
                raise ValueError("训练任务状态解析结果无效")
            else:
                state = resolved.state
        except Exception:
            errors += 1
            continue
        reason = "missing_job" if state is None else f"terminal_job:{state}"
        if state is not None and state not in TERMINAL_JOB_STATES:
            continue
        orphaned += 1
        if dry_run:
            continue
        try:
            recovery = repository.recover_terminal_job_allocation_leak(job_id=job_id)
            if type(recovery) is not AllocationLeakRecoveryResult or recovery.job_id != job_id:
                raise ValueError("泄漏恢复结果身份无效")
            if recovery.entry is not None and recovery.entry.job_id != job_id:
                raise ValueError("泄漏恢复队列身份无效")
            if recovery.already_recovered:
                continue
            intent = _recovery_intent(job_id, reason, recovery)
        except Exception:
            errors += 1
            continue
        recovered += 1
        intents.append(intent)

    return TerminalJobReconciliationResult(
        scanned=len(candidate_job_ids),
        orphaned=orphaned,
        recovered=recovered,
        errors=errors,
        recovery_intents=tuple(intents),
    )


def _validated_candidate_job_ids(value: object, *, limit: int) -> tuple[str, ...]:
    if not isinstance(value, tuple) or len(value) > limit:
        raise ValueError("恢复候选批次无效")
    try:
        job_ids = tuple(_strict_identity(job_id, field_name="候选 job_id") for job_id in value)
    except ValueError as exc:
        raise ValueError("恢复候选身份无效") from exc
    if len(set(job_ids)) != len(job_ids) or job_ids != tuple(sorted(job_ids)):
        raise ValueError("恢复候选顺序或唯一性无效")
    return job_ids


def _recovery_intent(
    job_id: str,
    reason: str,
    recovery: AllocationLeakRecoveryResult,
) -> TerminalJobRecoveryIntent:
    return TerminalJobRecoveryIntent(
        job_id=job_id,
        reason=reason,
        released_allocations=recovery.released_allocations,
        queue_completed=recovery.queue_completed,
    )


__all__ = [
    "JOB_STATES",
    "TERMINAL_JOB_STATES",
    "TerminalJobState",
    "TerminalJobReconciliationResult",
    "TerminalJobRecoveryIntent",
    "reconcile_terminal_jobs",
]
