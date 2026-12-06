"""Approval callback worker for gated training-agent writes.

The agent plugin must not import approval internals. It only uses the
SDK approval helpers to list approved/unresumed requests and mark successful
replays as resumed.
"""
from __future__ import annotations

from typing import Any

from src.plugin_sdk import Log, get_plugin
from src.plugin_sdk.services import approval as approval_service

from ..adapters.training_write import execute_approved_operation
from ..definitions import PHASE_1B_WRITE_OPERATIONS


def _as_dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _operation_from_request(request: dict, context: dict) -> str:
    return str(context.get("operation") or request.get("subject_type") or "").strip()


def approval_callback_handler(payload: dict | None = None) -> dict:
    """Replay approved training write operations.

    Returns a compact summary for scheduler/worker logs. The function is
    intentionally idempotent: a replayed request is marked resumed only after a
    successful operation result.
    """
    payload = _as_dict(payload)
    limit = payload.get("limit", 50)
    try:
        plugin = get_plugin("training-agent-optimizer")
    except Exception as exc:
        Log.warning(f"[training-agent-optimizer] approval callback plugin unavailable: {exc}")
        return {"success": False, "error": "plugin_unavailable", "processed": 0}

    requests = approval_service.list_approved_unresumed(
        subject_types=tuple(PHASE_1B_WRITE_OPERATIONS),
        limit=limit,
    )

    processed = 0
    replayed = 0
    failed = 0
    skipped = 0
    details: list[dict] = []

    for request in requests:
        processed += 1
        approval_id = str(request.get("approval_id") or request.get("uuid") or "")
        context = _as_dict(request.get("pending_context"))
        operation = _operation_from_request(request, context)
        args = _as_dict(context.get("args"))
        actor = _as_dict(context.get("actor_context"))

        if not approval_id or operation not in PHASE_1B_WRITE_OPERATIONS:
            skipped += 1
            details.append({
                "approval_id": approval_id,
                "operation": operation,
                "status": "skipped",
                "error": "invalid_request",
            })
            continue

        result = execute_approved_operation(plugin, operation, args, actor)
        if isinstance(result, dict) and result.get("success") is True:
            if approval_service.mark_resumed(approval_id):
                replayed += 1
                details.append({
                    "approval_id": approval_id,
                    "operation": operation,
                    "status": "replayed",
                })
            else:
                skipped += 1
                details.append({
                    "approval_id": approval_id,
                    "operation": operation,
                    "status": "skipped",
                    "error": "already_resumed_or_unavailable",
                })
            continue

        failed += 1
        details.append({
            "approval_id": approval_id,
            "operation": operation,
            "status": "failed",
            "error": (result or {}).get("error") if isinstance(result, dict) else "replay_failed",
        })

    return {
        "success": failed == 0,
        "processed": processed,
        "replayed": replayed,
        "failed": failed,
        "skipped": skipped,
        "details": details,
    }
