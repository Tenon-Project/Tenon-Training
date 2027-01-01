"""SDK V3 单条目调度器一轮周期的端到端本地编排。"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from ..repositories import SchedulerDataRepository, GpuAllocationSelection
from .fair_share_v3 import JobFairShareIdentity
from .scheduler_delivery_v3 import (
    SchedulerDeliveryBatch,
    deliver_prepared_single_entries,
)
from .scheduler_ordering_v3 import CandidateFairShareIdentity
from .scheduler_planning_v3 import (
    SchedulerPlanningConfig,
    SchedulerPlanningResult,
    plan_scheduler_cycle,
)
from .scheduler_preparation_v3 import (
    SchedulerPreparationBatch,
    prepare_planned_single_entries,
)
from .scheduler_runner_envelope_v3 import RunnerDispatchEnvelope
from .scheduler_tick_v3 import AuthoritativeSingleNodeJob, RunnerSelection, SingleEntryDispatchIntent


@dataclass(frozen=True)
class SchedulerCycleResult:
    """一轮调度周期的三段式结果：规划、准备与投递。"""

    planning: SchedulerPlanningResult
    preparation: SchedulerPreparationBatch
    delivery: SchedulerDeliveryBatch

    def __post_init__(self) -> None:
        """校验三段结果的类型，并要求投递总数与准备条目数一致。"""
        if type(self.planning) is not SchedulerPlanningResult:
            raise TypeError("planning 结果类型无效")
        if type(self.preparation) is not SchedulerPreparationBatch:
            raise TypeError("preparation 结果类型无效")
        if type(self.delivery) is not SchedulerDeliveryBatch:
            raise TypeError("delivery 结果类型无效")
        if self.delivery.counts.total != len(self.preparation.items):
            raise ValueError("delivery 与 preparation 数量不一致")


def run_single_entry_scheduler_cycle(
    repository: SchedulerDataRepository,
    *,
    now: datetime,
    config: SchedulerPlanningConfig,
    resolve_fair_share_job_identity: Callable[[str], JobFairShareIdentity | None],
    resolve_candidate_identity: Callable[[str], CandidateFairShareIdentity | None],
    resolve_job: Callable[[str], AuthoritativeSingleNodeJob | None],
    resolve_runner: Callable[[AuthoritativeSingleNodeJob], RunnerSelection | None],
    build_envelope: Callable[[SingleEntryDispatchIntent], RunnerDispatchEnvelope],
    deliver_core: Callable[[str, dict[str, object]], object],
    deliver_runner: Callable[[str, str, str, dict[str, object]], object],
    durable_dispatch: bool = False,
    on_core_ensured: Callable[[str], None] | None = None,
    verify_gpu_selection: Callable[[str, tuple[GpuAllocationSelection, ...]], None] | None = None,
) -> SchedulerCycleResult:
    """执行一轮有界调度周期，所有外部副作用都通过回调注入。

    Args:
        repository: 调度器声明式数据仓储，必须是精确的 SchedulerDataRepository。
        now: 本轮周期的权威时间基准。
        config: 调度规划配置（候选上限、超时阈值等）。
        resolve_fair_share_job_identity: 按任务 ID 解析公平份额身份。
        resolve_candidate_identity: 按任务 ID 解析候选公平份额身份。
        resolve_job: 解析权威的单机训练任务。
        resolve_runner: 为任务选定 runner 及其资源。
        build_envelope: 由派发意图构造 runner 派发信封。
        deliver_core: 向 Core 侧投递事件的回调。
        deliver_runner: 向 runner 投递派发指令的回调。
        durable_dispatch: 是否走持久化派发路径。
        on_core_ensured: Core 确认资源已预留、Runner 尚未开始调用时通知队列。

    Returns:
        含规划、准备与投递三段结果的 SchedulerCycleResult。

    Raises:
        TypeError: repository 类型不符，或任一回调不可调用。
    """
    if type(repository) is not SchedulerDataRepository:
        raise TypeError("repository 必须是精确 SchedulerDataRepository")
    callbacks = (
        resolve_fair_share_job_identity,
        resolve_candidate_identity,
        resolve_job,
        resolve_runner,
        build_envelope,
        deliver_core,
        deliver_runner,
    )
    if (any(not callable(callback) for callback in callbacks)
            or (on_core_ensured is not None and not callable(on_core_ensured))
            or (verify_gpu_selection is not None and not callable(verify_gpu_selection))):
        raise TypeError("scheduler cycle callbacks 必须可调用")
    planning = plan_scheduler_cycle(
        repository,
        now=now,
        config=config,
        resolve_fair_share_job_identity=resolve_fair_share_job_identity,
        resolve_candidate_identity=resolve_candidate_identity,
    )
    preparation = prepare_planned_single_entries(
        planning,
        repository,
        resolve_job=resolve_job,
        resolve_runner=resolve_runner,
        **({"verify_gpu_selection":verify_gpu_selection} if verify_gpu_selection is not None else {}),
    )
    delivery = deliver_prepared_single_entries(
        preparation,
        repository,
        build_envelope=build_envelope,
        deliver_core=deliver_core,
        deliver_runner=deliver_runner, durable_dispatch=durable_dispatch,
        on_core_ensured=on_core_ensured,
    )
    return SchedulerCycleResult(planning, preparation, delivery)


__all__ = ("SchedulerCycleResult", "run_single_entry_scheduler_cycle")
