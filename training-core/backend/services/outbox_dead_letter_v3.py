"""声明式数据层的 Outbox 死信扫描器，用于 API v2 切换期。"""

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
    """单条 Outbox 死信：未发布事件的标识、类型与滞留时长。"""

    event_id: str
    event_type: str
    aggregate_id: str
    project_id: str | None
    age_seconds: int

    def __post_init__(self):
        """校验标识与滞留时长字段。"""
        if not self.event_id or not self.event_type or not self.aggregate_id:
            raise ValueError("Outbox dead letter 标识无效")
        if type(self.age_seconds) is not int or self.age_seconds < 0:
            raise ValueError("Outbox dead letter age_seconds 无效")

    def event_payload(self) -> dict[str, object]:
        """返回用于发布死信告警的载荷字典。"""
        return {
            "event_id": self.event_id,
            "event_type": self.event_type,
            "aggregate_id": self.aggregate_id,
            "project_id": self.project_id,
            "age_seconds": self.age_seconds,
        }


@dataclass(frozen=True, slots=True)
class OutboxDeadLetterScanResult:
    """扫描结果：总数、错误数与成功解析的死信元组。"""

    scanned_count: int
    error_count: int
    events: tuple[OutboxDeadLetter, ...]

    def __post_init__(self):
        """校验计数一致性：总数等于事件数加错误数。"""
        if type(self.scanned_count) is not int or self.scanned_count < 0:
            raise ValueError("scanned_count 无效")
        if type(self.error_count) is not int or self.error_count < 0:
            raise ValueError("error_count 无效")
        if self.scanned_count != len(self.events) + self.error_count:
            raise ValueError("scanned_count 与 events/error_count 不一致")


class OutboxDeadLetterV3Scanner:
    """声明式数据层的 Outbox 死信扫描器：查询超时未发布事件并发布告警。"""

    __slots__ = ("_data", "_publish")

    def __init__(self, data, publish: Callable[[str, Mapping[str, object]], object]):
        """绑定数据层与事件发布函数。"""
        if not callable(publish):
            raise TypeError("publish 必须可调用")
        self._data = data
        self._publish = publish

    @staticmethod
    def _time(value: object) -> datetime:
        """校验并归一化带时区时间到 UTC。"""
        if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Outbox created_at 必须是带时区时间")
        return value.astimezone(timezone.utc)

    @classmethod
    def _record(cls, value: object, *, now: datetime) -> OutboxDeadLetter:
        """从仓库 DTO 严格解析单条死信记录。"""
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
        """查询超过 TTL 未发布的事件，逐条解析并发布死信告警。

        Args:
            now: 当前时间（UTC）。
            ttl_seconds: 判定死信的滞留秒数（60 秒到 7 天）。
            limit: 单轮扫描条数上限（1 到 500）。

        Returns:
            扫描结果；解析失败计入 error_count。

        Raises:
            ValueError: ttl_seconds 或 limit 越界。
            TypeError: 时间类型或分页返回无效。
        """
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
