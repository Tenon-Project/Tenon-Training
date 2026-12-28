"""V3 outbox 发布器测试。

验证发布 claim 仅在外部发布成功后确认、失败释放 claim 并在达到
上限时置死信、确认崩溃经 claim 超时恢复后重发，以及死信重放仅
超管可用且重置计数与状态并写审计。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.plugin_sdk.data import CreateRecord, UpdateRecord
from src.plugin_sdk.testing import FakeHost
from src.plugin_sdk.testing.fake_host import FakeHostGateway


pytestmark = pytest.mark.unit
NOW = datetime(2026, 7, 17, 12, 0, tzinfo=timezone.utc)


class _ConfirmationFailureGateway(FakeHostGateway):
    """可注入故障的宿主网关桩：按需让一次 published 确认更新失败。"""

    fail_confirmation = False

    def call_data(self, repository: str, operation: str, request: object):
        if (
            self.fail_confirmation and repository == "JobOutboxEvent" and operation == "update"
            and isinstance(request.payload, UpdateRecord)
            and request.payload.changes.get("published") is True
        ):
            self.fail_confirmation = False
            raise RuntimeError("injected confirmation failure")
        return super().call_data(repository, operation, request)


def _host(gateway: FakeHostGateway | None = None) -> FakeHost:
    """构造声明 JobOutboxEvent 发布模型的 FakeHost。

    Args:
        gateway: 可选的自定义网关桩，缺省使用默认 FakeHostGateway。

    Returns:
        已声明带 claim 令牌/超时与死信字段的 JobOutboxEvent 模型的 FakeHost。
    """
    fields = {
        "id": "uuid", "aggregate_id": "uuid", "project_id": "uuid", "event_type": "str",
        "payload_json": "json", "published": "bool", "publish_claim_token": "str",
        "publish_claimed_at": "datetime", "published_at": "datetime", "failure_count": "int",
        "last_error": "str", "last_attempted_at": "datetime", "dead_lettered_at": "datetime",
        "created_at": "datetime", "version": "int", "idempotency_key": "str",
    }
    return FakeHost(plugin_id="training-core", gateway=gateway).declare_model(
        "JobOutboxEvent",
        fields=fields,
        operations=("get", "list", "create", "update"),
        readable_fields=tuple(field for field in fields if field not in {"id", "idempotency_key"}),
        writable_fields=(
            "aggregate_id", "project_id", "event_type", "payload_json", "published",
            "publish_claim_token", "publish_claimed_at", "published_at", "failure_count",
            "last_error", "last_attempted_at", "dead_lettered_at",
        ),
        filters={
            "published": ("eq",), "dead_lettered_at": ("is_null",),
            "publish_claim_token": ("eq",),
            "publish_claimed_at": ("is_null", "lt"),
        },
        ordering=("created_at", "id"),
        version_field="version", idempotency_field="idempotency_key",
        auto_now_add_fields=("created_at",),
    )


def _event(host: FakeHost, *, key: str = "event-1"):
    """创建一条未发布的 training.job.submitted outbox 事件。

    Args:
        host: FakeHost 实例。
        key: 幂等键，缺省 event-1。

    Returns:
        创建出的 JobOutboxEvent 记录对象。
    """
    return host.context().data.repository("JobOutboxEvent").create(CreateRecord({
        "aggregate_id": "11111111-1111-1111-1111-111111111111",
        "project_id": "22222222-2222-2222-2222-222222222222",
        "event_type": "training.job.submitted", "payload_json": {"job_id": "job-1"},
        "published": False, "publish_claim_token": "", "publish_claimed_at": None,
        "published_at": None, "failure_count": 0, "last_error": "",
        "last_attempted_at": None, "dead_lettered_at": None,
    }), idempotency_key=key)


def _service(host: FakeHost, published: list, *, clock, consume=lambda _event: None):
    """构造 OutboxPublisherV3Service 并注入发布/时钟/消费依赖桩。

    Args:
        host: FakeHost 实例，提供数据上下文。
        published: 收集 (event_type, payload) 发布调用的列表。
        clock: 返回当前时间的时钟函数。
        consume: 消费回调桩，缺省空操作。

    Returns:
        注入依赖桩后的 OutboxPublisherV3Service 实例。
    """
    from backend.services.outbox_publisher_v3 import (
        OutboxPublisherDependencies,
        OutboxPublisherV3Service,
    )

    token_counter = iter(range(100))
    return OutboxPublisherV3Service(host.context().data, OutboxPublisherDependencies(
        publish=lambda event_type, payload: published.append((event_type, dict(payload))),
        consume=consume,
        now=clock,
        token=lambda event_id, version: f"{event_id}:{version}:{next(token_counter)}".encode().hex()[:64].ljust(64, "0"),
        audit_replay=lambda _actor, _event: None,
        monotonic=lambda: 1.0,
    ))


def test_v3_outbox_marks_published_only_after_external_publish() -> None:
    """验证 published 标记仅在外部发布成功后写入（发布时仍持有 claim）。"""
    host = _host()
    _event(host)
    observed_claim_state = []
    published = []

    def publish(event_type, payload):
        row = host.gateway.declared_v3_models["JobOutboxEvent"].rows[0]
        observed_claim_state.append((row["published"], bool(row["publish_claim_token"])))
        published.append((event_type, dict(payload)))

    from backend.services.outbox_publisher_v3 import OutboxPublisherDependencies, OutboxPublisherV3Service
    service = OutboxPublisherV3Service(host.context().data, OutboxPublisherDependencies(
        publish=publish, consume=lambda _event: None, now=lambda: NOW,
        token=lambda _event_id, _version: "a" * 64, monotonic=lambda: 1.0,
        audit_replay=lambda _actor, _event: None,
    ))
    result = service.drain()

    assert result == {
        "processed_count": 1, "published_count": 1,
        "failed_count": 0, "dead_lettered_count": 0,
    }
    assert observed_claim_state == [(False, True)]
    row = host.gateway.declared_v3_models["JobOutboxEvent"].rows[0]
    assert row["published"] is True and row["publish_claim_token"] == ""


def test_v3_outbox_failure_releases_claim_and_dead_letters_at_limit() -> None:
    """验证发布失败释放 claim，累计失败达上限后置死信时间戳。"""
    host = _host()
    _event(host)
    calls = []
    from backend.services.outbox_publisher_v3 import OutboxPublisherDependencies, OutboxPublisherV3Service
    service = OutboxPublisherV3Service(host.context().data, OutboxPublisherDependencies(
        publish=lambda _event_type, _payload: calls.append(1) or (_ for _ in ()).throw(RuntimeError("down")),
        consume=lambda _event: None, now=lambda: NOW,
        token=lambda _event_id, version: str(version).zfill(64), monotonic=lambda: 1.0,
        audit_replay=lambda _actor, _event: None,
    ))

    first = service.drain(max_attempts=2)
    second = service.drain(max_attempts=2)
    assert first["failed_count"] == 1 and first["dead_lettered_count"] == 0
    assert second["failed_count"] == 1 and second["dead_lettered_count"] == 1
    row = host.gateway.declared_v3_models["JobOutboxEvent"].rows[0]
    assert row["published"] is False and row["publish_claim_token"] == ""
    assert row["dead_lettered_at"] == NOW and len(calls) == 2


def test_v3_outbox_confirmation_crash_is_recovered_after_claim_timeout() -> None:
    """验证确认更新崩溃后 claim 超时接管，恢复重发且不产生重复可见发布。"""
    gateway = _ConfirmationFailureGateway(plugin_id="training-core")
    host = _host(gateway)
    _event(host)
    current = [NOW]
    published = []
    service = _service(host, published, clock=lambda: current[0])
    gateway.fail_confirmation = True

    with pytest.raises(RuntimeError, match="confirmation"):
        service.drain(claim_timeout_seconds=120)
    row = host.gateway.declared_v3_models["JobOutboxEvent"].rows[0]
    assert row["published"] is False and row["publish_claim_token"]

    current[0] = NOW + timedelta(seconds=121)
    recovered = service.drain(claim_timeout_seconds=120)
    assert recovered["published_count"] == 1
    assert len(published) == 2
    assert row["published"] is True and row["publish_claim_token"] == ""


def test_v3_outbox_dead_letter_replay_requires_superuser_and_resets_state() -> None:
    """验证死信重放仅超管可用，重置失败计数与死信状态并写审计。"""
    from backend.dtos import ActorContext
    from backend.exceptions import Forbidden
    from backend.services.outbox_publisher_v3 import (
        OutboxPublisherDependencies,
        OutboxPublisherV3Service,
    )

    host = _host()
    event = _event(host)
    row = host.gateway.declared_v3_models["JobOutboxEvent"].rows[0]
    row.update({"failure_count": 5, "last_error": "down", "dead_lettered_at": NOW})
    audits = []
    service = OutboxPublisherV3Service(host.context().data, OutboxPublisherDependencies(
        publish=lambda _event_type, _payload: None, consume=lambda _event: None,
        now=lambda: NOW, token=lambda _event_id, _version: "a" * 64,
        audit_replay=lambda actor, replayed: audits.append((actor.user_id, replayed.id)),
        monotonic=lambda: 1.0,
    ))

    with pytest.raises(Forbidden):
        service.replay_dead_letter(ActorContext(user_id=7), event.key.id)
    replayed = service.replay_dead_letter(
        ActorContext(user_id=1, is_superuser=True), event.key.id,
    )
    assert replayed.failure_count == 0 and replayed.dead_lettered_at is None
    assert replayed.last_error == "" and audits == [(1, str(event.key.id))]
