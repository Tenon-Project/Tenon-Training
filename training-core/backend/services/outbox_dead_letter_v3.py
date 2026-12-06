"""Declared-data outbox dead-letter scanner for the API v2 cutover."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Mapping

from src.plugin_sdk.data import DataFilter, DataQuery, DataSort, PageDTO, RecordDTO


_MODEL = "JobOutboxEvent"
_EXPECTED_FIELDS = {
    "aggregate_id",
    "project_id",
    "event_type",
    "published",
    "created_at",
}


@dataclass(frozen=True, slots=True)
class OutboxDeadLetter:
    event_id: str
    event_type: str
    aggregate_id: str
    project_id: str | None
    age_seconds: int

    def __post_init__(self):
        if not self.event_id or not self.event_type or not self.aggregate_id:
            raise ValueError("Outbox dead letter 标识无效")
        if type(self.age_seconds) is not int or self.age_seconds < 0:
            raise ValueError("Outbox dead letter age_seconds 无效")

    def event_payload(self) -> dict[str, object]:
        return {
            "event_id": self.event_id,
            "event_type": self.event_type,
            "aggregate_id": self.aggregate_id,
            "project_id": self.project_id,
            "age_seconds": self.age_seconds,
        }


@dataclass(frozen=True, slots=True)
class OutboxDeadLetterScanResult:
    scanned_count: int
    error_count: int
    events: tuple[OutboxDeadLetter, ...]

    def __post_init__(self):
        if type(self.scanned_count) is not int or self.scanned_count < 0:
            raise ValueError("scanned_count 无效")
        if type(self.error_count) is not int or self.error_count < 0:
            raise ValueError("error_count 无效")
        if self.scanned_count != len(self.events) + self.error_count:
            raise ValueError("scanned_count 与 events/error_count 不一致")


class OutboxDeadLetterV3Scanner:
    __slots__ = ("_data", "_publish")

    def __init__(self, data, publish: Callable[[str, Mapping[str, object]], object]):
        if not callable(publish):
            raise TypeError("publish 必须可调用")
        self._data = data
        self._publish = publish

    @staticmethod
    def _time(value: object) -> datetime:
        if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Outbox created_at 必须是带时区时间")
        return value.astimezone(timezone.utc)

    @classmethod
    def _record(cls, value: object, *, now: datetime) -> OutboxDeadLetter:
        if type(value) is not RecordDTO or type(value.key.id) not in {str, int}:
            raise TypeError("Outbox repository 返回类型无效")
        fields = value.fields
        if set(fields) != _EXPECTED_FIELDS or fields["published"] is not False:
            raise ValueError("Outbox repository 返回字段无效")
        created_at = cls._time(fields["created_at"])
        age_seconds = max(0, int((now - created_at).total_seconds()))
        project_id = fields["project_id"]
        if project_id is not None and type(project_id) is not str:
            project_id = str(project_id)
        return OutboxDeadLetter(
            event_id=str(value.key.id),
            event_type=str(fields["event_type"]),
            aggregate_id=str(fields["aggregate_id"]),
            project_id=project_id,
            age_seconds=age_seconds,
        )

    def scan(
        self,
        *,
        now: datetime,
        ttl_seconds: int = 600,
        limit: int = 200,
    ) -> OutboxDeadLetterScanResult:
        normalized_now = self._time(now)
        if type(ttl_seconds) is not int or not 60 <= ttl_seconds <= 7 * 24 * 60 * 60:
            raise ValueError("ttl_seconds 必须在 60 秒到 7 天之间")
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("limit 必须在 1 到 500 之间")
        page = self._data.repository(_MODEL).list(DataQuery(
            filters=(
                DataFilter("published", "eq", False),
                DataFilter("created_at", "lt", normalized_now - timedelta(seconds=ttl_seconds)),
            ),
            ordering=(DataSort("created_at", "asc"),),
            page=1,
            page_size=limit,
            select=tuple(sorted(_EXPECTED_FIELDS)),
        ))
        if type(page) is not PageDTO or type(page.total) is not int:
            raise TypeError("Outbox repository 分页返回无效")
        events: list[OutboxDeadLetter] = []
        errors = 0
        for record in page.records:
            try:
                event = self._record(record, now=normalized_now)
                self._publish("core.outbox.dead_letter_detected", event.event_payload())
                events.append(event)
            except Exception:
                errors += 1
        return OutboxDeadLetterScanResult(
            scanned_count=len(page.records),
            error_count=errors,
            events=tuple(events),
        )


__all__ = (
    "OutboxDeadLetter",
    "OutboxDeadLetterScanResult",
    "OutboxDeadLetterV3Scanner",
)
