from __future__ import annotations

import uuid

import pytest

from src.plugin_sdk.data import DataFilter, DataQuery
from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit


def _host() -> FakeHost:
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
    from backend.services.notification_delivery_v3 import (
        NotificationDeliveryDispatchError,
        NotificationDeliveryV3Service,
    )

    host = _host()
    context = host.context()

    class UncertainMessages:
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
    from backend.model_definitions import DATABASE_MODELS_BY_NAME

    model = DATABASE_MODELS_BY_NAME["TrainingNotificationDeliveryClaim"]
    assert model["table"] == "training_notification_delivery_claim"
    assert model["fields"]["idempotency_key"]["unique"] is True
    assert model["fields"]["version"] == {"type": "bigint", "default": 0}
    assert model["fields"]["delivered_at"]["null"] is True
