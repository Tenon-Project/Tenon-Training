"""End-to-end local orchestration for one SDK V3 single-entry scheduler cycle."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from ..repositories import SchedulerDataRepository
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
    planning: SchedulerPlanningResult
    preparation: SchedulerPreparationBatch
    delivery: SchedulerDeliveryBatch

    def __post_init__(self) -> None:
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
) -> SchedulerCycleResult:
    """Run one bounded cycle while keeping every external effect behind callbacks."""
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
    if any(not callable(callback) for callback in callbacks):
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
    )
    delivery = deliver_prepared_single_entries(
        preparation,
        repository,
        build_envelope=build_envelope,
        deliver_core=deliver_core,
        deliver_runner=deliver_runner, durable_dispatch=durable_dispatch,
    )
    return SchedulerCycleResult(planning, preparation, delivery)


__all__ = ("SchedulerCycleResult", "run_single_entry_scheduler_cycle")
