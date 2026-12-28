"""调度准备阶段回归：候选顺序、失败重试上限与批次计数不变量。"""
from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

import ast
from datetime import datetime, timezone
from pathlib import Path

import pytest

from test_v3_scheduler_tick import _authoritative_job, _runner
from test_v3_terminal_reconciliation import _device, _host_with_allocation_relation


pytestmark = pytest.mark.unit


class _CoerciblePreparationTimestamp:
    """可被隐式转换为时间戳的替身对象，用于检测强制转换调用。"""

    def __init__(self) -> None:
        """初始化转换调用计数。"""
        self.calls = 0

    def replace(self) -> datetime:
        """记录一次转换调用并返回伪造时间。"""
        self.calls += 1
        return datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


def test_v3_preparation_batch_rejects_coercible_timestamp_without_calling_it() -> None:
    """可被强制转换的时间戳字段被拒绝，且不触发任何转换调用。"""
    from backend.scheduler.services.scheduler_preparation_v3 import (
        SchedulerPreparationBatch,
        SchedulerPreparationCounts,
    )
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch
    from test_v3_scheduler_tick import _waiting_dispatch_fixture

    host, repository, candidate = _waiting_dispatch_fixture()
    outcome = prepare_single_entry_dispatch(
        repository,
        candidate=candidate,
        resolve_job=lambda job_id: _authoritative_job(job_id),
        resolve_runner=lambda job: _runner(job.job_id),
    )
    assert outcome.intent is not None
    attack = _CoerciblePreparationTimestamp()
    object.__setattr__(outcome.intent, "transitioned_at", attack)
    host.gateway.calls.clear()

    with pytest.raises((TypeError, ValueError), match="UTC|transition|时间"):
        SchedulerPreparationBatch(
            planned_candidates=(candidate,),
            items=(outcome,),
            counts=SchedulerPreparationCounts(1, 1, 0, 0, 0, 0, 0),
        )

    assert attack.calls == 0
    assert host.gateway.calls == []


def test_v3_preparation_consumes_planned_candidates_in_order() -> None:
    """批量准备应只消费规划前缀，并保持候选顺序。"""

    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.scheduler_planning_v3 import (
        SchedulerPlanningConfig,
        plan_scheduler_cycle,
    )
    from backend.scheduler.services.scheduler_preparation_v3 import (
        SchedulerPreparationCounts,
        prepare_planned_single_entries,
    )

    host = _host_with_allocation_relation()
    repository = SchedulerDataRepository(host.context().data)
    low = repository.enqueue_queue_entry(job_id="job-low", priority=10)
    high = repository.enqueue_queue_entry(job_id="job-high", priority=20)
    for index in range(2):
        repository.save_gpu_device({**_device(), "accelerator_id": f"gpu-{index}"})
    planning = plan_scheduler_cycle(
        repository,
        now=high.submitted_at,
        config=SchedulerPlanningConfig(
            aging=None,
            fair_share=None,
            dispatch_limit=2,
            waiting_scan_limit=2,
        ),
        resolve_fair_share_job_identity=lambda _job_id: None,
        resolve_candidate_identity=lambda _job_id: None,
    )
    calls: list[str] = []
    host.gateway.calls.clear()

    def resolve_job(job_id: str):
        """断言解析发生在事务外并核对各作业的提交进度。"""
        assert host.gateway.v3_transaction_snapshots == []
        transaction_commits = [
            name
            for name, _args, _kwargs in host.gateway.calls
            if name == "data:_transaction:commit"
        ]
        assert len(transaction_commits) == (0 if job_id == "job-high" else 1)
        calls.append(f"job:{job_id}")
        return _authoritative_job(
            job_id,
            project_id=f"project-{job_id.removeprefix('job-')}",
            job_version=41 if job_id == "job-high" else 42,
        )

    def resolve_runner(job):
        """解析运行器归属，同样不得处于事务内。"""
        assert host.gateway.v3_transaction_snapshots == []
        calls.append(f"runner:{job.job_id}")
        return _runner(job.job_id)

    batch = prepare_planned_single_entries(
        planning,
        repository,
        resolve_job=resolve_job,
        resolve_runner=resolve_runner,
    )

    assert tuple(outcome.entry_id for outcome in batch.outcomes) == (high.id, low.id)
    assert tuple(outcome.status for outcome in batch.outcomes) == ("prepared", "prepared")
    assert tuple(
        (outcome.intent.project_id, outcome.intent.job_version)
        for outcome in batch.outcomes
        if outcome.intent is not None
    ) == (("project-high", 41), ("project-low", 42))
    assert batch.failures == ()
    assert batch.counts == SchedulerPreparationCounts(2, 2, 0, 0, 0, 0, 0)
    assert calls == [
        "job:job-high",
        "runner:job-high",
        "job:job-low",
        "runner:job-low",
    ]
    data_names = [name for name, _args, _kwargs in host.gateway.calls]
    assert data_names.count("data:_transaction:begin") == 2
    assert data_names.count("data:_transaction:commit") == 2


@pytest.mark.parametrize("dataset_integrity", [False, True])
def test_invalid_gpu_vendor_has_bounded_retries_and_settles_once(dataset_integrity) -> None:
    """非法 GPU 厂商在重试上限内不投递，耗尽后才结算一次。"""

    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.scheduler_delivery_v3 import deliver_prepared_single_entries
    from backend.scheduler.services.scheduler_planning_v3 import SchedulerPlanningConfig, plan_scheduler_cycle
    from backend.scheduler.services.scheduler_preparation_v3 import prepare_planned_single_entries

    host = _host_with_allocation_relation()
    repository = SchedulerDataRepository(host.context().data)
    entry = repository.enqueue_queue_entry(job_id="invalid-vendor", priority=10)
    repository.save_gpu_device({**_device(), "accelerator_id": "gpu-0"})
    calls = []

    def invalid_job(job_id):
        """按参数化开关抛出数据集完整性错误或厂商非法异常。"""
        if dataset_integrity:
            from backend.exceptions import RunnerDatasetIntegrityError
            raise RunnerDatasetIntegrityError("fixture private key detail")
        raise ValueError("gpu vendor 无效")

    for attempt in range(1, 6):
        planning = plan_scheduler_cycle(
            repository, now=entry.submitted_at,
            config=SchedulerPlanningConfig(aging=None, fair_share=None, dispatch_limit=1, waiting_scan_limit=1),
            resolve_fair_share_job_identity=lambda _: None, resolve_candidate_identity=lambda _: None,
        )
        batch = prepare_planned_single_entries(
            planning, repository, resolve_job=invalid_job, resolve_runner=lambda _: pytest.fail("unexpected runner"),
        )
        assert batch.failures[0].entry.attempts == attempt
        assert batch.failures[0].error_code == ("dataset_dispatch_integrity" if dataset_integrity else "dispatch_prepare_failed")
        deliver_prepared_single_entries(
            batch, repository, build_envelope=lambda _: pytest.fail("unexpected build"),
            deliver_core=lambda name, payload: calls.append((name, payload)),
            deliver_runner=lambda *_: pytest.fail("unexpected launch"),
        )
        if attempt < 5:
            assert not calls
    assert [name for name, _ in calls] == ["training.job.update_state", "training.budget.settle"]
    assert calls[0][1]["new_state"] == "failed"
    if dataset_integrity:
        assert "数据集文件索引" in calls[0][1]["failure_reason"]
        assert "fixture private key detail" not in calls[0][1]["failure_reason"]
    assert repository.get_queue_entry_by_job("invalid-vendor").state == "done"


def test_v3_preparation_records_ordinary_failure_and_continues() -> None:
    """单候选普通异常应写入固定失败码，并继续后续规划候选。"""

    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.scheduler_planning_v3 import (
        SchedulerPlanningConfig,
        plan_scheduler_cycle,
    )
    from backend.scheduler.services.scheduler_preparation_v3 import prepare_planned_single_entries

    host = _host_with_allocation_relation()
    repository = SchedulerDataRepository(host.context().data)
    low = repository.enqueue_queue_entry(job_id="job-low", priority=10)
    high = repository.enqueue_queue_entry(job_id="job-high", priority=20)
    repository.save_gpu_device({**_device(), "accelerator_id": "gpu-0"})
    planning = plan_scheduler_cycle(
        repository,
        now=high.submitted_at,
        config=SchedulerPlanningConfig(
            aging=None,
            fair_share=None,
            dispatch_limit=2,
            waiting_scan_limit=2,
        ),
        resolve_fair_share_job_identity=lambda _job_id: None,
        resolve_candidate_identity=lambda _job_id: None,
    )
    calls: list[str] = []

    def resolve_job(job_id: str):
        """高优先级作业解析抛错，验证异常详情不进入失败记录。"""
        calls.append(f"job:{job_id}")
        if job_id == "job-high":
            raise RuntimeError("secret resolver detail")
        return _authoritative_job(job_id)

    batch = prepare_planned_single_entries(
        planning,
        repository,
        resolve_job=resolve_job,
        resolve_runner=lambda job: _runner(job.job_id),
    )

    assert tuple(outcome.entry_id for outcome in batch.outcomes) == (low.id,)
    assert len(batch.failures) == 1
    failure = batch.failures[0]
    candidate = planning.ordering.dispatch_candidates[0]
    assert failure.candidate == candidate
    assert failure.candidate is not candidate
    assert failure.error_code == "dispatch_prepare_failed"
    assert failure.entry.id == high.id
    assert (
        failure.entry.state,
        failure.entry.attempts,
        failure.entry.version,
        failure.entry.last_error,
        failure.released_allocations,
    ) == (
        "waiting",
        candidate.attempts + 1,
        candidate.version + 1,
        "dispatch_prepare_failed",
        0,
    )
    assert "secret resolver detail" not in repr(failure)
    assert batch.items[0].candidate.id == high.id
    assert batch.items[1].entry_id == low.id
    assert calls == ["job:job-high", "job:job-low"]


def test_v3_preparation_isolates_malformed_outcome_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """被篡改的单条结果必须按候选失败恢复，不能进入正常批次。"""

    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.scheduler_planning_v3 import (
        SchedulerPlanningConfig,
        plan_scheduler_cycle,
    )
    from backend.scheduler.services import scheduler_preparation_v3
    from backend.scheduler.services.scheduler_tick_v3 import SingleEntryDispatchOutcome

    host = _host_with_allocation_relation()
    repository = SchedulerDataRepository(host.context().data)
    entry = repository.enqueue_queue_entry(job_id="job-a", priority=10)
    planning = plan_scheduler_cycle(
        repository,
        now=entry.submitted_at,
        config=SchedulerPlanningConfig(
            aging=None,
            fair_share=None,
            dispatch_limit=1,
            waiting_scan_limit=1,
        ),
        resolve_fair_share_job_identity=lambda _job_id: None,
        resolve_candidate_identity=lambda _job_id: None,
    )

    def malformed_prepare(
        _repository: SchedulerDataRepository,
        *,
        candidate,
        resolve_job,
        resolve_runner,
    ) -> SingleEntryDispatchOutcome:
        """伪造 entry_id 的单条结果，用于验证批次身份校验。"""
        del resolve_job, resolve_runner
        outcome = SingleEntryDispatchOutcome(
            candidate.id,
            candidate.job_id,
            "no_capacity",
            None,
            False,
        )
        object.__setattr__(outcome, "entry_id", "entry-forged")
        return outcome

    monkeypatch.setattr(
        scheduler_preparation_v3,
        "prepare_single_entry_dispatch",
        malformed_prepare,
    )

    batch = scheduler_preparation_v3.prepare_planned_single_entries(
        planning,
        repository,
        resolve_job=lambda job_id: _authoritative_job(job_id),
        resolve_runner=lambda job: _runner(job.job_id),
    )

    assert batch.outcomes == ()
    assert len(batch.failures) == 1
    assert batch.failures[0].candidate.id == entry.id
    assert batch.failures[0].released_allocations == 0


def test_v3_preparation_releases_provisional_commit_after_validation_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """准备已提交后发现结果被篡改，应原子释放并重新入队。"""

    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.scheduler_planning_v3 import (
        SchedulerPlanningConfig,
        plan_scheduler_cycle,
    )
    from backend.scheduler.services import scheduler_preparation_v3

    host = _host_with_allocation_relation()
    repository = SchedulerDataRepository(host.context().data)
    entry = repository.enqueue_queue_entry(job_id="job-a", priority=10)
    repository.save_gpu_device({**_device(), "accelerator_id": "gpu-0"})
    planning = plan_scheduler_cycle(
        repository,
        now=entry.submitted_at,
        config=SchedulerPlanningConfig(
            aging=None,
            fair_share=None,
            dispatch_limit=1,
            waiting_scan_limit=1,
        ),
        resolve_fair_share_job_identity=lambda _job_id: None,
        resolve_candidate_identity=lambda _job_id: None,
    )
    original_prepare = scheduler_preparation_v3.prepare_single_entry_dispatch

    def commit_then_tamper(
        current_repository: SchedulerDataRepository,
        *,
        candidate,
        resolve_job,
        resolve_runner,
    ):
        """先正常提交再篡改结果意图，验证提交后的回滚释放。"""
        outcome = original_prepare(
            current_repository,
            candidate=candidate,
            resolve_job=resolve_job,
            resolve_runner=resolve_runner,
        )
        assert outcome.intent is not None
        object.__setattr__(outcome.intent, "job_id", "job-forged")
        return outcome

    monkeypatch.setattr(
        scheduler_preparation_v3,
        "prepare_single_entry_dispatch",
        commit_then_tamper,
    )

    batch = scheduler_preparation_v3.prepare_planned_single_entries(
        planning,
        repository,
        resolve_job=lambda job_id: _authoritative_job(job_id),
        resolve_runner=lambda job: _runner(job.job_id),
    )

    assert batch.outcomes == ()
    assert len(batch.failures) == 1
    candidate = planning.ordering.dispatch_candidates[0]
    failure = batch.failures[0]
    assert (
        failure.entry.state,
        failure.entry.attempts,
        failure.entry.version,
        failure.released_allocations,
    ) == (
        "waiting",
        candidate.attempts + 2,
        candidate.version + 2,
        1,
    )
    assert repository.list_job_gpu_allocations("job-a")[0].state == "released"


def test_v3_preparation_batch_rejects_tampered_nested_outcome() -> None:
    """批次构造必须深重建 outcome，拒绝已篡改的嵌套分配。"""

    from backend.scheduler.repositories import SingleEntryDispatchCandidate
    from backend.scheduler.services.scheduler_preparation_v3 import (
        SchedulerPreparationBatch,
        SchedulerPreparationCounts,
    )
    from backend.scheduler.services.scheduler_tick_v3 import (
        DispatchAllocation,
        SingleEntryDispatchIntent,
        SingleEntryDispatchOutcome,
    )

    candidate = SingleEntryDispatchCandidate(
        id="entry-a",
        job_id="job-a",
        priority=10,
        submitted_at=datetime(2026, 7, 16, tzinfo=timezone.utc),
        state="waiting",
        attempts=0,
        last_error="",
        state_changed_at=None,
        version=1,
    )
    allocation = DispatchAllocation("allocation-a", "gpu-a", "", "reserved")
    intent = SingleEntryDispatchIntent(
        entry_id="entry-a",
        job_id="job-a",
        project_id="project-a",
        job_version=7,
        entry_version=2,
        transitioned_at=datetime(2026, 7, 16, tzinfo=timezone.utc),
        runner_kind="docker",
        runner_plugin_id="training-runner-docker",
        node_uuid="node-a",
        allocations=(allocation,),
    )
    outcome = SingleEntryDispatchOutcome(
        "entry-a",
        "job-a",
        "prepared",
        intent,
        True,
    )
    object.__setattr__(allocation, "state", "released")

    with pytest.raises((TypeError, ValueError), match="allocation|准备|dispatch"):
        SchedulerPreparationBatch(
            planned_candidates=(candidate,),
            items=(outcome,),
            counts=SchedulerPreparationCounts(1, 1, 0, 0, 0, 0, 0),
        )


def test_v3_preparation_counts_are_exact_frozen_and_self_consistent() -> None:
    """准备计数必须是 exact、冻结且各分类之和等于 scanned。"""

    from backend.scheduler.services.scheduler_preparation_v3 import SchedulerPreparationCounts

    counts = SchedulerPreparationCounts(
        scanned=2,
        prepared=1,
        replayed=0,
        no_capacity=1,
        blocked_no_runner=0,
        retryable=0,
        failed=0,
    )

    assert (
        counts.scanned,
        counts.prepared,
        counts.replayed,
        counts.no_capacity,
        counts.blocked_no_runner,
        counts.retryable,
        counts.failed,
    ) == (2, 1, 0, 1, 0, 0, 0)
    with pytest.raises(AttributeError):
        counts.scanned = 1  # type: ignore[misc]
    with pytest.raises((TypeError, ValueError), match="count|计数|scanned|整数"):
        SchedulerPreparationCounts(True, 0, 0, 0, 0, 0, 0)  # type: ignore[arg-type]
    with pytest.raises((TypeError, ValueError), match="count|计数|scanned|一致"):
        SchedulerPreparationCounts(2, 1, 0, 0, 0, 0, 0)

    class CountsSubclass(SchedulerPreparationCounts):
        """用于验证 exact counts 契约。"""

    with pytest.raises(TypeError, match="不允许子类|exact|精确"):
        CountsSubclass(2, 1, 0, 1, 0, 0, 0)


@pytest.mark.parametrize(
    "malformation",
    ("wrong_status", "forged_bool", "extra_item", "short_tuple", "subclass"),
)
def test_v3_preparation_batch_rebuilds_and_binds_exact_counts(
    malformation: str,
) -> None:
    """批次必须重建 counts，并拒绝类型篡改或与 item 不一致的分类。"""

    from backend.scheduler.repositories import SingleEntryDispatchCandidate
    from backend.scheduler.services.scheduler_preparation_v3 import (
        SchedulerPreparationBatch,
        SchedulerPreparationCounts,
    )
    from backend.scheduler.services.scheduler_tick_v3 import SingleEntryDispatchOutcome

    candidate = SingleEntryDispatchCandidate(
        "entry-a",
        "job-a",
        10,
        datetime(2026, 7, 16, tzinfo=timezone.utc),
        "waiting",
        0,
        "",
        None,
        1,
    )
    outcome = SingleEntryDispatchOutcome(
        "entry-a",
        "job-a",
        "no_capacity",
        None,
        False,
    )
    valid = SchedulerPreparationCounts(1, 0, 0, 1, 0, 0, 0)
    batch = SchedulerPreparationBatch(
        planned_candidates=(candidate,),
        items=(outcome,),
        counts=valid,
    )
    assert batch.counts == valid
    assert batch.counts is not valid

    if malformation == "wrong_status":
        malformed: object = SchedulerPreparationCounts(1, 1, 0, 0, 0, 0, 0)
    elif malformation == "forged_bool":
        malformed = tuple.__new__(
            SchedulerPreparationCounts,
            (True, 0, 0, 1, 0, 0, 0),
        )
    elif malformation == "extra_item":
        malformed = tuple.__new__(
            SchedulerPreparationCounts,
            (1, 0, 0, 1, 0, 0, 0, 999),
        )
    elif malformation == "short_tuple":
        malformed = tuple.__new__(
            SchedulerPreparationCounts,
            (1, 0, 0, 1, 0, 0),
        )
    else:
        class CountsSubclass(SchedulerPreparationCounts):
            """用于伪造 counts 子类回包。"""

        malformed = tuple.__new__(CountsSubclass, tuple(valid))

    with pytest.raises((TypeError, ValueError), match="count|计数|status|状态|精确"):
        SchedulerPreparationBatch(
            planned_candidates=(candidate,),
            items=(outcome,),
            counts=malformed,  # type: ignore[arg-type]
        )


def test_v3_preparation_rejects_repository_impostor_before_calls() -> None:
    """即使规划前缀为空，也必须拒绝非真实调度数据仓储。"""

    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.scheduler_planning_v3 import (
        SchedulerPlanningConfig,
        plan_scheduler_cycle,
    )
    from backend.scheduler.services.scheduler_preparation_v3 import prepare_planned_single_entries

    host = _host_with_allocation_relation()
    repository = SchedulerDataRepository(host.context().data)
    planning = plan_scheduler_cycle(
        repository,
        now=datetime(2026, 7, 16, tzinfo=timezone.utc),
        config=SchedulerPlanningConfig(
            aging=None,
            fair_share=None,
            dispatch_limit=1,
            waiting_scan_limit=1,
        ),
        resolve_fair_share_job_identity=lambda _job_id: None,
        resolve_candidate_identity=lambda _job_id: None,
    )
    host.gateway.calls.clear()

    with pytest.raises(TypeError, match="repository|仓储"):
        prepare_planned_single_entries(
            planning,
            object(),  # type: ignore[arg-type]
            resolve_job=lambda job_id: _authoritative_job(job_id),
            resolve_runner=lambda job: _runner(job.job_id),
        )

    assert host.gateway.calls == []


def test_v3_preparation_requeues_failed_replay_and_continues() -> None:
    """allocating replay 的普通失败应释放既有分配并继续 waiting 候选。"""

    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.scheduler_planning_v3 import (
        SchedulerPlanningConfig,
        plan_scheduler_cycle,
    )
    from backend.scheduler.services.scheduler_preparation_v3 import prepare_planned_single_entries
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch

    host = _host_with_allocation_relation()
    repository = SchedulerDataRepository(host.context().data)
    replay_entry = repository.enqueue_queue_entry(job_id="job-replay", priority=5)
    for index in range(2):
        repository.save_gpu_device({**_device(), "accelerator_id": f"gpu-{index}"})
    waiting_candidate = repository.list_single_entry_dispatch_candidates(limit=1)[0]
    prepared = prepare_single_entry_dispatch(
        repository,
        candidate=waiting_candidate,
        resolve_job=lambda job_id: _authoritative_job(job_id),
        resolve_runner=lambda job: _runner(job.job_id),
    )
    assert prepared.status == "prepared"
    waiting_entry = repository.enqueue_queue_entry(job_id="job-waiting", priority=20)
    planning = plan_scheduler_cycle(
        repository,
        now=waiting_entry.submitted_at,
        config=SchedulerPlanningConfig(
            aging=None,
            fair_share=None,
            dispatch_limit=2,
            waiting_scan_limit=2,
        ),
        resolve_fair_share_job_identity=lambda _job_id: None,
        resolve_candidate_identity=lambda _job_id: None,
    )
    replay_candidate = planning.ordering.dispatch_candidates[0]
    assert replay_candidate.id == replay_entry.id
    assert replay_candidate.state == "allocating"

    def resolve_job(job_id: str):
        """重放候选解析抛错，验证失败回滚并释放既有分配。"""
        if job_id == "job-replay":
            raise RuntimeError("replay resolver failed")
        return _authoritative_job(job_id)

    batch = prepare_planned_single_entries(
        planning,
        repository,
        resolve_job=resolve_job,
        resolve_runner=lambda job: _runner(job.job_id),
    )

    assert batch.items[0].candidate.id == replay_entry.id
    assert batch.items[1].entry_id == waiting_entry.id
    failure = batch.failures[0]
    assert (
        failure.entry.state,
        failure.entry.attempts,
        failure.entry.version,
        failure.released_allocations,
    ) == (
        "waiting",
        replay_candidate.attempts + 1,
        replay_candidate.version + 1,
        1,
    )
    assert batch.outcomes[0].status == "prepared"


def test_v3_preparation_accepts_zero_release_allocating_failure_and_continues() -> None:
    """无活跃分配的 allocating 失败应安全 requeue，并继续后续候选。"""

    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.scheduler_planning_v3 import (
        SchedulerPlanningConfig,
        plan_scheduler_cycle,
    )
    from backend.scheduler.services.scheduler_preparation_v3 import prepare_planned_single_entries

    host = _host_with_allocation_relation()
    repository = SchedulerDataRepository(host.context().data)
    allocating_entry = repository.enqueue_queue_entry(job_id="job-empty", priority=5)
    repository.claim_queue_entry(allocating_entry.id)
    waiting_entry = repository.enqueue_queue_entry(job_id="job-waiting", priority=20)
    repository.save_gpu_device({**_device(), "accelerator_id": "gpu-0"})
    planning = plan_scheduler_cycle(
        repository,
        now=waiting_entry.submitted_at,
        config=SchedulerPlanningConfig(
            aging=None,
            fair_share=None,
            dispatch_limit=2,
            waiting_scan_limit=2,
        ),
        resolve_fair_share_job_identity=lambda _job_id: None,
        resolve_candidate_identity=lambda _job_id: None,
    )
    allocating_candidate = planning.ordering.dispatch_candidates[0]
    assert allocating_candidate.id == allocating_entry.id
    assert allocating_candidate.state == "allocating"

    def resolve_job(job_id: str):
        """allocating 候选解析抛错，验证零释放量的重新入队路径。"""
        if job_id == "job-empty":
            raise RuntimeError("resolver failed before replay")
        return _authoritative_job(job_id)

    batch = prepare_planned_single_entries(
        planning,
        repository,
        resolve_job=resolve_job,
        resolve_runner=lambda job: _runner(job.job_id),
    )

    assert batch.items[0].candidate.id == allocating_entry.id
    assert batch.items[1].entry_id == waiting_entry.id
    failure = batch.failures[0]
    assert (
        failure.entry.state,
        failure.entry.attempts,
        failure.entry.version,
        failure.released_allocations,
    ) == (
        "waiting",
        allocating_candidate.attempts + 1,
        allocating_candidate.version + 1,
        0,
    )
    assert tuple(outcome.status for outcome in batch.outcomes) == ("prepared",)


@pytest.mark.parametrize("failure_mode", ("missing", "malformed", "failing"))
def test_v3_preparation_failure_storage_contract_propagates_and_stops(
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    """失败恢复无法证明时应立即传播，不能继续后续候选。"""

    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.scheduler_planning_v3 import (
        SchedulerPlanningConfig,
        plan_scheduler_cycle,
    )
    from backend.scheduler.services.scheduler_preparation_v3 import prepare_planned_single_entries

    host = _host_with_allocation_relation()
    repository = SchedulerDataRepository(host.context().data)
    low = repository.enqueue_queue_entry(job_id="job-low", priority=10)
    high = repository.enqueue_queue_entry(job_id="job-high", priority=20)
    planning = plan_scheduler_cycle(
        repository,
        now=high.submitted_at,
        config=SchedulerPlanningConfig(
            aging=None,
            fair_share=None,
            dispatch_limit=2,
            waiting_scan_limit=2,
        ),
        resolve_fair_share_job_identity=lambda _job_id: None,
        resolve_candidate_identity=lambda _job_id: None,
    )
    repository_type = type(repository)
    if failure_mode == "missing":
        monkeypatch.delattr(repository_type, "record_queue_entry_failure")
    elif failure_mode == "malformed":
        monkeypatch.setattr(
            repository_type,
            "record_queue_entry_failure",
            lambda _self, _entry_id, *, error_message: object(),
        )
    else:
        def failing_storage(
            _self: SchedulerDataRepository,
            _entry_id: object,
            *,
            error_message: str,
        ) -> object:
            """写入失败记录时抛出存储异常，模拟基础设施不可用。"""
            del error_message
            raise OSError("storage unavailable")

        monkeypatch.setattr(
            repository_type,
            "record_queue_entry_failure",
            failing_storage,
        )
    resolver_calls: list[str] = []

    def resolve_job(job_id: str):
        """仅高优先级作业解析失败，验证首个失败后立即停止。"""
        resolver_calls.append(job_id)
        if job_id == "job-high":
            raise RuntimeError("prepare failed")
        return _authoritative_job(job_id)

    with pytest.raises((AttributeError, OSError, TypeError)):
        prepare_planned_single_entries(
            planning,
            repository,
            resolve_job=resolve_job,
            resolve_runner=lambda job: _runner(job.job_id),
        )

    assert resolver_calls == ["job-high"]
    unchanged = repository.get_queue_entry_by_job("job-low")
    assert unchanged is not None
    assert (unchanged.id, unchanged.attempts, unchanged.version) == (
        low.id,
        0,
        low.version,
    )


def test_v3_preparation_keeps_all_explicit_normal_statuses_as_outcomes() -> None:
    """replay、容量不足、无 runner 与显式重试均不应写第二次失败。"""

    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.scheduler_planning_v3 import (
        SchedulerPlanningConfig,
        plan_scheduler_cycle,
    )
    from backend.scheduler.services.scheduler_preparation_v3 import (
        SchedulerPreparationCounts,
        prepare_planned_single_entries,
    )
    from backend.scheduler.services.scheduler_tick_v3 import (
        RetryableDispatchResolutionError,
        prepare_single_entry_dispatch,
    )

    host = _host_with_allocation_relation()
    repository = SchedulerDataRepository(host.context().data)
    repository.enqueue_queue_entry(job_id="job-replay", priority=5)
    for index in range(2):
        repository.save_gpu_device({**_device(), "accelerator_id": f"gpu-{index}"})
    replay_waiting = repository.list_single_entry_dispatch_candidates(limit=1)[0]
    prepare_single_entry_dispatch(
        repository,
        candidate=replay_waiting,
        resolve_job=lambda job_id: _authoritative_job(job_id),
        resolve_runner=lambda job: _runner(job.job_id),
    )
    entries = (
        repository.enqueue_queue_entry(job_id="job-prepared", priority=40),
        repository.enqueue_queue_entry(job_id="job-no-capacity", priority=30),
        repository.enqueue_queue_entry(job_id="job-blocked", priority=20),
        repository.enqueue_queue_entry(job_id="job-retryable", priority=10),
    )
    planning = plan_scheduler_cycle(
        repository,
        now=entries[0].submitted_at,
        config=SchedulerPlanningConfig(
            aging=None,
            fair_share=None,
            dispatch_limit=5,
            waiting_scan_limit=5,
        ),
        resolve_fair_share_job_identity=lambda _job_id: None,
        resolve_candidate_identity=lambda _job_id: None,
    )

    def resolve_runner(job):
        """按作业分别返回无 runner、可重试异常与正常 runner。"""
        if job.job_id == "job-blocked":
            return None
        if job.job_id == "job-retryable":
            raise RetryableDispatchResolutionError("retry later")
        return _runner(job.job_id)

    batch = prepare_planned_single_entries(
        planning,
        repository,
        resolve_job=lambda job_id: _authoritative_job(job_id),
        resolve_runner=resolve_runner,
    )

    assert tuple(item.job_id for item in batch.items) == (
        "job-replay",
        "job-prepared",
        "job-no-capacity",
        "job-blocked",
        "job-retryable",
    )
    assert tuple(outcome.status for outcome in batch.outcomes) == (
        "replayed",
        "prepared",
        "no_capacity",
        "blocked_no_runner",
        "retryable",
    )
    assert batch.failures == ()
    assert batch.counts == SchedulerPreparationCounts(5, 1, 1, 1, 1, 1, 0)


def test_v3_preparation_accepts_allocating_no_capacity_without_failure_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """allocating 候选的 exact no-capacity 结果仍属于正常 outcome。"""

    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.scheduler_planning_v3 import (
        SchedulerPlanningConfig,
        plan_scheduler_cycle,
    )
    from backend.scheduler.services import scheduler_preparation_v3
    from backend.scheduler.services.scheduler_tick_v3 import SingleEntryDispatchOutcome

    host = _host_with_allocation_relation()
    repository = SchedulerDataRepository(host.context().data)
    entry = repository.enqueue_queue_entry(job_id="job-a", priority=10)
    repository.claim_queue_entry(entry.id)
    planning = plan_scheduler_cycle(
        repository,
        now=entry.submitted_at,
        config=SchedulerPlanningConfig(
            aging=None,
            fair_share=None,
            dispatch_limit=1,
            waiting_scan_limit=1,
        ),
        resolve_fair_share_job_identity=lambda _job_id: None,
        resolve_candidate_identity=lambda _job_id: None,
    )
    candidate = planning.ordering.dispatch_candidates[0]
    assert candidate.state == "allocating"
    failure_calls: list[str] = []
    original_failure = type(repository).record_queue_entry_failure

    def record_failure(
        current_repository: SchedulerDataRepository,
        entry_id: object,
        *,
        error_message: str,
    ):
        """记录失败写入的调用轨迹后委托原始实现。"""
        failure_calls.append(str(entry_id))
        return original_failure(
            current_repository,
            entry_id,
            error_message=error_message,
        )

    monkeypatch.setattr(
        type(repository),
        "record_queue_entry_failure",
        record_failure,
    )
    monkeypatch.setattr(
        scheduler_preparation_v3,
        "prepare_single_entry_dispatch",
        lambda _repository, *, candidate, resolve_job, resolve_runner: (
            SingleEntryDispatchOutcome(
                candidate.id,
                candidate.job_id,
                "no_capacity",
                None,
                False,
            )
        ),
    )

    batch = scheduler_preparation_v3.prepare_planned_single_entries(
        planning,
        repository,
        resolve_job=lambda job_id: _authoritative_job(job_id),
        resolve_runner=lambda job: _runner(job.job_id),
    )

    assert tuple(outcome.status for outcome in batch.outcomes) == ("no_capacity",)
    assert batch.failures == ()
    assert failure_calls == []


@pytest.mark.parametrize(
    "malformation",
    (
        "candidate_list",
        "item_list",
        "duplicate_candidates",
        "missing_item",
        "extra_item",
        "wrong_item_identity",
        "candidate_subclass",
        "outcome_subclass",
    ),
)
def test_v3_preparation_batch_rejects_non_exact_or_unbound_items(
    malformation: str,
) -> None:
    """公开批次构造必须拒绝可变容器、子类及不完整候选绑定。"""

    from backend.scheduler.repositories import SingleEntryDispatchCandidate
    from backend.scheduler.services.scheduler_preparation_v3 import (
        SchedulerPreparationBatch,
        SchedulerPreparationCounts,
    )
    from backend.scheduler.services.scheduler_tick_v3 import SingleEntryDispatchOutcome

    candidate_a = SingleEntryDispatchCandidate(
        "entry-a",
        "job-a",
        20,
        datetime(2026, 7, 16, tzinfo=timezone.utc),
        "waiting",
        0,
        "",
        None,
        1,
    )
    candidate_b = SingleEntryDispatchCandidate(
        "entry-b",
        "job-b",
        10,
        datetime(2026, 7, 16, tzinfo=timezone.utc),
        "waiting",
        0,
        "",
        None,
        1,
    )
    outcome_a = SingleEntryDispatchOutcome(
        "entry-a",
        "job-a",
        "no_capacity",
        None,
        False,
    )
    outcome_b = SingleEntryDispatchOutcome(
        "entry-b",
        "job-b",
        "no_capacity",
        None,
        False,
    )
    counts = SchedulerPreparationCounts(2, 0, 0, 2, 0, 0, 0)
    planned_candidates: object = (candidate_a, candidate_b)
    items: object = (outcome_a, outcome_b)
    if malformation == "candidate_list":
        planned_candidates = [candidate_a, candidate_b]
    elif malformation == "item_list":
        items = [outcome_a, outcome_b]
    elif malformation == "duplicate_candidates":
        planned_candidates = (candidate_a, candidate_a)
        items = (outcome_a, outcome_a)
    elif malformation == "missing_item":
        items = (outcome_a,)
    elif malformation == "extra_item":
        planned_candidates = (candidate_a,)
    elif malformation == "wrong_item_identity":
        items = (outcome_a, outcome_a)
    elif malformation == "candidate_subclass":
        class CandidateSubclass(SingleEntryDispatchCandidate):
            """用于验证 exact candidate 契约。"""

        planned_candidates = (
            CandidateSubclass(
                "entry-a",
                "job-a",
                20,
                datetime(2026, 7, 16, tzinfo=timezone.utc),
                "waiting",
                0,
                "",
                None,
                1,
            ),
            candidate_b,
        )
    else:
        class OutcomeSubclass(SingleEntryDispatchOutcome):
            """用于验证 exact outcome 契约。"""

        items = (
            OutcomeSubclass(
                "entry-a",
                "job-a",
                "no_capacity",
                None,
                False,
            ),
            outcome_b,
        )

    with pytest.raises((TypeError, ValueError), match="候选|容器|item|身份|精确"):
        SchedulerPreparationBatch(
            planned_candidates=planned_candidates,  # type: ignore[arg-type]
            items=items,  # type: ignore[arg-type]
            counts=counts,
        )


@pytest.mark.parametrize("tampering", ("reordered", "replaced"))
def test_v3_preparation_batch_persists_candidate_order_and_rejects_hostile_items(
    tampering: str,
) -> None:
    """Batch 必须持久化候选顺序，使 hostile exact shape 无法只替换 items。"""

    from backend.scheduler.repositories import SingleEntryDispatchCandidate
    from backend.scheduler.services.scheduler_preparation_v3 import (
        SchedulerPreparationBatch,
        SchedulerPreparationCounts,
    )
    from backend.scheduler.services.scheduler_tick_v3 import SingleEntryDispatchOutcome

    submitted_at = datetime(2026, 7, 16, tzinfo=timezone.utc)
    candidates = tuple(
        SingleEntryDispatchCandidate(
            f"entry-{suffix}",
            f"job-{suffix}",
            priority,
            submitted_at,
            "waiting",
            0,
            "",
            None,
            1,
        )
        for suffix, priority in (("a", 30), ("b", 20), ("c", 10))
    )
    outcomes = tuple(
        SingleEntryDispatchOutcome(
            candidate.id,
            candidate.job_id,
            "no_capacity",
            None,
            False,
        )
        for candidate in candidates
    )
    source_candidates = candidates[:2]
    batch = SchedulerPreparationBatch(
        planned_candidates=source_candidates,
        items=outcomes[:2],
        counts=SchedulerPreparationCounts(2, 0, 0, 2, 0, 0, 0),
    )

    assert type(batch.planned_candidates) is tuple
    assert batch.planned_candidates == source_candidates
    assert batch.planned_candidates is not source_candidates
    assert all(
        rebuilt is not source
        for rebuilt, source in zip(
            batch.planned_candidates,
            source_candidates,
            strict=True,
        )
    )
    assert tuple(batch) == (
        batch.planned_candidates,
        batch.items,
        batch.counts,
    )
    with pytest.raises(AttributeError):
        batch.planned_candidates = ()  # type: ignore[misc]

    hostile_items = (
        tuple(reversed(batch.items))
        if tampering == "reordered"
        else (batch.items[0], outcomes[2])
    )
    hostile = tuple.__new__(
        SchedulerPreparationBatch,
        (batch.planned_candidates, hostile_items, batch.counts),
    )

    with pytest.raises((TypeError, ValueError), match="候选|身份|状态|不匹配"):
        SchedulerPreparationBatch(
            planned_candidates=hostile.planned_candidates,
            items=hostile.items,
            counts=hostile.counts,
        )


def test_v3_preparation_rebuilds_planning_before_resolver_or_data_calls() -> None:
    """规划内嵌候选被篡改时，应在 resolver 与数据写入前拒绝。"""

    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.scheduler_planning_v3 import (
        SchedulerPlanningConfig,
        plan_scheduler_cycle,
    )
    from backend.scheduler.services.scheduler_preparation_v3 import prepare_planned_single_entries

    host = _host_with_allocation_relation()
    repository = SchedulerDataRepository(host.context().data)
    entry = repository.enqueue_queue_entry(job_id="job-a", priority=10)
    planning = plan_scheduler_cycle(
        repository,
        now=entry.submitted_at,
        config=SchedulerPlanningConfig(
            aging=None,
            fair_share=None,
            dispatch_limit=1,
            waiting_scan_limit=1,
        ),
        resolve_fair_share_job_identity=lambda _job_id: None,
        resolve_candidate_identity=lambda _job_id: None,
    )
    object.__setattr__(planning.ordering.dispatch_candidates[0], "priority", True)
    resolver_calls: list[str] = []
    host.gateway.calls.clear()

    with pytest.raises((TypeError, ValueError), match="priority|候选|ordering"):
        prepare_planned_single_entries(
            planning,
            repository,
            resolve_job=lambda job_id: resolver_calls.append(job_id),  # type: ignore[arg-type,func-returns-value]
            resolve_runner=lambda job: _runner(job.job_id),
        )

    assert resolver_calls == []
    assert host.gateway.calls == []


def test_v3_preparation_does_not_catch_base_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BaseException 必须原样传播，且不得写入队列失败。"""

    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.scheduler_planning_v3 import (
        SchedulerPlanningConfig,
        plan_scheduler_cycle,
    )
    from backend.scheduler.services.scheduler_preparation_v3 import prepare_planned_single_entries

    host = _host_with_allocation_relation()
    repository = SchedulerDataRepository(host.context().data)
    entry = repository.enqueue_queue_entry(job_id="job-a", priority=10)
    planning = plan_scheduler_cycle(
        repository,
        now=entry.submitted_at,
        config=SchedulerPlanningConfig(
            aging=None,
            fair_share=None,
            dispatch_limit=1,
            waiting_scan_limit=1,
        ),
        resolve_fair_share_job_identity=lambda _job_id: None,
        resolve_candidate_identity=lambda _job_id: None,
    )
    failure_calls: list[str] = []
    original_failure = type(repository).record_queue_entry_failure

    def record_failure(
        current_repository: SchedulerDataRepository,
        entry_id: object,
        *,
        error_message: str,
    ):
        """记录失败写入的调用轨迹后委托原始实现。"""
        failure_calls.append(str(entry_id))
        return original_failure(
            current_repository,
            entry_id,
            error_message=error_message,
        )

    monkeypatch.setattr(
        type(repository),
        "record_queue_entry_failure",
        record_failure,
    )

    def stop(_job_id: str):
        """抛出 KeyboardInterrupt，验证基础异常不被吞掉。"""
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        prepare_planned_single_entries(
            planning,
            repository,
            resolve_job=stop,
            resolve_runner=lambda job: _runner(job.job_id),
        )

    assert failure_calls == []


def test_v3_preparation_imports_only_approved_local_boundaries() -> None:
    """批量准备模块不得直接导入 Host、事务、事件或 live tick。"""

    source_path = (
        plugin_paths_for(__file__).root
        / "backend"
        / "scheduler"
        / "services"
        / "scheduler_preparation_v3.py"
    )
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    imports = {
        (node.level, node.module)
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
    }

    assert imports == {
        (0, "__future__"),
        (0, "collections.abc"),
        (0, "datetime"),
        (0, "src.plugin_sdk"),
        (3, "exceptions"),  # shared domain error, not service/host I/O
        (2, "repositories"),
        (1, "scheduler_planning_v3"),
        (1, "scheduler_tick_v3"),
    }
    assert not [node for node in ast.walk(tree) if isinstance(node, ast.Import)]


def test_v3_preparation_downgrades_not_dispatchable_to_retryable_without_attempt_burn() -> None:
    """权威任务挂起（blocked_no_runner）时降级为 retryable，不烧 attempts。

    任务由 core 对账器挂起属可恢复中间态：Runner 上线后会转回 queued。该原因
    每个 tick 都会复现，若沿用失败写入会每 5 秒累加一次 attempts，UI 把「等待
    上线」渲染成「重试中（第 N 次）」；同时 ``state_changed_at`` 被反复刷新会让
    Scheduler 的 ``transitioned_at`` 与 Core 记录持续漂移，ensure 响应被判无效后
    任务永久停在 allocating。

    修复前该场景还会每 5 秒刷一条 ERROR 并把通用失败码写进 last_error。
    """
    from src.plugin_sdk import Log

    from backend.scheduler.services.scheduler_preparation_v3 import (
        JobNotDispatchableError,
        prepare_planned_single_entries,
    )
    from backend.scheduler.services.scheduler_planning_v3 import (
        SchedulerPlanningConfig,
        plan_scheduler_cycle,
    )
    from test_v3_scheduler_tick import _waiting_dispatch_fixture
    from test_v3_terminal_reconciliation import _device

    host, repository, candidate = _waiting_dispatch_fixture()
    repository.save_gpu_device({**_device(), "accelerator_id": "gpu-0"})
    planning = plan_scheduler_cycle(
        repository,
        now=candidate.submitted_at,
        config=SchedulerPlanningConfig(
            aging=None,
            fair_share=None,
            dispatch_limit=2,
            waiting_scan_limit=2,
        ),
        resolve_fair_share_job_identity=lambda _job_id: None,
        resolve_candidate_identity=lambda _job_id: None,
    )

    def resolve_job(job_id: str):
        """解析始终抛不可派发错误，验证降级为可重试而非失败。"""
        # 模拟 core 对账器已把任务挂起为 blocked_no_runner。
        raise JobNotDispatchableError(
            "job state blocked_no_runner 不可派发（等待 core 对账器恢复）"
        )

    info_messages: list[str] = []
    error_messages: list[str] = []
    original_info = Log.info
    original_error = Log.error
    Log.info = lambda message, *a, **k: info_messages.append(str(message))
    Log.error = lambda message, *a, **k: error_messages.append(str(message))
    try:
        batch = prepare_planned_single_entries(
            planning,
            repository,
            resolve_job=resolve_job,
            resolve_runner=lambda job: _runner(job.job_id),
        )
    finally:
        Log.info = original_info
        Log.error = original_error

    assert batch.failures == ()
    assert batch.counts.retryable == 1
    assert batch.counts.failed == 0
    outcome = batch.items[0]
    assert outcome.status == "retryable"
    assert outcome.reservation_retained is False
    entry = repository.get_queue_entry_by_job(candidate.job_id)
    assert entry is not None
    assert entry.state == "waiting"
    assert entry.attempts == candidate.attempts
    assert entry.state_changed_at == candidate.state_changed_at
    assert entry.last_error == ""
    assert any("waiting for recovery" in m for m in info_messages)
    assert not any("dispatch preparation failed" in m for m in error_messages)
