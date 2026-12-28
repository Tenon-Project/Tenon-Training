"""声明式数据层 Outbox 发布器与管理入口。"""

from __future__ import annotations

from collections.abc import Mapping

from ..dtos import ActorContext
from ..repositories.outbox_publisher import OutboxPublishRecord
from .workers_live_v3 import outbox_publisher_service_v3, publish_outbox_events_handler_v3


DEFAULT_MAX_ATTEMPTS = 5


def _plugin():
    """返回当前插件实例；不可用时抛 RuntimeError。"""
    from .. import _get_plugin

    value = _get_plugin()
    if value is None:
        raise RuntimeError("training-core 插件实例不可用")
    return value


def _response(record: OutboxPublishRecord) -> dict[str, object]:
    """把 Outbox 记录转换为 API 响应字典。"""
    return {
        "id": record.id,
        "aggregate_id": record.aggregate_id,
        "project_id": record.project_id or "",
        "event_type": record.event_type,
        "payload": dict(record.payload),
        "published": record.published,
        "published_at": record.published_at.isoformat() if record.published_at else None,
        "failure_count": record.failure_count,
        "last_error": record.last_error,
        "last_attempted_at": (
            record.last_attempted_at.isoformat() if record.last_attempted_at else None
        ),
        "dead_lettered_at": (
            record.dead_lettered_at.isoformat() if record.dead_lettered_at else None
        ),
        "created_at": record.created_at.isoformat(),
    }


def publish_outbox_event(
    event_id: object,
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> dict[str, int]:
    """发布指定 Outbox 事件并返回计数结果。"""
    return outbox_publisher_service_v3(_plugin()).publish_event(
        event_id,
        max_attempts=max_attempts,
    )


def publish_outbox_events_handler(payload: Mapping[str, object]) -> dict[str, int]:
    """调度任务入口：委托 V3 处理器批量排空 Outbox 事件。"""
    return publish_outbox_events_handler_v3(_plugin(), payload)


def replay_dead_letter_event(actor: ActorContext, event_id: str) -> dict[str, object]:
    """管理入口：系统管理员重放死信事件并返回事件详情。"""
    record = outbox_publisher_service_v3(_plugin()).replay_dead_letter(actor, event_id)
    return {"event": _response(record), "replayed": True}


__all__ = (
    "DEFAULT_MAX_ATTEMPTS",
    "publish_outbox_event",
    "publish_outbox_events_handler",
    "replay_dead_letter_event",
)
