"""Incremental training-output searches via the host-owned log service."""
import json

from src.plugin_sdk.http import JsonResponse
from .. import _require_plugin


def _response(result):
    if not isinstance(result, dict):
        return result
    status = int(result["http_status"])
    if status < 400:
        return JsonResponse({"status": 1, "message": "success", "data": result["data"]}, status=status)
    return JsonResponse({"status": 0, "code": result["code"], "message": result["code"]}, status=status)


def create(request, job_id):
    try:
        if len(request.body) > 32768:
            raise ValueError
        body = json.loads(request.body)
    except (ValueError, TypeError):
        return JsonResponse({"status": 0, "code": "INVALID_SEARCH_OPTIONS"}, status=400)
    return _response(_require_plugin().ctx.business_logs.execution_search(
        job_id=str(job_id), action="create", body=body,
        idempotency_key=request.headers.get("Idempotency-Key", "")))


def events(request, job_id, search_id):
    return _response(_require_plugin().ctx.business_logs.execution_search(
        job_id=str(job_id), action="events", search_id=str(search_id),
        last_event_id=request.headers.get("Last-Event-ID", "")))


def cancel(request, job_id, search_id):
    return _response(_require_plugin().ctx.business_logs.execution_search(
        job_id=str(job_id), action="cancel", search_id=str(search_id)))
