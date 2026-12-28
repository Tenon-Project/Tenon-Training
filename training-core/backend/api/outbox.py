"""Outbox 管理 HTTP 视图。"""
from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..exceptions import TrainingCoreError
from ..services import outbox as outbox_service
from . import _helpers as H


def replay_outbox_event(request: HttpRequest, event_id) -> JsonResponse:
    """重放指定死信 Outbox 事件。

    Args:
        request: 当前 HTTP 请求，须已认证且不带请求体字段。
        event_id: 待重放的 Outbox 事件 ID。

    Returns:
        重放结果的成功响应；未认证或参数非法时返回错误响应。
    """
    try:
        actor = H.require_actor(request)
        H.parse_request_body(request, allowed=set())
        return H.json_response(outbox_service.replay_dead_letter_event(actor, str(event_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


__all__ = ('replay_outbox_event',)
