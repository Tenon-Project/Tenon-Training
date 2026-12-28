"""队列优先级老化回归：候选查询、CAS 更新与畸形响应回滚。"""
from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone

import pytest

from src.plugin_sdk.data import (
    CreateRecord,
    PageDTO,
    RecordDTO,
    RecordKey,
    UpdateRecord,
)
from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit


def _host() -> FakeHost:
    """构造声明 QueueEntry 模型与老化过滤排序能力的测试宿主。"""
    return FakeHost(plugin_id="training-scheduler").declare_model(
        "QueueEntry",
        fields={
            "id": "uuid",
            "job_id": "str",
            "priority": "int",
            "submitted_at": "datetime",
            "state": "str",
            "attempts": "int",
            "last_error": "str",
            "state_changed_at": "datetime",
            "gang_id": "str",
            "version": "int",
            "idempotency_key": "str",
        },
        operations=("get", "list", "create", "update"),
        readable_fields=(
            "job_id", "priority", "submitted_at", "state", "attempts", "last_error",
            "state_changed_at", "gang_id", "version", "idempotency_key",
        ),
        writable_fields=(
            "job_id", "priority", "submitted_at", "state", "attempts", "last_error",
            "state_changed_at", "gang_id",
        ),
        filters={
            "job_id": ("eq",),
            "state": ("eq", "in"),
            "submitted_at": ("lt", "lte"),
        },
        ordering=("priority", "submitted_at", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
    )


def _create_entry(
    host: FakeHost,
    *,
    job_id: str,
    submitted_at: datetime,
    priority: int = 0,
    state: str = "waiting",
):
    """写入一条等待中的队列条目并返回其记录。"""
    return host.context().data.repository("QueueEntry").create(
        CreateRecord({
            "job_id": job_id,
            "priority": priority,
            "submitted_at": submitted_at,
            "state": state,
            "attempts": 0,
            "last_error": "",
            "state_changed_at": None,
            "gang_id": None,
        }),
        idempotency_key=job_id,
    )


def _aging_dto(
    *,
    entry_id: object = "entry-1",
    job_id: object = "job-1",
    priority: object = 1,
    submitted_at: object = "2026-07-15T09:59:59+08:00",
    state: object = "waiting",
    version: object = 1,
) -> RecordDTO:
    """按可覆盖字段构造一条老化候选记录。"""
    return RecordDTO(
        key=RecordKey(entry_id),  # type: ignore[arg-type]
        fields={
            "job_id": job_id,
            "priority": priority,
            "submitted_at": submitted_at,
            "state": state,
        },
        version=version,  # type: ignore[arg-type]
    )


def test_v3_priority_aging_query_filters_before_limit_and_uses_strict_cutoff() -> None:
    """候选查询先按截止时间过滤再限量，边界时间点不计入老化。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    cutoff = datetime(2026, 7, 15, 2, 0, tzinfo=timezone.utc)
    host = _host()
    old = _create_entry(
        host,
        job_id="job-old",
        submitted_at=cutoff - timedelta(microseconds=1),
        priority=-10,
    )
    _create_entry(
        host,
        job_id="job-equal",
        submitted_at=cutoff,
        priority=900,
    )
    _create_entry(
        host,
        job_id="job-fresh-high",
        submitted_at=cutoff + timedelta(microseconds=1),
        priority=1_000,
    )

    batch = SchedulerDataRepository(host.context().data).list_priority_aging_candidates(
        cutoff=cutoff,
        limit=1,
    )

    candidates = batch.candidates
    assert batch.malformed_count == 0
    assert tuple(item.id for item in candidates) == (str(old.key.id),)
    assert tuple(item.job_id for item in candidates) == ("job-old",)
    list_calls = [call for call in host.gateway.calls if call[0] == "data:QueueEntry:list"]
    assert len(list_calls) == 1
    query = list_calls[0][1][0]
    assert tuple((item.field, item.operator, item.value) for item in query.filters) == (
        ("state", "eq", "waiting"),
        ("submitted_at", "lt", cutoff),
    )
    assert tuple((item.field, item.direction) for item in query.ordering) == (
        ("submitted_at", "asc"),
        ("id", "asc"),
    )
    assert query.page == 1
    assert query.page_size == 1


def test_v3_priority_aging_query_orders_equal_timestamps_by_id() -> None:
    """提交时间相同时按主键升序排列，保证分页稳定。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    cutoff = datetime(2026, 7, 15, 2, 0, tzinfo=timezone.utc)
    submitted_at = cutoff - timedelta(seconds=1)
    host = _host()
    records = tuple(
        _create_entry(host, job_id=f"job-{suffix}", submitted_at=submitted_at)
        for suffix in ("c", "a", "b")
    )
    expected = tuple(
        str(record.key.id)
        for record in sorted(records, key=lambda item: str(item.key.id))
    )

    batch = SchedulerDataRepository(host.context().data).list_priority_aging_candidates(
        cutoff=cutoff,
        limit=3,
    )

    assert tuple(item.id for item in batch.candidates) == expected
    assert batch.malformed_count == 0


def test_v3_priority_aging_query_is_one_bounded_page_and_rejects_501() -> None:
    """候选查询只发一次单页请求，超出 500 的限量被拒绝。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    cutoff = datetime(2026, 7, 15, 2, 0, tzinfo=timezone.utc)
    host = _host()
    for index in range(505):
        _create_entry(
            host,
            job_id=f"job-{index:03d}",
            submitted_at=cutoff - timedelta(seconds=600 - index),
        )
    repository = SchedulerDataRepository(host.context().data)
    host.gateway.calls.clear()

    batch = repository.list_priority_aging_candidates(cutoff=cutoff, limit=500)

    assert len(batch.candidates) == 500
    assert batch.malformed_count == 0
    list_calls = [call for call in host.gateway.calls if call[0] == "data:QueueEntry:list"]
    assert len(list_calls) == 1
    assert list_calls[0][1][0].page_size == 500
    with pytest.raises(ValueError, match="limit"):
        repository.list_priority_aging_candidates(cutoff=cutoff, limit=501)


@pytest.mark.parametrize("cutoff", [None, "2026-07-15T02:00:00Z", datetime(2026, 7, 15, 2, 0)])
def test_v3_priority_aging_query_rejects_invalid_cutoff(cutoff: object) -> None:
    """截止时间必须是带时区的 datetime，其它类型直接拒绝。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    with pytest.raises(ValueError, match="cutoff"):
        SchedulerDataRepository(_host().context().data).list_priority_aging_candidates(
            cutoff=cutoff,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize("limit", [True, 1.0, "1", 0, 501])
def test_v3_priority_aging_query_rejects_non_exact_or_out_of_range_limit(limit: object) -> None:
    """候选查询限量拒绝非精确整数与越界取值。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    with pytest.raises(ValueError, match="limit"):
        SchedulerDataRepository(_host().context().data).list_priority_aging_candidates(
            cutoff=datetime.now(timezone.utc),
            limit=limit,  # type: ignore[arg-type]
        )


def test_v3_priority_aging_update_rechecks_waiting_state_inside_transaction() -> None:
    """事务内复查状态，条目已被派发时跳过而不写入。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    cutoff = datetime(2026, 7, 15, 2, 0, tzinfo=timezone.utc)
    host = _host()
    created = _create_entry(host, job_id="job-raced", submitted_at=cutoff - timedelta(seconds=1))
    repository = SchedulerDataRepository(host.context().data)
    candidate = repository.list_priority_aging_candidates(cutoff=cutoff, limit=1).candidates[0]
    host.context().data.repository("QueueEntry").update(
        RecordKey(created.key.id),
        UpdateRecord({"state": "dispatched"}),
        expected_version=candidate.version,
    )
    host.gateway.calls.clear()

    result = repository.age_waiting_queue_entry(
        entry_id=candidate.id,
        expected_job_id=candidate.job_id,
        boost_per_tick=2,
        max_priority=10,
    )

    assert result.status == "skipped"
    assert result.job_id == "job-raced"
    assert result.priority == 0
    assert [name for name, _args, _kwargs in host.gateway.calls] == [
        "data:_transaction:begin",
        "data:QueueEntry:get",
        "data:_transaction:commit",
    ]


def test_v3_priority_aging_update_uses_current_priority_cap_and_cas_transaction() -> None:
    """老化以事务内当前版本做 CAS，已到上限时只回报不再写入。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    cutoff = datetime(2026, 7, 15, 2, 0, tzinfo=timezone.utc)
    host = _host()
    created = _create_entry(
        host,
        job_id="job-current",
        submitted_at=cutoff - timedelta(seconds=1),
        priority=1,
    )
    repository = SchedulerDataRepository(host.context().data)
    candidate = repository.list_priority_aging_candidates(cutoff=cutoff, limit=1).candidates[0]
    changed = host.context().data.repository("QueueEntry").update(
        RecordKey(created.key.id),
        UpdateRecord({"priority": 9}),
        expected_version=candidate.version,
    )
    host.gateway.calls.clear()

    aged = repository.age_waiting_queue_entry(
        entry_id=candidate.id,
        expected_job_id=candidate.job_id,
        boost_per_tick=2,
        max_priority=10,
    )

    assert aged.status == "aged"
    assert aged.priority == 10
    assert aged.job_id == "job-current"
    assert [name for name, _args, _kwargs in host.gateway.calls] == [
        "data:_transaction:begin",
        "data:QueueEntry:get",
        "data:QueueEntry:update",
        "data:_transaction:commit",
    ]
    update_operation = host.gateway.calls[2][1][0]
    assert update_operation.expected_version == changed.version
    assert dict(update_operation.payload.changes) == {"priority": 10}
    with pytest.raises(FrozenInstanceError):
        aged.priority = 99  # type: ignore[misc]

    host.gateway.calls.clear()
    capped = repository.age_waiting_queue_entry(
        entry_id=candidate.id,
        expected_job_id=candidate.job_id,
        boost_per_tick=2,
        max_priority=10,
    )
    assert capped.status == "capped"
    assert capped.priority == 10
    assert "data:QueueEntry:update" not in [name for name, _args, _kwargs in host.gateway.calls]


@pytest.mark.parametrize("entry_id", [None, 1, "", " job", "job ", "job\n", "x" * 129])
def test_v3_priority_aging_update_rejects_invalid_entry_id(entry_id: object) -> None:
    """条目 ID 拒绝非字符串、空白与超长取值。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    with pytest.raises(ValueError, match="ID"):
        SchedulerDataRepository(_host().context().data).age_waiting_queue_entry(
            entry_id=entry_id,  # type: ignore[arg-type]
            expected_job_id="job-1",
            boost_per_tick=1,
            max_priority=10,
        )


@pytest.mark.parametrize("job_id", [None, 1, "", " job", "job ", "job\n", "\ud800", "x" * 129])
def test_v3_priority_aging_update_rejects_invalid_expected_job_id(job_id: object) -> None:
    """期望作业号拒绝非字符串、空白、非法码点与超长取值。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    with pytest.raises(ValueError, match="job_id"):
        SchedulerDataRepository(_host().context().data).age_waiting_queue_entry(
            entry_id="entry-1",
            expected_job_id=job_id,  # type: ignore[arg-type]
            boost_per_tick=1,
            max_priority=10,
        )


@pytest.mark.parametrize(
    ("boost", "cap"),
    [(True, 10), (1.0, 10), ("1", 10), (0, 10), (1001, 10), (1, True), (1, 10.0), (1, "10"), (1, -1001), (1, 1001)],
)
def test_v3_priority_aging_update_rejects_non_exact_or_out_of_range_numbers(
    boost: object,
    cap: object,
) -> None:
    """提升步长与优先级上限拒绝非精确整数与越界取值。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    with pytest.raises(ValueError):
        SchedulerDataRepository(_host().context().data).age_waiting_queue_entry(
            entry_id="entry-1",
            expected_job_id="job-1",
            boost_per_tick=boost,  # type: ignore[arg-type]
            max_priority=cap,  # type: ignore[arg-type]
        )


def test_v3_priority_aging_service_continues_after_per_entry_failure() -> None:
    """单条老化失败不影响其余条目，各状态分别计数且结果不可变。"""
    from backend.scheduler.repositories import (
        QueueEntryAgingBatch,
        QueueEntryAgingCandidate,
        QueueEntryAgingResult,
    )
    from backend.scheduler.services.priority_aging_v3 import PriorityAgingConfig, apply_priority_aging

    now = datetime(2026, 7, 15, 2, 0, tzinfo=timezone.utc)
    candidates = tuple(
        QueueEntryAgingCandidate(
            id=f"entry-{index}",
            job_id=f"job-{index}",
            priority=0,
            submitted_at=now - timedelta(seconds=301 + index),
            state="waiting",
            version=1,
        )
        for index in range(4)
    )

    class StubRepository:
        """记录调用参数并按条目返回不同老化结果的替身仓储。"""

        def __init__(self) -> None:
            """初始化候选截止时间、限量与已更新条目记录。"""
            self.cutoff = None
            self.limit = None
            self.updated_ids: list[str] = []

        def list_priority_aging_candidates(self, *, cutoff, limit):
            """记录查询参数并返回四条候选与一条畸形计数。"""
            self.cutoff = cutoff
            self.limit = limit
            return QueueEntryAgingBatch(candidates=candidates, malformed_count=1)

        def age_waiting_queue_entry(
            self,
            *,
            entry_id,
            expected_job_id,
            boost_per_tick,
            max_priority,
        ):
            """对首条注入 CAS 冲突，其余按条目返回对应老化状态。"""
            self.updated_ids.append(entry_id)
            assert expected_job_id == f"job-{entry_id[-1]}"
            if entry_id == "entry-0":
                raise RuntimeError("simulated CAS conflict")
            status = {"entry-1": "skipped", "entry-2": "capped", "entry-3": "aged"}[entry_id]
            return QueueEntryAgingResult(
                entry_id=entry_id,
                job_id=f"job-{entry_id[-1]}",
                status=status,
                priority=10 if status in {"capped", "aged"} else 0,
            )

    repository = StubRepository()
    result = apply_priority_aging(
        repository,  # type: ignore[arg-type]
        now=now,
        config=PriorityAgingConfig(
            threshold_seconds=300,
            boost_per_tick=2,
            max_priority=10,
            limit=4,
        ),
    )

    assert repository.cutoff == now - timedelta(seconds=300)
    assert repository.limit == 4
    assert repository.updated_ids == ["entry-0", "entry-1", "entry-2", "entry-3"]
    assert result.aged_job_ids == ("job-3",)
    assert result.skipped == 3
    assert result.capped == 1
    with pytest.raises(FrozenInstanceError):
        result.skipped = 0  # type: ignore[misc]


def test_v3_priority_aging_candidate_accepts_real_host_offset_iso_and_aware_datetime() -> None:
    """候选同时接受带偏移的 ISO 字符串与带时区的 datetime。"""
    from backend.scheduler.repositories import QueueEntryAgingCandidate

    from_iso = QueueEntryAgingCandidate.from_dto(_aging_dto())
    from_datetime = QueueEntryAgingCandidate.from_dto(_aging_dto(
        submitted_at=datetime(2026, 7, 15, 1, 59, 59, tzinfo=timezone.utc),
    ))

    assert from_iso.submitted_at.utcoffset() == timedelta(hours=8)
    assert from_datetime.submitted_at.utcoffset() == timedelta(0)


def test_v3_priority_aging_candidate_direct_construction_requires_aware_datetime() -> None:
    """直接构造候选时提交时间必须是带时区的 datetime。"""
    from backend.scheduler.repositories import QueueEntryAgingCandidate

    with pytest.raises(ValueError, match="submitted_at"):
        QueueEntryAgingCandidate(
            id="entry-1",
            job_id="job-1",
            priority=1,
            submitted_at="2026-07-15T09:59:59+08:00",  # type: ignore[arg-type]
            state="waiting",
            version=1,
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"entry_id": 1},
        {"entry_id": " entry"},
        {"entry_id": "entry\n"},
        {"entry_id": "\ud800"},
        {"job_id": 1},
        {"job_id": "job id"},
        {"job_id": "job\x00"},
        {"job_id": "\ud800"},
        {"priority": True},
        {"priority": 1.0},
        {"priority": "1"},
        {"version": True},
        {"version": 1.0},
        {"version": "1"},
        {"version": 0},
        {"state": 1},
        {"state": "dispatched"},
        {"submitted_at": datetime(2026, 7, 15, 1, 59, 59)},
        {"submitted_at": "2026-07-15T01:59:59"},
        {"submitted_at": 1},
    ],
)
def test_v3_priority_aging_candidate_rejects_malformed_record(changes: dict[str, object]) -> None:
    """候选记录字段畸形时 from_dto 直接拒绝。"""
    from backend.scheduler.repositories import QueueEntryAgingCandidate

    values = {
        "entry_id": "entry-1",
        "job_id": "job-1",
        "priority": 1,
        "submitted_at": "2026-07-15T09:59:59+08:00",
        "state": "waiting",
        "version": 1,
        **changes,
    }

    with pytest.raises((TypeError, ValueError)):
        QueueEntryAgingCandidate.from_dto(_aging_dto(**values))


def test_v3_priority_aging_query_counts_malformed_rows_and_keeps_valid_rows() -> None:
    """候选批次里畸形记录只计数，合法记录照常返回。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    class StubRepository:
        """返回一条畸形与一条合法记录的替身仓储。"""

        def list(self, query):
            """断言只查第一页并返回混合记录。"""
            assert query.page == 1
            return PageDTO(
                records=(
                    _aging_dto(entry_id="entry-bad", job_id="job-bad", priority="1"),
                    _aging_dto(entry_id="entry-valid", job_id="job-valid"),
                ),
                total=2,
                page=1,
                page_size=query.page_size,
            )

    class StubData:
        """只应答 QueueEntry 仓储请求的替身数据网关。"""

        def repository(self, name):
            """断言仓储名并返回替身仓储实例。"""
            assert name == "QueueEntry"
            return StubRepository()

    batch = SchedulerDataRepository(StubData()).list_priority_aging_candidates(
        cutoff=datetime(2026, 7, 15, 2, 0, tzinfo=timezone.utc),
        limit=2,
    )

    assert tuple(item.job_id for item in batch.candidates) == ("job-valid",)
    assert batch.malformed_count == 1


def test_v3_priority_aging_current_malformed_record_rolls_back() -> None:
    """事务内读到的当前记录字段畸形时回滚，不改写数据。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    cutoff = datetime(2026, 7, 15, 2, 0, tzinfo=timezone.utc)
    host = _host()
    created = _create_entry(host, job_id="job-malformed", submitted_at=cutoff - timedelta(seconds=1))
    row = next(
        item
        for item in host.gateway.declared_v3_models["QueueEntry"].rows
        if item["id"] == created.key.id
    )
    row["priority"] = "9"
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="priority"):
        SchedulerDataRepository(host.context().data).age_waiting_queue_entry(
            entry_id=str(created.key.id),
            expected_job_id="job-malformed",
            boost_per_tick=2,
            max_priority=10,
        )

    assert row["priority"] == "9"
    assert [name for name, _args, _kwargs in host.gateway.calls] == [
        "data:_transaction:begin",
        "data:QueueEntry:get",
        "data:_transaction:rollback",
    ]


@pytest.mark.parametrize("state", [1, "unknown"])
def test_v3_priority_aging_current_rejects_non_string_or_unknown_state(state: object) -> None:
    """当前记录状态非字符串或不属于等待态时拒绝解析。"""
    from backend.scheduler.repositories import QueueEntryAgingCurrent

    with pytest.raises(ValueError, match="state"):
        QueueEntryAgingCurrent.from_dto(_aging_dto(state=state))


def test_v3_priority_aging_service_counts_malformed_current_and_continues() -> None:
    """当前记录在候选之后被改坏时计入畸形并继续处理其余条目。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.priority_aging_v3 import PriorityAgingConfig, apply_priority_aging

    now = datetime(2026, 7, 15, 2, 0, tzinfo=timezone.utc)
    host = _host()
    malformed = _create_entry(
        host,
        job_id="job-malformed-current",
        submitted_at=now - timedelta(seconds=302),
    )
    _create_entry(
        host,
        job_id="job-valid-current",
        submitted_at=now - timedelta(seconds=301),
    )
    delegate = SchedulerDataRepository(host.context().data)

    class RacingRepository:
        """在候选返回后改坏一行数据，模拟候选与更新之间的竞态。"""

        def list_priority_aging_candidates(self, *, cutoff, limit):
            """委托真实查询并在返回后篡改畸形行的优先级。"""
            batch = delegate.list_priority_aging_candidates(cutoff=cutoff, limit=limit)
            row = next(
                item
                for item in host.gateway.declared_v3_models["QueueEntry"].rows
                if item["id"] == malformed.key.id
            )
            row["priority"] = "9"
            return batch

        def age_waiting_queue_entry(self, **kwargs):
            """委托真实老化更新。"""
            return delegate.age_waiting_queue_entry(**kwargs)

    result = apply_priority_aging(
        RacingRepository(),  # type: ignore[arg-type]
        now=now,
        config=PriorityAgingConfig(300, 2, 10, 2),
    )

    assert result.aged_job_ids == ("job-valid-current",)
    assert result.skipped == 1
    assert result.capped == 0


def test_v3_priority_aging_update_rejects_job_identity_race_before_write() -> None:
    """条目在候选之后被改派到其它作业时拒绝老化并回滚。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    cutoff = datetime(2026, 7, 15, 2, 0, tzinfo=timezone.utc)
    host = _host()
    created = _create_entry(
        host,
        job_id="job-original",
        submitted_at=cutoff - timedelta(seconds=1),
        priority=3,
    )
    repository = SchedulerDataRepository(host.context().data)
    candidate = repository.list_priority_aging_candidates(cutoff=cutoff, limit=1).candidates[0]
    host.context().data.repository("QueueEntry").update(
        RecordKey(created.key.id),
        UpdateRecord({"job_id": "job-reassigned"}),
        expected_version=candidate.version,
    )
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="身份"):
        repository.age_waiting_queue_entry(
            entry_id=candidate.id,
            expected_job_id=candidate.job_id,
            boost_per_tick=2,
            max_priority=10,
        )

    row = next(
        item
        for item in host.gateway.declared_v3_models["QueueEntry"].rows
        if item["id"] == created.key.id
    )
    assert row["job_id"] == "job-reassigned"
    assert row["priority"] == 3
    assert [name for name, _args, _kwargs in host.gateway.calls] == [
        "data:_transaction:begin",
        "data:QueueEntry:get",
        "data:_transaction:rollback",
    ]


def test_v3_priority_aging_update_rejects_wrong_current_key_without_write(monkeypatch) -> None:
    """当前记录主键与请求不符时拒绝老化，不产生任何更新。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    cutoff = datetime(2026, 7, 15, 2, 0, tzinfo=timezone.utc)
    host = _host()
    created = _create_entry(
        host,
        job_id="job-wrong-key",
        submitted_at=cutoff - timedelta(seconds=1),
        priority=3,
    )
    repository = SchedulerDataRepository(host.context().data)
    candidate = repository.list_priority_aging_candidates(cutoff=cutoff, limit=1).candidates[0]
    original_call_data = host.gateway.call_data

    def wrong_key_call_data(repository_name, operation, request):
        """把 get 响应的主键替换成错误值。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name == "QueueEntry" and operation == "get" and result is not None:
            return RecordDTO(
                key=RecordKey("wrong-entry-key"),
                fields=result.fields,
                version=result.version,
            )
        return result

    monkeypatch.setattr(host.gateway, "call_data", wrong_key_call_data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="身份"):
        repository.age_waiting_queue_entry(
            entry_id=candidate.id,
            expected_job_id=candidate.job_id,
            boost_per_tick=2,
            max_priority=10,
        )

    row = next(
        item
        for item in host.gateway.declared_v3_models["QueueEntry"].rows
        if item["id"] == created.key.id
    )
    assert row["priority"] == 3
    assert "data:QueueEntry:update" not in [name for name, _args, _kwargs in host.gateway.calls]
    assert [name for name, _args, _kwargs in host.gateway.calls] == [
        "data:_transaction:begin",
        "data:QueueEntry:get",
        "data:_transaction:rollback",
    ]


@pytest.mark.parametrize("malformation", ["version", "submitted_at"])
def test_v3_priority_aging_update_rejects_malformed_update_response_and_rolls_back(
    malformation: str,
    monkeypatch,
) -> None:
    """更新响应版本或提交时间不符时拒绝并回滚整笔事务。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    cutoff = datetime(2026, 7, 15, 2, 0, tzinfo=timezone.utc)
    host = _host()
    created = _create_entry(
        host,
        job_id="job-malformed-update",
        submitted_at=cutoff - timedelta(seconds=1),
        priority=3,
    )
    repository = SchedulerDataRepository(host.context().data)
    candidate = repository.list_priority_aging_candidates(cutoff=cutoff, limit=1).candidates[0]
    original_call_data = host.gateway.call_data

    def malformed_update_call_data(repository_name, operation, request):
        """在更新响应上注入版本或提交时间篡改。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name != "QueueEntry" or operation != "update":
            return result
        fields = dict(result.fields)
        version = result.version
        if malformation == "version":
            version = candidate.version
        else:
            fields["submitted_at"] = cutoff - timedelta(days=1)
        return RecordDTO(key=result.key, fields=fields, version=version)

    monkeypatch.setattr(host.gateway, "call_data", malformed_update_call_data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="更新结果"):
        repository.age_waiting_queue_entry(
            entry_id=candidate.id,
            expected_job_id=candidate.job_id,
            boost_per_tick=2,
            max_priority=10,
        )

    row = next(
        item
        for item in host.gateway.declared_v3_models["QueueEntry"].rows
        if item["id"] == created.key.id
    )
    assert row["priority"] == 3
    assert row["version"] == candidate.version
    assert row["submitted_at"] == candidate.submitted_at
    assert [name for name, _args, _kwargs in host.gateway.calls] == [
        "data:_transaction:begin",
        "data:QueueEntry:get",
        "data:QueueEntry:update",
        "data:_transaction:rollback",
    ]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"aged_job_ids": ["job-1"], "skipped": 0, "capped": 0},
        {"aged_job_ids": ("job-1", "job-1"), "skipped": 0, "capped": 0},
        {"aged_job_ids": ("job id",), "skipped": 0, "capped": 0},
        {"aged_job_ids": ("\ud800",), "skipped": 0, "capped": 0},
        {"aged_job_ids": (), "skipped": True, "capped": 0},
        {"aged_job_ids": (), "skipped": 1.0, "capped": 0},
        {"aged_job_ids": (), "skipped": -1, "capped": 0},
        {"aged_job_ids": (), "skipped": 0, "capped": True},
        {"aged_job_ids": (), "skipped": 0, "capped": -1},
    ],
)
def test_v3_priority_aging_result_rejects_mutable_or_invalid_values(
    kwargs: dict[str, object],
) -> None:
    """老化结果拒绝可变容器、重复作业号与非精确计数。"""
    from backend.scheduler.services.priority_aging_v3 import PriorityAgingResult

    with pytest.raises((TypeError, ValueError)):
        PriorityAgingResult(**kwargs)  # type: ignore[arg-type]


def test_v3_priority_aging_result_is_deeply_immutable() -> None:
    """老化结果字段为元组且实例整体不可变。"""
    from backend.scheduler.services.priority_aging_v3 import PriorityAgingResult

    result = PriorityAgingResult(aged_job_ids=("job-1",), skipped=0, capped=1)

    assert isinstance(result.aged_job_ids, tuple)
    with pytest.raises(FrozenInstanceError):
        result.aged_job_ids = ()  # type: ignore[misc]


@pytest.mark.parametrize(
    "kwargs",
    [
        {
            "aged_job_ids": tuple(f"job-{index}" for index in range(501)),
            "skipped": 0,
            "capped": 0,
        },
        {"aged_job_ids": (), "skipped": 501, "capped": 0},
        {"aged_job_ids": ("job-1",), "skipped": 250, "capped": 250},
    ],
)
def test_v3_priority_aging_result_rejects_total_over_single_page(
    kwargs: dict[str, object],
) -> None:
    """老化结果合计超过单页上限时被拒绝。"""
    from backend.scheduler.services.priority_aging_v3 import PriorityAgingResult

    with pytest.raises(ValueError, match="500"):
        PriorityAgingResult(**kwargs)  # type: ignore[arg-type]


def test_v3_priority_aging_service_rejects_non_dto_and_wrong_identity_results() -> None:
    """仓储返回非 DTO 或身份不匹配的结果时按跳过计入。"""
    from backend.scheduler.repositories import (
        QueueEntryAgingBatch,
        QueueEntryAgingCandidate,
        QueueEntryAgingResult,
    )
    from backend.scheduler.services.priority_aging_v3 import PriorityAgingConfig, apply_priority_aging

    now = datetime(2026, 7, 15, 2, 0, tzinfo=timezone.utc)
    candidate = QueueEntryAgingCandidate(
        id="entry-1",
        job_id="job-1",
        priority=1,
        submitted_at=now - timedelta(seconds=301),
        state="waiting",
        version=1,
    )
    outcomes = (
        object(),
        QueueEntryAgingResult("wrong-entry", "job-1", "aged", 2),
        QueueEntryAgingResult("entry-1", "wrong-job", "aged", 2),
    )

    class StubRepository:
        """按预置顺序返回异常老化结果的替身仓储。"""

        def __init__(self) -> None:
            """初始化结果取用下标。"""
            self.index = 0

        def list_priority_aging_candidates(self, *, cutoff, limit):
            """返回单条候选批次。"""
            return QueueEntryAgingBatch(candidates=(candidate,), malformed_count=0)

        def age_waiting_queue_entry(self, **kwargs):
            """依次返回非 DTO 结果与身份不匹配的结果。"""
            outcome = outcomes[self.index]
            self.index += 1
            return outcome

    repository = StubRepository()
    config = PriorityAgingConfig(300, 1, 10, 1)
    for _outcome in outcomes:
        result = apply_priority_aging(repository, now=now, config=config)  # type: ignore[arg-type]
        assert result.aged_job_ids == ()
        assert result.skipped == 1
        assert result.capped == 0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"entry_id": "entry-1", "job_id": "job-1", "status": "invalid", "priority": 1},
        {"entry_id": "entry-1", "job_id": "job-1", "status": 1, "priority": 1},
        {"entry_id": "entry-1", "job_id": "job-1", "status": "aged", "priority": "1"},
    ],
)
def test_v3_priority_aging_update_result_rejects_invalid_status_or_priority(
    kwargs: dict[str, object],
) -> None:
    """单条老化结果拒绝未知状态与非精确优先级取值。"""
    from backend.scheduler.repositories import QueueEntryAgingResult

    with pytest.raises(ValueError):
        QueueEntryAgingResult(**kwargs)  # type: ignore[arg-type]


def test_v3_priority_aging_service_does_not_count_fresh_rows_as_skipped() -> None:
    """未过阈值的行不进入候选，因此也不计为跳过。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.priority_aging_v3 import PriorityAgingConfig, apply_priority_aging

    now = datetime(2026, 7, 15, 2, 0, tzinfo=timezone.utc)
    host = _host()
    _create_entry(
        host,
        job_id="job-old",
        submitted_at=now - timedelta(seconds=301),
        priority=1,
    )
    _create_entry(
        host,
        job_id="job-equal",
        submitted_at=now - timedelta(seconds=300),
        priority=500,
    )
    _create_entry(
        host,
        job_id="job-fresh",
        submitted_at=now - timedelta(seconds=299),
        priority=1_000,
    )

    result = apply_priority_aging(
        SchedulerDataRepository(host.context().data),
        now=now,
        config=PriorityAgingConfig(
            threshold_seconds=300,
            boost_per_tick=2,
            max_priority=10,
            limit=1,
        ),
    )

    assert result.aged_job_ids == ("job-old",)
    assert result.skipped == 0
    assert result.capped == 0


def test_v3_priority_aging_service_source_has_no_runtime_boundary_escape() -> None:
    """老化服务源码不含宿主、ORM、事务或动态属性调用逃逸。"""
    from pathlib import Path

    source = (
        plugin_paths_for(__file__).root / "backend" / "scheduler" / "services" / "priority_aging_v3.py"
    ).read_text(encoding="utf-8")
    forbidden = (
        "get_context(",
        "host.",
        "plugin_api",
        "objects.",
        "django",
        "transaction",
        "publish(",
        "getattr(",
        "setattr(",
        "hasattr(",
        "__import__(",
    )

    assert not [token for token in forbidden if token in source]
