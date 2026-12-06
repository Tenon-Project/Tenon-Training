"""Approval gate tests for core approval SDK integration."""
from __future__ import annotations

import time

from backend.services import approval_gate as G


def test_unavailable_when_call_raises(monkeypatch):
    import src.plugin_sdk.services.approval as approval_service
    monkeypatch.setattr(approval_service, 'request_decision', lambda **kwargs: (_ for _ in ()).throw(RuntimeError('boom')))

    result = G.request_approval(
        operation='training.delete.project',
        resource_id='proj-1',
        requester_user_id=42,
        timeout_seconds=0,
    )

    assert result.unavailable
    assert 'boom' in result.reason


def test_terminal_approved_returned_immediately(monkeypatch):
    import src.plugin_sdk.services.approval as approval_service
    monkeypatch.setattr(approval_service, 'request_decision', lambda **kwargs: {'approval_id': 'A1', 'decision': 'approved', 'resolution_note': 'ok'})

    result = G.request_approval(
        operation='training.delete.experiment',
        resource_id='exp-1',
        requester_user_id=42,
        timeout_seconds=0,
    )

    assert result.approved
    assert result.approval_id == 'A1'


def test_denied_propagated(monkeypatch):
    import src.plugin_sdk.services.approval as approval_service
    monkeypatch.setattr(approval_service, 'request_decision', lambda **kwargs: {'approval_id': 'A2', 'decision': 'denied', 'resolution_note': 'no'})

    result = G.request_approval(
        operation='training.delete.dataset',
        resource_id='ds-1',
        requester_user_id=7,
        timeout_seconds=0,
    )

    assert result.denied
    assert result.reason == 'no'


def test_pending_returns_approval_id_for_polling(monkeypatch):
    import src.plugin_sdk.services.approval as approval_service
    monkeypatch.setattr(approval_service, 'request_decision', lambda **kwargs: {'approval_id': 'A3', 'decision': 'pending'})

    result = G.request_approval(
        operation='training.delete.envpreset',
        resource_id='env-1',
        requester_user_id=9,
        timeout_seconds=0,
    )

    assert result.pending
    assert result.approval_id == 'A3'


def test_idempotency_token_forwarded(monkeypatch):
    import src.plugin_sdk.services.approval as approval_service
    captured = {}
    monkeypatch.setattr(approval_service, 'request_decision', lambda **kwargs: captured.update(kwargs) or {'approval_id': 'A4', 'decision': 'approved'})

    G.request_approval(
        operation='training.delete.dataset_version',
        resource_id='v1',
        requester_user_id=3,
        idempotency_token='tok-xyz',
        timeout_seconds=0,
    )

    assert captured.get('idempotency_token') == 'tok-xyz'


def test_pending_then_approved_via_polling(monkeypatch):
    import src.plugin_sdk.services.approval as approval_service
    state = {'n': 0}

    def _request(**kwargs):
        return {'approval_id': 'POLL-1', 'decision': 'pending'}

    def _get(approval_id):
        state['n'] += 1
        if state['n'] >= 2:
            return {'approval_id': approval_id, 'decision': 'approved'}
        return {'approval_id': approval_id, 'decision': 'pending'}

    monkeypatch.setattr(approval_service, 'request_decision', _request)
    monkeypatch.setattr(approval_service, 'get_decision', _get)

    result = G.request_approval(
        operation='training.delete.project',
        resource_id='p',
        requester_user_id=1,
        timeout_seconds=2.0,
        poll_interval_seconds=0.05,
    )

    assert result.approved
    assert result.approval_id == 'POLL-1'


def test_get_decision_returns_unavailable_on_exception(monkeypatch):
    import src.plugin_sdk.services.approval as approval_service
    monkeypatch.setattr(approval_service, 'get_decision', lambda approval_id: (_ for _ in ()).throw(RuntimeError('boom')))

    result = G.get_decision('any-id')

    assert result.unavailable


def test_request_approval_default_does_not_block_on_pending(monkeypatch):
    import src.plugin_sdk.services.approval as approval_service
    calls = []
    monkeypatch.setattr(approval_service, 'request_decision', lambda **kwargs: calls.append(kwargs) or {'approval_id': 'a-1', 'decision': 'pending'})

    t0 = time.monotonic()
    result = G.request_approval(
        operation='training.delete.project',
        resource_id='abc',
        requester_user_id=1,
    )
    elapsed = time.monotonic() - t0

    assert result.pending
    assert result.approval_id == 'a-1'
    assert elapsed < 0.5, f'request_approval should return immediately on pending; took {elapsed:.2f}s'
    assert len(calls) == 1
