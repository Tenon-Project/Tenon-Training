"""声明式数据之上的至少一次（at-least-once）outbox 发布状态机。"""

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
    """解析带时区的时间值；nullable=False 时缺失或无时区均抛错。"""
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
    """outbox 发布记录：发布状态、claim 令牌、失败计数与死信时间。"""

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
        """从 Host 返回的 RecordDTO 构造发布记录，严格校验字段集与状态类型。"""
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
    """outbox 发布仓储：claim、确认、失败计数与死信重放的 CAS 状态机。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """要求传入精确类型的 DataClient，防止误用鸭子类型对象。"""
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    @staticmethod
    def _query(*, now: datetime, claim_timeout_seconds: int, limit: int) -> DataQuery:
        """构造待发布查询：未发布、未死信、且无活跃 claim 或 claim 已超时。"""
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
        """拉取待发布事件批次，含 claim 超时后可重新抢占的记录。"""
        page = self.__data.repository("JobOutboxEvent").list(self._query(
            now=now, claim_timeout_seconds=claim_timeout_seconds, limit=limit,
        ))
        if type(page) is not PageDTO or len(page.records) > limit:
            raise ValueError("JobOutboxEvent pending Host 响应无效")
        return tuple(OutboxPublishRecord.from_dto(record) for record in page.records)

    def get(self, event_id: object) -> OutboxPublishRecord | None:
        """按主键读取发布记录；不存在返回 None。"""
        value = self.__data.repository("JobOutboxEvent").get(
            key=RecordKey(str(event_id)), select=tuple(sorted(_FIELDS)),
        )
        return OutboxPublishRecord.from_dto(value) if value is not None else None

    def _update(
        self, current: OutboxPublishRecord, changes: Mapping[str, object],
    ) -> OutboxPublishRecord:
        """以 CAS 更新发布记录字段；版本不匹配时抛冲突。"""
        value = self.__data.repository("JobOutboxEvent").update(
            RecordKey(current.id), UpdateRecord(dict(changes)),
            expected_version=current.version, select=tuple(sorted(_FIELDS)),
        )
        return OutboxPublishRecord.from_dto(value)

    def claim(
        self, current: OutboxPublishRecord, *, token: str, now: datetime,
    ) -> OutboxPublishRecord:
        """写入 claim 令牌抢占发布权；令牌必须为 64 位十六进制串。"""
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
        """确认发布成功：置 published 并清空 claim 与错误信息。"""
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
        """记录发布失败：递增失败计数，达到 max_attempts 时进死信。"""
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
        """重置记录的全部失败痕迹，重新进入待发布队列。

        Raises:
            ValueError: 事件已发布时不允许重放。
        """
        if current.published:
            raise ValueError("已发布事件不能重放")
        return self._update(current, {
            "published": False, "publish_claim_token": "", "publish_claimed_at": None,
            "failure_count": 0, "last_error": "", "last_attempted_at": None,
            "dead_lettered_at": None, "published_at": None,
        })


__all__ = ("OutboxPublishRecord", "OutboxPublisherRepository")
