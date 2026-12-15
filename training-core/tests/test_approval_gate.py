"""Approval gate tests for the Guard business approval SDK bridge."""
from __future__ import annotations

import time

from src.plugin_sdk.services.business_approval import BusinessApprovalDecision

from backend.services import approval_gate as G


def _decision(status: str, approval_id: str = "A1", note: str = "", reason: str = "") -> BusinessApprovalDecision:
    """构造审批门控测试使用的 Guard 决策。"""
    return BusinessApprovalDecision(
        approval_id=approval_id,
        status=status,
        resolution_note=note,
        reason=reason,
    )


def test_unavailable_when_call_raises(monkeypatch):
    import src.plugin_sdk.services.business_approval as approval_service
    monkeypatch.setattr(approval_service, 'request', lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError('boom')))

    result = G.request_approval(
        operation='training.delete.project',
        resource_id='proj-1',
        requester_user_id=42,
        timeout_seconds=0,
    )

    assert result.unavailable
    assert 'boom' in result.reason


def test_cancelled_delete_confirmation_is_renewable_across_resources(monkeypatch):
    import src.plugin_sdk.services.business_approval as approval_service

    monkeypatch.setattr(approval_service, 'request', lambda intent: BusinessApprovalDecision(
        approval_id='old', status='denied', source_status='cancelled',
    ))
    for resource in ('dataset', 'dataset_tag', 'dataset_branch', 'dataset_version', 'envpreset', 'envpreset_version'):
        result = G.request_approval(operation=f'training.delete.{resource}', resource_id='res', requester_user_id=42)
        assert result.status == G.STATUS_EXPIRED


def test_expired_delete_can_be_renewed_without_changing_rejection_semantics(monkeypatch):
    import src.plugin_sdk.services.business_approval as approval_service

    def request(intent):
        if intent.idempotency_token == 'retry-delete-experiment:old':
            return _decision('pending', 'new')
        return BusinessApprovalDecision(approval_id='old', status='denied', source_status='expired')

    monkeypatch.setattr(approval_service, 'request', request)
    args = dict(operation='training.delete.experiment', resource_id='exp-1', requester_user_id=42)
    expired = G.request_approval(**args, idempotency_token='delete-experiment:exp-1')
    assert expired.status == G.STATUS_EXPIRED
    renewed = G.request_approval(**args, idempotency_token=f'retry-delete-experiment:{expired.approval_id}')
    assert renewed.pending and renewed.approval_id != expired.approval_id
    dataset = dict(operation='training.delete.dataset', resource_id='ds-1', requester_user_id=42)
    assert G.request_approval(**dataset).status == G.STATUS_EXPIRED
    monkeypatch.setattr(approval_service, 'request', lambda intent: BusinessApprovalDecision(
        approval_id='rejected', status='denied', source_status='rejected',
    ))
    assert G.request_approval(**dataset).denied


def test_terminal_approved_returned_immediately(monkeypatch):
    import src.plugin_sdk.services.business_approval as approval_service
    monkeypatch.setattr(
        approval_service,
        'request',
        lambda *_a, **_kw: _decision('approved', 'A1', note='ok'),
    )

    result = G.request_approval(
        operation='training.delete.experiment',
        resource_id='exp-1',
        requester_user_id=42,
        timeout_seconds=0,
    )

    assert result.approved
    assert result.approval_id == 'A1'


def test_denied_propagated(monkeypatch):
    import src.plugin_sdk.services.business_approval as approval_service
    monkeypatch.setattr(
        approval_service,
        'request',
        lambda *_a, **_kw: _decision('denied', 'A2', note='no'),
    )

    result = G.request_approval(
        operation='training.delete.dataset',
        resource_id='ds-1',
        requester_user_id=7,
        timeout_seconds=0,
    )

    assert result.denied
    assert result.reason == 'no'


def test_pending_returns_approval_id_for_polling(monkeypatch):
    import src.plugin_sdk.services.business_approval as approval_service
    monkeypatch.setattr(
        approval_service,
        'request',
        lambda *_a, **_kw: _decision('pending', 'A3'),
    )

    result = G.request_approval(
        operation='training.delete.envpreset',
        resource_id='env-1',
        requester_user_id=9,
        timeout_seconds=0,
    )

    assert result.pending
    assert result.approval_id == 'A3'


def test_idempotency_token_forwarded(monkeypatch):
    import src.plugin_sdk.services.business_approval as approval_service
    captured = {}

    def _request(request):
        captured['request'] = request
        return _decision('approved', 'A4')

    monkeypatch.setattr(approval_service, 'request', _request)

    G.request_approval(
        operation='training.delete.dataset_version',
        resource_id='v1',
        requester_user_id=3,
        idempotency_token='tok-xyz',
        timeout_seconds=0,
    )

    assert captured['request'].idempotency_token == 'tok-xyz'


def test_dataset_refs_operations_map_to_dataset_delete_kind(monkeypatch):
    """标签/分支删除复用 dataset_delete Guard 类型（E39：kind 缺失时 gate 恒 unavailable）。"""
    import src.plugin_sdk.services.business_approval as approval_service
    captured = {}

    def _request(request):
        captured['kind'] = request.kind
        return _decision('approved', 'A-REFS')

    monkeypatch.setattr(approval_service, 'request', _request)

    for operation in ('training.delete.dataset_tag', 'training.delete.dataset_branch'):
        G.request_approval(
            operation=operation,
            resource_id='ref-1',
            requester_user_id=5,
            timeout_seconds=0,
        )
        assert captured['kind'] == 'dataset_delete'


def test_pending_then_approved_via_polling(monkeypatch):
    import src.plugin_sdk.services.business_approval as approval_service
    state = {'n': 0}

    def _request(_request):
        return _decision('pending', 'POLL-1')

    def _get(approval_id, **_kwargs):
        state['n'] += 1
        if state['n'] >= 2:
            return _decision('approved', approval_id)
        return _decision('pending', approval_id)

    monkeypatch.setattr(approval_service, 'request', _request)
    monkeypatch.setattr(approval_service, 'status', _get)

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
    import src.plugin_sdk.services.business_approval as approval_service
    monkeypatch.setattr(approval_service, 'status', lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError('boom')))

    result = G.get_decision('any-id')

    assert result.unavailable


def test_request_approval_default_does_not_block_on_pending(monkeypatch):
    import src.plugin_sdk.services.business_approval as approval_service
    calls = []

    def _request(request):
        calls.append(request)
        return _decision('pending', 'a-1')

    monkeypatch.setattr(approval_service, 'request', _request)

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
