"""V3 通知投递服务测试。

验证投递 claim 的缓存丢失重放幂等（用户可见效果一次）、按事件/
接收者/通道作用域隔离、payload 篡改冲突先于效果拒绝、不确定效果
经宿主幂等重试（错误脱敏）、消息发送先于事务提交的顺序，以及
claim 模型作为持久事实的声明契约。
"""
from __future__ import annotations

import uuid

import pytest

from src.plugin_sdk.data import DataFilter, DataQuery
from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit


def _host() -> FakeHost:
    """构造声明通知投递 claim 模型的 FakeHost。

    Returns:
        已声明 TrainingNotificationDeliveryClaim（含幂等键与版本字段、
        默认 pending 状态）的 FakeHost。
    """
    return FakeHost(plugin_id="training-core").declare_model(
        "TrainingNotificationDeliveryClaim",
        fields={
            "id": "uuid",
            "project_id": "str",
            "event_key": "str",
            "channel": "str",
            "recipient_key": "str",
            "event_type": "str",
            "entity_id": "str",
            "payload_digest": "str",
            "state": "str",
            "attempt_count": "int",
            "last_error_code": "str",
            "idempotency_key": "str",
            "claimed_at": "datetime",
            "delivered_at": "datetime",
            "updated_at": "datetime",
            "version": "int",
        },
        operations=("list", "create", "update"),
        readable_fields=(
            "project_id",
            "event_key",
            "channel",
            "recipient_key",
            "event_type",
            "entity_id",
            "payload_digest",
            "state",
            "attempt_count",
            "last_error_code",
            "idempotency_key",
            "claimed_at",
            "delivered_at",
            "updated_at",
        ),
        writable_fields=(
            "project_id",
            "event_key",
            "channel",
            "recipient_key",
            "event_type",
            "entity_id",
            "payload_digest",
            "state",
            "attempt_count",
            "last_error_code",
            "delivered_at",
        ),
        filters={
            "project_id": ("eq",),
            "event_key": ("eq",),
            "idempotency_key": ("eq",),
        },
        ordering=("claimed_at", "id"),
        version_field="version",
        idempotency_field="idempotency_key",
        defaults={
            "state": "pending",
            "attempt_count": 0,
            "last_error_code": "",
            "delivered_at": None,
            "version": 0,
        },
        auto_now_add_fields=("claimed_at",),
        auto_now_fields=("updated_at",),
    )


def _intent(*, event_key: str = "event-0001", channel: str = "site", recipient_key: str = "7"):
    """构造投递意图（job.failed 站内信）。

    Args:
        event_key: 事件键，缺省 event-0001。
        channel: 投递通道，缺省 site。
        recipient_key: 接收者键，缺省 "7"。

    Returns:
        含固定项目、事件类型与中文文案的 NotificationDeliveryIntent。
    """
    from backend.services.notification_delivery_v3 import NotificationDeliveryIntent

    return NotificationDeliveryIntent(
        project_id=str(uuid.UUID("11111111-1111-4111-8111-111111111111")),
        event_key=event_key,
        channel=channel,
        recipient_key=recipient_key,
        event_type="job.failed",
        entity_id="job-0001",
        title="训练任务失败",
        content="任务已失败，请检查日志。",
        level="error",
    )


def _claims(host: FakeHost):
    """查询测试项目的全部投递 claim 记录。

    Args:
        host: FakeHost 实例。

    Returns:
        该项目下投递 claim 的记录列表。
    """
    return host.context().data.repository("TrainingNotificationDeliveryClaim").list(
        DataQuery(
            filters=(
                DataFilter(
                    "project_id",
                    "eq",
                    "11111111-1111-4111-8111-111111111111",
                ),
            ),
            page=1,
            page_size=100,
        )
    ).records


def test_v3_notification_replay_after_cache_loss_has_one_user_visible_effect():
    """验证缓存丢失后重放幂等：用户可见效果一次、claim 唯一且不经缓存操作。"""
    from backend.services.notification_delivery_v3 import NotificationDeliveryV3Service

    host = _host()
    context = host.context()
    service = NotificationDeliveryV3Service(context.data, context.messages)

    first = service.dispatch_once(_intent())
    host.clear_cache()
    replay = service.dispatch_once(_intent())

    assert first.dispatched is True
    assert first.replayed is False
    assert replay.dispatched is False
    assert replay.replayed is True
    assert replay.delivery_id == first.delivery_id
    assert len(host.gateway.messages) == 1
    assert len(_claims(host)) == 1
    assert not any(operation.startswith("cache") for operation, _args, _kwargs in host.gateway.calls)
    operations = [operation for operation, _args, _kwargs in host.gateway.calls]
    message_index = operations.index("messages.send")
    assert operations[message_index - 1] == "data:_transaction:commit"


def test_v3_notification_claim_is_scoped_by_event_recipient_and_channel():
    """验证投递 claim 按事件/接收者/通道组合隔离，不同组合互不抢占。"""
    from backend.services.notification_delivery_v3 import NotificationDeliveryV3Service

    host = _host()
    context = host.context()
    service = NotificationDeliveryV3Service(context.data, context.messages)

    for intent in (
        _intent(recipient_key="7"),
        _intent(recipient_key="8"),
        _intent(event_key="event-0002", recipient_key="7"),
    ):
        assert service.dispatch_once(intent).dispatched is True

    assert [message["user_ids"] for message in host.gateway.messages] == [[7], [8], [7]]
    assert len(_claims(host)) == 3


def test_v3_notification_same_event_with_changed_payload_conflicts_before_effect():
    """验证同事件键但 payload 变化的重放先冲突拒绝，不产生任何消息。"""
    from backend.services.notification_delivery_v3 import (
        NotificationDeliveryConflict,
        NotificationDeliveryIntent,
        NotificationDeliveryV3Service,
    )

    host = _host()
    context = host.context()
    service = NotificationDeliveryV3Service(context.data, context.messages)
    original = _intent()
    service.dispatch_once(original)
    changed = NotificationDeliveryIntent(
        project_id=original.project_id,
        event_key=original.event_key,
        channel=original.channel,
        recipient_key=original.recipient_key,
        event_type=original.event_type,
        entity_id=original.entity_id,
        title=original.title,
        content="被篡改的重放内容",
        level=original.level,
    )

    with pytest.raises(NotificationDeliveryConflict, match="投递 claim 冲突"):
        service.dispatch_once(changed)

    assert len(host.gateway.messages) == 1
    assert len(_claims(host)) == 1


def test_v3_notification_uncertain_effect_is_retried_through_host_idempotency():
    """验证宿主发送结果不确定时错误脱敏，重试经宿主幂等收敛到一次效果。"""
    from backend.services.notification_delivery_v3 import (
        NotificationDeliveryDispatchError,
        NotificationDeliveryV3Service,
    )

    host = _host()
    context = host.context()

    class UncertainMessages:
        """首次发送即抛错的宿主消息桩，模拟结果不确定的失败。"""

        def __init__(self):
            self.calls = 0

        def send(self, payload):
            self.calls += 1
            result = context.messages.send(payload)
            if self.calls == 1:
                raise RuntimeError("sensitive-host-error")
            return result

    messages = UncertainMessages()
    service = NotificationDeliveryV3Service(context.data, messages)

    with pytest.raises(NotificationDeliveryDispatchError, match="宿主投递失败") as error:
        service.dispatch_once(_intent())

    assert "sensitive-host-error" not in str(error.value)
    replay = service.dispatch_once(_intent())
    assert replay.replayed is True
    assert replay.dispatched is False
    assert replay.host_replayed is True
    assert messages.calls == 2
    assert len(host.gateway.messages) == 1
    assert len(_claims(host)) == 1


def test_v3_notification_claim_model_is_declared_as_durable_fact():
    """验证 claim 模型按持久事实声明：表名、唯一幂等键、版本与可空时间。"""
    from backend.model_definitions import DATABASE_MODELS_BY_NAME

    model = DATABASE_MODELS_BY_NAME["TrainingNotificationDeliveryClaim"]
    assert model["table"] == "training_notification_delivery_claim"
    assert model["fields"]["idempotency_key"]["unique"] is True
    assert model["fields"]["version"] == {"type": "bigint", "default": 0}
    assert model["fields"]["delivered_at"]["null"] is True
