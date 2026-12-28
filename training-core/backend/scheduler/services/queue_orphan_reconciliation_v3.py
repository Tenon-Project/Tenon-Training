"""QueueEntry orphan 的声明式检测与提交后恢复意图。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from ..repositories import (
    QueueOrphanCandidate,
    QueueOrphanRecoveryResult,
    SchedulerDataRepository,
)
from .reconciliation_v3 import JOB_STATES, TERMINAL_JOB_STATES


def _strict_identity(value: object, *, field_name: str) -> str:
    """严格校验标识字符串：非空、无空白与控制字符、长度受限且可 UTF-8 编码。"""
    if (
        type(value) is not str
        or not value
        or value != value.strip()
        or len(value) > 128
        or any(
            character.isspace()
            or ord(character) < 32
            or ord(character) == 127
            for character in value
        )
    ):
        raise ValueError(f"{field_name} 无效")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} 必须是有效 UTF-8 文本") from exc
    return value


@dataclass(frozen=True)
class QueueOrphanJobState:
    """training-core resolver 返回的严格任务身份与状态。"""

    job_id: str
    state: str

    def __post_init__(self) -> None:
        """校验任务 ID 与状态取值是否合法。"""
        _strict_identity(self.job_id, field_name="job_id")
        if type(self.state) is not str or self.state not in JOB_STATES:
            raise ValueError("训练任务状态无效")


def _strict_count(value: object, *, field_name: str, maximum: int = 500) -> int:
    """严格校验计数为区间内的整数。"""
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError(f"{field_name} 无效")
    return value


@dataclass(frozen=True)
class QueueOrphanRecoveryIntent:
    """本地数据成功提交后可发布的 orphan 事件事实。"""

    entry_id: str
    job_id: str
    previous_state: str
    reason: str
    released_allocations: int

    def __post_init__(self) -> None:
        """校验条目与任务身份、前置状态、恢复原因格式及释放分配数上限。"""
        _strict_identity(self.entry_id, field_name="entry_id")
        _strict_identity(self.job_id, field_name="job_id")
        if type(self.previous_state) is not str or self.previous_state not in {
            "waiting",
            "allocating",
            "dispatched",
        }:
            raise ValueError("previous_state 无效")
        if type(self.reason) is not str:
            raise ValueError("orphan 恢复原因无效")
        if self.reason == "missing_job":
            pass
        elif self.reason.startswith("terminal_job:"):
            if self.reason.removeprefix("terminal_job:") not in TERMINAL_JOB_STATES:
                raise ValueError("orphan 恢复原因无效")
        else:
            raise ValueError("orphan 恢复原因无效")
        _strict_count(
            self.released_allocations,
            field_name="released_allocations",
            maximum=5_000,
        )


@dataclass(frozen=True)
class QueueOrphanReconciliationResult:
    """队列孤儿恢复的汇总计数、干跑标记与逐条目恢复意图集合。"""

    scanned: int
    orphaned: int
    cleaned: int
    errors: int
    dry_run: bool
    recovery_intents: tuple[QueueOrphanRecoveryIntent, ...]

    def __post_init__(self) -> None:
        """校验计数偏序关系、干跑约束，并重建意图集合验证内容与身份唯一性。"""
        scanned = _strict_count(self.scanned, field_name="scanned")
        orphaned = _strict_count(self.orphaned, field_name="orphaned")
        cleaned = _strict_count(self.cleaned, field_name="cleaned")
        errors = _strict_count(self.errors, field_name="errors")
        if (
            orphaned > scanned
            or cleaned > orphaned
            or errors > scanned
            or cleaned + errors > scanned
        ):
            raise ValueError("queue orphan 汇总计数无效")
        if type(self.dry_run) is not bool:
            raise ValueError("dry_run 必须是布尔值")
        if type(self.recovery_intents) is not tuple or any(
            type(intent) is not QueueOrphanRecoveryIntent
            for intent in self.recovery_intents
        ):
            raise ValueError("queue orphan 恢复意图集合无效")
        try:
            intents = tuple(QueueOrphanRecoveryIntent(
                entry_id=intent.entry_id,
                job_id=intent.job_id,
                previous_state=intent.previous_state,
                reason=intent.reason,
                released_allocations=intent.released_allocations,
            ) for intent in self.recovery_intents)
        except (TypeError, ValueError) as exc:
            raise ValueError("queue orphan 恢复意图内容无效") from exc
        if (
            len(intents) != cleaned
            or len({intent.entry_id for intent in intents}) != cleaned
            or len({intent.job_id for intent in intents}) != cleaned
            or (self.dry_run and (cleaned != 0 or intents))
        ):
            raise ValueError("queue orphan 恢复意图计数或身份无效")


def reconcile_queue_orphans(
    repository: SchedulerDataRepository,
    *,
    resolve_job_state: Callable[[str], QueueOrphanJobState | None],
    limit: int = 200,
    dry_run: bool = False,
) -> QueueOrphanReconciliationResult:
    """检测 missing/terminal job，并返回成功恢复后的冻结事件意图。

    Args:
        repository: 调度器声明式数据仓储。
        resolve_job_state: 按任务 ID 解析任务状态的回调，返回 None 表示任务已消失。
        limit: 单轮扫描的候选上限，取值 1..500。
        dry_run: 为 True 时只统计孤儿计数，不执行恢复也不产生意图。

    Returns:
        队列孤儿恢复汇总结果；单条目解析或恢复失败按 errors 计入而不中断整批。

    Raises:
        ValueError: limit 或 dry_run 非法，或候选批次校验失败。
    """
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("queue orphan 扫描 limit 必须在 1 到 500 之间")
    if type(dry_run) is not bool:
        raise ValueError("dry_run 必须为布尔值")
    candidates = _validated_candidates(
        repository.list_queue_orphan_candidates(limit=limit),
        limit=limit,
    )
    orphaned = cleaned = errors = 0
    intents: list[QueueOrphanRecoveryIntent] = []
    for candidate in candidates:
        try:
            resolved = resolve_job_state(candidate.job_id)
            if resolved is None:
                state = None
            elif type(resolved) is not QueueOrphanJobState or resolved.job_id != candidate.job_id:
                raise ValueError("训练任务状态解析结果无效")
            else:
                state = QueueOrphanJobState(
                    job_id=resolved.job_id,
                    state=resolved.state,
                ).state
        except Exception:
            errors += 1
            continue
        if state is not None and state not in TERMINAL_JOB_STATES:
            continue
        orphaned += 1
        if dry_run:
            continue
        reason = "missing_job" if state is None else f"terminal_job:{state}"
        try:
            recovery = repository.recover_terminal_queue_orphan(
                job_id=candidate.job_id,
                expected_entry_id=candidate.entry_id,
            )
            if type(recovery) is not QueueOrphanRecoveryResult:
                raise ValueError("queue orphan 恢复结果类型无效")
            recovery = QueueOrphanRecoveryResult(
                entry_id=recovery.entry_id,
                job_id=recovery.job_id,
                previous_state=recovery.previous_state,
                final_state=recovery.final_state,
                released_allocations=recovery.released_allocations,
                status=recovery.status,
            )
            if recovery.entry_id != candidate.entry_id or recovery.job_id != candidate.job_id:
                raise ValueError("queue orphan 恢复结果身份无效")
            if recovery.status == "skipped":
                continue
            intent = QueueOrphanRecoveryIntent(
                entry_id=recovery.entry_id,
                job_id=recovery.job_id,
                previous_state=recovery.previous_state,
                reason=reason,
                released_allocations=recovery.released_allocations,
            )
        except Exception:
            errors += 1
            continue
        cleaned += 1
        intents.append(intent)
    return QueueOrphanReconciliationResult(
        scanned=len(candidates),
        orphaned=orphaned,
        cleaned=cleaned,
        errors=errors,
        dry_run=dry_run,
        recovery_intents=tuple(intents),
    )


def _validated_candidates(value: object, *, limit: int) -> tuple[QueueOrphanCandidate, ...]:
    """校验候选批次：类型与上限、内容可重建、身份唯一且按 (job_id, entry_id) 有序。"""
    if type(value) is not tuple or len(value) > limit:
        raise ValueError("queue orphan 候选批次无效")
    if any(type(candidate) is not QueueOrphanCandidate for candidate in value):
        raise ValueError("queue orphan 候选类型无效")
    try:
        candidates = tuple(QueueOrphanCandidate(
            entry_id=candidate.entry_id,
            job_id=candidate.job_id,
            state=candidate.state,
            version=candidate.version,
        ) for candidate in value)
    except (TypeError, ValueError) as exc:
        raise ValueError("queue orphan 候选内容无效") from exc
    identities = tuple((candidate.job_id, candidate.entry_id) for candidate in candidates)
    if (
        len({candidate.entry_id for candidate in candidates}) != len(candidates)
        or len({candidate.job_id for candidate in candidates}) != len(candidates)
        or identities != tuple(sorted(identities))
    ):
        raise ValueError("queue orphan 候选身份或顺序无效")
    return candidates


__all__ = [
    "QueueOrphanJobState",
    "QueueOrphanReconciliationResult",
    "QueueOrphanRecoveryIntent",
    "reconcile_queue_orphans",
]
