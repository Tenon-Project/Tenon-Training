"""单条队列条目调度 tick 的契约冻结、伪造拒绝与回滚校验。

覆盖派发候选查询的冻结与上界、权威任务与 Runner 选择的精确类型契约、派发意图
的构造与重放、ack 的严格复核与幂等，以及宿主返回被篡改时全量写入的回滚行为。
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone

import pytest

from src.plugin_sdk.data import PageDTO, RecordDTO, RecordKey
from test_v3_terminal_reconciliation import _device, _host_with_allocation_relation


pytestmark = pytest.mark.unit


class _PageSubclass(PageDTO):
    """用于伪造分页类型不精确的 PageDTO 子类。"""

    __slots__ = ()


class _RecordSubclass(RecordDTO):
    """用于伪造记录类型不精确的 RecordDTO 子类。"""

    __slots__ = ()


class _RecordKeySubclass(RecordKey):
    """用于伪造主键类型不精确的 RecordKey 子类。"""

    __slots__ = ()


class _TextSubclass(str):
    """用于伪造字符串字段类型不精确的 str 子类。"""

    pass


class _IntSubclass(int):
    """用于伪造整数字段类型不精确的 int 子类。"""

    pass


class _DatetimeSubclass(datetime):
    """用于伪造时间字段类型不精确的 datetime 子类。"""

    pass


class _CoercibleAckTimestamp:
    """记录被调用次数的可强制转换时间戳攻击桩。"""

    def __init__(self) -> None:
        """初始化调用计数。"""
        self.calls = 0

    def replace(self) -> datetime:
        """被调用时累加计数并返回一个合法 UTC 时间。"""
        self.calls += 1
        return datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


def _forge_record(
    record: RecordDTO,
    *,
    fields: dict[str, object] | None = None,
    key: RecordKey | None = None,
    version: object | None = None,
    created: object | None = None,
    record_type: type[RecordDTO] = RecordDTO,
) -> RecordDTO:
    """基于既有记录重建一条可指定字段、主键、版本与类型的伪造记录。

    Args:
        record: 作为基准的原记录。
        fields: 覆盖的字段字典，None 表示沿用原字段。
        key: 覆盖的主键，None 表示沿用原主键。
        version: 覆盖的记录版本。
        created: 覆盖的 created 标记。
        record_type: 构造记录所用的类型。

    Returns:
        新建的 RecordDTO 实例。
    """
    return record_type(
        key=record.key if key is None else key,
        fields=dict(record.fields) if fields is None else fields,
        version=record.version if version is None else version,
        relations=record.relations,
        created=record.created if created is None else created,
    )


def _forge_page(
    page: PageDTO,
    *,
    records: tuple[RecordDTO, ...] | None = None,
    total: object | None = None,
    page_number: object | None = None,
    page_size: object | None = None,
    page_type: type[PageDTO] = PageDTO,
) -> PageDTO:
    """基于既有分页重建一份可指定记录、总数、页码与类型的伪造分页。

    Args:
        page: 作为基准的原分页。
        records: 覆盖的记录元组。
        total: 覆盖的总条数。
        page_number: 覆盖的页码。
        page_size: 覆盖的每页条数。
        page_type: 构造分页所用的类型。

    Returns:
        新建的 PageDTO 实例。
    """
    return tuple.__new__(page_type, (
        page.records if records is None else records,
        page.total if total is None else total,
        page.page if page_number is None else page_number,
        page.page_size if page_size is None else page_size,
    ))


def test_v3_dispatch_candidate_query_is_frozen_ordered_and_bounded() -> None:
    """派发候选按优先级降序返回且为冻结实例，不可被改写。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_host_with_allocation_relation().context().data)
    low = repository.enqueue_queue_entry(job_id="job-low", priority=1)
    allocating = repository.enqueue_queue_entry(job_id="job-allocating", priority=10)
    high = repository.enqueue_queue_entry(job_id="job-high", priority=20)
    repository.claim_queue_entry(allocating.id)

    candidates = repository.list_single_entry_dispatch_candidates(limit=3)

    assert tuple(candidate.id for candidate in candidates) == (
        high.id,
        allocating.id,
        low.id,
    )
    assert tuple(candidate.state for candidate in candidates) == (
        "waiting",
        "allocating",
        "waiting",
    )
    with pytest.raises(FrozenInstanceError):
        candidates[0].state = "done"  # type: ignore[misc]


@pytest.mark.parametrize("limit", (True, 0, 151, 1.5))
def test_v3_dispatch_candidate_query_rejects_invalid_limit_without_data_calls(
    limit: object,
) -> None:
    """非法 limit 在触达数据层之前被拒绝，不产生任何数据调用。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host_with_allocation_relation()
    repository = SchedulerDataRepository(host.context().data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="limit|候选|上限"):
        repository.list_single_entry_dispatch_candidates(limit=limit)  # type: ignore[arg-type]

    assert not [name for name, _args, _kwargs in host.gateway.calls if name.startswith("data:")]


@pytest.mark.parametrize(
    "malformation",
    (
        "page_subclass",
        "records_list",
        "page_bool",
        "page_size_bool",
        "total_bool",
        "total_over_limit",
        "record_subclass",
        "key_subclass",
        "extra_field",
        "missing_idempotency_key",
        "version_field_mismatch",
        "version_bool",
        "idempotency_subclass",
        "wrong_state",
        "gang",
        "naive_submitted_at",
        "created_true",
        "duplicate_entry_id",
        "duplicate_job_id",
        "unordered",
    ),
)
def test_v3_dispatch_candidate_query_rejects_forged_page_before_processing(
    malformation: str,
    monkeypatch,
) -> None:
    """Host 返回的分页或记录被伪造时，在处理前拒绝且不发起任何写入。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host_with_allocation_relation()
    repository = SchedulerDataRepository(host.context().data)
    repository.enqueue_queue_entry(job_id="job-a", priority=20)
    repository.enqueue_queue_entry(job_id="job-b", priority=10)
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        """在 QueueEntry 列表响应上注入指定的畸形分页或记录形状。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name != "QueueEntry" or operation != "list":
            return result
        assert type(result) is PageDTO and len(result.records) == 2
        records = list(result.records)
        if malformation == "page_subclass":
            return _forge_page(result, page_type=_PageSubclass)
        if malformation == "records_list":
            return tuple.__new__(PageDTO, (
                list(result.records),
                result.total,
                result.page,
                result.page_size,
            ))
        if malformation == "page_bool":
            return _forge_page(result, page_number=True)
        if malformation == "page_size_bool":
            return _forge_page(result, page_size=True)
        if malformation == "total_bool":
            return _forge_page(result, total=True)
        if malformation == "total_over_limit":
            return _forge_page(result, total=3)
        first_fields = dict(records[0].fields)
        if malformation == "record_subclass":
            records[0] = _forge_record(records[0], record_type=_RecordSubclass)
        elif malformation == "key_subclass":
            records[0] = _forge_record(
                records[0],
                key=_RecordKeySubclass(records[0].key.id),
            )
        elif malformation == "extra_field":
            first_fields["unexpected"] = "value"
            records[0] = _forge_record(records[0], fields=first_fields)
        elif malformation == "missing_idempotency_key":
            first_fields.pop("idempotency_key")
            records[0] = _forge_record(records[0], fields=first_fields)
        elif malformation == "version_field_mismatch":
            first_fields["version"] = records[0].version + 1
            records[0] = _forge_record(records[0], fields=first_fields)
        elif malformation == "version_bool":
            first_fields["version"] = True
            records[0] = _forge_record(records[0], fields=first_fields, version=True)
        elif malformation == "idempotency_subclass":
            first_fields["idempotency_key"] = _TextSubclass(
                first_fields["idempotency_key"]
            )
            records[0] = _forge_record(records[0], fields=first_fields)
        elif malformation == "wrong_state":
            first_fields["state"] = "ready"
            records[0] = _forge_record(records[0], fields=first_fields)
        elif malformation == "gang":
            first_fields["gang_id"] = "gang-a"
            records[0] = _forge_record(records[0], fields=first_fields)
        elif malformation == "naive_submitted_at":
            first_fields["submitted_at"] = datetime(2026, 1, 1)
            records[0] = _forge_record(records[0], fields=first_fields)
        elif malformation == "created_true":
            records[0] = _forge_record(records[0], created=True)
        elif malformation == "duplicate_entry_id":
            records[1] = _forge_record(records[1], key=records[0].key)
        elif malformation == "duplicate_job_id":
            second_fields = dict(records[1].fields)
            second_fields["job_id"] = records[0].fields["job_id"]
            records[1] = _forge_record(records[1], fields=second_fields)
        elif malformation == "unordered":
            records.reverse()
        return _forge_page(result, records=tuple(records))

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="候选|分页|记录|排序"):
        repository.list_single_entry_dispatch_candidates(limit=2)

    assert not [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name in {"data:QueueEntry:update", "data:_transaction:begin"}
    ]


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("id", _TextSubclass("entry-a")),
        ("job_id", "bad\njob"),
        ("priority", True),
        ("submitted_at", datetime(2026, 1, 1)),
        ("state", "ready"),
        ("attempts", True),
        ("last_error", "bad\nerror"),
        ("version", True),
    ),
)
def test_v3_dispatch_candidate_dto_rejects_non_exact_or_unsafe_fields(
    field: str,
    value: object,
) -> None:
    """候选 DTO 拒绝不精确类型、含换行文本与非法定型取值。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_host_with_allocation_relation().context().data)
    repository.enqueue_queue_entry(job_id="job-a", priority=10)
    candidate = repository.list_single_entry_dispatch_candidates(limit=1)[0]

    with pytest.raises((TypeError, ValueError), match="候选|entry|job|priority|时间|state|attempts|error|version"):
        replace(candidate, **{field: value})


def _authoritative_job(job_id: str, **changes: object):
    """构造一份字段合法的权威单节点任务快照。

    Args:
        job_id: 任务 ID。
        **changes: 覆盖默认字段的键值。

    Returns:
        AuthoritativeSingleNodeJob 实例。
    """
    from backend.scheduler.services.scheduler_tick_v3 import AuthoritativeSingleNodeJob

    values: dict[str, object] = {
        "job_id": job_id,
        "project_id": "project-a",
        "job_version": 7,
        "state": "queued",
        "runner_kind": "docker",
        "gpu_count": 1,
        "gpu_vendor": "nvidia",
        "min_gpu_memory_bytes": 80 * 1024**3,
        "online_node_uuids": ("node-a",),
        "node_uuids": (),
        "mig_profile": "",
    }
    values.update(changes)
    return AuthoritativeSingleNodeJob(**values)


def _runner(job_id: str, **changes: object):
    """构造一份字段合法的 Runner 选择结果。

    Args:
        job_id: 任务 ID。
        **changes: 覆盖默认字段的键值。

    Returns:
        RunnerSelection 实例。
    """
    from backend.scheduler.services.scheduler_tick_v3 import RunnerSelection

    values: dict[str, object] = {
        "job_id": job_id,
        "runner_kind": "docker",
        "runner_plugin_id": "training-runner-docker",
    }
    values.update(changes)
    return RunnerSelection(**values)


def _waiting_dispatch_fixture(*, device_count: int = 1):
    """准备一条等待派发条目与指定数量的 GPU 设备快照。

    Args:
        device_count: 注册的 GPU 设备数量，0 表示无可用容量。

    Returns:
        (宿主, 仓储, 候选条目) 三元组。
    """
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host_with_allocation_relation()
    repository = SchedulerDataRepository(host.context().data)
    entry = repository.enqueue_queue_entry(job_id="job-a", priority=10)
    for index in range(device_count):
        repository.save_gpu_device({**_device(), "accelerator_id": f"gpu-{index}"})
    candidate = repository.list_single_entry_dispatch_candidates(limit=1)[0]
    assert candidate.id == entry.id
    return host, repository, candidate


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("job_id", _TextSubclass("job-a")),
        ("job_id", "bad\njob"),
        ("state", "allocating"),
        ("runner_kind", "unknown"),
        ("gpu_count", True),
        ("gpu_count", 0),
        ("gpu_vendor", "bad\nvendor"),
        ("min_gpu_memory_bytes", float("inf")),
        ("online_node_uuids", ["node-a"]),
        ("online_node_uuids", ("node-a", "node-a")),
        ("node_uuids", ("node-unknown",)),
        ("node_uuids", ("node-a", "node-b")),
        ("mig_profile", _TextSubclass("1g.10gb")),
    ),
)
def test_v3_authoritative_single_node_job_rejects_invalid_exact_contract(
    field: str,
    value: object,
) -> None:
    """权威任务快照拒绝非法状态、GPU 规格、节点集合与不精确类型。"""
    with pytest.raises((TypeError, ValueError), match="job|任务|状态|runner|GPU|节点|MIG|在线|单节点"):
        _authoritative_job("job-a", **{field: value})


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("project_id", ""),
        ("project_id", " project-a"),
        ("project_id", "project-a "),
        ("project_id", "bad\nproject"),
        ("project_id", "bad\u200bproject"),
        ("project_id", "x" * 65),
        ("project_id", 7),
        ("project_id", _TextSubclass("project-a")),
        ("job_version", True),
        ("job_version", 1.0),
        ("job_version", "1"),
        ("job_version", _IntSubclass(1)),
        ("job_version", -1),
        ("job_version", 2**63),
    ),
)
def test_v3_authoritative_job_rejects_invalid_project_and_job_version(
    field: str,
    value: object,
) -> None:
    """项目 ID 与任务版本号只接受严格定型的合法取值。"""
    changes: dict[str, object] = {
        "project_id": "project-a",
        "job_version": 41,
    }
    changes[field] = value
    with pytest.raises((TypeError, ValueError), match="project|项目|version|版本"):
        _authoritative_job("job-a", **changes)


def test_v3_authoritative_project_and_job_version_propagate_to_intent() -> None:
    """权威任务的项目与版本透传到派发意图，且与条目版本相互独立。"""
    from backend.scheduler.services.scheduler_tick_v3 import (
        AuthoritativeSingleNodeJob,
        prepare_single_entry_dispatch,
    )

    _host, repository, candidate = _waiting_dispatch_fixture()
    raw_job = _authoritative_job(
        "job-a",
        project_id="project-a",
        job_version=41,
    )

    def resolve_runner(job):
        """断言收到的是重新构造的权威任务，再返回选定的 runner。"""
        assert type(job) is AuthoritativeSingleNodeJob
        assert job is not raw_job
        assert (job.project_id, job.job_version) == ("project-a", 41)
        return _runner(job.job_id)

    outcome = prepare_single_entry_dispatch(
        repository,
        candidate=candidate,
        resolve_job=lambda _job_id: raw_job,
        resolve_runner=resolve_runner,
    )

    assert outcome.intent is not None
    assert outcome.intent.project_id == "project-a"
    assert outcome.intent.job_version == 41
    assert outcome.intent.entry_version != outcome.intent.job_version
    allocating = repository.get_queue_entry_by_job("job-a")
    assert allocating is not None
    assert outcome.intent.transitioned_at == allocating.state_changed_at

    replay_candidate = repository.list_single_entry_dispatch_candidates(limit=1)[0]
    replayed = prepare_single_entry_dispatch(
        repository,
        candidate=replay_candidate,
        resolve_job=lambda _job_id: raw_job,
        resolve_runner=resolve_runner,
    )
    assert replayed.intent is not None
    assert replayed.intent.transitioned_at == outcome.intent.transitioned_at


@pytest.mark.parametrize(
    "value",
    (
        None,
        datetime(2026, 7, 16),
        datetime(2026, 7, 16, tzinfo=timezone(timedelta(hours=8))),
        _DatetimeSubclass(2026, 7, 16, tzinfo=timezone.utc),
    ),
)
def test_v3_dispatch_intent_rejects_non_exact_non_utc_transition_time(
    value: object,
) -> None:
    """派发意图的状态迁移时间只接受精确的 UTC datetime。"""
    _host, _repository, intent = _prepared_intent()

    with pytest.raises((TypeError, ValueError), match="UTC|transition|时间"):
        replace(intent, transitioned_at=value)


def test_v3_ack_revalidates_mutated_transition_time_before_data_calls() -> None:
    """ack 前重新校验被篡改的迁移时间，不合法时不触达数据层。"""
    from backend.scheduler.services.scheduler_tick_v3 import acknowledge_single_entry_dispatch

    host, repository, intent = _prepared_intent()
    object.__setattr__(intent, "transitioned_at", datetime(2026, 7, 16))
    host.gateway.calls.clear()

    with pytest.raises((TypeError, ValueError), match="UTC|transition|时间"):
        acknowledge_single_entry_dispatch(repository, intent=intent)

    assert not [
        name for name, _args, _kwargs in host.gateway.calls
        if name.startswith("data:")
    ]


def test_v3_ack_rejects_coercible_timestamp_without_calling_it() -> None:
    """可强制转换的时间戳攻击对象在被调用前即被拒绝。"""
    from backend.scheduler.services.scheduler_tick_v3 import acknowledge_single_entry_dispatch

    host, repository, intent = _prepared_intent()
    attack = _CoercibleAckTimestamp()
    object.__setattr__(intent, "transitioned_at", attack)
    host.gateway.calls.clear()

    with pytest.raises((TypeError, ValueError), match="UTC|transition|时间"):
        acknowledge_single_entry_dispatch(repository, intent=intent)

    assert attack.calls == 0
    assert not [
        name for name, _args, _kwargs in host.gateway.calls
        if name.startswith("data:")
    ]


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("project_id", "project-other"),
        ("job_version", 41),
        ("job_version", True),
        ("job_version", 2**63),
    ),
)
@pytest.mark.parametrize("runner_available", (True, False))
def test_v3_runner_resolver_cannot_mutate_authoritative_job_before_allocation(
    field: str,
    value: object,
    runner_available: bool,
) -> None:
    """Runner 解析器改写权威任务字段时，分配前即拒绝且不产生任何数据调用。"""
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch

    host, repository, candidate = _waiting_dispatch_fixture()
    before_entry = repository.get_queue_entry_by_job("job-a")
    before_allocations = repository.list_job_gpu_allocations("job-a")

    def resolve_runner(job):
        """在解析 runner 前篡改权威任务的指定字段，验证派发前的再校验。"""
        object.__setattr__(job, field, value)
        return _runner(job.job_id) if runner_available else None

    host.gateway.calls.clear()
    with pytest.raises((TypeError, ValueError), match="authoritative|job|任务|项目|版本"):
        prepare_single_entry_dispatch(
            repository,
            candidate=candidate,
            resolve_job=lambda job_id: _authoritative_job(job_id),
            resolve_runner=resolve_runner,
        )

    assert host.gateway.calls == []
    assert repository.get_queue_entry_by_job("job-a") == before_entry
    assert repository.list_job_gpu_allocations("job-a") == before_allocations


@pytest.mark.parametrize("job_version", (0, 2**63 - 1))
def test_v3_authoritative_job_accepts_job_version_boundaries(
    job_version: int,
) -> None:
    """任务版本号的合法边界值（0 与 2^63-1）被原样接受。"""
    job = _authoritative_job(
        "job-a",
        project_id="project-a",
        job_version=job_version,
    )

    assert job.job_version == job_version


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("job_id", _TextSubclass("job-a")),
        ("runner_kind", "unknown"),
        ("runner_plugin_id", "Bad Plugin"),
        ("runner_plugin_id", "bad\nplugin"),
        ("runner_plugin_id", "x" * 129),
    ),
)
def test_v3_runner_selection_rejects_unsafe_or_non_exact_fields(
    field: str,
    value: object,
) -> None:
    """Runner 选择结果拒绝不安全的插件 ID 与不精确类型。"""
    with pytest.raises((TypeError, ValueError), match="job|runner|插件"):
        _runner("job-a", **{field: value})


def test_v3_waiting_entry_prepares_frozen_post_commit_dispatch_intent() -> None:
    """等待条目在事务外完成解析，产出冻结的派发意图并占用一次尝试次数。"""
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch

    host, repository, candidate = _waiting_dispatch_fixture()
    resolver_order: list[str] = []
    host.gateway.calls.clear()

    def resolve_job(job_id: str):
        """记录解析顺序，并断言解析发生在事务开启之前。"""
        resolver_order.append("job")
        assert job_id == "job-a"
        assert not [
            name for name, _args, _kwargs in host.gateway.calls
            if name == "data:_transaction:begin"
        ]
        return _authoritative_job(job_id)

    def resolve_runner(job):
        """记录解析顺序，并断言解析发生在事务开启之前。"""
        resolver_order.append("runner")
        assert job.job_id == "job-a"
        assert not [
            name for name, _args, _kwargs in host.gateway.calls
            if name == "data:_transaction:begin"
        ]
        return _runner(job.job_id)

    outcome = prepare_single_entry_dispatch(
        repository,
        candidate=candidate,
        resolve_job=resolve_job,
        resolve_runner=resolve_runner,
    )

    assert resolver_order == ["job", "runner"]
    assert outcome.status == "prepared"
    assert outcome.reservation_retained is True
    assert outcome.intent is not None
    assert outcome.intent.entry_id == candidate.id
    assert outcome.intent.job_id == "job-a"
    assert outcome.intent.runner_kind == "docker"
    assert outcome.intent.runner_plugin_id == "training-runner-docker"
    assert outcome.intent.node_uuid == "node-a"
    assert len(outcome.intent.allocations) == 1
    assert outcome.intent.allocations[0].gpu_device_id
    with pytest.raises(FrozenInstanceError):
        outcome.status = "retryable"  # type: ignore[misc]
    current = repository.get_queue_entry_by_job("job-a")
    assert current is not None and (current.state, current.attempts) == ("allocating", 1)


def test_v3_allocating_replay_returns_same_logical_intent_without_second_allocation() -> None:
    """allocating 重放返回同一逻辑意图，不重复创建 GPU 分配。"""
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch

    _host, repository, candidate = _waiting_dispatch_fixture()
    first = prepare_single_entry_dispatch(
        repository,
        candidate=candidate,
        resolve_job=lambda job_id: _authoritative_job(job_id),
        resolve_runner=lambda job: _runner(job.job_id),
    )
    replay_candidate = repository.list_single_entry_dispatch_candidates(limit=1)[0]

    replay = prepare_single_entry_dispatch(
        repository,
        candidate=replay_candidate,
        resolve_job=lambda job_id: _authoritative_job(job_id),
        resolve_runner=lambda job: _runner(job.job_id),
    )

    assert first.status == "prepared"
    assert replay.status == "replayed"
    assert replay.intent is not None and first.intent is not None
    assert (first.intent.project_id, first.intent.job_version) == ("project-a", 7)
    assert (replay.intent.project_id, replay.intent.job_version) == ("project-a", 7)
    assert first.intent.entry_version != first.intent.job_version
    assert replay.intent.entry_version != replay.intent.job_version
    assert replace(replay.intent, entry_version=first.intent.entry_version) == first.intent
    current = repository.get_queue_entry_by_job("job-a")
    assert current is not None and current.attempts == 1
    assert len(repository.list_job_gpu_allocations("job-a")) == 1


def test_v3_no_capacity_records_reason_without_spending_attempts() -> None:
    """无可用容量时记录等待原因但不消耗尝试次数，重复记录不改变条目。"""
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch

    _host, repository, candidate = _waiting_dispatch_fixture(device_count=0)
    outcome = prepare_single_entry_dispatch(
        repository,
        candidate=candidate,
        resolve_job=lambda job_id: _authoritative_job(job_id),
        resolve_runner=lambda job: _runner(job.job_id),
    )

    assert outcome.status == "no_capacity"
    assert outcome.intent is None
    assert outcome.reservation_retained is False
    current = repository.get_queue_entry_by_job("job-a")
    assert current is not None
    from types import SimpleNamespace
    from backend.services.job_query import job_waiting_reasons
    from backend.scheduler.services.plugin_apis_v3 import _unscheduled_reason

    assert current.last_error.startswith("capacity:")
    jobs = [SimpleNamespace(id="job-a", state="queued"), SimpleNamespace(id="job-b", state="running")]
    assert job_waiting_reasons(jobs, data=_host.context().data) == {"job-a": _unscheduled_reason(current)}
    assert (current.state, current.attempts, current.version) == (
        "waiting",
        0,
        candidate.version + 1,
    )
    repository.record_capacity_wait(candidate, "capacity:过期快照")
    assert repository.get_queue_entry_by_job("job-a") == current


def test_v3_no_runner_blocks_waiting_entry_after_strict_local_commit() -> None:
    """无可用 Runner 时严格本地提交后终结条目，不产生 GPU 分配。"""
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch

    _host, repository, candidate = _waiting_dispatch_fixture()
    outcome = prepare_single_entry_dispatch(
        repository,
        candidate=candidate,
        resolve_job=lambda job_id: _authoritative_job(job_id),
        resolve_runner=lambda _job: None,
    )

    assert outcome.status == "blocked_no_runner"
    assert outcome.intent is None
    assert outcome.reservation_retained is False
    assert outcome.blocked_no_runner_intent is not None
    assert outcome.blocked_no_runner_intent.entry_id == candidate.id
    assert outcome.blocked_no_runner_intent.job_id == "job-a"
    assert outcome.blocked_no_runner_intent.runner_kind == "docker"
    assert outcome.blocked_no_runner_intent.entry_version == candidate.version + 1
    current = repository.get_queue_entry_by_job("job-a")
    assert current is not None
    assert (current.state, current.attempts, current.last_error) == (
        "done",
        1,
        "no_runner:docker",
    )
    assert repository.list_job_gpu_allocations("job-a") == ()


def test_v3_no_runner_on_allocating_entry_retains_reservation_without_data_calls() -> None:
    """allocating 条目遇到 Runner 缺失时保留预占，且不产生任何数据调用。"""
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch

    host, repository, candidate = _waiting_dispatch_fixture()
    prepared = prepare_single_entry_dispatch(
        repository,
        candidate=candidate,
        resolve_job=lambda job_id: _authoritative_job(job_id),
        resolve_runner=lambda job: _runner(job.job_id),
    )
    assert prepared.intent is not None
    replay_candidate = repository.list_single_entry_dispatch_candidates(limit=1)[0]
    before_entry = repository.get_queue_entry_by_job("job-a")
    before_allocations = repository.list_job_gpu_allocations("job-a")
    host.gateway.calls.clear()

    outcome = prepare_single_entry_dispatch(
        repository,
        candidate=replay_candidate,
        resolve_job=lambda job_id: _authoritative_job(job_id),
        resolve_runner=lambda _job: None,
    )

    assert outcome.status == "retryable"
    assert outcome.reservation_retained is True
    assert outcome.intent is None
    assert not [name for name, _args, _kwargs in host.gateway.calls if name.startswith("data:")]
    assert repository.get_queue_entry_by_job("job-a") == before_entry
    assert repository.list_job_gpu_allocations("job-a") == before_allocations


def test_v3_only_explicit_retryable_resolver_error_becomes_retryable_outcome() -> None:
    """只有显式的可重试解析异常转为 retryable，其他异常原样抛出。"""
    from backend.scheduler.services.scheduler_tick_v3 import (
        RetryableDispatchResolutionError,
        prepare_single_entry_dispatch,
    )

    host, repository, candidate = _waiting_dispatch_fixture()
    host.gateway.calls.clear()

    def retryable(_job_id: str):
        """抛出可重试的解析错误，验证结果被标记为可重试且不落库。"""
        raise RetryableDispatchResolutionError("training-core timeout")

    outcome = prepare_single_entry_dispatch(
        repository,
        candidate=candidate,
        resolve_job=retryable,
        resolve_runner=lambda job: _runner(job.job_id),
    )

    assert outcome.status == "retryable"
    assert outcome.reservation_retained is False
    assert not [name for name, _args, _kwargs in host.gateway.calls if name.startswith("data:")]

    def unexpected(_job_id: str):
        """抛出非约定异常，验证不会被误判为可重试而吞掉。"""
        raise RuntimeError("resolver bug")

    with pytest.raises(RuntimeError, match="resolver bug"):
        prepare_single_entry_dispatch(
            repository,
            candidate=candidate,
            resolve_job=unexpected,
            resolve_runner=lambda job: _runner(job.job_id),
        )


@pytest.mark.parametrize(
    "malformation",
    (
        "missing_job",
        "job_object",
        "job_subclass",
        "wrong_job",
        "tampered_job_state",
        "tampered_project",
        "tampered_job_version",
        "runner_object",
        "wrong_runner_job",
        "wrong_runner_kind",
    ),
)
def test_v3_malformed_or_mismatched_resolver_result_fails_without_allocation_writes(
    malformation: str,
) -> None:
    """解析结果缺失、类型不符或身份不匹配时失败，不产生分配写入。"""
    from backend.scheduler.services.scheduler_tick_v3 import (
        AuthoritativeSingleNodeJob,
        prepare_single_entry_dispatch,
    )

    host, repository, candidate = _waiting_dispatch_fixture()
    valid_job = _authoritative_job("job-a")
    valid_runner = _runner("job-a")
    class JobSubclass(AuthoritativeSingleNodeJob):
        """权威任务 DTO 的子类，用于验证严格类型身份校验。"""

        pass

    subclass_job = JobSubclass(
        job_id="job-a",
        project_id="project-a",
        job_version=7,
        state="queued",
        runner_kind="docker",
        gpu_count=1,
        gpu_vendor="nvidia",
        min_gpu_memory_bytes=80 * 1024**3,
        online_node_uuids=("node-a",),
    )
    if malformation == "tampered_job_state":
        object.__setattr__(valid_job, "state", "running")
    elif malformation == "tampered_project":
        object.__setattr__(valid_job, "project_id", _TextSubclass("project-a"))
    elif malformation == "tampered_job_version":
        object.__setattr__(valid_job, "job_version", True)

    def resolve_job(_job_id: str):
        """按畸形场景返回缺失、非 DTO、子类、错身份或合法任务。"""
        if malformation == "missing_job":
            return None
        if malformation == "job_object":
            return object()
        if malformation == "job_subclass":
            return subclass_job
        if malformation == "wrong_job":
            return _authoritative_job("job-other")
        return valid_job

    def resolve_runner(_job):
        """按畸形场景返回非 DTO、错 job 或错 runner 形态的解析器结果。"""
        if malformation == "runner_object":
            return object()
        if malformation == "wrong_runner_job":
            return _runner("job-other")
        if malformation == "wrong_runner_kind":
            return _runner("job-a", runner_kind="venv")
        return valid_runner

    host.gateway.calls.clear()
    with pytest.raises((LookupError, TypeError, ValueError), match="job|任务|runner|identity|匹配|不存在|结果"):
        prepare_single_entry_dispatch(
            repository,
            candidate=candidate,
            resolve_job=resolve_job,
            resolve_runner=resolve_runner,
        )

    assert not [name for name, _args, _kwargs in host.gateway.calls if name.startswith("data:")]


@pytest.mark.parametrize("tamper_target", ("queue_update", "second_allocation_create"))
def test_v3_dispatch_preparation_rejects_forged_write_and_rolls_back_all_writes(
    tamper_target: str,
    monkeypatch,
) -> None:
    """宿主返回被篡改时拒绝派发并回滚队列与 GPU 的全部写入。"""
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch

    host, repository, candidate = _waiting_dispatch_fixture(device_count=2)
    original_call_data = host.gateway.call_data
    allocation_creates = 0

    def forged_call_data(repository_name: str, operation: str, request: object):
        """在指定的仓储写响应上伪造 job_id，制造身份不一致。"""
        nonlocal allocation_creates
        result = original_call_data(repository_name, operation, request)
        if repository_name == "QueueEntry" and operation == "update" and tamper_target == "queue_update":
            fields = dict(result.fields)
            fields["job_id"] = "job-forged"
            return _forge_record(result, fields=fields)
        if repository_name == "GpuAllocation" and operation == "create":
            allocation_creates += 1
            if tamper_target == "second_allocation_create" and allocation_creates == 2:
                fields = dict(result.fields)
                fields["job_id"] = "job-forged"
                return _forge_record(result, fields=fields)
        return result

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)

    with pytest.raises((RuntimeError, ValueError), match="dispatch|分配|队列|GPU|结果|契约"):
        prepare_single_entry_dispatch(
            repository,
            candidate=candidate,
            resolve_job=lambda job_id: _authoritative_job(job_id, gpu_count=2),
            resolve_runner=lambda job: _runner(job.job_id),
        )

    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    current = repository.get_queue_entry_by_job("job-a")
    assert current is not None
    assert (current.state, current.attempts, current.version) == (
        "waiting",
        0,
        candidate.version,
    )
    assert repository.list_job_gpu_allocations("job-a") == ()


def test_v3_no_runner_forged_update_rolls_back_waiting_entry(
    monkeypatch,
) -> None:
    """无 Runner 路径上的伪造更新被拒绝，等待条目完整回滚。"""
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch

    host, repository, candidate = _waiting_dispatch_fixture()
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        """在 QueueEntry 更新响应上伪造递增后的 attempts，制造乐观锁冲突。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name == "QueueEntry" and operation == "update":
            fields = dict(result.fields)
            fields["attempts"] = result.fields["attempts"] + 1
            return _forge_record(result, fields=fields)
        return result

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)

    with pytest.raises(ValueError, match="no-runner|更新结果|blocked"):
        prepare_single_entry_dispatch(
            repository,
            candidate=candidate,
            resolve_job=lambda job_id: _authoritative_job(job_id),
            resolve_runner=lambda _job: None,
        )

    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    current = repository.get_queue_entry_by_job("job-a")
    assert current is not None
    assert (current.state, current.attempts, current.version) == (
        "waiting",
        0,
        candidate.version,
    )


def _prepared_intent():
    """准备一份已完成的派发意图。

    Returns:
        (宿主, 仓储, 派发意图) 三元组。
    """
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch

    host, repository, candidate = _waiting_dispatch_fixture()
    outcome = prepare_single_entry_dispatch(
        repository,
        candidate=candidate,
        resolve_job=lambda job_id: _authoritative_job(job_id),
        resolve_runner=lambda job: _runner(job.job_id),
    )
    assert outcome.intent is not None
    return host, repository, outcome.intent


def test_v3_dispatch_acknowledgement_is_strict_and_idempotent() -> None:
    """派发确认严格校验版本并幂等，重放结果仅 replayed 标记不同且实例冻结。"""
    from backend.scheduler.services.scheduler_tick_v3 import acknowledge_single_entry_dispatch

    _host, repository, intent = _prepared_intent()
    intent = replace(intent, job_version=41)

    first = acknowledge_single_entry_dispatch(repository, intent=intent)
    replay = acknowledge_single_entry_dispatch(repository, intent=intent)

    assert (first.entry_id, first.job_id, first.state) == (
        intent.entry_id,
        intent.job_id,
        "dispatched",
    )
    assert first.version == intent.entry_version + 1
    assert first.version != intent.job_version + 1
    assert first.replayed is False
    assert replay == replace(first, replayed=True)
    with pytest.raises(FrozenInstanceError):
        first.replayed = True  # type: ignore[misc]


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("entry_id", "entry-other"),
        ("job_id", "job-other"),
        ("entry_version", 999),
    ),
)
def test_v3_dispatch_acknowledgement_rejects_wrong_intent_identity_without_writes(
    field: str,
    value: object,
) -> None:
    """意图身份或版本不匹配时 ack 拒绝执行，不发起队列更新。"""
    from backend.scheduler.services.scheduler_tick_v3 import acknowledge_single_entry_dispatch

    host, repository, intent = _prepared_intent()
    forged_intent = replace(intent, **{field: value})
    host.gateway.calls.clear()

    with pytest.raises((LookupError, ValueError), match="ack|dispatch|队列|identity|版本|不存在|匹配"):
        acknowledge_single_entry_dispatch(repository, intent=forged_intent)

    assert not [
        name for name, _args, _kwargs in host.gateway.calls
        if name == "data:QueueEntry:update"
    ]


@pytest.mark.parametrize(
    "malformation",
    (
        "wrong_job",
        "wrong_state",
        "version_jump",
        "naive_state_changed_at",
        "changed_priority",
        "created_true",
    ),
)
def test_v3_dispatch_acknowledgement_rejects_forged_host_update_and_rolls_back(
    malformation: str,
    monkeypatch,
) -> None:
    """ack 遇到被篡改的宿主更新结果时拒绝并回滚到 allocating 态。"""
    from backend.scheduler.services.scheduler_tick_v3 import acknowledge_single_entry_dispatch

    host, repository, intent = _prepared_intent()
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        """在 QueueEntry 更新响应上篡改版本号或字段，验证 ACK 的严格再校验。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name != "QueueEntry" or operation != "update":
            return result
        fields = dict(result.fields)
        version: object = result.version
        created: object = result.created
        if malformation == "wrong_job":
            fields["job_id"] = "job-forged"
        elif malformation == "wrong_state":
            fields["state"] = "allocating"
        elif malformation == "version_jump":
            version = result.version + 1
            fields["version"] = version
        elif malformation == "naive_state_changed_at":
            fields["state_changed_at"] = datetime(2026, 1, 1)
        elif malformation == "changed_priority":
            fields["priority"] = result.fields["priority"] + 1
        else:
            created = True
        return _forge_record(result, fields=fields, version=version, created=created)

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)

    with pytest.raises((RuntimeError, ValueError), match="ack|dispatch|更新结果|队列|时间"):
        acknowledge_single_entry_dispatch(repository, intent=intent)

    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    current = repository.get_queue_entry_by_job("job-a")
    assert current is not None
    assert (current.state, current.version) == ("allocating", intent.entry_version)


def test_v3_dispatch_intent_and_outcome_reject_impossible_aggregate_combinations() -> None:
    """派发意图拒绝重复分配，结果对象拒绝非法的状态与预占组合。"""
    from backend.scheduler.services.scheduler_tick_v3 import (
        SingleEntryDispatchOutcome,
    )

    _host, _repository, intent = _prepared_intent()

    with pytest.raises(ValueError, match="重复"):
        replace(intent, allocations=(intent.allocations[0], intent.allocations[0]))
    with pytest.raises(ValueError, match="组合"):
        SingleEntryDispatchOutcome(
            intent.entry_id,
            intent.job_id,
            "prepared",
            None,
            True,
        )
    with pytest.raises(ValueError, match="reservation"):
        SingleEntryDispatchOutcome(
            intent.entry_id,
            intent.job_id,
            "no_capacity",
            None,
            True,
        )


def _guard_rows(host) -> tuple[dict[str, object], ...]:
    """读取宿主声明模型中分配守卫表的全部行副本。

    Args:
        host: 提供声明数据网关的沙箱宿主。

    Returns:
        以字典形式表示的守卫行元组。
    """
    return tuple(
        dict(row)
        for row in host.gateway.declared_v3_models["JobAllocationGuard"].rows
    )


def test_v3_stale_waiting_candidate_rejects_before_queue_gpu_writes_and_keeps_intent_ackable() -> None:
    """陈旧候选在队列与 GPU 写入前被拒并回滚，先前意图仍可正常确认。"""
    from backend.scheduler.services.scheduler_tick_v3 import (
        acknowledge_single_entry_dispatch,
        prepare_single_entry_dispatch,
    )

    host, repository, stale_waiting = _waiting_dispatch_fixture()
    prepared = prepare_single_entry_dispatch(
        repository,
        candidate=stale_waiting,
        resolve_job=lambda job_id: _authoritative_job(job_id),
        resolve_runner=lambda job: _runner(job.job_id),
    )
    assert prepared.intent is not None
    before_entry = repository.get_queue_entry_by_job("job-a")
    before_allocations = repository.list_job_gpu_allocations("job-a")
    before_guard = _guard_rows(host)
    host.gateway.calls.clear()

    with pytest.raises(RuntimeError, match="stale|候选|状态|版本"):
        prepare_single_entry_dispatch(
            repository,
            candidate=stale_waiting,
            resolve_job=lambda job_id: _authoritative_job(job_id),
            resolve_runner=lambda job: _runner(job.job_id),
        )

    failed_calls = tuple(name for name, _args, _kwargs in host.gateway.calls)
    assert "data:_transaction:rollback" in failed_calls
    assert "data:QueueEntry:update" not in failed_calls
    assert "data:GpuAllocation:create" not in failed_calls
    assert _guard_rows(host) == before_guard
    assert repository.get_queue_entry_by_job("job-a") == before_entry
    assert repository.list_job_gpu_allocations("job-a") == before_allocations

    acknowledgement = acknowledge_single_entry_dispatch(
        repository,
        intent=prepared.intent,
    )
    assert acknowledgement.state == "dispatched"
    assert acknowledgement.version == prepared.intent.entry_version + 1


def test_v3_allocating_replay_keeps_stable_dispatch_intent_and_remains_ackable() -> None:
    """allocating 重放保持稳定意图，仅递增守卫版本且仍可确认。"""
    from backend.scheduler.services.scheduler_tick_v3 import (
        acknowledge_single_entry_dispatch,
        prepare_single_entry_dispatch,
    )

    host, repository, waiting = _waiting_dispatch_fixture()
    first = prepare_single_entry_dispatch(
        repository,
        candidate=waiting,
        resolve_job=lambda job_id: _authoritative_job(job_id),
        resolve_runner=lambda job: _runner(job.job_id),
    )
    assert first.intent is not None
    stale_allocating = repository.list_single_entry_dispatch_candidates(limit=1)[0]
    replayed = prepare_single_entry_dispatch(
        repository,
        candidate=stale_allocating,
        resolve_job=lambda job_id: _authoritative_job(job_id),
        resolve_runner=lambda job: _runner(job.job_id),
    )
    assert replayed.intent is not None
    before_entry = repository.get_queue_entry_by_job("job-a")
    before_allocations = repository.list_job_gpu_allocations("job-a")
    before_guard = _guard_rows(host)
    host.gateway.calls.clear()

    replayed_again = prepare_single_entry_dispatch(
        repository,
        candidate=stale_allocating,
        resolve_job=lambda job_id: _authoritative_job(job_id),
        resolve_runner=lambda job: _runner(job.job_id),
    )
    assert replayed_again.intent == replayed.intent == first.intent

    replay_calls = tuple(name for name, _args, _kwargs in host.gateway.calls)
    assert "data:_transaction:commit" in replay_calls
    assert "data:QueueEntry:update" not in replay_calls
    assert "data:GpuAllocation:create" not in replay_calls
    after_guard = _guard_rows(host)
    assert len(after_guard) == len(before_guard) == 1
    assert after_guard[0]["id"] == before_guard[0]["id"]
    assert after_guard[0]["version"] == before_guard[0]["version"] + 1
    assert repository.get_queue_entry_by_job("job-a") == before_entry
    assert repository.list_job_gpu_allocations("job-a") == before_allocations

    acknowledgement = acknowledge_single_entry_dispatch(
        repository,
        intent=replayed.intent,
    )
    assert acknowledgement.state == "dispatched"
    assert acknowledgement.version == replayed.intent.entry_version + 1


@pytest.mark.parametrize(
    "malformation",
    (
        "job_guard_page",
        "job_guard_record",
        "job_guard_identity",
        "job_guard_version",
        "queue_wrong_job",
        "queue_wrong_state",
    ),
)
def test_v3_reservation_contract_errors_are_not_masked_as_no_capacity(
    malformation: str,
    monkeypatch,
) -> None:
    """预占契约错误不得被误判为无容量，守卫与条目保持原状。"""
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch

    host, repository, candidate = _waiting_dispatch_fixture()
    original_call_data = host.gateway.call_data
    before_guard = _guard_rows(host)

    def forged_call_data(repository_name: str, operation: str, request: object):
        """在作业分配守卫的读取与写入响应上注入畸形分页或记录。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name == "JobAllocationGuard" and operation == "list":
            assert type(result) is PageDTO and len(result.records) == 1
            if malformation == "job_guard_page":
                return _forge_page(result, page_type=_PageSubclass)
            record = result.records[0]
            if malformation == "job_guard_record":
                return _forge_page(
                    result,
                    records=(_forge_record(record, record_type=_RecordSubclass),),
                )
            if malformation == "job_guard_identity":
                fields = dict(record.fields)
                fields["job_id"] = "job-forged"
                return _forge_page(result, records=(_forge_record(record, fields=fields),))
            if malformation == "job_guard_version":
                fields = dict(record.fields)
                fields["version"] = record.version + 1
                return _forge_page(result, records=(_forge_record(record, fields=fields),))
        if repository_name == "QueueEntry" and operation == "get":
            fields = dict(result.fields)
            if malformation == "queue_wrong_job":
                fields["job_id"] = "job-forged"
            elif malformation == "queue_wrong_state":
                fields["state"] = "done"
            else:
                return result
            return _forge_record(result, fields=fields)
        return result

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)
    host.gateway.calls.clear()

    with pytest.raises((RuntimeError, ValueError), match="JobAllocationGuard|契约|队列|job|stale|状态"):
        prepare_single_entry_dispatch(
            repository,
            candidate=candidate,
            resolve_job=lambda job_id: _authoritative_job(job_id),
            resolve_runner=lambda job: _runner(job.job_id),
        )

    assert _guard_rows(host) == before_guard
    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    current = repository.get_queue_entry_by_job("job-a")
    assert current is not None and (current.state, current.version) == (
        "waiting",
        candidate.version,
    )
    assert repository.list_job_gpu_allocations("job-a") == ()


def test_v3_concurrent_ack_replays_when_inner_current_already_dispatched(
    monkeypatch,
) -> None:
    """事务内已 dispatched 时并发 ack 走重放，不再发起队列更新。"""
    from backend.scheduler.services.scheduler_tick_v3 import acknowledge_single_entry_dispatch

    host, repository, intent = _prepared_intent()
    raw_allocating = repository._repository("QueueEntry").get(
        key=RecordKey(intent.entry_id),
    )
    assert raw_allocating is not None
    first = acknowledge_single_entry_dispatch(repository, intent=intent)
    original_call_data = host.gateway.call_data
    queue_gets = 0

    def stale_snapshot_call_data(repository_name: str, operation: str, request: object):
        """首次读取返回陈旧的 allocating 快照，之后返回真实记录。"""
        nonlocal queue_gets
        result = original_call_data(repository_name, operation, request)
        if repository_name == "QueueEntry" and operation == "get":
            queue_gets += 1
            if queue_gets == 1:
                return raw_allocating
        return result

    monkeypatch.setattr(host.gateway, "call_data", stale_snapshot_call_data)
    host.gateway.calls.clear()

    replay = acknowledge_single_entry_dispatch(repository, intent=intent)

    assert replay == replace(first, replayed=True)
    assert queue_gets == 2
    assert not [
        name for name, _args, _kwargs in host.gateway.calls
        if name == "data:QueueEntry:update"
    ]


@pytest.mark.parametrize("operation", ("claim", "ack", "no_runner"))
def test_v3_queue_write_rejects_changed_idempotency_key_and_rolls_back(
    operation: str,
    monkeypatch,
) -> None:
    """领取、确认与无 Runner 三条路径都拒绝被改写的幂等键并整体回滚。"""
    from backend.scheduler.services.scheduler_tick_v3 import (
        acknowledge_single_entry_dispatch,
        prepare_single_entry_dispatch,
    )

    host, repository, candidate = _waiting_dispatch_fixture()
    intent = None
    if operation == "ack":
        prepared = prepare_single_entry_dispatch(
            repository,
            candidate=candidate,
            resolve_job=lambda job_id: _authoritative_job(job_id),
            resolve_runner=lambda job: _runner(job.job_id),
        )
        intent = prepared.intent
        assert intent is not None
    before_entry = repository.get_queue_entry_by_job("job-a")
    before_allocations = repository.list_job_gpu_allocations("job-a")
    original_call_data = host.gateway.call_data

    def forged_key_call_data(repository_name: str, operation_name: str, request: object):
        """在队列更新响应上伪造幂等键，验证键变更被拒绝。"""
        result = original_call_data(repository_name, operation_name, request)
        if repository_name == "QueueEntry" and operation_name == "update":
            fields = dict(result.fields)
            fields["idempotency_key"] = "queue-entry:forged"
            return _forge_record(result, fields=fields)
        return result

    monkeypatch.setattr(host.gateway, "call_data", forged_key_call_data)

    with pytest.raises((RuntimeError, ValueError), match="idempotency|队列|更新结果|领取|ack"):
        if operation == "ack":
            acknowledge_single_entry_dispatch(repository, intent=intent)
        else:
            prepare_single_entry_dispatch(
                repository,
                candidate=candidate,
                resolve_job=lambda job_id: _authoritative_job(job_id),
                resolve_runner=(
                    (lambda _job: None)
                    if operation == "no_runner"
                    else (lambda job: _runner(job.job_id))
                ),
            )

    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    assert repository.get_queue_entry_by_job("job-a") == before_entry
    assert repository.list_job_gpu_allocations("job-a") == before_allocations


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("allocation_id", "bad\nallocation"),
        ("state", "released"),
    ),
)
def test_v3_ack_deeply_revalidates_tampered_nested_allocation_before_data_calls(
    field: str,
    value: object,
) -> None:
    """ack 深度复核嵌套分配对象，字段被篡改时不触达数据层。"""
    from backend.scheduler.services.scheduler_tick_v3 import acknowledge_single_entry_dispatch

    host, repository, intent = _prepared_intent()
    object.__setattr__(intent.allocations[0], field, value)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="allocation|state|不安全|无效"):
        acknowledge_single_entry_dispatch(repository, intent=intent)

    assert not [name for name, _args, _kwargs in host.gateway.calls if name.startswith("data:")]


@pytest.mark.parametrize("malformation", ("mutable_container", "non_exact_item"))
def test_v3_ack_rejects_post_construction_non_exact_allocation_shape_without_data_calls(
    malformation: str,
) -> None:
    """构造后被替换为可变容器或非精确类型时，ack 拒绝且不触达数据层。"""
    from backend.scheduler.services.scheduler_tick_v3 import acknowledge_single_entry_dispatch

    host, repository, intent = _prepared_intent()
    allocation = intent.allocations[0]
    if malformation == "mutable_container":
        object.__setattr__(intent, "allocations", [allocation])
    else:
        class AllocationLike:
            """字段齐全但不是分配 DTO 的鸭子类型替身。"""

            allocation_id = allocation.allocation_id
            gpu_device_id = allocation.gpu_device_id
            mig_slice_id = allocation.mig_slice_id
            state = allocation.state

        object.__setattr__(intent, "allocations", (AllocationLike(),))
    host.gateway.calls.clear()

    with pytest.raises((TypeError, ValueError), match="allocation|tuple|类型|无效"):
        acknowledge_single_entry_dispatch(repository, intent=intent)

    assert not [name for name, _args, _kwargs in host.gateway.calls if name.startswith("data:")]


def test_v3_ack_binds_safe_nested_allocation_identity_before_queue_update() -> None:
    """嵌套分配 ID 被篡改时在队列更新前即失败，条目保持不变。"""
    from backend.scheduler.services.scheduler_tick_v3 import acknowledge_single_entry_dispatch

    host, repository, intent = _prepared_intent()
    object.__setattr__(intent.allocations[0], "allocation_id", "allocation-forged")
    before_entry = repository.get_queue_entry_by_job("job-a")
    host.gateway.calls.clear()

    with pytest.raises((RuntimeError, ValueError), match="allocation|identity|匹配|ack"):
        acknowledge_single_entry_dispatch(repository, intent=intent)

    assert not [
        name for name, _args, _kwargs in host.gateway.calls
        if name == "data:QueueEntry:update"
    ]
    assert repository.get_queue_entry_by_job("job-a") == before_entry


def test_v3_ack_allows_reserved_intent_when_runner_already_activated_allocation() -> None:
    """Runner 已激活分配后，reserved 状态的意图仍可正常确认。"""
    from backend.scheduler.services.scheduler_tick_v3 import acknowledge_single_entry_dispatch

    _host, repository, intent = _prepared_intent()
    assert intent.allocations[0].state == "reserved"
    assert repository.activate_job_gpu_allocations("job-a") == 1
    assert repository.list_job_gpu_allocations("job-a")[0].state == "active"

    acknowledgement = acknowledge_single_entry_dispatch(repository, intent=intent)

    assert acknowledgement.state == "dispatched"
    assert acknowledgement.replayed is False


def test_v3_allocating_replay_does_not_replace_a_drifted_reservation() -> None:
    """预占已漂移（分配释放或设备变化）时重放判为陈旧候选，不替换原预占。"""
    from backend.scheduler.repositories import StaleSingleEntryDispatchCandidate
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch

    host, repository, waiting = _waiting_dispatch_fixture(device_count=2)
    prepared = prepare_single_entry_dispatch(
        repository,
        candidate=waiting,
        resolve_job=lambda job_id: _authoritative_job(job_id),
        resolve_runner=lambda job: _runner(job.job_id),
    )
    assert prepared.intent is not None
    allocating = repository.list_single_entry_dispatch_candidates(limit=1)[0]
    original_allocation = repository.list_job_gpu_allocations("job-a")[0]
    assert repository.release_job_gpu_allocations("job-a") == 1
    repository.set_gpu_device_state(original_allocation.gpu_device_id, state="offline")
    before_entry = repository.get_queue_entry_by_job("job-a")
    before_allocations = repository.list_job_gpu_allocations("job-a")
    host.gateway.calls.clear()

    with pytest.raises(StaleSingleEntryDispatchCandidate, match="replay|allocation|候选|变化"):
        prepare_single_entry_dispatch(
            repository,
            candidate=allocating,
            resolve_job=lambda job_id: _authoritative_job(job_id),
            resolve_runner=lambda job: _runner(job.job_id),
        )

    assert repository.get_queue_entry_by_job("job-a") == before_entry
    assert repository.list_job_gpu_allocations("job-a") == before_allocations
    assert not [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name in {"data:QueueEntry:update", "data:GpuAllocation:create"}
    ]


def test_v3_stale_waiting_candidate_is_not_masked_by_preselection_no_capacity() -> None:
    """陈旧等待候选不得被预选阶段的无容量分支掩盖，须报陈旧错误。"""
    from backend.scheduler.repositories import StaleSingleEntryDispatchCandidate
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch

    host, repository, stale_waiting = _waiting_dispatch_fixture(device_count=0)
    repository.claim_queue_entry(stale_waiting.id)
    before_entry = repository.get_queue_entry_by_job("job-a")
    host.gateway.calls.clear()

    with pytest.raises(StaleSingleEntryDispatchCandidate, match="stale|候选|状态|版本"):
        prepare_single_entry_dispatch(
            repository,
            candidate=stale_waiting,
            resolve_job=lambda job_id: _authoritative_job(job_id),
            resolve_runner=lambda job: _runner(job.job_id),
        )

    assert repository.get_queue_entry_by_job("job-a") == before_entry
    assert repository.list_job_gpu_allocations("job-a") == ()
    assert not [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name in {"data:QueueEntry:update", "data:GpuAllocation:create"}
    ]


def test_v3_claim_rejects_wrong_host_entry_key_before_updating_another_row(
    monkeypatch,
) -> None:
    """宿主返回错误条目主键时，领取在更新其他行之前被拒绝。"""
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch

    host, repository, candidate = _waiting_dispatch_fixture()
    other = repository.enqueue_queue_entry(job_id="job-b", priority=1)
    queue_repository = repository._repository("QueueEntry")
    target_raw = queue_repository.get(key=RecordKey(candidate.id))
    other_raw = queue_repository.get(key=RecordKey(other.id))
    assert target_raw is not None and other_raw is not None
    before_target = repository.get_queue_entry_by_job("job-a")
    before_other = repository.get_queue_entry_by_job("job-b")
    original_call_data = host.gateway.call_data

    def forged_entry_key_call_data(repository_name: str, operation: str, request: object):
        """把队列读写指向另一条记录的主键，验证条目身份校验。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name != "QueueEntry":
            return result
        if operation == "get":
            return RecordDTO(
                key=RecordKey(other.id),
                fields=dict(target_raw.fields),
                version=target_raw.version,
                relations={},
                created=False,
            )
        if operation == "update":
            fields = dict(target_raw.fields)
            for field_name in ("state", "attempts", "last_error", "state_changed_at", "version"):
                fields[field_name] = result.fields[field_name]
            return RecordDTO(
                key=RecordKey(other.id),
                fields=fields,
                version=result.version,
                relations={},
                created=False,
            )
        return result

    monkeypatch.setattr(host.gateway, "call_data", forged_entry_key_call_data)

    with pytest.raises((RuntimeError, ValueError), match="identity|entry|队列|dispatch|契约"):
        prepare_single_entry_dispatch(
            repository,
            candidate=candidate,
            resolve_job=lambda job_id: _authoritative_job(job_id),
            resolve_runner=lambda job: _runner(job.job_id),
        )

    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    assert repository.get_queue_entry_by_job("job-a") == before_target
    assert repository.get_queue_entry_by_job("job-b") == before_other
    assert repository.list_job_gpu_allocations("job-a") == ()


@pytest.mark.parametrize("drift", ("allocation_released", "device_version"))
def test_v3_allocating_replay_binds_pre_read_reservation_inside_job_guard(
    drift: str,
    monkeypatch,
) -> None:
    """守卫获取前发生的预读漂移被判为陈旧候选，不新建分配。"""
    from backend.scheduler.repositories import StaleSingleEntryDispatchCandidate
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch

    host, repository, waiting = _waiting_dispatch_fixture()
    first = prepare_single_entry_dispatch(
        repository,
        candidate=waiting,
        resolve_job=lambda job_id: _authoritative_job(job_id),
        resolve_runner=lambda job: _runner(job.job_id),
    )
    assert first.intent is not None
    allocating = repository.list_single_entry_dispatch_candidates(limit=1)[0]
    allocation = repository.list_job_gpu_allocations("job-a")[0]
    repository_type = type(repository)
    original_guard = repository_type._acquire_job_allocation_guard
    interleaved = False

    def drift_before_guard(self: object, transaction: object, job_id: str):
        """在获取守卫前注入一次分配漂移，验证守卫内的再校验。"""
        nonlocal interleaved
        if not interleaved:
            interleaved = True
            if drift == "allocation_released":
                row = next(
                    item
                    for item in host.gateway.declared_v3_models["GpuAllocation"].rows
                    if item["id"] == allocation.id
                )
                row["state"] = "released"
                row["released_at"] = datetime.now(timezone.utc)
                row["version"] += 1
            else:
                row = next(
                    item
                    for item in host.gateway.declared_v3_models["GpuDevice"].rows
                    if item["id"] == allocation.gpu_device_id
                )
                row["version"] += 1
        return original_guard(self, transaction, job_id)

    monkeypatch.setattr(repository_type, "_acquire_job_allocation_guard", drift_before_guard)
    host.gateway.calls.clear()

    with pytest.raises(StaleSingleEntryDispatchCandidate, match="replay|allocation|候选|设备|变化"):
        prepare_single_entry_dispatch(
            repository,
            candidate=allocating,
            resolve_job=lambda job_id: _authoritative_job(job_id),
            resolve_runner=lambda job: _runner(job.job_id),
        )

    assert interleaved is True
    assert not [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name == "data:GpuAllocation:create"
    ]


def test_v3_no_capacity_recheck_classifies_legal_ready_transition_as_stale() -> None:
    """容量复查发现合法的 ready 迁移时判为陈旧候选，不产生写入。"""
    from backend.scheduler.repositories import StaleSingleEntryDispatchCandidate
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch

    host, repository, waiting = _waiting_dispatch_fixture(device_count=0)
    row = next(
        item
        for item in host.gateway.declared_v3_models["QueueEntry"].rows
        if item["id"] == waiting.id
    )
    row["state"] = "ready"
    row["version"] += 1
    host.gateway.calls.clear()

    with pytest.raises(StaleSingleEntryDispatchCandidate, match="stale|候选|状态|版本"):
        prepare_single_entry_dispatch(
            repository,
            candidate=waiting,
            resolve_job=lambda job_id: _authoritative_job(job_id),
            resolve_runner=lambda job: _runner(job.job_id),
        )

    assert not [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name in {"data:QueueEntry:update", "data:GpuAllocation:create"}
    ]


@pytest.mark.parametrize("malformation", ("page_number", "records_list", "total_mismatch"))
def test_v3_allocating_replay_rejects_forged_guard_allocation_page_metadata(
    malformation: str,
    monkeypatch,
) -> None:
    """重放路径上被伪造的分配分页元数据触发契约违规，条目与分配保持不变。"""
    from backend.scheduler.repositories import SchedulerDataContractViolation
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch

    host, repository, waiting = _waiting_dispatch_fixture()
    first = prepare_single_entry_dispatch(
        repository,
        candidate=waiting,
        resolve_job=lambda job_id: _authoritative_job(job_id),
        resolve_runner=lambda job: _runner(job.job_id),
    )
    assert first.intent is not None
    allocating = repository.list_single_entry_dispatch_candidates(limit=1)[0]
    before_entry = repository.get_queue_entry_by_job("job-a")
    before_allocations = repository.list_job_gpu_allocations("job-a")
    original_call_data = host.gateway.call_data
    allocation_lists = 0

    def forged_guard_page(repository_name: str, operation: str, request: object):
        """在第二次加速器分配列表响应上注入畸形分页元数据。"""
        nonlocal allocation_lists
        result = original_call_data(repository_name, operation, request)
        if repository_name == "GpuAllocation" and operation == "list":
            allocation_lists += 1
            if allocation_lists == 2:
                if malformation == "page_number":
                    return _forge_page(result, page_number=2)
                if malformation == "records_list":
                    return _forge_page(result, records=list(result.records))
                return _forge_page(result, total=0)
        return result

    monkeypatch.setattr(host.gateway, "call_data", forged_guard_page)
    host.gateway.calls.clear()

    with pytest.raises(SchedulerDataContractViolation, match="replay|allocation|分页|Host|契约"):
        prepare_single_entry_dispatch(
            repository,
            candidate=allocating,
            resolve_job=lambda job_id: _authoritative_job(job_id),
            resolve_runner=lambda job: _runner(job.job_id),
        )

    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    assert repository.get_queue_entry_by_job("job-a") == before_entry
    assert repository.list_job_gpu_allocations("job-a") == before_allocations
