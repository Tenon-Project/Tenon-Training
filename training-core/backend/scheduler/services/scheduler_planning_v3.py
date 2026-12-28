"""声明式调度周期的本地只读规划编排边界。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from ..repositories import SchedulerDataRepository
from .fair_share_v3 import (
    FairShareConfig,
    FairShareResult,
    JobFairShareIdentity,
    compute_fair_share,
)
from .priority_aging_v3 import (
    PriorityAgingConfig,
    PriorityAgingResult,
    apply_priority_aging,
)
from .scheduler_ordering_v3 import (
    CandidateFairShareIdentity,
    SchedulerOrderingBatch,
    rank_scheduler_candidates,
)


def _strict_limit(value: object, *, field_name: str) -> int:
    """严格校验批次上限为 1 到 150 之间的整数。"""
    if type(value) is not int or not 1 <= value <= 150:
        raise ValueError(f"{field_name} 必须在 1 到 150 之间")
    return value


def _strict_aware_datetime(value: object, *, field_name: str) -> datetime:
    """校验时间为带时区的精确 datetime 实例，拒绝 naive 时间。"""
    if type(value) is not datetime:
        raise ValueError(f"{field_name} 必须是 exact datetime")
    try:
        offset = value.utcoffset()
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 必须是带时区的 datetime") from exc
    if value.tzinfo is None or offset is None:
        raise ValueError(f"{field_name} 必须是带时区的 datetime")
    return value


def _rebuild_aging_config(value: object) -> PriorityAgingConfig:
    """按字段重建老化配置以验证类型与精确整数约束。"""
    if type(value) is not PriorityAgingConfig:
        raise TypeError("aging 必须是精确 PriorityAgingConfig")
    for field_name, field_value in (
        ("threshold_seconds", value.threshold_seconds),
        ("boost_per_tick", value.boost_per_tick),
        ("max_priority", value.max_priority),
        ("limit", value.limit),
    ):
        if type(field_value) is not int:
            raise ValueError(f"aging.{field_name} 必须是精确整数")
    return PriorityAgingConfig(
        threshold_seconds=value.threshold_seconds,
        boost_per_tick=value.boost_per_tick,
        max_priority=value.max_priority,
        limit=value.limit,
    )


def _rebuild_fair_share_config(value: object) -> FairShareConfig:
    """按字段重建公平份额配置以验证类型。"""
    if type(value) is not FairShareConfig:
        raise TypeError("fair_share 必须是精确 FairShareConfig")
    return FairShareConfig(
        weight=value.weight,
        max_penalty=value.max_penalty,
    )


@dataclass(frozen=True)
class SchedulerPlanningConfig:
    """单轮本地调度规划的严格不可变配置。"""

    aging: PriorityAgingConfig | None
    fair_share: FairShareConfig | None
    dispatch_limit: int
    waiting_scan_limit: int

    def __post_init__(self) -> None:
        """禁止子类化，校验子配置可重建，并限制两个扫描上限。"""
        if type(self) is not SchedulerPlanningConfig:
            raise TypeError("SchedulerPlanningConfig 不允许子类")
        if self.aging is not None:
            _rebuild_aging_config(self.aging)
        if self.fair_share is not None:
            _rebuild_fair_share_config(self.fair_share)
        _strict_limit(self.dispatch_limit, field_name="dispatch_limit")
        _strict_limit(self.waiting_scan_limit, field_name="waiting_scan_limit")


def _rebuild_planning_config(value: object) -> SchedulerPlanningConfig:
    """按字段重建规划配置，逐层验证子配置与扫描上限。"""
    if type(value) is not SchedulerPlanningConfig:
        raise TypeError("config 必须是精确 SchedulerPlanningConfig")
    aging = None if value.aging is None else _rebuild_aging_config(value.aging)
    fair_share = (
        None
        if value.fair_share is None
        else _rebuild_fair_share_config(value.fair_share)
    )
    return SchedulerPlanningConfig(
        aging=aging,
        fair_share=fair_share,
        dispatch_limit=_strict_limit(value.dispatch_limit, field_name="dispatch_limit"),
        waiting_scan_limit=_strict_limit(
            value.waiting_scan_limit,
            field_name="waiting_scan_limit",
        ),
    )


def _empty_aging_result() -> PriorityAgingResult:
    """构造空的老化结果，用于未启用老化配置的轮次。"""
    return PriorityAgingResult(aged_job_ids=(), skipped=0, capped=0)


def _empty_fair_share_result() -> FairShareResult:
    """构造空的公平份额结果，用于未启用公平调度的轮次。"""
    return FairShareResult(
        user_penalties=(),
        project_penalties=(),
        active_allocations=0,
        unresolved_job_ids=(),
    )


def _rebuild_aging_result(
    value: object,
    *,
    maximum_count: int = 500,
) -> PriorityAgingResult:
    """重建老化结果并校验总量不超过配置读取上限。

    Args:
        value: 待重建的老化结果对象。
        maximum_count: 允许的最大总计数，默认 500。

    Returns:
        重建后的 PriorityAgingResult。

    Raises:
        TypeError: 结果类型或 aged_job_ids 元素类型不符。
        ValueError: 计数非精确整数，或总量超过上限。
    """
    if type(value) is not PriorityAgingResult:
        raise TypeError("aging 结果必须是精确 PriorityAgingResult")
    if type(value.aged_job_ids) is not tuple or any(
        type(job_id) is not str for job_id in value.aged_job_ids
    ):
        raise TypeError("aging.aged_job_ids 必须是 exact str tuple")
    if type(value.skipped) is not int or type(value.capped) is not int:
        raise ValueError("aging 计数必须是精确整数")
    rebuilt = PriorityAgingResult(
        aged_job_ids=value.aged_job_ids,
        skipped=value.skipped,
        capped=value.capped,
    )
    if len(rebuilt.aged_job_ids) + rebuilt.skipped + rebuilt.capped > maximum_count:
        raise ValueError("aging 结果超过配置读取上限")
    return rebuilt


def _rebuild_fair_share_result(value: object) -> FairShareResult:
    """按字段重建公平份额结果以验证类型。"""
    if type(value) is not FairShareResult:
        raise TypeError("fair_share 结果必须是精确 FairShareResult")
    return FairShareResult(
        user_penalties=value.user_penalties,
        project_penalties=value.project_penalties,
        active_allocations=value.active_allocations,
        unresolved_job_ids=value.unresolved_job_ids,
    )


def _rebuild_ordering_result(value: object) -> SchedulerOrderingBatch:
    """按字段重建候选排序批次以触发其自洽校验。"""
    if type(value) is not SchedulerOrderingBatch:
        raise TypeError("ordering 结果必须是精确 SchedulerOrderingBatch")
    return SchedulerOrderingBatch(
        dispatch_candidates=value.dispatch_candidates,
        ranked_waiting_candidates=value.ranked_waiting_candidates,
        unresolved_job_ids=value.unresolved_job_ids,
    )


class SchedulerPlanningResult(tuple):
    """构造时重建嵌套 DTO 的严格不可变规划结果。"""

    __slots__ = ()

    def __new__(
        cls: type[SchedulerPlanningResult],
        aging: PriorityAgingResult,
        fair_share: FairShareResult,
        ordering: SchedulerOrderingBatch,
    ) -> SchedulerPlanningResult:
        """重建三个阶段结果并创建无可变属性的精确 tuple 值。

        Args:
            aging: 优先级老化结果。
            fair_share: 公平份额结果。
            ordering: 候选排序批次。

        Returns:
            不可变的规划结果 tuple。

        Raises:
            TypeError: 尝试子类化，或任一阶段结果类型不符。
        """
        if cls is not SchedulerPlanningResult:
            raise TypeError("SchedulerPlanningResult 不允许子类")
        rebuilt_aging = _rebuild_aging_result(aging)
        rebuilt_fair_share = _rebuild_fair_share_result(fair_share)
        rebuilt_ordering = _rebuild_ordering_result(ordering)
        return tuple.__new__(cls, (
            rebuilt_aging,
            rebuilt_fair_share,
            rebuilt_ordering,
        ))

    @property
    def aging(self) -> PriorityAgingResult:
        """返回重建后的优先级老化结果。"""

        return self[0]

    @property
    def fair_share(self) -> FairShareResult:
        """返回重建后的公平份额结果。"""

        return self[1]

    @property
    def ordering(self) -> SchedulerOrderingBatch:
        """返回重建后的候选排序结果。"""

        return self[2]


def _planning_result(
    *,
    aging: PriorityAgingResult,
    fair_share: FairShareResult,
    ordering: SchedulerOrderingBatch,
) -> SchedulerPlanningResult:
    """重建各阶段结果并组装规划结果三元组。"""
    return SchedulerPlanningResult(
        aging=_rebuild_aging_result(aging),
        fair_share=_rebuild_fair_share_result(fair_share),
        ordering=_rebuild_ordering_result(ordering),
    )


def plan_scheduler_cycle(
    repository: SchedulerDataRepository,
    *,
    now: datetime,
    config: SchedulerPlanningConfig,
    resolve_fair_share_job_identity: Callable[[str], JobFairShareIdentity | None],
    resolve_candidate_identity: Callable[[str], CandidateFairShareIdentity | None],
) -> SchedulerPlanningResult:
    """依次执行本地老化、候选读取、公平份额与纯排序规划。

    Args:
        repository: 调度器声明式数据仓储。
        now: 当前时间基准，必须带时区。
        config: 单轮规划配置，决定老化、公平调度开关与扫描上限。
        resolve_fair_share_job_identity: 按任务 ID 解析公平份额归属的回调。
        resolve_candidate_identity: 按任务 ID 解析候选归属的回调。

    Returns:
        含老化、公平份额与候选排序三段结果的规划结果。

    Raises:
        TypeError: config 类型不符，或 waiting 候选批次不是精确 tuple。
        ValueError: now 不带时区，或 waiting 候选批次超过请求上限。
    """
    current_config = _rebuild_planning_config(config)
    current_time = _strict_aware_datetime(now, field_name="now")

    if current_config.aging is None:
        aging = _empty_aging_result()
    else:
        aging = _rebuild_aging_result(
            apply_priority_aging(
                repository,
                now=current_time,
                config=current_config.aging,
            ),
            maximum_count=current_config.aging.limit,
        )

    empty_fair_share = _empty_fair_share_result()
    replay_candidates = repository.list_allocating_single_entry_replay_candidates(
        limit=current_config.dispatch_limit,
    )
    replay_only_ordering = rank_scheduler_candidates(
        replay_candidates=replay_candidates,
        waiting_candidates=(),
        fair_share=empty_fair_share,
        resolve_candidate_identity=resolve_candidate_identity,
        dispatch_limit=current_config.dispatch_limit,
    )
    if len(replay_only_ordering.dispatch_candidates) == current_config.dispatch_limit:
        return _planning_result(
            aging=aging,
            fair_share=empty_fair_share,
            ordering=replay_only_ordering,
        )

    waiting_candidates = repository.list_waiting_single_entry_dispatch_candidates(
        limit=current_config.waiting_scan_limit,
    )
    if type(waiting_candidates) is not tuple:
        raise TypeError("waiting 候选批次必须是精确 tuple")
    if len(waiting_candidates) > current_config.waiting_scan_limit:
        raise ValueError("waiting 候选批次超过请求上限")
    if not waiting_candidates:
        return _planning_result(
            aging=aging,
            fair_share=empty_fair_share,
            ordering=replay_only_ordering,
        )

    zero_penalty_ordering = rank_scheduler_candidates(
        replay_candidates=replay_candidates,
        waiting_candidates=waiting_candidates,
        fair_share=empty_fair_share,
        resolve_candidate_identity=resolve_candidate_identity,
        dispatch_limit=current_config.dispatch_limit,
    )
    if current_config.fair_share is None:
        return _planning_result(
            aging=aging,
            fair_share=empty_fair_share,
            ordering=zero_penalty_ordering,
        )
    fair_share = _rebuild_fair_share_result(compute_fair_share(
        repository,
        resolve_job_identity=resolve_fair_share_job_identity,
        config=current_config.fair_share,
    ))
    ordering = rank_scheduler_candidates(
        replay_candidates=replay_candidates,
        waiting_candidates=waiting_candidates,
        fair_share=fair_share,
        resolve_candidate_identity=resolve_candidate_identity,
        dispatch_limit=current_config.dispatch_limit,
    )
    return _planning_result(
        aging=aging,
        fair_share=fair_share,
        ordering=ordering,
    )


__all__ = (
    "SchedulerPlanningConfig",
    "SchedulerPlanningResult",
    "plan_scheduler_cycle",
)
