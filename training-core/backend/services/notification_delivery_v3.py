"""Crash-safe V3 site-notification delivery backed by a durable plugin claim."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import UUID

from src.plugin_sdk.data import (
    CreateRecord,
    DataFilter,
    DataQuery,
    PageDTO,
    RecordDTO,
    RecordKey,
    UpdateRecord,
)
from src.plugin_sdk.errors import PluginConflictError


_MODEL = "TrainingNotificationDeliveryClaim"
_SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
_LEVELS = frozenset({"info", "success", "warning", "error"})
_STATES = frozenset({"pending", "delivered"})


class NotificationDeliveryConflict(RuntimeError):
    pass


class NotificationDeliveryDispatchError(RuntimeError):
    pass


def _canonical_uuid(value: object, *, field_name: str) -> str:
    if type(value) is not str or value != value.strip():
        raise ValueError(f"{field_name} 无效")
    try:
        parsed = UUID(value)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 无效") from exc
    if value != str(parsed):
        raise ValueError(f"{field_name} 必须是规范 UUID")
    return value


def _safe_key(value: object, *, field_name: str, maximum: int) -> str:
    if (
        type(value) is not str
        or not value
        or value != value.strip()
        or len(value) > maximum
        or not _SAFE_KEY_RE.fullmatch(value)
    ):
        raise ValueError(f"{field_name} 无效")
    return value


def _bounded_text(value: object, *, field_name: str, maximum: int, allow_empty: bool = False) -> str:
    if type(value) is not str or len(value) > maximum or (not allow_empty and not value.strip()):
        raise ValueError(f"{field_name} 无效")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} 必须是有效 UTF-8") from exc
    if len(encoded) > maximum:
        raise ValueError(f"{field_name} 无效")
    return value


def _positive_recipient(value: object) -> str:
    text = _safe_key(value, field_name="recipient_key", maximum=20)
    if not text.isdecimal() or text.startswith("0") or int(text) <= 0:
        raise ValueError("recipient_key 必须是规范正整数")
    return text


def _digest(values: tuple[str, ...], *, domain: bytes) -> str:
    framed = bytearray(domain)
    for value in values:
        encoded = value.encode("utf-8")
        framed.extend(len(encoded).to_bytes(8, "big"))
        framed.extend(encoded)
    return hashlib.sha256(bytes(framed)).hexdigest()


def _timestamp(value: object, *, field_name: str, nullable: bool) -> datetime | None:
    if value is None and nullable:
        return None
    if type(value) is str:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"{field_name} 无效") from exc
    elif type(value) is datetime:
        parsed = value
    else:
        raise TypeError(f"{field_name} 类型无效")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field_name} 必须包含时区")
    return parsed.astimezone(timezone.utc)


@dataclass(frozen=True, slots=True)
class NotificationDeliveryIntent:
    project_id: str
    event_key: str
    channel: str
    recipient_key: str
    event_type: str
    entity_id: str
    title: str
    content: str = field(repr=False)
    level: str = "info"

    def __post_init__(self):
        _canonical_uuid(self.project_id, field_name="project_id")
        _safe_key(self.event_key, field_name="event_key", maximum=128)
        if self.channel != "site":
            raise ValueError("V3 通知当前只支持 site 渠道")
        _positive_recipient(self.recipient_key)
        _safe_key(self.event_type, field_name="event_type", maximum=80)
        _safe_key(self.entity_id, field_name="entity_id", maximum=128)
        _bounded_text(self.title, field_name="title", maximum=100)
        _bounded_text(self.content, field_name="content", maximum=20_000, allow_empty=True)
        if type(self.level) is not str or self.level not in _LEVELS:
            raise ValueError("level 无效")

    @property
    def payload_digest(self) -> str:
        return _digest(
            (self.event_type, self.entity_id, self.title, self.content, self.level),
            domain=b"training-core:notification-payload:v1",
        )

    @property
    def idempotency_key(self) -> str:
        fact_digest = _digest(
            (self.project_id, self.event_key, self.channel, self.recipient_key),
            domain=b"training-core:notification-fact:v1",
        )
        return f"notification:{fact_digest}"


@dataclass(frozen=True, slots=True)
class _DeliveryClaim:
    id: str
    project_id: str
    event_key: str
    channel: str
    recipient_key: str
    event_type: str
    entity_id: str
    payload_digest: str
    state: str
    attempt_count: int
    last_error_code: str
    idempotency_key: str
    claimed_at: datetime
    delivered_at: datetime | None
    updated_at: datetime
    version: int

    @classmethod
    def from_dto(cls, record: object) -> "_DeliveryClaim":
        if type(record) is not RecordDTO:
            raise TypeError("通知投递 claim 返回类型无效")
        fields = record.fields
        expected = {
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
        }
        if set(fields) != expected or type(record.created) is not bool:
            raise ValueError("通知投递 claim 字段无效")
        if type(record.version) is not int or isinstance(record.version, bool) or record.version < 0:
            raise ValueError("通知投递 claim 版本无效")
        state = fields["state"]
        attempt_count = fields["attempt_count"]
        if type(state) is not str or state not in _STATES:
            raise ValueError("通知投递 claim 状态无效")
        if type(attempt_count) is not int or isinstance(attempt_count, bool) or attempt_count < 0:
            raise ValueError("通知投递 claim 尝试次数无效")
        last_error_code = fields["last_error_code"]
        if type(last_error_code) is not str or len(last_error_code) > 64:
            raise ValueError("通知投递 claim 错误码无效")
        payload_digest = fields["payload_digest"]
        if (
            type(payload_digest) is not str
            or len(payload_digest) != 64
            or any(character not in "0123456789abcdef" for character in payload_digest)
        ):
            raise ValueError("通知投递 claim 摘要无效")
        delivered_at = _timestamp(fields["delivered_at"], field_name="delivered_at", nullable=True)
        if (state == "delivered") != (delivered_at is not None):
            raise ValueError("通知投递 claim 完成时间与状态不一致")
        if type(record.key.id) is not str:
            raise TypeError("通知投递 claim ID 类型无效")
        return cls(
            id=_canonical_uuid(record.key.id, field_name="claim_id"),
            project_id=_canonical_uuid(fields["project_id"], field_name="project_id"),
            event_key=_safe_key(fields["event_key"], field_name="event_key", maximum=128),
            channel=_safe_key(fields["channel"], field_name="channel", maximum=16),
            recipient_key=_positive_recipient(fields["recipient_key"]),
            event_type=_safe_key(fields["event_type"], field_name="event_type", maximum=80),
            entity_id=_safe_key(fields["entity_id"], field_name="entity_id", maximum=128),
            payload_digest=payload_digest,
            state=state,
            attempt_count=attempt_count,
            last_error_code=last_error_code,
            idempotency_key=_safe_key(
                fields["idempotency_key"],
                field_name="idempotency_key",
                maximum=128,
            ),
            claimed_at=_timestamp(fields["claimed_at"], field_name="claimed_at", nullable=False),
            delivered_at=delivered_at,
            updated_at=_timestamp(fields["updated_at"], field_name="updated_at", nullable=False),
            version=record.version,
        )

    def matches(self, intent: NotificationDeliveryIntent) -> bool:
        return (
            self.project_id == intent.project_id
            and self.event_key == intent.event_key
            and self.channel == intent.channel
            and self.recipient_key == intent.recipient_key
            and self.event_type == intent.event_type
            and self.entity_id == intent.entity_id
            and self.payload_digest == intent.payload_digest
            and self.idempotency_key == intent.idempotency_key
        )


@dataclass(frozen=True, slots=True)
class NotificationDeliveryResult:
    delivery_id: str
    dispatched: bool
    replayed: bool
    host_replayed: bool

    def __post_init__(self):
        _canonical_uuid(self.delivery_id, field_name="delivery_id")
        if any(type(value) is not bool for value in (self.dispatched, self.replayed, self.host_replayed)):
            raise TypeError("通知投递结果标志无效")
        if self.dispatched == self.replayed:
            raise ValueError("通知投递结果必须恰有一个 outcome")
        if self.dispatched and self.host_replayed:
            raise ValueError("新投递不能同时是 Host replay")


class NotificationDeliveryV3Service:
    __slots__ = ("_data", "_messages")

    def __init__(self, data, messages):
        self._data = data
        self._messages = messages

    @staticmethod
    def _repository(data):
        return data.repository(_MODEL)

    def _find(self, intent: NotificationDeliveryIntent, *, data=None) -> _DeliveryClaim | None:
        source = data or self._data
        page = self._repository(source).list(DataQuery(
            filters=(
                DataFilter("project_id", "eq", intent.project_id),
                DataFilter("idempotency_key", "eq", intent.idempotency_key),
            ),
            page=1,
            page_size=2,
        ))
        if type(page) is not PageDTO or type(page.total) is not int or page.total != len(page.records):
            raise ValueError("通知投递 claim 查询返回无效")
        if len(page.records) > 1:
            raise NotificationDeliveryConflict("通知投递 claim 唯一性冲突")
        return _DeliveryClaim.from_dto(page.records[0]) if page.records else None

    def _claim(self, intent: NotificationDeliveryIntent) -> _DeliveryClaim:
        try:
            with self._data.transaction() as transaction:
                existing = self._find(intent, data=transaction)
                if existing is not None:
                    claim = existing
                else:
                    created = self._repository(transaction).create(
                        CreateRecord({
                            "project_id": intent.project_id,
                            "event_key": intent.event_key,
                            "channel": intent.channel,
                            "recipient_key": intent.recipient_key,
                            "event_type": intent.event_type,
                            "entity_id": intent.entity_id,
                            "payload_digest": intent.payload_digest,
                        }),
                        idempotency_key=intent.idempotency_key,
                    )
                    claim = _DeliveryClaim.from_dto(created)
        except PluginConflictError:
            claim = self._find(intent)
            if claim is None:
                raise NotificationDeliveryConflict("通知投递 claim 创建冲突") from None
        if not claim.matches(intent):
            raise NotificationDeliveryConflict("通知投递 claim 冲突")
        return claim

    @staticmethod
    def _host_result(value: object) -> tuple[int, int, bool]:
        if type(value) is not dict or set(value) != {
            "delivered_count",
            "skipped_count",
            "replayed",
        }:
            raise ValueError("宿主通知投递返回无效")
        delivered = value["delivered_count"]
        skipped = value["skipped_count"]
        replayed = value["replayed"]
        if (
            type(delivered) is not int
            or delivered < 0
            or type(skipped) is not int
            or skipped < 0
            or delivered + skipped != 1
            or type(replayed) is not bool
        ):
            raise ValueError("宿主通知投递返回无效")
        return delivered, skipped, replayed

    def _mark_failure(self, intent: NotificationDeliveryIntent) -> None:
        try:
            with self._data.transaction() as transaction:
                current = self._find(intent, data=transaction)
                if current is None or current.state == "delivered" or not current.matches(intent):
                    return
                self._repository(transaction).update(
                    RecordKey(current.id),
                    UpdateRecord({
                        "attempt_count": current.attempt_count + 1,
                        "last_error_code": "host_unavailable",
                    }),
                    expected_version=current.version,
                )
        except Exception:
            return

    def _mark_delivered(
        self,
        intent: NotificationDeliveryIntent,
        *,
        host_replayed: bool,
    ) -> NotificationDeliveryResult:
        try:
            with self._data.transaction() as transaction:
                current = self._find(intent, data=transaction)
                if current is None or not current.matches(intent):
                    raise NotificationDeliveryConflict("通知投递 claim 在 Host 投递后丢失")
                if current.state == "delivered":
                    return NotificationDeliveryResult(
                        delivery_id=current.id,
                        dispatched=False,
                        replayed=True,
                        host_replayed=True,
                    )
                updated = self._repository(transaction).update(
                    RecordKey(current.id),
                    UpdateRecord({
                        "state": "delivered",
                        "attempt_count": current.attempt_count + 1,
                        "last_error_code": "",
                        "delivered_at": datetime.now(timezone.utc),
                    }),
                    expected_version=current.version,
                )
                if type(updated) is not RecordDTO or updated.created is not False:
                    raise ValueError("通知投递 claim 更新返回无效")
                persisted = _DeliveryClaim.from_dto(updated)
        except PluginConflictError:
            persisted = self._find(intent)
            if persisted is None or not persisted.matches(intent) or persisted.state != "delivered":
                raise NotificationDeliveryConflict("通知投递 claim 完成冲突") from None
            return NotificationDeliveryResult(
                delivery_id=persisted.id,
                dispatched=False,
                replayed=True,
                host_replayed=True,
            )
        if not persisted.matches(intent) or persisted.state != "delivered":
            raise NotificationDeliveryConflict("通知投递 claim 完成结果无效")
        return NotificationDeliveryResult(
            delivery_id=persisted.id,
            dispatched=not host_replayed,
            replayed=host_replayed,
            host_replayed=host_replayed,
        )

    def dispatch_once(self, intent: NotificationDeliveryIntent) -> NotificationDeliveryResult:
        if type(intent) is not NotificationDeliveryIntent:
            raise TypeError("intent 必须是 NotificationDeliveryIntent")
        claim = self._claim(intent)
        if claim.state == "delivered":
            return NotificationDeliveryResult(
                delivery_id=claim.id,
                dispatched=False,
                replayed=True,
                host_replayed=True,
            )
        try:
            host_value = self._messages.send({
                "user_ids": [int(intent.recipient_key)],
                "title": intent.title,
                "content": intent.content,
                "level": intent.level,
                "metadata": {
                    "project_id": intent.project_id,
                    "event_type": intent.event_type,
                    "entity_id": intent.entity_id,
                },
                "idempotency_key": intent.idempotency_key,
            })
            _delivered, _skipped, host_replayed = self._host_result(host_value)
        except Exception:
            self._mark_failure(intent)
            raise NotificationDeliveryDispatchError("宿主投递失败，可使用同一事件安全重试") from None
        return self._mark_delivered(intent, host_replayed=host_replayed)


__all__ = (
    "NotificationDeliveryConflict",
    "NotificationDeliveryDispatchError",
    "NotificationDeliveryIntent",
    "NotificationDeliveryResult",
    "NotificationDeliveryV3Service",
)
