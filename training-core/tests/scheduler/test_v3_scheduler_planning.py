"""调度规划阶段回归：老化、候选读取、公平份额计算与排序边界。"""
from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
import ast

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost
from test_v3_priority_aging import _create_entry, _host as _aging_host


pytestmark = pytest.mark.unit


def _planning_host() -> FakeHost:
    """创建同时声明队列与公平份额聚合的真实 SDK 测试宿主。"""

    return _aging_host().declare_model(
        "GpuAllocation",
        fields={
            "id": "uuid",
            "job_id": "str",
            "state": "str",
            "idempotency_key": "str",
        },
        operations=("list", "create"),
        readable_fields=("job_id", "state", "idempotency_key"),
        writable_fields=("job_id", "state"),
        filters={"state": ("eq", "in")},
        ordering=("id",),
        scope="plugin",
        idempotency_field="idempotency_key",
        named_queries=(
            {
                "name": "active_allocation_counts_by_job",
                "result": "scalar",
                "filters": {"state": ("in",)},
                "aggregate": "count",
                "field": "id",
                "group_fields": ("job_id",),
                "max_groups": 500,
            },
        ),
    )


def test_v3_planning_enabled_path_ages_then_reads_and_ranks() -> None:
    """启用阶段应先老化，再读 replay/waiting，最后计算并应用公平份额。"""

    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.fair_share_v3 import FairShareConfig, JobFairShareIdentity
    from backend.scheduler.services.priority_aging_v3 import PriorityAgingConfig
    from backend.scheduler.services.scheduler_ordering_v3 import CandidateFairShareIdentity
    from backend.scheduler.services.scheduler_planning_v3 import (
        SchedulerPlanningConfig,
        plan_scheduler_cycle,
    )

    now = datetime(2026, 7, 16, 12, 0, tzinfo=timezone.utc)
    host = _planning_host()
    waiting_record = _create_entry(
        host,
        job_id="job-waiting",
        submitted_at=now - timedelta(minutes=10),
        priority=20,
    )
    allocations = host.context().data.repository("GpuAllocation")
    for suffix in ("a", "b"):
        allocations.create(
            CreateRecord({"job_id": "job-busy", "state": "active"}),
            idempotency_key=f"busy-{suffix}",
        )
    allocations.create(
        CreateRecord({"job_id": "job-idle", "state": "active"}),
        idempotency_key="idle-a",
    )
    repository = SchedulerDataRepository(host.context().data)
    resolver_calls: list[str] = []
    active_identities = {
        "job-busy": JobFairShareIdentity("job-busy", 10, "project-busy"),
        "job-idle": JobFairShareIdentity("job-idle", 20, "project-idle"),
    }

    def resolve_job_identity(job_id: str) -> JobFairShareIdentity:
        """解析作业公平份额身份，并断言不在事务内。"""
        assert host.gateway.v3_transaction_snapshots == []
        resolver_calls.append(f"fair:{job_id}")
        return active_identities[job_id]

    def resolve_candidate_identity(job_id: str) -> CandidateFairShareIdentity:
        """解析派发候选身份，并断言不在事务内。"""
        assert host.gateway.v3_transaction_snapshots == []
        resolver_calls.append(f"candidate:{job_id}")
        return CandidateFairShareIdentity(job_id, 10, "project-busy")

    host.gateway.calls.clear()

    result = plan_scheduler_cycle(
        repository,
        now=now,
        config=SchedulerPlanningConfig(
            aging=PriorityAgingConfig(
                threshold_seconds=60,
                boost_per_tick=5,
                max_priority=100,
                limit=10,
            ),
            fair_share=FairShareConfig(weight=1.0, max_penalty=30),
            dispatch_limit=2,
            waiting_scan_limit=3,
        ),
        resolve_fair_share_job_identity=resolve_job_identity,
        resolve_candidate_identity=resolve_candidate_identity,
    )

    assert result.aging.aged_job_ids == ("job-waiting",)
    assert result.aging.skipped == result.aging.capped == 0
    assert result.fair_share.user_penalties == ((10, 9), (20, 0))
    assert result.fair_share.project_penalties == (
        ("project-busy", 9),
        ("project-idle", 0),
    )
    assert tuple(item.job_id for item in result.ordering.dispatch_candidates) == (
        "job-waiting",
    )
    ranked = result.ordering.ranked_waiting_candidates
    assert len(ranked) == 1
    assert ranked[0].candidate.id == str(waiting_record.key.id)
    assert ranked[0].candidate.priority == 25
    assert ranked[0].effective_priority == 16
    assert resolver_calls == [
        "fair:job-busy",
        "fair:job-idle",
        "candidate:job-waiting",
    ]
    assert [name for name, _args, _kwargs in host.gateway.calls] == [
        "data:QueueEntry:list",
        "data:_transaction:begin",
        "data:QueueEntry:get",
        "data:QueueEntry:update",
        "data:_transaction:commit",
        "data:QueueEntry:list",
        "data:QueueEntry:list",
        "data:GpuAllocation:query_named",
    ]


def test_v3_planning_rejects_malformed_waiting_before_fair_share_query() -> None:
    """畸形 waiting 阶段结果必须阻止后续公平份额查询。"""

    from backend.scheduler.repositories import SingleEntryDispatchCandidate
    from backend.scheduler.services.fair_share_v3 import FairShareConfig
    from backend.scheduler.services.scheduler_planning_v3 import (
        SchedulerPlanningConfig,
        plan_scheduler_cycle,
    )

    candidate = SingleEntryDispatchCandidate(
        id="entry-waiting",
        job_id="job-waiting",
        priority=10,
        submitted_at=datetime(2026, 7, 16, 12, 0, tzinfo=timezone.utc),
        state="waiting",
        attempts=0,
        last_error="",
        state_changed_at=None,
        version=1,
    )
    object.__setattr__(candidate, "priority", True)

    class Repository:
        """返回畸形 waiting 阶段结果的最小仓储替身。"""

        @staticmethod
        def list_allocating_single_entry_replay_candidates(*, limit: int):
            """校验请求上限为 1 并返回空 replay 页。"""
            assert limit == 1
            return ()

        @staticmethod
        def list_waiting_single_entry_dispatch_candidates(*, limit: int):
            """返回优先级被篡改为布尔值的畸形 waiting 候选。"""
            assert limit == 1
            return (candidate,)

        @staticmethod
        def active_allocation_counts_by_job():
            """畸形 waiting 必须先拦截，不得走到公平份额查询。"""
            pytest.fail("malformed waiting must prevent fair-share query")

    with pytest.raises(ValueError, match="候选|priority"):
        plan_scheduler_cycle(
            Repository(),  # type: ignore[arg-type]
            now=datetime(2026, 7, 16, 12, 0, tzinfo=timezone.utc),
            config=SchedulerPlanningConfig(
                aging=None,
                fair_share=FairShareConfig(weight=1.0, max_penalty=10),
                dispatch_limit=1,
                waiting_scan_limit=1,
            ),
            resolve_fair_share_job_identity=lambda _job_id: pytest.fail(
                "fair-share resolver must be skipped"
            ),
            resolve_candidate_identity=lambda _job_id: pytest.fail(
                "candidate resolver must be skipped"
            ),
        )


def test_v3_planning_rejects_waiting_page_over_requested_limit() -> None:
    """waiting 仓储结果超过本轮请求上限时必须阻止公平份额阶段。"""

    from backend.scheduler.repositories import SingleEntryDispatchCandidate
    from backend.scheduler.services.fair_share_v3 import FairShareConfig
    from backend.scheduler.services.scheduler_planning_v3 import (
        SchedulerPlanningConfig,
        plan_scheduler_cycle,
    )

    candidates = tuple(
        SingleEntryDispatchCandidate(
            id=f"entry-{index}",
            job_id=f"job-{index}",
            priority=10 - index,
            submitted_at=datetime(2026, 7, 16, 11, index, tzinfo=timezone.utc),
            state="waiting",
            attempts=0,
            last_error="",
            state_changed_at=None,
            version=1,
        )
        for index in range(2)
    )

    class Repository:
        """返回超过请求上限 waiting 页的仓储替身。"""

        @staticmethod
        def list_allocating_single_entry_replay_candidates(*, limit: int) -> tuple[object, ...]:
            """本轮无 replay 候选，返回空页。"""
            return ()

        @staticmethod
        def list_waiting_single_entry_dispatch_candidates(*, limit: int) -> tuple[object, ...]:
            """返回条数超过本轮上限的 waiting 页。"""
            assert limit == 1
            return candidates

        @staticmethod
        def active_allocation_counts_by_job() -> dict[str, int]:
            """超限 waiting 页必须先拦截，不得走到公平份额查询。"""
            pytest.fail("oversized waiting page must prevent fair-share query")

    with pytest.raises(ValueError, match="waiting|上限"):
        plan_scheduler_cycle(
            Repository(),  # type: ignore[arg-type]
            now=datetime(2026, 7, 16, 12, 0, tzinfo=timezone.utc),
            config=SchedulerPlanningConfig(
                aging=None,
                fair_share=FairShareConfig(weight=1.0, max_penalty=10),
                dispatch_limit=1,
                waiting_scan_limit=1,
            ),
            resolve_fair_share_job_identity=lambda _job_id: pytest.fail(
                "resolver must be skipped"
            ),
            resolve_candidate_identity=lambda _job_id: pytest.fail(
                "resolver must be skipped"
            ),
        )


def test_v3_planning_full_replay_short_circuits_waiting_and_fair_share() -> None:
    """replay 填满派发上限后不得读取 waiting 或解析任何外部身份。"""

    from backend.scheduler.repositories import SingleEntryDispatchCandidate
    from backend.scheduler.services.fair_share_v3 import FairShareConfig
    from backend.scheduler.services.scheduler_planning_v3 import (
        SchedulerPlanningConfig,
        plan_scheduler_cycle,
    )

    replay = SingleEntryDispatchCandidate(
        id="entry-replay",
        job_id="job-replay",
        priority=1,
        submitted_at=datetime(2026, 7, 16, 11, 0, tzinfo=timezone.utc),
        state="allocating",
        attempts=1,
        last_error="",
        state_changed_at=datetime(2026, 7, 16, 11, 30, tzinfo=timezone.utc),
        version=2,
    )

    class Repository:
        """只允许读取 replay 的最小仓储替身。"""

        @staticmethod
        def list_allocating_single_entry_replay_candidates(*, limit: int) -> tuple[object, ...]:
            """replay 候选填满派发上限。"""
            assert limit == 1
            return (replay,)

        @staticmethod
        def list_waiting_single_entry_dispatch_candidates(*, limit: int) -> tuple[object, ...]:
            """replay 已满时不得再读取 waiting 候选。"""
            pytest.fail(f"waiting read must be skipped, got limit={limit}")

        @staticmethod
        def active_allocation_counts_by_job() -> dict[str, int]:
            """公平份额阶段必须被跳过，不得查询活跃分配计数。"""
            pytest.fail("fair-share query must be skipped")

    result = plan_scheduler_cycle(
        Repository(),  # type: ignore[arg-type]
        now=datetime(2026, 7, 16, 12, 0, tzinfo=timezone.utc),
        config=SchedulerPlanningConfig(
            aging=None,
            fair_share=FairShareConfig(weight=1.0, max_penalty=10),
            dispatch_limit=1,
            waiting_scan_limit=3,
        ),
        resolve_fair_share_job_identity=lambda _job_id: pytest.fail(
            "fair-share resolver must be skipped"
        ),
        resolve_candidate_identity=lambda _job_id: pytest.fail(
            "candidate resolver must be skipped"
        ),
    )

    assert result.aging.aged_job_ids == ()
    assert result.fair_share.active_allocations == 0
    assert result.ordering.dispatch_candidates == (replay,)
    assert result.ordering.ranked_waiting_candidates == ()


def test_v3_planning_no_waiting_short_circuits_fair_share() -> None:
    """没有 waiting 候选时不得查询公平份额或调用 resolver。"""

    from backend.scheduler.services.fair_share_v3 import FairShareConfig
    from backend.scheduler.services.scheduler_planning_v3 import (
        SchedulerPlanningConfig,
        plan_scheduler_cycle,
    )

    calls: list[str] = []

    class Repository:
        """记录候选读取且拒绝公平份额查询的仓储替身。"""

        @staticmethod
        def list_allocating_single_entry_replay_candidates(*, limit: int) -> tuple[object, ...]:
            """记录 replay 读取的上限参数。"""
            calls.append(f"replay:{limit}")
            return ()

        @staticmethod
        def list_waiting_single_entry_dispatch_candidates(*, limit: int) -> tuple[object, ...]:
            """记录 waiting 读取的上限参数并返回空页。"""
            calls.append(f"waiting:{limit}")
            return ()

        @staticmethod
        def active_allocation_counts_by_job() -> dict[str, int]:
            """公平份额阶段必须被跳过，不得查询活跃分配计数。"""
            pytest.fail("fair-share query must be skipped")

    result = plan_scheduler_cycle(
        Repository(),  # type: ignore[arg-type]
        now=datetime(2026, 7, 16, 12, 0, tzinfo=timezone.utc),
        config=SchedulerPlanningConfig(
            aging=None,
            fair_share=FairShareConfig(weight=1.0, max_penalty=10),
            dispatch_limit=2,
            waiting_scan_limit=3,
        ),
        resolve_fair_share_job_identity=lambda _job_id: pytest.fail(
            "fair-share resolver must be skipped"
        ),
        resolve_candidate_identity=lambda _job_id: pytest.fail(
            "candidate resolver must be skipped"
        ),
    )

    assert calls == ["replay:2", "waiting:3"]
    assert result.fair_share.active_allocations == 0
    assert result.ordering.dispatch_candidates == ()


def test_v3_planning_disabled_aging_and_fair_share_use_zero_results() -> None:
    """禁用阶段应返回规范空结果，且不得调用对应仓储与 resolver。"""

    from backend.scheduler.repositories import SingleEntryDispatchCandidate
    from backend.scheduler.services.scheduler_planning_v3 import (
        SchedulerPlanningConfig,
        plan_scheduler_cycle,
    )

    waiting = SingleEntryDispatchCandidate(
        id="entry-waiting",
        job_id="job-waiting",
        priority=10,
        submitted_at=datetime(2026, 7, 16, 11, 0, tzinfo=timezone.utc),
        state="waiting",
        attempts=0,
        last_error="",
        state_changed_at=None,
        version=1,
    )

    class Repository:
        """只允许两类候选读取的仓储替身。"""

        @staticmethod
        def list_priority_aging_candidates(*, cutoff: datetime, limit: int) -> object:
            """老化关闭时不得读取老化候选。"""
            pytest.fail(f"aging read must be skipped: {cutoff=}, {limit=}")

        @staticmethod
        def list_allocating_single_entry_replay_candidates(*, limit: int) -> tuple[object, ...]:
            """校验上限为 1 并返回空 replay 页。"""
            assert limit == 1
            return ()

        @staticmethod
        def list_waiting_single_entry_dispatch_candidates(*, limit: int) -> tuple[object, ...]:
            """校验上限为 1 并返回预置 waiting 候选。"""
            assert limit == 1
            return (waiting,)

        @staticmethod
        def active_allocation_counts_by_job() -> dict[str, int]:
            """公平份额阶段必须被跳过，不得查询活跃分配计数。"""
            pytest.fail("fair-share query must be skipped")

    result = plan_scheduler_cycle(
        Repository(),  # type: ignore[arg-type]
        now=datetime(2026, 7, 16, 12, 0, tzinfo=timezone.utc),
        config=SchedulerPlanningConfig(
            aging=None,
            fair_share=None,
            dispatch_limit=1,
            waiting_scan_limit=1,
        ),
        resolve_fair_share_job_identity=lambda _job_id: pytest.fail(
            "fair-share resolver must be skipped"
        ),
        resolve_candidate_identity=lambda _job_id: pytest.fail(
            "candidate resolver must be skipped"
        ),
    )

    assert result.aging.aged_job_ids == ()
    assert result.aging.skipped == result.aging.capped == 0
    assert result.fair_share.user_penalties == ()
    assert result.fair_share.project_penalties == ()
    assert result.fair_share.active_allocations == 0
    assert result.fair_share.unresolved_job_ids == ()
    assert result.ordering.dispatch_candidates == (waiting,)


def test_v3_planning_zero_penalty_skips_candidate_owner_resolver() -> None:
    """启用公平份额但罚分全零时，只解析活跃任务，不解析 waiting 归属。"""

    from backend.scheduler.repositories import SingleEntryDispatchCandidate
    from backend.scheduler.services.fair_share_v3 import FairShareConfig, JobFairShareIdentity
    from backend.scheduler.services.scheduler_planning_v3 import (
        SchedulerPlanningConfig,
        plan_scheduler_cycle,
    )

    waiting = SingleEntryDispatchCandidate(
        id="entry-waiting",
        job_id="job-waiting",
        priority=10,
        submitted_at=datetime(2026, 7, 16, 11, 0, tzinfo=timezone.utc),
        state="waiting",
        attempts=0,
        last_error="",
        state_changed_at=None,
        version=1,
    )

    class Repository:
        """返回单一活跃归属以产生零罚分的仓储替身。"""

        @staticmethod
        def list_allocating_single_entry_replay_candidates(*, limit: int) -> tuple[object, ...]:
            """本轮无 replay 候选，返回空页。"""
            return ()

        @staticmethod
        def list_waiting_single_entry_dispatch_candidates(*, limit: int) -> tuple[object, ...]:
            """返回预置的 waiting 候选页。"""
            return (waiting,)

        @staticmethod
        def active_allocation_counts_by_job() -> dict[str, int]:
            """返回按作业分组的活跃分配计数。"""
            return {"job-active": 1}

    result = plan_scheduler_cycle(
        Repository(),  # type: ignore[arg-type]
        now=datetime(2026, 7, 16, 12, 0, tzinfo=timezone.utc),
        config=SchedulerPlanningConfig(
            aging=None,
            fair_share=FairShareConfig(weight=1.0, max_penalty=10),
            dispatch_limit=1,
            waiting_scan_limit=1,
        ),
        resolve_fair_share_job_identity=lambda job_id: JobFairShareIdentity(
            job_id,
            10,
            "project-a",
        ),
        resolve_candidate_identity=lambda _job_id: pytest.fail(
            "all-zero penalties must skip candidate owner resolver"
        ),
    )

    assert result.fair_share.user_penalties == ((10, 0),)
    assert result.fair_share.project_penalties == (("project-a", 0),)
    assert result.ordering.dispatch_candidates == (waiting,)


@pytest.mark.parametrize(
    "now",
    (
        "2026-07-16T12:00:00+00:00",
        datetime(2026, 7, 16, 12, 0),
        type("DatetimeSubclass", (datetime,), {})(
            2026,
            7,
            16,
            12,
            0,
            tzinfo=timezone.utc,
        ),
    ),
)
def test_v3_planning_rejects_non_exact_or_naive_now_before_data_access(
    now: object,
) -> None:
    """非精确或无时区 now 必须在任何候选读取前失败。"""

    from backend.scheduler.services.scheduler_planning_v3 import (
        SchedulerPlanningConfig,
        plan_scheduler_cycle,
    )

    class Repository:
        """任何读取都表示边界验证顺序错误。"""

        @staticmethod
        def list_allocating_single_entry_replay_candidates(*, limit: int) -> tuple[object, ...]:
            """非法 now 必须在任何数据访问前失败。"""
            pytest.fail(f"invalid now must fail before data access: {limit=}")

    with pytest.raises(ValueError, match="now|datetime|时区"):
        plan_scheduler_cycle(
            Repository(),  # type: ignore[arg-type]
            now=now,  # type: ignore[arg-type]
            config=SchedulerPlanningConfig(
                aging=None,
                fair_share=None,
                dispatch_limit=1,
                waiting_scan_limit=1,
            ),
            resolve_fair_share_job_identity=lambda _job_id: pytest.fail(
                "resolver must be skipped"
            ),
            resolve_candidate_identity=lambda _job_id: pytest.fail(
                "resolver must be skipped"
            ),
        )


@pytest.mark.parametrize(
    ("field_name", "invalid_value"),
    (
        ("dispatch_limit", True),
        ("dispatch_limit", 1.0),
        ("dispatch_limit", type("IntSubclass", (int,), {})(1)),
        ("dispatch_limit", 0),
        ("waiting_scan_limit", 151),
    ),
)
def test_v3_planning_config_rejects_non_exact_or_out_of_range_limits(
    field_name: str,
    invalid_value: object,
) -> None:
    """planning 限制必须是范围内的精确整数。"""

    from backend.scheduler.services.scheduler_planning_v3 import SchedulerPlanningConfig

    values: dict[str, object] = {
        "aging": None,
        "fair_share": None,
        "dispatch_limit": 1,
        "waiting_scan_limit": 1,
    }
    values[field_name] = invalid_value

    with pytest.raises(ValueError, match="limit|1 到 150"):
        SchedulerPlanningConfig(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize("nested_name", ("aging", "fair_share"))
def test_v3_planning_revalidates_tampered_nested_config_before_data_access(
    nested_name: str,
) -> None:
    """构造后被篡改的嵌套配置必须在 planning 边界失败。"""

    from backend.scheduler.services.fair_share_v3 import FairShareConfig
    from backend.scheduler.services.priority_aging_v3 import PriorityAgingConfig
    from backend.scheduler.services.scheduler_planning_v3 import (
        SchedulerPlanningConfig,
        plan_scheduler_cycle,
    )

    aging = PriorityAgingConfig(60, 1, 100, 10)
    fair_share = FairShareConfig(1.0, 10)
    config = SchedulerPlanningConfig(aging, fair_share, 1, 1)
    if nested_name == "aging":
        object.__setattr__(aging, "limit", True)
    else:
        object.__setattr__(fair_share, "weight", float("nan"))

    class Repository:
        """任何读取都表示嵌套配置未预先重建。"""

        @staticmethod
        def list_priority_aging_candidates(*, cutoff: datetime, limit: int) -> object:
            """被篡改的配置必须在任何数据访问前失败。"""
            pytest.fail(f"tampered config must fail before data access: {cutoff=}, {limit=}")

        @staticmethod
        def list_allocating_single_entry_replay_candidates(*, limit: int) -> tuple[object, ...]:
            """被篡改的配置必须在任何数据访问前失败。"""
            pytest.fail(f"tampered config must fail before data access: {limit=}")

    with pytest.raises((TypeError, ValueError), match="aging|fair_share|limit|权重"):
        plan_scheduler_cycle(
            Repository(),  # type: ignore[arg-type]
            now=datetime(2026, 7, 16, 12, 0, tzinfo=timezone.utc),
            config=config,
            resolve_fair_share_job_identity=lambda _job_id: pytest.fail(
                "resolver must be skipped"
            ),
            resolve_candidate_identity=lambda _job_id: pytest.fail(
                "resolver must be skipped"
            ),
        )


def test_v3_planning_config_and_result_are_frozen_and_exact() -> None:
    """planning 顶层 DTO 必须冻结且拒绝子类。"""

    from backend.scheduler.services.fair_share_v3 import FairShareResult
    from backend.scheduler.services.priority_aging_v3 import PriorityAgingResult
    from backend.scheduler.services.scheduler_ordering_v3 import SchedulerOrderingBatch
    from backend.scheduler.services.scheduler_planning_v3 import (
        SchedulerPlanningConfig,
        SchedulerPlanningResult,
    )

    config = SchedulerPlanningConfig(None, None, 1, 1)
    result = SchedulerPlanningResult(
        aging=PriorityAgingResult((), 0, 0),
        fair_share=FairShareResult((), (), 0, ()),
        ordering=SchedulerOrderingBatch((), (), ()),
    )

    with pytest.raises(FrozenInstanceError):
        config.dispatch_limit = 2
    with pytest.raises(AttributeError):
        result.aging = PriorityAgingResult((), 0, 0)

    class ConfigSubclass(SchedulerPlanningConfig):
        """用于验证精确类型约束。"""

    class ResultSubclass(SchedulerPlanningResult):
        """用于验证精确类型约束。"""

    with pytest.raises(TypeError, match="子类"):
        ConfigSubclass(None, None, 1, 1)
    with pytest.raises(TypeError, match="子类"):
        ResultSubclass(
            PriorityAgingResult((), 0, 0),
            FairShareResult((), (), 0, ()),
            SchedulerOrderingBatch((), (), ()),
        )


def test_v3_planning_result_detaches_rebuilt_nested_values_from_caller() -> None:
    """直接构造 result 时应保存重建副本，不受 caller 后续篡改影响。"""

    from backend.scheduler.services.fair_share_v3 import FairShareResult
    from backend.scheduler.services.priority_aging_v3 import PriorityAgingResult
    from backend.scheduler.services.scheduler_ordering_v3 import SchedulerOrderingBatch
    from backend.scheduler.services.scheduler_planning_v3 import SchedulerPlanningResult

    aging = PriorityAgingResult(("job-aged",), 1, 2)
    fair_share = FairShareResult(((10, 3),), (("project-a", 3),), 4, ())
    ordering = SchedulerOrderingBatch((), (), ())

    result = SchedulerPlanningResult(
        aging=aging,
        fair_share=fair_share,
        ordering=ordering,
    )

    assert result.aging == aging
    assert result.fair_share == fair_share
    assert result.ordering == ordering
    assert result.aging is not aging
    assert result.fair_share is not fair_share
    assert result.ordering is not ordering

    object.__setattr__(aging, "aged_job_ids", ("job-tampered",))
    object.__setattr__(fair_share, "active_allocations", 99)
    object.__setattr__(ordering, "dispatch_candidates", [])

    assert result.aging == PriorityAgingResult(("job-aged",), 1, 2)
    assert result.fair_share == FairShareResult(
        ((10, 3),),
        (("project-a", 3),),
        4,
        (),
    )
    assert result.ordering == SchedulerOrderingBatch((), (), ())


@pytest.mark.parametrize("malformation", ("mutable", "non_exact_count", "identity"))
def test_v3_planning_result_rebuilds_and_rejects_tampered_nested_values(
    malformation: str,
) -> None:
    """result 构造必须重建嵌套 DTO 并拒绝可变、非精确或身份矛盾值。"""

    from backend.scheduler.repositories import SingleEntryDispatchCandidate
    from backend.scheduler.services.fair_share_v3 import FairShareResult
    from backend.scheduler.services.priority_aging_v3 import PriorityAgingResult
    from backend.scheduler.services.scheduler_ordering_v3 import SchedulerOrderingBatch
    from backend.scheduler.services.scheduler_planning_v3 import SchedulerPlanningResult

    aging = PriorityAgingResult(("job-aged",), 0, 0)
    candidate = SingleEntryDispatchCandidate(
        id="entry-replay",
        job_id="job-replay",
        priority=1,
        submitted_at=datetime(2026, 7, 16, 11, 0, tzinfo=timezone.utc),
        state="allocating",
        attempts=1,
        last_error="",
        state_changed_at=None,
        version=1,
    )
    ordering = SchedulerOrderingBatch((candidate,), (), ())
    if malformation == "mutable":
        object.__setattr__(aging, "aged_job_ids", ["job-aged"])
    elif malformation == "non_exact_count":
        object.__setattr__(aging, "skipped", True)
    else:
        object.__setattr__(candidate, "state", "done")

    with pytest.raises((TypeError, ValueError), match="aging|tuple|计数|候选|状态"):
        SchedulerPlanningResult(
            aging=aging,
            fair_share=FairShareResult((), (), 0, ()),
            ordering=ordering,
        )


def test_v3_planning_malformed_aging_output_prevents_candidate_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """aging 服务返回子类结果时必须在 replay 读取前失败。"""

    from backend.scheduler.services.priority_aging_v3 import (
        PriorityAgingConfig,
        PriorityAgingResult,
    )
    from backend.scheduler.services import scheduler_planning_v3

    class AgingResultSubclass(PriorityAgingResult):
        """用于模拟服务边界返回的非精确 DTO。"""

    monkeypatch.setattr(
        scheduler_planning_v3,
        "apply_priority_aging",
        lambda _repository, *, now, config: AgingResultSubclass((), 0, 0),
    )

    class Repository:
        """任何 replay 读取都表示畸形 aging 输出未阻断后续阶段。"""

        @staticmethod
        def list_allocating_single_entry_replay_candidates(*, limit: int) -> tuple[object, ...]:
            """老化结果畸形时必须阻止 replay 读取。"""
            pytest.fail(f"malformed aging must prevent replay read: {limit=}")

    with pytest.raises(TypeError, match="aging|精确"):
        scheduler_planning_v3.plan_scheduler_cycle(
            Repository(),  # type: ignore[arg-type]
            now=datetime(2026, 7, 16, 12, 0, tzinfo=timezone.utc),
            config=scheduler_planning_v3.SchedulerPlanningConfig(
                aging=PriorityAgingConfig(60, 1, 100, 10),
                fair_share=None,
                dispatch_limit=1,
                waiting_scan_limit=1,
            ),
            resolve_fair_share_job_identity=lambda _job_id: pytest.fail(
                "resolver must be skipped"
            ),
            resolve_candidate_identity=lambda _job_id: pytest.fail(
                "resolver must be skipped"
            ),
        )


def test_v3_planning_malformed_fair_share_output_prevents_candidate_resolver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """fair-share 服务的篡改结果必须在 candidate resolver 前失败。"""

    from backend.scheduler.repositories import SingleEntryDispatchCandidate
    from backend.scheduler.services.fair_share_v3 import FairShareConfig, FairShareResult
    from backend.scheduler.services import scheduler_planning_v3

    waiting = SingleEntryDispatchCandidate(
        id="entry-waiting",
        job_id="job-waiting",
        priority=10,
        submitted_at=datetime(2026, 7, 16, 11, 0, tzinfo=timezone.utc),
        state="waiting",
        attempts=0,
        last_error="",
        state_changed_at=None,
        version=1,
    )
    malformed = FairShareResult(((10, 1),), (), 1, ())
    object.__setattr__(malformed, "user_penalties", [(10, 1)])
    monkeypatch.setattr(
        scheduler_planning_v3,
        "compute_fair_share",
        lambda _repository, *, resolve_job_identity, config: malformed,
    )

    class Repository:
        """提供一个严格 waiting 候选的仓储替身。"""

        @staticmethod
        def list_allocating_single_entry_replay_candidates(*, limit: int) -> tuple[object, ...]:
            """本轮无 replay 候选，返回空页。"""
            return ()

        @staticmethod
        def list_waiting_single_entry_dispatch_candidates(*, limit: int) -> tuple[object, ...]:
            """返回预置的 waiting 候选页。"""
            return (waiting,)

    with pytest.raises(ValueError, match="罚分|tuple"):
        scheduler_planning_v3.plan_scheduler_cycle(
            Repository(),  # type: ignore[arg-type]
            now=datetime(2026, 7, 16, 12, 0, tzinfo=timezone.utc),
            config=scheduler_planning_v3.SchedulerPlanningConfig(
                aging=None,
                fair_share=FairShareConfig(1.0, 10),
                dispatch_limit=1,
                waiting_scan_limit=1,
            ),
            resolve_fair_share_job_identity=lambda _job_id: pytest.fail(
                "patched fair-share must not call resolver"
            ),
            resolve_candidate_identity=lambda _job_id: pytest.fail(
                "malformed fair-share must prevent candidate resolver"
            ),
        )


@pytest.mark.parametrize("resolver_stage", ("fair_share", "candidate"))
def test_v3_planning_propagates_ordinary_resolver_errors(
    resolver_stage: str,
) -> None:
    """只有显式可重试/None 可降级，普通 resolver 异常必须传播。"""

    from backend.scheduler.repositories import SingleEntryDispatchCandidate
    from backend.scheduler.services.fair_share_v3 import FairShareConfig, JobFairShareIdentity
    from backend.scheduler.services.scheduler_ordering_v3 import CandidateFairShareIdentity
    from backend.scheduler.services.scheduler_planning_v3 import (
        SchedulerPlanningConfig,
        plan_scheduler_cycle,
    )

    waiting = SingleEntryDispatchCandidate(
        id="entry-waiting",
        job_id="job-waiting",
        priority=10,
        submitted_at=datetime(2026, 7, 16, 11, 0, tzinfo=timezone.utc),
        state="waiting",
        attempts=0,
        last_error="",
        state_changed_at=None,
        version=1,
    )

    class Repository:
        """产生非零公平份额罚分的仓储替身。"""

        @staticmethod
        def list_allocating_single_entry_replay_candidates(*, limit: int) -> tuple[object, ...]:
            """本轮无 replay 候选，返回空页。"""
            return ()

        @staticmethod
        def list_waiting_single_entry_dispatch_candidates(*, limit: int) -> tuple[object, ...]:
            """返回预置的 waiting 候选页。"""
            return (waiting,)

        @staticmethod
        def active_allocation_counts_by_job() -> dict[str, int]:
            """返回产生非零罚分所需的活跃分配计数。"""
            return {"job-busy": 2, "job-idle": 1}

    def resolve_fair_share(job_id: str) -> JobFairShareIdentity:
        """按阶段开关抛出普通异常或返回作业身份。"""
        if resolver_stage == "fair_share":
            raise RuntimeError("ordinary fair-share resolver failure")
        if job_id == "job-busy":
            return JobFairShareIdentity(job_id, 10, "project-busy")
        return JobFairShareIdentity(job_id, 20, "project-idle")

    def resolve_candidate(job_id: str) -> CandidateFairShareIdentity:
        """按阶段开关抛出普通异常或返回候选身份。"""
        if resolver_stage == "candidate":
            raise RuntimeError("ordinary candidate resolver failure")
        return CandidateFairShareIdentity(job_id, 10, "project-busy")

    with pytest.raises(RuntimeError, match=f"ordinary {resolver_stage.replace('_', '-')}"):
        plan_scheduler_cycle(
            Repository(),  # type: ignore[arg-type]
            now=datetime(2026, 7, 16, 12, 0, tzinfo=timezone.utc),
            config=SchedulerPlanningConfig(
                aging=None,
                fair_share=FairShareConfig(1.0, 30),
                dispatch_limit=1,
                waiting_scan_limit=1,
            ),
            resolve_fair_share_job_identity=resolve_fair_share,
            resolve_candidate_identity=resolve_candidate,
        )


def test_v3_pure_ranking_boundary_preserves_replay_and_penalized_order() -> None:
    """纯排序边界必须保持 replay 优先并按罚分后优先级选择 waiting。"""

    from backend.scheduler.repositories import SingleEntryDispatchCandidate
    from backend.scheduler.services.fair_share_v3 import FairShareResult
    from backend.scheduler.services.scheduler_ordering_v3 import (
        CandidateFairShareIdentity,
        rank_scheduler_candidates,
    )

    submitted_at = datetime(2026, 7, 16, 11, 0, tzinfo=timezone.utc)
    replay = SingleEntryDispatchCandidate(
        "entry-replay",
        "job-replay",
        1,
        submitted_at,
        "allocating",
        1,
        "",
        None,
        2,
    )
    high = SingleEntryDispatchCandidate(
        "entry-high",
        "job-high",
        20,
        submitted_at,
        "waiting",
        0,
        "",
        None,
        1,
    )
    low = SingleEntryDispatchCandidate(
        "entry-low",
        "job-low",
        15,
        submitted_at,
        "waiting",
        0,
        "",
        None,
        1,
    )
    identities = {
        "job-high": CandidateFairShareIdentity("job-high", 10, "project-busy"),
        "job-low": CandidateFairShareIdentity("job-low", 20, "project-idle"),
    }

    result = rank_scheduler_candidates(
        replay_candidates=(replay,),
        waiting_candidates=(high, low),
        fair_share=FairShareResult(
            ((10, 10), (20, 0)),
            (("project-busy", 10), ("project-idle", 0)),
            3,
            (),
        ),
        resolve_candidate_identity=identities.get,
        dispatch_limit=2,
    )

    assert result.dispatch_candidates == (replay, low)
    assert tuple(item.candidate for item in result.ranked_waiting_candidates) == (
        low,
        high,
    )
    assert tuple(item.effective_priority for item in result.ranked_waiting_candidates) == (
        15,
        10,
    )


def test_v3_pure_ranking_full_replay_validates_waiting_then_skips_resolver() -> None:
    """满 replay 仍校验 waiting/跨分区身份，但不得解析 owner 或返回 waiting 排名。"""

    from backend.scheduler.repositories import SingleEntryDispatchCandidate
    from backend.scheduler.services.fair_share_v3 import FairShareResult
    from backend.scheduler.services.scheduler_ordering_v3 import rank_scheduler_candidates

    submitted_at = datetime(2026, 7, 16, 11, 0, tzinfo=timezone.utc)
    replay = SingleEntryDispatchCandidate(
        "entry-replay",
        "job-replay",
        10,
        submitted_at,
        "allocating",
        1,
        "",
        None,
        2,
    )
    waiting = SingleEntryDispatchCandidate(
        "entry-waiting",
        "job-waiting",
        20,
        submitted_at,
        "waiting",
        0,
        "",
        None,
        1,
    )
    fair_share = FairShareResult(((10, 5),), (("project-a", 5),), 1, ())

    result = rank_scheduler_candidates(
        replay_candidates=(replay,),
        waiting_candidates=(waiting,),
        fair_share=fair_share,
        resolve_candidate_identity=lambda _job_id: pytest.fail(
            "full replay must skip candidate owner resolver"
        ),
        dispatch_limit=1,
    )

    assert result.dispatch_candidates == (replay,)
    assert result.ranked_waiting_candidates == ()
    assert result.unresolved_job_ids == ()

    object.__setattr__(waiting, "state", "allocating")
    with pytest.raises(ValueError, match="候选|状态"):
        rank_scheduler_candidates(
            replay_candidates=(replay,),
            waiting_candidates=(waiting,),
            fair_share=fair_share,
            resolve_candidate_identity=lambda _job_id: pytest.fail(
                "malformed waiting must fail before resolver"
            ),
            dispatch_limit=1,
        )

    overlapping_waiting = SingleEntryDispatchCandidate(
        "entry-overlap",
        "job-replay",
        20,
        submitted_at,
        "waiting",
        0,
        "",
        None,
        1,
    )
    with pytest.raises(ValueError, match="job identity 重复"):
        rank_scheduler_candidates(
            replay_candidates=(replay,),
            waiting_candidates=(overlapping_waiting,),
            fair_share=fair_share,
            resolve_candidate_identity=lambda _job_id: pytest.fail(
                "overlap must fail before resolver"
            ),
            dispatch_limit=1,
        )


def test_v3_planning_module_imports_only_approved_local_boundaries() -> None:
    """planning 模块不得越过简报限定的本地声明式依赖边界。"""

    source_path = (
        plugin_paths_for(__file__).backend
        / "scheduler"
        / "services"
        / "scheduler_planning_v3.py"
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
        (0, "dataclasses"),
        (0, "datetime"),
        (2, "repositories"),
        (1, "fair_share_v3"),
        (1, "priority_aging_v3"),
        (1, "scheduler_ordering_v3"),
    }


def test_v3_planning_backend_passes_plugin_sandbox_scan() -> None:
    """planning 生产实现必须通过插件真实 AST 沙箱扫描。"""

    import yaml

    from src.apps.plugin.core.sandbox import PluginSandbox
    from src.apps.plugin.permissions import get_manifest_permission_names

    plugin_root = plugin_paths_for(__file__).root
    manifest = yaml.safe_load(
        (plugin_root / "plugin.yaml").read_text(encoding="utf-8")
    )

    warnings = PluginSandbox().validate_plugin_code(
        str(plugin_root),
        get_manifest_permission_names(manifest),
    )

    assert warnings == []
