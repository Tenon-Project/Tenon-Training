"""调度器与 Runner Hook 观察事件的声明式 outbox 持久化。"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import Mapping

from src.plugin_sdk.data import CreateRecord, DataClient, RecordDTO


_MAX_PAYLOAD_BYTES = 64 * 1024


def _canonical_payload(value: object) -> tuple[dict[str, object], bytes]:
    """把 payload 规范化为键排序、紧凑分隔的 JSON；超限或非法抛错。"""
    if not isinstance(value, Mapping):
        raise TypeError("observation payload 必须是对象")
    payload = {str(key): item for key, item in value.items()}
    try:
        encoded = json.dumps(
            payload, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("observation payload 必须是规范 JSON") from exc
    if len(encoded) > _MAX_PAYLOAD_BYTES:
        raise ValueError("observation payload 超过 64KiB")
    return json.loads(encoded), encoded


def _canonical_uuid(value: object) -> str | None:
    """把值规范化为带连字符的 UUID 文本；原样不等于规范形式时返回 None。"""
    try:
        parsed = uuid.UUID(str(value))
    except (AttributeError, TypeError, ValueError):
        return None
    result = str(parsed)
    return result if str(value) == result else None


@dataclass(frozen=True, slots=True)
class SchedulerObservation:
    """观察事件 outbox 记录结果：事件 id、聚合、类型与是否重放。"""

    event_id: str
    aggregate_id: str
    event_type: str
    replayed: bool


class SchedulerObservationRepository:
    """观察事件 outbox 写入仓储：幂等键由事件类型与规范 JSON 摘要派生。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """要求传入精确类型的 DataClient，防止误用鸭子类型对象。"""
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    def record(self, event_name: str, payload: Mapping[str, object]) -> SchedulerObservation | None:
        """登记一条调度/Runner 观察事件；聚合 id 缺失返回 None，重复登记返回重放标记。"""
        if type(event_name) is not str or not event_name or len(event_name) > 100:
            raise ValueError("event_name 无效")
        # training 域事件去掉 training. 段再拼观察前缀，观察事件名
        # 保持 training.observed.<域>.<动作> 形态，与事件重命名解耦。
        if event_name.startswith("training."):
            event_name = event_name[len("training."):]
        normalized, encoded = _canonical_payload(payload)
        aggregate_id = next((
            _canonical_uuid(normalized.get(key))
            for key in ("job_id", "aggregate_id", "id")
            if normalized.get(key) not in (None, "")
        ), None)
        if aggregate_id is None:
            return None
        project_id = _canonical_uuid(normalized.get("project_id"))
        event_type = f"training.observed.{event_name}"
        digest = hashlib.sha256(event_type.encode("utf-8") + b"\0" + encoded).hexdigest()
        record = self.__data.repository("JobOutboxEvent").create(CreateRecord({
            "aggregate_id": aggregate_id,
            "project_id": project_id,
            "event_type": event_type,
            "payload_json": normalized,
            "published": False,
        }), idempotency_key=f"observation:{digest}", select=("event_type",))
        if type(record) is not RecordDTO or set(record.fields) != {"event_type"}:
            raise ValueError("observation outbox Host 返回无效")
        if record.fields["event_type"] != event_type:
            raise ValueError("observation outbox event_type 不一致")
        return SchedulerObservation(
            event_id=str(record.key.id), aggregate_id=aggregate_id,
            event_type=event_type, replayed=not record.created,
        )


__all__ = ("SchedulerObservation", "SchedulerObservationRepository")
