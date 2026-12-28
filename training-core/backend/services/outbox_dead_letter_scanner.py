"""Outbox 死信扫描器的实时 SDK V3 门面。"""

from __future__ import annotations

from typing import Any, Mapping

from src.plugin_sdk import Log
from src.plugin_sdk.runtime import get_context
from src.plugin_sdk.time import system_now

from .outbox_dead_letter_v3 import OutboxDeadLetterV3Scanner


_DEFAULT_TTL_SECONDS = 600
_ALLOWED_PAYLOAD_FIELDS = frozenset({"limit", "ttl_seconds"})


def _default_publish_event(event_name: str, data: Any) -> None:
    """默认事件发布实现：转发到宿主域事件总线。"""
    from .. import publish_domain_event

    publish_domain_event(event_name, data)


_publish_event = _default_publish_event


def configure_dead_letter_scanner(publish_event=None) -> None:
    """测试注入入口：替换模块级事件发布函数。"""
    global _publish_event
    if publish_event is not None:
        if not callable(publish_event):
            raise TypeError("publish_event 必须可调用")
        _publish_event = publish_event


def reset_dead_letter_scanner() -> None:
    """恢复模块级事件发布函数为默认实现。"""
    global _publish_event
    _publish_event = _default_publish_event


def _positive_int(value: object, *, field: str, default: int) -> int:
    """校验可选整数字段；None 取默认值，非整数抛 ValueError。"""
    if value is None:
        return default
    if type(value) is not int:
        raise ValueError(f"{field} 必须是整数")
    return value


def scan_outbox_dead_letters(
    data,
    payload: Mapping[str, object],
    *,
    publish_event,
    now=None,
) -> dict[str, int]:
    """扫描超过 TTL 仍未发布的 Outbox 事件并发布死信告警。

    Args:
        data: 数据层客户端。
        payload: 含可选 ``limit`` / ``ttl_seconds`` 的字段集合。
        publish_event: 事件发布函数。
        now: 当前时间；缺省取系统时间。

    Returns:
        含 ``scanned_count`` 与 ``error_count`` 的计数字典。

    Raises:
        ValueError: 载荷字段非法。
    """
    if type(payload) is not dict or not set(payload) <= _ALLOWED_PAYLOAD_FIELDS:
        raise ValueError("outbox dead-letter payload 字段无效")
    limit = _positive_int(payload.get("limit"), field="limit", default=200)
    ttl_seconds = _positive_int(
        payload.get("ttl_seconds"), field="ttl_seconds", default=_DEFAULT_TTL_SECONDS,
    )
    result = OutboxDeadLetterV3Scanner(data, publish_event).scan(
        now=system_now() if now is None else now,
        ttl_seconds=ttl_seconds,
        limit=limit,
    )
    if result.scanned_count:
        Log.warning(
            f"[training-core/outbox-scanner] found {result.scanned_count} stuck "
            f"outbox events; errors={result.error_count}",
        )
    return {
        "scanned_count": result.scanned_count,
        "error_count": result.error_count,
    }


def scan_outbox_dead_letters_handler(payload: Mapping[str, object]) -> dict[str, int]:
    """调度任务入口：以当前上下文数据层与已配置发布函数执行扫描。"""
    return scan_outbox_dead_letters(
        get_context().data,
        payload,
        publish_event=_publish_event,
    )


__all__ = [
    "configure_dead_letter_scanner",
    "reset_dead_letter_scanner",
    "scan_outbox_dead_letters",
    "scan_outbox_dead_letters_handler",
]
