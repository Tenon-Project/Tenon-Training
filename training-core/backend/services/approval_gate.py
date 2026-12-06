"""Approval gate for delete operations.

Wraps the host approval service with a circuit breaker:
when the approval service is unavailable or raises, the gate returns a
DecisionResult with status='unavailable' so callers can persist a
pending_approval_unavailable state instead of crashing the request.

Uses src.plugin_sdk.services.approval stable SDK interface.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional


STATUS_APPROVED = 'approved'
STATUS_DENIED = 'denied'
STATUS_PENDING = 'pending'
STATUS_EXPIRED = 'expired'
STATUS_UNAVAILABLE = 'unavailable'

_TERMINAL_STATUSES = frozenset({STATUS_APPROVED, STATUS_DENIED, STATUS_EXPIRED})


def _log():
    from src.plugin_sdk.logger import Log
    return Log


@dataclass(frozen=True)
class DecisionResult:
    status: str
    approval_id: str
    reason: str = ''
    raw: Optional[dict] = None

    @property
    def approved(self) -> bool:
        return self.status == STATUS_APPROVED

    @property
    def denied(self) -> bool:
        return self.status == STATUS_DENIED

    @property
    def pending(self) -> bool:
        return self.status == STATUS_PENDING

    @property
    def unavailable(self) -> bool:
        return self.status == STATUS_UNAVAILABLE


def _normalize_status(value: str) -> str:
    if not value:
        return STATUS_PENDING
    v = str(value).lower()
    if v in ('approved', 'granted', 'allow', 'allowed'):
        return STATUS_APPROVED
    if v in ('denied', 'rejected', 'deny', 'reject'):
        return STATUS_DENIED
    if v == 'expired':
        return STATUS_EXPIRED
    return STATUS_PENDING


def request_approval(
    *,
    operation: str,
    resource_id: str,
    requester_user_id: int,
    reason: str = '',
    urgency: str = 'normal',
    timeout_seconds: float = 0.0,
    poll_interval_seconds: float = 0.5,
    idempotency_token: str = '',
    pending_context: Optional[dict] = None,
) -> DecisionResult:
    """Request an approval decision via core approval service with a circuit breaker."""
    Log = _log()
    try:
        from src.plugin_sdk.services.approval import request_decision
        raw = request_decision(
            operation=operation,
            resource_id=resource_id,
            requester_user_id=int(requester_user_id),
            reason=reason or operation,
            urgency=urgency,
            idempotency_token=idempotency_token or '',
            pending_context=pending_context or {},
        )
    except Exception as exc:
        Log.warning(f'[training-core] approval_gate: request_decision raised: {exc}')
        return DecisionResult(status=STATUS_UNAVAILABLE, approval_id='', reason=str(exc))

    if not isinstance(raw, dict):
        Log.warning(f'[training-core] approval_gate: malformed response: {raw!r}')
        return DecisionResult(status=STATUS_UNAVAILABLE, approval_id='', reason='malformed response')

    approval_id = str(raw.get('approval_id') or '')
    status = _normalize_status(raw.get('decision') or raw.get('status') or '')

    if status in _TERMINAL_STATUSES:
        return DecisionResult(status=status, approval_id=approval_id, reason=raw.get('resolution_note') or '', raw=raw)

    if timeout_seconds <= 0 or not approval_id:
        return DecisionResult(status=status, approval_id=approval_id, raw=raw)

    deadline = time.monotonic() + float(timeout_seconds)
    sleep_for = max(float(poll_interval_seconds), 0.05)
    while time.monotonic() < deadline:
        try:
            polled = get_decision(approval_id)
        except Exception as exc:
            Log.warning(f'[training-core] approval_gate: get_decision raised: {exc}')
            return DecisionResult(status=STATUS_UNAVAILABLE, approval_id=approval_id, reason=str(exc))
        if polled.unavailable:
            time.sleep(sleep_for)
            continue
        if polled.status in _TERMINAL_STATUSES:
            return polled
        time.sleep(sleep_for)

    return DecisionResult(status=STATUS_PENDING, approval_id=approval_id, raw=raw)


def get_decision(approval_id: str) -> DecisionResult:
    if not approval_id:
        return DecisionResult(status=STATUS_UNAVAILABLE, approval_id='', reason='approval_id required')
    try:
        from src.plugin_sdk.services.approval import get_decision as _get
        raw = _get(str(approval_id))
    except Exception as exc:
        return DecisionResult(status=STATUS_UNAVAILABLE, approval_id=str(approval_id), reason=str(exc))
    if not isinstance(raw, dict):
        return DecisionResult(status=STATUS_UNAVAILABLE, approval_id=str(approval_id), reason='malformed response')
    status = _normalize_status(raw.get('decision') or raw.get('status') or '')
    return DecisionResult(status=status, approval_id=str(approval_id), reason=raw.get('resolution_note') or '', raw=raw)


__all__ = (
    'DecisionResult',
    'request_approval',
    'get_decision',
    'STATUS_APPROVED',
    'STATUS_DENIED',
    'STATUS_PENDING',
    'STATUS_EXPIRED',
    'STATUS_UNAVAILABLE',
)
