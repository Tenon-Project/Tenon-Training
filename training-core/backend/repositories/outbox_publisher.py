"""At-least-once outbox publisher state machine over declared data."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Mapping

from src.plugin_sdk.data import (
    DataClient, DataFilter, DataPredicate, DataQuery, DataSort, PageDTO,
    RecordDTO, RecordKey, UpdateRecord,
)
from src.plugin_sdk.time import parse_datetime_value


_FIELDS = frozenset({
    "aggregate_id", "project_id", "event_type", "payload_json", "published",
    "publish_claim_token", "publish_claimed_at", "published_at", "failure_count",
    "last_error", "last_attempted_at", "dead_lettered_at", "created_at", "version",
})


def _time(value: object, *, field: str, nullable: bool = True) -> datetime | None:
    parsed = parse_datetime_value(value)
    if parsed is None:
        if nullable:
            return None
        raise ValueError(f"{field} 无效")
    if parsed.tzinfo is None:
        raise ValueError(f"{field} 缺少时区")
    return parsed


@dataclass(frozen=True, slots=True)
class OutboxPublishRecord:
    id: str
    aggregate_id: str
    project_id: str | None
    event_type: str
    payload: Mapping[str, object]
    published: bool
    claim_token: str
    claimed_at: datetime | None
    published_at: datetime | None
    failure_count: int
    last_error: str
    last_attempted_at: datetime | None
    dead_lettered_at: datetime | None
    created_at: datetime
    version: int

    @classmethod
    def from_dto(cls, value: object) -> "OutboxPublishRecord":
        if type(value) is not RecordDTO or value.relations or set(value.fields) != _FIELDS:
            raise ValueError("JobOutboxEvent publisher Host 返回字段无效")
        fields = value.fields
        if (
            type(value.version) is not int or fields["version"] != value.version
            or type(fields["published"]) is not bool
            or type(fields["failure_count"]) is not int or fields["failure_count"] < 0
            or type(fields["publish_claim_token"]) is not str
        ):
            raise ValueError("JobOutboxEvent publisher 状态无效")
        payload = fields["payload_json"]
        if type(payload) is not dict:
            raise ValueError("JobOutboxEvent payload_json 无效")
        normalized = json.loads(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        project_id = fields["project_id"]
        return cls(
            id=str(value.key.id), aggregate_id=str(fields["aggregate_id"]),
            project_id=None if project_id is None else str(project_id),
            event_type=str(fields["event_type"]), payload=MappingProxyType(normalized),
            published=fields["published"], claim_token=fields["publish_claim_token"],
            claimed_at=_time(fields["publish_claimed_at"], field="publish_claimed_at"),
            published_at=_time(fields["published_at"], field="published_at"),
            failure_count=fields["failure_count"], last_error=str(fields["last_error"] or ""),
            last_attempted_at=_time(fields["last_attempted_at"], field="last_attempted_at"),
            dead_lettered_at=_time(fields["dead_lettered_at"], field="dead_lettered_at"),
            created_at=_time(fields["created_at"], field="created_at", nullable=False),
            version=value.version,
        )


class OutboxPublisherRepository:
    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    @staticmethod
    def _query(*, now: datetime, claim_timeout_seconds: int, limit: int) -> DataQuery:
        if type(now) is not datetime or now.tzinfo is None:
            raise ValueError("now 必须包含时区")
        if type(claim_timeout_seconds) is not int or not 30 <= claim_timeout_seconds <= 3600:
            raise ValueError("claim_timeout_seconds 无效")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit 无效")
        return DataQuery(
            predicate=DataPredicate.all_of(
                DataFilter("published", "eq", False),
                DataFilter("dead_lettered_at", "is_null", True),
                DataPredicate.any_of(
                    DataFilter("publish_claim_token", "eq", ""),
                    DataFilter("publish_claimed_at", "is_null", True),
                    DataFilter(
                        "publish_claimed_at", "lt",
                        now - timedelta(seconds=claim_timeout_seconds),
                    ),
                ),
            ),
            ordering=(DataSort("created_at"), DataSort("id")),
            page_size=limit,
            select=tuple(sorted(_FIELDS)),
        )

    def pending(
        self, *, now: datetime, claim_timeout_seconds: int = 120, limit: int = 100,
    ) -> tuple[OutboxPublishRecord, ...]:
        page = self.__data.repository("JobOutboxEvent").list(self._query(
            now=now, claim_timeout_seconds=claim_timeout_seconds, limit=limit,
        ))
        if type(page) is not PageDTO or len(page.records) > limit:
            raise ValueError("JobOutboxEvent pending Host 响应无效")
        return tuple(OutboxPublishRecord.from_dto(record) for record in page.records)

    def get(self, event_id: object) -> OutboxPublishRecord | None:
        value = self.__data.repository("JobOutboxEvent").get(
            key=RecordKey(str(event_id)), select=tuple(sorted(_FIELDS)),
        )
        return OutboxPublishRecord.from_dto(value) if value is not None else None

    def _update(
        self, current: OutboxPublishRecord, changes: Mapping[str, object],
    ) -> OutboxPublishRecord:
        value = self.__data.repository("JobOutboxEvent").update(
            RecordKey(current.id), UpdateRecord(dict(changes)),
            expected_version=current.version, select=tuple(sorted(_FIELDS)),
        )
        return OutboxPublishRecord.from_dto(value)

    def claim(
        self, current: OutboxPublishRecord, *, token: str, now: datetime,
    ) -> OutboxPublishRecord:
        if type(token) is not str or len(token) != 64:
            raise ValueError("claim token 无效")
        claimed = self._update(current, {
            "publish_claim_token": token, "publish_claimed_at": now,
            "last_attempted_at": now,
        })
        if claimed.published or claimed.claim_token != token or claimed.claimed_at != now:
            raise ValueError("JobOutboxEvent claim 结果无效")
        return claimed

    def succeed(
        self, claimed: OutboxPublishRecord, *, token: str, now: datetime,
    ) -> OutboxPublishRecord:
        if claimed.claim_token != token:
            raise ValueError("claim token 不匹配")
        result = self._update(claimed, {
            "published": True, "published_at": now, "publish_claim_token": "",
            "publish_claimed_at": None, "last_error": "",
        })
        if not result.published or result.claim_token:
            raise ValueError("JobOutboxEvent publish 确认无效")
        return result

    def fail(
        self, claimed: OutboxPublishRecord, *, token: str, now: datetime,
        error: str, max_attempts: int,
    ) -> OutboxPublishRecord:
        if claimed.claim_token != token or not 1 <= max_attempts <= 20:
            raise ValueError("JobOutboxEvent failure 参数无效")
        failure_count = claimed.failure_count + 1
        return self._update(claimed, {
            "published": False, "publish_claim_token": "", "publish_claimed_at": None,
            "failure_count": failure_count, "last_error": str(error)[:500],
            "last_attempted_at": now,
            "dead_lettered_at": now if failure_count >= max_attempts else None,
        })

    def replay(self, current: OutboxPublishRecord) -> OutboxPublishRecord:
        if current.published:
            raise ValueError("已发布事件不能重放")
        return self._update(current, {
            "published": False, "publish_claim_token": "", "publish_claimed_at": None,
            "failure_count": 0, "last_error": "", "last_attempted_at": None,
            "dead_lettered_at": None, "published_at": None,
        })


__all__ = ("OutboxPublishRecord", "OutboxPublisherRepository")
