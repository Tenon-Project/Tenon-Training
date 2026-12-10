"""声明式队列优先级老化用例。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from ..repositories import QueueEntryAgingBatch, QueueEntryAgingResult, SchedulerDataRepository


@dataclass(frozen=True)
class PriorityAgingConfig:
    """V3 单页优先级老化配置。"""

    threshold_seconds: int
    boost_per_tick: int
    max_priority: int
    limit: int = 200

    def __post_init__(self) -> None:
        for field_name, value, minimum, maximum in (
            ("threshold_seconds", self.threshold_seconds, 1, 7 * 24 * 3600),
            ("boost_per_tick", self.boost_per_tick, 1, 1_000),
            ("max_priority", self.max_priority, -1_000, 1_000),
            ("limit", self.limit, 1, 500),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or not minimum <= value <= maximum
            ):
                raise ValueError(f"{field_name} 无效")


@dataclass(frozen=True)
class PriorityAgingResult:
    """本轮候选处理完毕后的不可变计数。"""

    aged_job_ids: tuple[str, ...]
    skipped: int
    capped: int

    def __post_init__(self) -> None:
        if not isinstance(self.aged_job_ids, tuple):
            raise TypeError("aged_job_ids 必须是 tuple")
        seen: set[str] = set()
        for job_id in self.aged_job_ids:
            _strict_identity(job_id, field_name="aged_job_id")
            if job_id in seen:
                raise ValueError("aged_job_ids 不得重复")
            seen.add(job_id)
        for field_name, value in (("skipped", self.skipped), ("capped", self.capped)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field_name} 必须是非负整数")
        if len(self.aged_job_ids) + self.skipped + self.capped > 500:
            raise ValueError("优先级老化结果总计不得超过 500")


def _aware_datetime(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} 必须是带时区的 datetime")
    return value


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


def apply_priority_aging(
    repository: SchedulerDataRepository,
    *,
    now: datetime,
    config: PriorityAgingConfig,
) -> PriorityAgingResult:
    """提升真正过期且在写入时仍处于 waiting 的队列条目。"""
    if not isinstance(config, PriorityAgingConfig):
        raise TypeError("config 必须是 PriorityAgingConfig")
    current_time = _aware_datetime(now, field_name="now")
    cutoff = current_time - timedelta(seconds=config.threshold_seconds)
    batch = repository.list_priority_aging_candidates(
        cutoff=cutoff,
        limit=config.limit,
    )
    if not isinstance(batch, QueueEntryAgingBatch):
        raise TypeError("优先级老化查询必须返回 QueueEntryAgingBatch")

    aged: list[str] = []
    skipped = batch.malformed_count
    capped = 0
    for candidate in batch.candidates:
        try:
            outcome = repository.age_waiting_queue_entry(
                entry_id=candidate.id,
                expected_job_id=candidate.job_id,
                boost_per_tick=config.boost_per_tick,
                max_priority=config.max_priority,
            )
            if (
                not isinstance(outcome, QueueEntryAgingResult)
                or outcome.entry_id != candidate.id
                or outcome.job_id != candidate.job_id
            ):
                raise ValueError("队列老化结果身份无效")
            if outcome.status == "aged":
                aged.append(outcome.job_id)
            elif outcome.status == "capped":
                capped += 1
            elif outcome.status == "skipped":
                skipped += 1
            else:
                raise ValueError("队列老化结果状态无效")
        except Exception:
            skipped += 1

    return PriorityAgingResult(
        aged_job_ids=tuple(aged),
        skipped=skipped,
        capped=capped,
    )


__all__ = (
    "PriorityAgingConfig",
    "PriorityAgingResult",
    "apply_priority_aging",
)
