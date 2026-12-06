"""Outbox administration HTTP views."""
from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..exceptions import TrainingCoreError
from ..services import outbox as outbox_service
from . import _helpers as H


def replay_outbox_event(request: HttpRequest, event_id) -> JsonResponse:
    try:
        actor = H.require_actor(request)
        H.parse_request_body(request, allowed=set())
        return H.json_response(outbox_service.replay_dead_letter_event(actor, str(event_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


__all__ = ('replay_outbox_event',)
