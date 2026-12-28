"""队列等待告警回归：超时判定、分页边界、意图脱敏与配置校验。"""
from __future__ import annotations

import importlib
import json
from dataclasses import replace
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit


def _host() -> FakeHost:
    """构造声明 QueueEntry 模型与排序过滤能力的测试宿主。"""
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
            "job_id",
            "priority",
            "submitted_at",
            "state",
            "attempts",
            "last_error",
            "state_changed_at",
            "gang_id",
            "version",
            "idempotency_key",
        ),
        writable_fields=(
            "job_id",
            "priority",
            "submitted_at",
            "state",
            "attempts",
            "last_error",
            "state_changed_at",
            "gang_id",
        ),
        filters={
            "job_id": ("eq",),
            "state": ("eq", "in"),
            "submitted_at": ("lte",),
            "state_changed_at": ("lte", "is_null"),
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
    state_changed_at: datetime | None,
    state: str = "waiting",
    priority: int = 0,
    attempts: int = 0,
    last_error: str = "",
) -> None:
    """按幂等键写入一条队列条目。"""
    host.context().data.repository("QueueEntry").create(
        CreateRecord({
            "job_id": job_id,
            "priority": priority,
            "submitted_at": submitted_at,
            "state": state,
            "attempts": attempts,
            "last_error": last_error,
            "state_changed_at": state_changed_at,
            "gang_id": None,
        }),
        idempotency_key=f"queue:{job_id}",
    )


def test_v3_repository_queries_only_overdue_rows_with_declared_predicate() -> None:
    """超时查询只命中声明的谓词，按优先级、提交时间与主键稳定排序。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    now = datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc)
    cutoff = now - timedelta(hours=1)
    host = _host()
    _create_entry(
        host,
        job_id="old-null",
        submitted_at=cutoff - timedelta(seconds=3),
        state_changed_at=None,
        priority=5,
    )
    _create_entry(
        host,
        job_id="old-state",
        submitted_at=cutoff - timedelta(seconds=2),
        state_changed_at=cutoff,
        priority=10,
    )
    _create_entry(
        host,
        job_id="recent-submit",
        submitted_at=cutoff + timedelta(seconds=1),
        state_changed_at=None,
        priority=100,
    )
    _create_entry(
        host,
        job_id="recent-state",
        submitted_at=cutoff - timedelta(seconds=4),
        state_changed_at=cutoff + timedelta(seconds=1),
        priority=100,
    )
    _create_entry(
        host,
        job_id="allocating",
        submitted_at=cutoff - timedelta(seconds=1),
        state_changed_at=None,
        state="allocating",
        priority=20,
    )
    _create_entry(
        host,
        job_id="exact-null",
        submitted_at=cutoff,
        state_changed_at=None,
        priority=8,
    )
    _create_entry(
        host,
        job_id="exact-state",
        submitted_at=cutoff,
        state_changed_at=cutoff,
        priority=7,
    )
    for job_id in ("tie-a", "tie-b"):
        _create_entry(
            host,
            job_id=job_id,
            submitted_at=cutoff - timedelta(seconds=1),
            state_changed_at=None,
            priority=6,
        )

    repository = SchedulerDataRepository(host.context().data)

    waiting = repository.list_overdue_queue_entries(cutoff=cutoff)
    including_allocating = repository.list_overdue_queue_entries(
        cutoff=cutoff,
        include_allocating=True,
    )

    assert tuple(row.job_id for row in waiting[:3]) == (
        "old-state",
        "exact-null",
        "exact-state",
    )
    assert waiting[-1].job_id == "old-null"
    tied = tuple(row for row in waiting if row.job_id in {"tie-a", "tie-b"})
    assert tuple(row.id for row in tied) == tuple(sorted(row.id for row in tied))
    assert including_allocating[0].job_id == "allocating"
    assert tuple(row.job_id for row in including_allocating[1:]) == tuple(
        row.job_id for row in waiting
    )
    assert waiting[0].state_changed_at == cutoff
    assert waiting[1].state_changed_at is None


def test_v3_queue_alert_service_exposes_frozen_use_case_contract() -> None:
    """告警服务模块导出约定的用例契约名称。"""
    module = importlib.import_module("backend.scheduler.services.queue_alerts_v3")

    assert {
        "QueueJobIdentity",
        "QueueWaitAlertConfig",
        "QueueWaitAlertIntent",
        "QueueWaitAlertScanResult",
        "scan_queue_wait_alerts",
    } <= set(dir(module))


def test_v3_repository_uses_one_bounded_query_and_rejects_multi_page_alert_scan() -> None:
    """超时查询只发一次受限分页请求，超出单页上限的入参被拒绝。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    cutoff = datetime(2026, 7, 15, 7, 0, tzinfo=timezone.utc)
    host = _host()
    for index in range(505):
        _create_entry(
            host,
            job_id=f"job-{index:04d}",
            submitted_at=cutoff - timedelta(seconds=505 - index),
            state_changed_at=None,
            priority=10,
        )
    host.gateway.calls.clear()

    repository = SchedulerDataRepository(host.context().data)
    rows = repository.list_overdue_queue_entries(
        cutoff=cutoff,
        limit=500,
    )

    assert tuple(row.job_id for row in rows[:2]) == ("job-0000", "job-0001")
    assert rows[-1].job_id == "job-0499"
    queries = [
        args[0]
        for operation, args, _kwargs in host.gateway.calls
        if operation == "data:QueueEntry:list"
    ]
    assert [query.page for query in queries] == [1]
    assert [query.page_size for query in queries] == [500]
    with pytest.raises(ValueError, match="1 到 500"):
        repository.list_overdue_queue_entries(cutoff=cutoff, limit=501)


def test_v3_shared_static_offset_pagination_keeps_fixed_page_width() -> None:
    """只证明静态数据分页无重漏；不代表并发插入/删除时存在快照。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    cutoff = datetime(2026, 7, 15, 7, 0, tzinfo=timezone.utc)
    host = _host()
    for index in range(505):
        _create_entry(
            host,
            job_id=f"job-{index:04d}",
            submitted_at=cutoff - timedelta(seconds=505 - index),
            state_changed_at=None,
            priority=10,
        )
    host.gateway.calls.clear()

    rows = SchedulerDataRepository(host.context().data).list_queue_entries(
        states=("waiting",),
        limit=503,
    )

    assert len(rows) == 503
    assert len({row.id for row in rows}) == 503
    assert rows[0].job_id == "job-0000"
    assert rows[-1].job_id == "job-0502"
    queries = [
        args[0]
        for operation, args, _kwargs in host.gateway.calls
        if operation == "data:QueueEntry:list"
    ]
    assert [query.page for query in queries] == [1, 2]
    assert [query.page_size for query in queries] == [500, 500]


@pytest.mark.parametrize("limit", ("500", 500.0, True, 501))
def test_v3_repository_rejects_non_exact_or_multi_page_alert_limit(limit: object) -> None:
    """告警扫描上限拒绝非精确整数与多页取值。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    with pytest.raises(ValueError, match="1 到 500"):
        SchedulerDataRepository(_host().context().data).list_overdue_queue_entries(
            cutoff=datetime(2026, 7, 15, 7, 0, tzinfo=timezone.utc),
            limit=limit,
        )


def test_v3_queue_alert_builds_exact_frozen_intent_without_side_effects() -> None:
    """扫描产出字段完整且不可变的告警意图，载荷字典不可就地修改。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.queue_alerts_v3 import (
        EVENT_QUEUE_WAIT_OVERDUE,
        QueueJobIdentity,
        QueueWaitAlertConfig,
        scan_queue_wait_alerts,
    )

    now = datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc)
    submitted_at = now - timedelta(seconds=3_601)
    state_changed_at = now - timedelta(seconds=3_600)
    host = _host()
    _create_entry(
        host,
        job_id="job-a",
        submitted_at=submitted_at,
        state_changed_at=state_changed_at,
        priority=7,
        attempts=2,
        last_error="runner unavailable",
    )

    result = scan_queue_wait_alerts(
        SchedulerDataRepository(host.context().data),
        now=now,
        config=QueueWaitAlertConfig(wait_threshold_seconds=3_600),
        resolve_job_identity=lambda job_id: QueueJobIdentity(
            project_id="project-a",
            job_id=job_id,
        ),
    )

    assert result.scanned_entries == 1
    assert result.alert_intents == 1
    assert result.skipped_entries == 0
    assert len(result.intents) == 1
    intent = result.intents[0]
    assert intent.event_name == EVENT_QUEUE_WAIT_OVERDUE
    assert dict(intent.payload) == {
        "project_id": "project-a",
        "job_id": "job-a",
        "queue_entry_id": intent.queue_entry_id,
        "queue_state": "waiting",
        "priority": 7,
        "attempts": 2,
        "submitted_at": submitted_at.isoformat(),
        "state_changed_at": state_changed_at.isoformat(),
        "wait_seconds": 3_601,
        "threshold_seconds": 3_600,
        "last_error": "runner unavailable",
    }
    with pytest.raises(FrozenInstanceError):
        intent.priority = 8  # type: ignore[misc]
    with pytest.raises(TypeError):
        intent.payload["last_error"] = "mutated"  # type: ignore[index]
    with pytest.raises(FrozenInstanceError):
        result.scanned_entries = 2  # type: ignore[misc]


def test_v3_queue_alert_filters_recent_rows_and_respects_allocating_switch() -> None:
    """未超时的条目被过滤，allocating 状态仅在显式开关下纳入告警。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.queue_alerts_v3 import (
        QueueJobIdentity,
        QueueWaitAlertConfig,
        scan_queue_wait_alerts,
    )

    now = datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc)
    cutoff = now - timedelta(hours=1)
    host = _host()
    _create_entry(
        host,
        job_id="recent-submit",
        submitted_at=cutoff + timedelta(seconds=1),
        state_changed_at=None,
    )
    _create_entry(
        host,
        job_id="recent-state",
        submitted_at=cutoff - timedelta(seconds=1),
        state_changed_at=cutoff + timedelta(seconds=1),
    )
    _create_entry(
        host,
        job_id="old-null",
        submitted_at=cutoff - timedelta(seconds=2),
        state_changed_at=None,
    )
    _create_entry(
        host,
        job_id="old-allocating",
        submitted_at=cutoff - timedelta(seconds=3),
        state_changed_at=None,
        state="allocating",
    )
    repository = SchedulerDataRepository(host.context().data)

    def resolve(job_id: str) -> QueueJobIdentity:
        """把任意作业解析为固定项目下的队列身份。"""
        return QueueJobIdentity(project_id="project-a", job_id=job_id)

    waiting = scan_queue_wait_alerts(
        repository,
        now=now,
        config=QueueWaitAlertConfig(wait_threshold_seconds=3_600),
        resolve_job_identity=resolve,
    )
    with_allocating = scan_queue_wait_alerts(
        repository,
        now=now,
        config=QueueWaitAlertConfig(
            wait_threshold_seconds=3_600,
            include_allocating=True,
        ),
        resolve_job_identity=resolve,
    )

    assert tuple(intent.job_id for intent in waiting.intents) == ("old-null",)
    assert tuple(intent.job_id for intent in with_allocating.intents) == (
        "old-allocating",
        "old-null",
    )


def test_v3_queue_alert_skips_bad_resolvers_and_continues_in_priority_order() -> None:
    """归属异常、缺失、类型不符与解析报错的条目被跳过，其余照常告警。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.queue_alerts_v3 import (
        QueueJobIdentity,
        QueueWaitAlertConfig,
        scan_queue_wait_alerts,
    )

    now = datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc)
    host = _host()
    for priority, job_id in enumerate(
        ("good", "mismatch", "missing", "mapping", "error"),
        start=1,
    ):
        _create_entry(
            host,
            job_id=job_id,
            submitted_at=now - timedelta(hours=2),
            state_changed_at=None,
            priority=priority,
        )

    def resolve(job_id: str) -> QueueJobIdentity | None:
        """按作业名分别返回正常身份、None、字典或抛异常。"""
        if job_id == "error":
            raise RuntimeError("training-core unavailable")
        if job_id == "missing":
            return None
        if job_id == "mapping":
            return {"project_id": "project-a", "job_id": job_id}  # type: ignore[return-value]
        if job_id == "mismatch":
            return QueueJobIdentity(project_id="project-a", job_id="another-job")
        return QueueJobIdentity(project_id="project-a", job_id=job_id)

    result = scan_queue_wait_alerts(
        SchedulerDataRepository(host.context().data),
        now=now,
        config=QueueWaitAlertConfig(wait_threshold_seconds=3_600, limit=5),
        resolve_job_identity=resolve,
    )

    assert result.scanned_entries == 5
    assert result.skipped_entries == 4
    assert result.alert_intents == 1
    assert tuple(intent.job_id for intent in result.intents) == ("good",)


def test_v3_queue_alert_sanitizes_redacts_and_bounds_historical_error_payload() -> None:
    """历史错误文本被清洗控制字符、脱敏凭据并限制在载荷字节上限内。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services import queue_alerts_v3

    now = datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc)
    raw_error = (
        "Bearer supersecret123\r\nx-api-key=topsecret\x00\x01\x1f\x7f"
        + "多字节🙂" * 1_000
    )
    host = _host()
    _create_entry(
        host,
        job_id="job-sensitive",
        submitted_at=now - timedelta(hours=2),
        state_changed_at=None,
        last_error=raw_error,
    )

    result = queue_alerts_v3.scan_queue_wait_alerts(
        SchedulerDataRepository(host.context().data),
        now=now,
        config=queue_alerts_v3.QueueWaitAlertConfig(),
        resolve_job_identity=lambda job_id: queue_alerts_v3.QueueJobIdentity(
            project_id="project-a",
            job_id=job_id,
        ),
    )

    intent = result.intents[0]
    assert len(intent.last_error) == 1_000
    assert not any(ord(character) < 32 or ord(character) == 127 for character in intent.last_error)
    assert "supersecret123" not in intent.last_error
    assert "topsecret" not in intent.last_error
    assert "Bearer [redacted]" in intent.last_error
    assert "x-api-key [redacted]" in intent.last_error
    serialized = json.dumps(
        dict(intent.payload),
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    assert len(serialized) <= queue_alerts_v3.MAX_QUEUE_WAIT_ALERT_PAYLOAD_BYTES
    assert len(serialized) > len(serialized.decode("utf-8"))


def test_v3_queue_alert_intent_rejects_unsafe_direct_last_error_construction() -> None:
    """直接构造意图时超长、含控制字符或未脱敏的错误文本被拒绝。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services import queue_alerts_v3

    now = datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc)
    host = _host()
    _create_entry(
        host,
        job_id="job-safe",
        submitted_at=now - timedelta(hours=2),
        state_changed_at=None,
        last_error="safe",
    )
    intent = queue_alerts_v3.scan_queue_wait_alerts(
        SchedulerDataRepository(host.context().data),
        now=now,
        config=queue_alerts_v3.QueueWaitAlertConfig(),
        resolve_job_identity=lambda job_id: queue_alerts_v3.QueueJobIdentity(
            project_id="project-a",
            job_id=job_id,
        ),
    ).intents[0]

    with pytest.raises(ValueError, match="last_error"):
        replace(intent, last_error="x" * 1_001)
    with pytest.raises(ValueError, match="last_error"):
        replace(intent, last_error="line\r\nbreak\x00\x7f")
    with pytest.raises(ValueError, match="last_error"):
        replace(intent, last_error="Bearer directly-constructed-secret")

    unsafe_identities = (
        " leading",
        "trailing ",
        "internal space",
        "unicode\u2003space",
        "ascii\x00control",
        "ascii\x1fcontrol",
        "ascii\x7fcontrol",
        "x" * 129,
    )
    for field_name in ("project_id", "job_id", "queue_entry_id"):
        for unsafe_identity in unsafe_identities:
            with pytest.raises(ValueError, match=field_name):
                replace(intent, **{field_name: unsafe_identity})


@pytest.mark.parametrize(
    "kwargs",
    (
        {"wait_threshold_seconds": True},
        {"wait_threshold_seconds": 59},
        {"wait_threshold_seconds": 604_801},
        {"wait_threshold_seconds": 3_600, "include_allocating": "yes"},
        {"wait_threshold_seconds": 3_600, "limit": 0},
        {"wait_threshold_seconds": 3_600, "limit": 501},
        {"wait_threshold_seconds": 3_600, "limit": 2_001},
    ),
)
def test_v3_queue_alert_rejects_invalid_config(kwargs: dict[str, object]) -> None:
    """告警配置的阈值、开关与扫描上限拒绝非法取值。"""
    from backend.scheduler.services.queue_alerts_v3 import QueueWaitAlertConfig

    with pytest.raises(ValueError):
        QueueWaitAlertConfig(**kwargs)


@pytest.mark.parametrize(
    ("project_id", "job_id"),
    (
        ("", "job-a"),
        ("project-a", ""),
        (True, "job-a"),
        ("project-a", None),
        ("project other", "job-a"),
        ("project\u2003other", "job-a"),
        ("project\x00other", "job-a"),
        ("project-a", "job\tother"),
        ("x" * 129, "job-a"),
        ("project-a", "x" * 129),
    ),
)
def test_v3_queue_alert_rejects_invalid_identity(project_id: object, job_id: object) -> None:
    """队列作业身份拒绝空值、非字符串与含空白控制字符的标识。"""
    from backend.scheduler.services.queue_alerts_v3 import QueueJobIdentity

    with pytest.raises(ValueError):
        QueueJobIdentity(project_id=project_id, job_id=job_id)


def test_v3_queue_alert_rejects_naive_now_and_non_contract_identity() -> None:
    """扫描拒绝无时区的 now 与非契约类型的配置对象。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.queue_alerts_v3 import QueueWaitAlertConfig, scan_queue_wait_alerts

    repository = SchedulerDataRepository(_host().context().data)
    config = QueueWaitAlertConfig(wait_threshold_seconds=3_600)
    with pytest.raises(ValueError, match="now"):
        scan_queue_wait_alerts(
            repository,
            now=datetime(2026, 7, 15, 8, 0),
            config=config,
            resolve_job_identity=lambda _job_id: None,
        )
    with pytest.raises(TypeError, match="config"):
        scan_queue_wait_alerts(
            repository,
            now=datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc),
            config=object(),
            resolve_job_identity=lambda _job_id: None,
        )


def test_v3_queue_alert_source_has_no_host_or_orm_escape_hatch() -> None:
    """仓储与告警服务源码不含宿主、ORM 逃逸或动态属性调用。"""
    from backend.scheduler import repositories
    from backend.scheduler.services import queue_alerts_v3

    forbidden = (
        "from django",
        "import django",
        "src.plugin_sdk.database",
        "._models",
        "apps.",
    )
    for module in (repositories, queue_alerts_v3):
        source = open(module.__file__, encoding="utf-8").read()
        assert all(token not in source for token in forbidden)
    service_source = open(queue_alerts_v3.__file__, encoding="utf-8").read()
    assert "getattr(" not in service_source
    assert "setattr(" not in service_source
    assert "publish_event" not in service_source
    assert "call_plugin_api" not in service_source
    assert ".transaction(" not in service_source
