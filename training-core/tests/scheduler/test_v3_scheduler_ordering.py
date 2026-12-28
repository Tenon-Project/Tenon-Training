"""V3 调度候选排序回归：重放优先、公平份额罚分与严格类型校验。"""
from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from pathlib import Path
import ast

import pytest

from src.plugin_sdk.data import PageDTO, RecordDTO, RecordKey
from test_v3_terminal_reconciliation import _host_with_allocation_relation


pytestmark = pytest.mark.unit


class _PageSubclass(PageDTO):
    """PageDTO 子类，用于验证分页类型必须精确匹配。"""

    __slots__ = ()


class _RecordSubclass(RecordDTO):
    """RecordDTO 子类，用于验证记录类型必须精确匹配。"""

    __slots__ = ()


class _RecordKeySubclass(RecordKey):
    """RecordKey 子类，用于验证记录键类型必须精确匹配。"""

    __slots__ = ()


def _raw_record(record: RecordDTO, *, fields: object) -> RecordDTO:
    """绕过构造器直接构造携带任意字段的 RecordDTO。"""
    return tuple.__new__(RecordDTO, (
        record.key,
        fields,
        record.version,
        record.relations,
        record.created,
    ))


def _raw_page(
    page: PageDTO,
    *,
    records: object,
    page_type: type[PageDTO] = PageDTO,
) -> PageDTO:
    """绕过构造器直接构造指定类型的 PageDTO。"""
    return tuple.__new__(page_type, (
        records,
        page.total,
        page.page,
        page.page_size,
    ))


def test_v3_repository_reads_replay_and_waiting_candidates_separately() -> None:
    """重放候选与等待候选分两次查询，过滤条件与排序各自正确。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host_with_allocation_relation()
    repository = SchedulerDataRepository(host.context().data)
    waiting = repository.enqueue_queue_entry(job_id="job-waiting", priority=100)
    allocating = repository.enqueue_queue_entry(job_id="job-replay", priority=1)
    repository.claim_queue_entry(allocating.id)
    host.gateway.calls.clear()

    replays = repository.list_allocating_single_entry_replay_candidates(limit=2)
    waiting_rows = repository.list_waiting_single_entry_dispatch_candidates(limit=3)

    assert tuple((item.id, item.state) for item in replays) == ((allocating.id, "allocating"),)
    assert tuple((item.id, item.state) for item in waiting_rows) == ((waiting.id, "waiting"),)
    queries = [
        args[0]
        for name, args, _kwargs in host.gateway.calls
        if name == "data:QueueEntry:list"
    ]
    assert len(queries) == 2
    assert tuple((item.field, item.operator, item.value) for item in queries[0].filters) == (
        ("state", "eq", "allocating"),
    )
    assert tuple((item.field, item.operator, item.value) for item in queries[1].filters) == (
        ("state", "eq", "waiting"),
    )
    assert tuple((item.field, item.direction) for item in queries[0].ordering) == (
        ("priority", "desc"),
        ("submitted_at", "asc"),
        ("id", "asc"),
    )
    assert [(query.page, query.page_size) for query in queries] == [(1, 2), (1, 3)]


@pytest.mark.parametrize(
    ("state", "method_name"),
    (
        ("waiting", "list_waiting_single_entry_dispatch_candidates"),
        ("allocating", "list_allocating_single_entry_replay_candidates"),
    ),
)
def test_v3_separate_candidate_reads_accept_full_first_page_with_larger_total(
    state: str,
    method_name: str,
) -> None:
    """总数超过一页时仍返回满页候选，且只发一次查询。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host_with_allocation_relation()
    repository = SchedulerDataRepository(host.context().data)
    entries = []
    for index in range(151):
        entry = repository.enqueue_queue_entry(
            job_id=f"job-{index:03d}",
            priority=151 - index,
        )
        entries.append(entry)
        if state == "allocating":
            repository.claim_queue_entry(entry.id)
    host.gateway.calls.clear()

    candidates = getattr(repository, method_name)(limit=150)

    assert len(candidates) == 150
    assert tuple(candidate.job_id for candidate in candidates) == tuple(
        f"job-{index:03d}" for index in range(150)
    )
    assert {candidate.state for candidate in candidates} == {state}
    queries = [
        args[0]
        for name, args, _kwargs in host.gateway.calls
        if name == "data:QueueEntry:list"
    ]
    assert len(queries) == 1
    assert (queries[0].page, queries[0].page_size) == (1, 150)


def test_v3_separate_candidate_reads_reject_mutable_record_fields(monkeypatch) -> None:
    """记录字段容器被换成可变 dict 时拒绝读取候选。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host_with_allocation_relation()
    repository = SchedulerDataRepository(host.context().data)
    repository.enqueue_queue_entry(job_id="job-waiting", priority=10)
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        """把队列 list 结果的记录字段替换为可变容器。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name != "QueueEntry" or operation != "list":
            return result
        assert type(result) is PageDTO and len(result.records) == 1
        raw_record = _raw_record(result.records[0], fields=dict(result.records[0].fields))
        return _raw_page(result, records=(raw_record,))

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)

    with pytest.raises(ValueError, match="候选|记录"):
        repository.list_waiting_single_entry_dispatch_candidates(limit=1)


@pytest.mark.parametrize(
    "method_name",
    (
        "list_allocating_single_entry_replay_candidates",
        "list_waiting_single_entry_dispatch_candidates",
    ),
)
@pytest.mark.parametrize("limit", (True, 0, 151, 1.5))
def test_v3_separate_candidate_reads_reject_invalid_limit_before_data_call(
    method_name: str,
    limit: object,
) -> None:
    """非法 limit 在触达数据层之前就被拒绝。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host_with_allocation_relation()
    repository = SchedulerDataRepository(host.context().data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="limit|候选"):
        getattr(repository, method_name)(limit=limit)

    assert not [name for name, _args, _kwargs in host.gateway.calls if name.startswith("data:")]


@pytest.mark.parametrize("malformation", ("page_subclass", "records_list", "record_subclass", "key_subclass"))
def test_v3_separate_candidate_read_rejects_non_exact_page_or_record(
    malformation: str,
    monkeypatch,
) -> None:
    """分页、记录或记录键为子类/非元组容器时拒绝候选读取。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host_with_allocation_relation()
    repository = SchedulerDataRepository(host.context().data)
    repository.enqueue_queue_entry(job_id="job-waiting", priority=10)
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        """按畸形类型替换队列 list 的分页或记录结构。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name != "QueueEntry" or operation != "list":
            return result
        assert type(result) is PageDTO and len(result.records) == 1
        if malformation == "page_subclass":
            return _raw_page(result, records=result.records, page_type=_PageSubclass)
        if malformation == "records_list":
            return _raw_page(result, records=list(result.records))
        record = result.records[0]
        if malformation == "record_subclass":
            forged_record = tuple.__new__(_RecordSubclass, tuple(record))
        else:
            forged_record = tuple.__new__(RecordDTO, (
                _RecordKeySubclass(record.key.id),
                record.fields,
                record.version,
                record.relations,
                record.created,
            ))
        return _raw_page(result, records=(forged_record,))

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)

    with pytest.raises(ValueError, match="候选|分页|记录"):
        repository.list_waiting_single_entry_dispatch_candidates(limit=1)


def test_v3_batch_prioritizes_replays_then_ranks_waiting_by_fair_share() -> None:
    """批次先放重放候选，再按用户与项目罚分对等待候选排序。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.fair_share_v3 import FairShareResult
    from backend.scheduler.services.scheduler_ordering_v3 import (
        CandidateFairShareIdentity,
        build_scheduler_ordering_batch,
    )

    host = _host_with_allocation_relation()
    repository = SchedulerDataRepository(host.context().data)
    replay_a = repository.enqueue_queue_entry(job_id="job-replay-a", priority=2)
    replay_b = repository.enqueue_queue_entry(job_id="job-replay-b", priority=1)
    repository.claim_queue_entry(replay_a.id)
    repository.claim_queue_entry(replay_b.id)
    waiting_a = repository.enqueue_queue_entry(job_id="job-wait-z", priority=20)
    waiting_b = repository.enqueue_queue_entry(job_id="job-wait-a", priority=15)
    waiting_c = repository.enqueue_queue_entry(job_id="job-wait-m", priority=11)
    identities = {
        "job-wait-a": CandidateFairShareIdentity("job-wait-a", 1, "project-a"),
        "job-wait-m": CandidateFairShareIdentity("job-wait-m", 3, "project-c"),
        "job-wait-z": CandidateFairShareIdentity("job-wait-z", 2, "project-b"),
    }
    calls: list[str] = []

    def resolver(job_id: str) -> CandidateFairShareIdentity:
        """在事务外返回候选的公平份额身份。"""
        assert host.gateway.v3_transaction_snapshots == []
        calls.append(job_id)
        return identities[job_id]

    batch = build_scheduler_ordering_batch(
        repository,
        fair_share=FairShareResult(
            user_penalties=((1, 0), (2, 8), (3, 0)),
            project_penalties=(("project-a", 5), ("project-b", 1), ("project-c", 0)),
            active_allocations=9,
            unresolved_job_ids=(),
        ),
        resolve_candidate_identity=resolver,
        dispatch_limit=4,
        waiting_scan_limit=3,
    )

    assert calls == ["job-wait-a", "job-wait-m", "job-wait-z"]
    assert tuple(item.id for item in batch.dispatch_candidates) == (
        replay_a.id,
        replay_b.id,
        waiting_a.id,
        waiting_c.id,
    )
    assert tuple(
        (
            item.candidate.id,
            item.user_penalty,
            item.project_penalty,
            item.applied_penalty,
            item.effective_priority,
        )
        for item in batch.ranked_waiting_candidates
    ) == (
        (waiting_a.id, 8, 1, 8, 12),
        (waiting_c.id, 0, 0, 0, 11),
        (waiting_b.id, 0, 5, 5, 10),
    )
    assert batch.unresolved_job_ids == ()


def _candidate(
    job_id: str,
    *,
    state: str = "waiting",
    priority: int = 10,
    entry_id: str | None = None,
):
    """构造一条单条目派发候选。"""
    from backend.scheduler.repositories import SingleEntryDispatchCandidate

    return SingleEntryDispatchCandidate(
        id=entry_id or f"entry-{job_id}",
        job_id=job_id,
        priority=priority,
        submitted_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        state=state,
        attempts=1 if state == "allocating" else 0,
        last_error="",
        state_changed_at=None,
        version=1,
    )


def _zero_fair_share():
    """构造罚分全为 0 的公平份额结果。"""
    from backend.scheduler.services.fair_share_v3 import FairShareResult

    return FairShareResult(
        user_penalties=((1, 0),),
        project_penalties=(("project-a", 0),),
        active_allocations=1,
        unresolved_job_ids=(),
    )


def test_v3_replay_full_batch_skips_waiting_read_and_identity_resolution() -> None:
    """重放批次占满派发额度时跳过等待读取与身份解析。"""
    from backend.scheduler.services.scheduler_ordering_v3 import build_scheduler_ordering_batch

    replay = _candidate("job-replay", state="allocating")

    class Repository:
        """记录读取次数的仓储替身。"""

        @staticmethod
        def list_allocating_single_entry_replay_candidates(*, limit: int):
            """返回预设的重放候选。"""
            assert limit == 1
            return (replay,)

        @staticmethod
        def list_waiting_single_entry_dispatch_candidates(*, limit: int):
            """被调用即失败：等待候选读取必须被跳过。"""
            pytest.fail(f"waiting read must be skipped, got limit={limit}")

    batch = build_scheduler_ordering_batch(
        Repository(),  # type: ignore[arg-type]
        fair_share=_zero_fair_share(),
        resolve_candidate_identity=lambda _job_id: pytest.fail("resolver must be skipped"),
        dispatch_limit=1,
        waiting_scan_limit=150,
    )

    assert batch.dispatch_candidates == (replay,)
    assert batch.ranked_waiting_candidates == ()
    assert batch.unresolved_job_ids == ()


def test_v3_all_zero_penalties_preserve_waiting_order_without_resolver() -> None:
    """罚分全为 0 时保持原始等待顺序，且不需要身份解析器。"""
    from backend.scheduler.services.scheduler_ordering_v3 import build_scheduler_ordering_batch

    high = _candidate("job-high", priority=20)
    low = _candidate("job-low", priority=10)

    class Repository:
        """返回固定候选集合的仓储替身。"""

        @staticmethod
        def list_allocating_single_entry_replay_candidates(*, limit: int):
            """无重放候选。"""
            assert limit == 2
            return ()

        @staticmethod
        def list_waiting_single_entry_dispatch_candidates(*, limit: int):
            """按给定顺序返回等待候选。"""
            assert limit == 2
            return (high, low)

    batch = build_scheduler_ordering_batch(
        Repository(),  # type: ignore[arg-type]
        fair_share=_zero_fair_share(),
        resolve_candidate_identity=lambda _job_id: pytest.fail("resolver must be skipped"),
        dispatch_limit=2,
        waiting_scan_limit=2,
    )

    assert batch.dispatch_candidates == (high, low)
    assert tuple(item.candidate for item in batch.ranked_waiting_candidates) == (high, low)
    assert all(item.applied_penalty == 0 for item in batch.ranked_waiting_candidates)


def test_v3_only_retryable_identity_error_and_none_exclude_waiting_candidates() -> None:
    """只有可重试身份错误与 None 会把候选排除出等待排名。"""
    from backend.scheduler.services.fair_share_v3 import FairShareResult
    from backend.scheduler.services.scheduler_ordering_v3 import (
        CandidateFairShareIdentity,
        RetryableCandidateIdentityResolutionError,
        build_scheduler_ordering_batch,
    )

    waiting = (
        _candidate("job-z", priority=30),
        _candidate("job-a", priority=20),
        _candidate("job-m", priority=10),
    )

    class Repository:
        """返回固定候选集合的仓储替身。"""

        @staticmethod
        def list_allocating_single_entry_replay_candidates(*, limit: int):
            """无重放候选。"""
            return ()

        @staticmethod
        def list_waiting_single_entry_dispatch_candidates(*, limit: int):
            """返回三条等待候选。"""
            return waiting

    calls: list[str] = []

    def resolver(job_id: str):
        """按 job 分别返回 None、可重试错误或正常身份。"""
        calls.append(job_id)
        if job_id == "job-a":
            return None
        if job_id == "job-z":
            raise RetryableCandidateIdentityResolutionError("temporary")
        return CandidateFairShareIdentity(job_id, 1, "project-a")

    batch = build_scheduler_ordering_batch(
        Repository(),  # type: ignore[arg-type]
        fair_share=FairShareResult(
            user_penalties=((1, 1),),
            project_penalties=(("project-a", 2),),
            active_allocations=1,
            unresolved_job_ids=(),
        ),
        resolve_candidate_identity=resolver,
        dispatch_limit=3,
        waiting_scan_limit=3,
    )

    assert calls == ["job-a", "job-m", "job-z"]
    assert tuple(item.job_id for item in batch.dispatch_candidates) == ("job-m",)
    assert tuple(item.candidate.job_id for item in batch.ranked_waiting_candidates) == ("job-m",)
    assert batch.unresolved_job_ids == ("job-a", "job-z")


def test_v3_ordinary_identity_resolver_exception_propagates() -> None:
    """身份解析器的普通异常原样向上传播，不静默降级。"""
    from backend.scheduler.services.fair_share_v3 import FairShareResult
    from backend.scheduler.services.scheduler_ordering_v3 import build_scheduler_ordering_batch

    candidate = _candidate("job-a")

    class Repository:
        """返回单条候选的仓储替身。"""

        @staticmethod
        def list_allocating_single_entry_replay_candidates(*, limit: int):
            """无重放候选。"""
            return ()

        @staticmethod
        def list_waiting_single_entry_dispatch_candidates(*, limit: int):
            """返回单条等待候选。"""
            return (candidate,)

    def resolver(_job_id: str):
        """抛出非可重试异常。"""
        raise RuntimeError("resolver bug")

    with pytest.raises(RuntimeError, match="resolver bug"):
        build_scheduler_ordering_batch(
            Repository(),  # type: ignore[arg-type]
            fair_share=FairShareResult(((1, 1),), (("project-a", 0),), 1, ()),
            resolve_candidate_identity=resolver,
            dispatch_limit=1,
            waiting_scan_limit=1,
        )


@pytest.mark.parametrize("mode", ("subclass", "tampered", "mismatched"))
def test_v3_malformed_candidate_identity_result_propagates(mode: str) -> None:
    """身份结果为子类、被篡改或 job 不匹配时向上传播错误。"""
    from backend.scheduler.services.fair_share_v3 import FairShareResult
    from backend.scheduler.services.scheduler_ordering_v3 import (
        CandidateFairShareIdentity,
        build_scheduler_ordering_batch,
    )

    class IdentitySubclass(CandidateFairShareIdentity):
        """身份 DTO 的伪造子类。"""

        pass

    candidate = _candidate("job-a")

    class Repository:
        """返回单条候选的仓储替身。"""

        @staticmethod
        def list_allocating_single_entry_replay_candidates(*, limit: int):
            """无重放候选。"""
            return ()

        @staticmethod
        def list_waiting_single_entry_dispatch_candidates(*, limit: int):
            """返回单条等待候选。"""
            return (candidate,)

    if mode == "subclass":
        identity = IdentitySubclass("job-a", 1, "project-a")
    elif mode == "tampered":
        identity = CandidateFairShareIdentity("job-a", 1, "project-a")
        object.__setattr__(identity, "project_id", "bad project")
    else:
        identity = CandidateFairShareIdentity("job-other", 1, "project-a")

    with pytest.raises((TypeError, ValueError), match="候选|项目|匹配"):
        build_scheduler_ordering_batch(
            Repository(),  # type: ignore[arg-type]
            fair_share=FairShareResult(((1, 1),), (("project-a", 0),), 1, ()),
            resolve_candidate_identity=lambda _job_id: identity,
            dispatch_limit=1,
            waiting_scan_limit=1,
        )


def test_v3_tampered_fair_share_is_revalidated_before_repository_access() -> None:
    """被篡改的公平份额结果在触达仓储之前就被重新校验拒绝。"""
    from backend.scheduler.services.scheduler_ordering_v3 import build_scheduler_ordering_batch

    fair_share = _zero_fair_share()
    object.__setattr__(fair_share, "user_penalties", [(1, 0)])

    class Repository:
        """统计读取次数的仓储替身。"""

        calls = 0

        def list_allocating_single_entry_replay_candidates(self, *, limit: int):
            """累加调用次数并返回空集合。"""
            self.calls += 1
            return ()

    repository = Repository()
    with pytest.raises(ValueError, match="罚分|tuple"):
        build_scheduler_ordering_batch(
            repository,  # type: ignore[arg-type]
            fair_share=fair_share,
            resolve_candidate_identity=lambda _job_id: None,
            dispatch_limit=1,
            waiting_scan_limit=1,
        )

    assert repository.calls == 0


@pytest.mark.parametrize("mode", ("list", "subclass", "tampered", "wrong_state", "unordered"))
def test_v3_service_revalidates_repository_candidate_batches(mode: str) -> None:
    """候选批次为 list、子类、被篡改、状态不符或未排序时全部拒绝。"""
    from backend.scheduler.repositories import SingleEntryDispatchCandidate
    from backend.scheduler.services.scheduler_ordering_v3 import build_scheduler_ordering_batch

    class CandidateSubclass(SingleEntryDispatchCandidate):
        """候选 DTO 的伪造子类。"""

        pass

    high = _candidate("job-high", priority=20)
    low = _candidate("job-low", priority=10)
    if mode == "list":
        waiting: object = [high]
    elif mode == "subclass":
        waiting = (CandidateSubclass(**high.__dict__),)
    elif mode == "tampered":
        object.__setattr__(high, "priority", True)
        waiting = (high,)
    elif mode == "wrong_state":
        waiting = (_candidate("job-high", state="allocating"),)
    else:
        waiting = (low, high)

    class Repository:
        """返回预设等待候选的仓储替身。"""

        @staticmethod
        def list_allocating_single_entry_replay_candidates(*, limit: int):
            """无重放候选。"""
            return ()

        @staticmethod
        def list_waiting_single_entry_dispatch_candidates(*, limit: int):
            """返回本用例构造的等待候选集合。"""
            return waiting

    with pytest.raises((TypeError, ValueError), match="候选|tuple|状态|排序|priority"):
        build_scheduler_ordering_batch(
            Repository(),  # type: ignore[arg-type]
            fair_share=_zero_fair_share(),
            resolve_candidate_identity=lambda _job_id: None,
            dispatch_limit=2,
            waiting_scan_limit=2,
        )


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("submitted_at", "2026-01-01T00:00:00+00:00"),
        ("state_changed_at", "2026-01-01T00:00:00+00:00"),
        ("submitted_at", datetime(2026, 1, 1)),
        ("state_changed_at", datetime(2026, 1, 1)),
        (
            "submitted_at",
            type("DatetimeSubclass", (datetime,), {})(2026, 1, 1, tzinfo=timezone.utc),
        ),
        (
            "state_changed_at",
            type("DatetimeSubclass", (datetime,), {})(2026, 1, 1, tzinfo=timezone.utc),
        ),
    ),
)
def test_v3_service_rejects_coerced_or_subclassed_candidate_times(
    field: str,
    value: object,
) -> None:
    """候选时间字段为字符串、无时区或 datetime 子类时被拒绝。"""
    from backend.scheduler.services.scheduler_ordering_v3 import build_scheduler_ordering_batch

    candidate = _candidate("job-a")
    object.__setattr__(candidate, field, value)

    class Repository:
        """返回单条候选的仓储替身。"""

        @staticmethod
        def list_allocating_single_entry_replay_candidates(*, limit: int):
            """无重放候选。"""
            return ()

        @staticmethod
        def list_waiting_single_entry_dispatch_candidates(*, limit: int):
            """返回被篡改时间字段的候选。"""
            return (candidate,)

    with pytest.raises(ValueError, match="时间|datetime|候选"):
        build_scheduler_ordering_batch(
            Repository(),  # type: ignore[arg-type]
            fair_share=_zero_fair_share(),
            resolve_candidate_identity=lambda _job_id: None,
            dispatch_limit=1,
            waiting_scan_limit=1,
        )


@pytest.mark.parametrize(
    ("field_name", "value"),
    (
        ("dispatch_limit", True),
        ("dispatch_limit", 0),
        ("dispatch_limit", 151),
        ("waiting_scan_limit", True),
        ("waiting_scan_limit", 0),
        ("waiting_scan_limit", 151),
    ),
)
def test_v3_service_rejects_invalid_exact_limits_before_repository_access(
    field_name: str,
    value: object,
) -> None:
    """非法派发或扫描上限在触达仓储之前就被拒绝。"""
    from backend.scheduler.services.scheduler_ordering_v3 import build_scheduler_ordering_batch

    class Repository:
        """统计读取次数的仓储替身。"""

        calls = 0

        def list_allocating_single_entry_replay_candidates(self, *, limit: int):
            """累加调用次数并返回空集合。"""
            self.calls += 1
            return ()

    repository = Repository()
    arguments = {"dispatch_limit": 1, "waiting_scan_limit": 1, field_name: value}
    with pytest.raises(ValueError, match="limit"):
        build_scheduler_ordering_batch(
            repository,  # type: ignore[arg-type]
            fair_share=_zero_fair_share(),
            resolve_candidate_identity=lambda _job_id: None,
            **arguments,  # type: ignore[arg-type]
        )

    assert repository.calls == 0


def test_v3_ordering_dtos_are_frozen_and_strict() -> None:
    """排序相关 DTO 不可变，且对非法字段组合严格拒绝。"""
    from backend.scheduler.services.scheduler_ordering_v3 import (
        CandidateFairShareIdentity,
        RankedWaitingCandidate,
        SchedulerOrderingBatch,
    )

    candidate = _candidate("job-a")
    identity = CandidateFairShareIdentity("job-a", 1, "project-a")
    ranked = RankedWaitingCandidate(candidate, 1, 2, 2, 8)
    batch = SchedulerOrderingBatch((candidate,), (ranked,), ())

    with pytest.raises(FrozenInstanceError):
        identity.project_id = "project-b"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        ranked.applied_penalty = 1  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        batch.unresolved_job_ids = ("job-b",)  # type: ignore[misc]
    with pytest.raises(ValueError, match="用户"):
        CandidateFairShareIdentity("job-a", True, "project-a")
    with pytest.raises(ValueError, match="应用罚分"):
        RankedWaitingCandidate(candidate, 1, 2, 1, 9)
    with pytest.raises(ValueError, match="未解析"):
        SchedulerOrderingBatch((), (), ("job-z", "job-a"))


def test_v3_ordering_batch_rejects_unordered_replay_candidates() -> None:
    """重放候选未按优先级降序排列时被拒绝。"""
    from backend.scheduler.services.scheduler_ordering_v3 import SchedulerOrderingBatch

    high = _candidate("job-high", state="allocating", priority=20)
    low = _candidate("job-low", state="allocating", priority=10)

    with pytest.raises(ValueError, match="重放|排序"):
        SchedulerOrderingBatch((low, high), (), ())


def test_v3_ordering_batch_rejects_replay_job_repeated_in_waiting_ranking() -> None:
    """同一 job 同时出现在重放与等待排名中被拒绝。"""
    from backend.scheduler.services.scheduler_ordering_v3 import (
        RankedWaitingCandidate,
        SchedulerOrderingBatch,
    )

    replay = _candidate("job-a", state="allocating")
    waiting = _candidate("job-a", state="waiting", entry_id="entry-waiting")
    ranked = RankedWaitingCandidate(waiting, 0, 0, 0, waiting.priority)

    with pytest.raises(ValueError, match="replay|waiting|身份|重复"):
        SchedulerOrderingBatch((replay,), (ranked,), ())


def test_v3_ordering_service_imports_only_allowed_modules() -> None:
    """排序服务只允许导入标准库白名单与两个同级模块。"""
    from backend.scheduler.services import scheduler_ordering_v3

    source = Path(scheduler_ordering_v3.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    allowed_standard_modules = {
        "__future__",
        "collections.abc",
        "dataclasses",
        "datetime",
        "unicodedata",
    }
    imports: list[tuple[int, str | None]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend((0, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.append((node.level, node.module))

    assert all(
        (level == 2 and module == "repositories")
        or (level == 1 and module == "fair_share_v3")
        or (level == 0 and module in allowed_standard_modules)
        for level, module in imports
    )
