"""V3 outbox 死信扫描器测试。

验证扫描按 TTL 过滤、按时序排序、有界批量发布死信检测事件、
单事件发布失败计数不中断其余事件、live 门面结果信封与未知字段
拒绝，以及越界参数的校验拒绝。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit
_NOW = datetime(2026, 7, 17, 4, 0, tzinfo=timezone.utc)


def _host() -> FakeHost:
    """构造声明 JobOutboxEvent 扫描模型的 FakeHost。

    Returns:
        已声明 JobOutboxEvent（支持 published 与 created_at 过滤）的 FakeHost。
    """
    return FakeHost(plugin_id="training-core").declare_model(
        "JobOutboxEvent",
        fields={
            "id": "str",
            "aggregate_id": "str",
            "project_id": "str",
            "event_type": "str",
            "published": "bool",
            "created_at": "datetime",
        },
        operations=("list", "create"),
        readable_fields=(
            "aggregate_id", "project_id", "event_type", "published", "created_at",
        ),
        writable_fields=(
            "aggregate_id", "project_id", "event_type", "published", "created_at",
        ),
        filters={"published": ("eq",), "created_at": ("lt",)},
        ordering=("created_at", "id"),
    )


def _create(host: FakeHost, *, key: str, age_seconds: int, published: bool = False):
    """创建指定年龄与发布状态的 outbox 事件行。

    Args:
        host: FakeHost 实例。
        key: 幂等键标识（聚合 ID 派生自它）。
        age_seconds: 事件年龄（秒），创建时间 = NOW - age_seconds。
        published: 是否已发布，缺省 False。

    Returns:
        创建出的 JobOutboxEvent 记录对象。
    """
    return host.context().data.repository("JobOutboxEvent").create(
        CreateRecord({
            "aggregate_id": f"job-{key}",
            "project_id": "project-a",
            "event_type": "training.job.state_changed",
            "published": published,
            "created_at": _NOW - timedelta(seconds=age_seconds),
        }),
        idempotency_key=f"outbox-{key}",
    )


def test_v3_outbox_scanner_filters_orders_and_publishes_bounded_events():
    """验证扫描按 TTL 与发布状态过滤、按创建时序排序且有界发布死信事件。"""
    from backend.services.outbox_dead_letter_v3 import OutboxDeadLetterV3Scanner

    host = _host()
    older = _create(host, key="older", age_seconds=900)
    newer = _create(host, key="newer", age_seconds=700)
    _create(host, key="recent", age_seconds=100)
    _create(host, key="published", age_seconds=1000, published=True)
    published: list[tuple[str, dict[str, object]]] = []

    result = OutboxDeadLetterV3Scanner(
        host.context().data,
        lambda name, payload: published.append((name, dict(payload))),
    ).scan(now=_NOW, ttl_seconds=600, limit=2)

    assert result.scanned_count == 2
    assert result.error_count == 0
    assert [event.event_id for event in result.events] == [str(older.key.id), str(newer.key.id)]
    assert [item[0] for item in published] == [
        "core.outbox.dead_letter_detected",
        "core.outbox.dead_letter_detected",
    ]
    assert published[0][1]["age_seconds"] == 900


def test_v3_outbox_scanner_counts_publish_failure_without_aborting_other_events():
    """验证单事件发布失败计入 error_count 且不中断其余事件发布。"""
    from backend.services.outbox_dead_letter_v3 import OutboxDeadLetterV3Scanner

    host = _host()
    first = _create(host, key="first", age_seconds=900)
    second = _create(host, key="second", age_seconds=800)
    published: list[str] = []

    def publish(_name, payload):
        if payload["event_id"] == str(first.key.id):
            raise RuntimeError("event bus unavailable")
        published.append(payload["event_id"])

    result = OutboxDeadLetterV3Scanner(host.context().data, publish).scan(
        now=_NOW, ttl_seconds=600, limit=2,
    )

    assert result.scanned_count == 2
    assert result.error_count == 1
    assert published == [str(second.key.id)]


def test_v3_outbox_live_facade_preserves_result_envelope_and_rejects_unknown_fields():
    """验证 live 门面保留结果信封结构并拒绝未知参数字段。"""
    from backend.services.outbox_dead_letter_scanner import scan_outbox_dead_letters

    host = _host()
    _create(host, key="stuck", age_seconds=900)
    events = []

    result = scan_outbox_dead_letters(
        host.context().data,
        {"limit": 3, "ttl_seconds": 600},
        publish_event=lambda name, payload: events.append((name, payload)),
        now=_NOW,
    )

    assert result == {"scanned_count": 1, "error_count": 0}
    assert len(events) == 1
    with pytest.raises(ValueError, match="字段无效"):
        scan_outbox_dead_letters(
            host.context().data,
            {"limit": 3, "unknown": True},
            publish_event=lambda *_args: None,
            now=_NOW,
        )


@pytest.mark.parametrize(
    ("ttl_seconds", "limit"),
    ((59, 10), (604801, 10), (600, 0), (600, 501), (True, 10)),
)
def test_v3_outbox_scanner_rejects_unbounded_requests(ttl_seconds, limit):
    """验证 TTL 与 limit 越界、非法类型均被拒绝（防无界扫描）。"""
    from backend.services.outbox_dead_letter_v3 import OutboxDeadLetterV3Scanner

    scanner = OutboxDeadLetterV3Scanner(_host().context().data, lambda *_args: None)
    with pytest.raises(ValueError):
        scanner.scan(now=_NOW, ttl_seconds=ttl_seconds, limit=limit)
