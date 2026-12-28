from types import SimpleNamespace
from uuid import uuid4

import pytest

from test_v3_capability_reads import OPERATION_ID, _host, _start, _workspace


def environment(monkeypatch, *, state='cancelled', lease_id=None):
    """构建运行时启动清理的测试环境，配置操作和响应"""
    from backend.repositories.runtime_start_cleanup import WorkspaceRuntimeStartCleanupRepository

    host = _host()
    workspace_id = str(_workspace(host, project_id=str(uuid4()), owner_user_id=21).id)
    _start(host, workspace_id, str(uuid4()))
    binding = host.gateway.declared_v3_models['WorkspaceRuntimeBinding'].rows[0]
    binding.update(lease_id=lease_id, runtime_operation_id=OPERATION_ID if lease_id else None,
        runtime_state='acquiring' if lease_id else 'unbound')
    host.gateway.declared_v3_models['WorkspaceReservation'].rows.append({
        'id': str(uuid4()), 'workspace_id': workspace_id, 'operation_id': OPERATION_ID,
        'state': 'reserved', 'released_at': None, 'version': 1,
    })
    repository = WorkspaceRuntimeStartCleanupRepository(host.context().data)
    repository.reserve(operation_id=OPERATION_ID, workspace_id=workspace_id)
    operation = host.gateway.declared_v3_models['WorkspaceOperation'].rows[0]
    operation['state'] = 'failed'
    calls, revocations, tasks = [], [], []
    response = {'workspace_id': workspace_id, 'request_id': OPERATION_ID, 'state': state,
        'lease_id': lease_id, 'fencing_epoch': 1 if lease_id else 0, 'placement_version': 1 if lease_id else 0,
        'forced_with_unsaved_risk': False}

    def cancel(request):
        calls.append(request)
        return dict(response)

    monkeypatch.setattr('backend.runtime_host.workspace_runtime_host', lambda _plugin: SimpleNamespace(cancel_runtime_start=cancel))
    monkeypatch.setattr('backend.api._helpers.capability_service', lambda: SimpleNamespace(
        revoke_workspace=lambda *args, **kwargs: revocations.append((args, kwargs))))
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=host.context().data), host_enqueue_task=lambda *args, **kwargs: tasks.append((args, kwargs)))
    return host, repository, plugin, response, calls, revocations


def test_request_is_durable_before_prepare_and_cleanup_ack_needs_cancellation_proof(monkeypatch):
    """验证请求在准备前持久化且清理确认需要撤销证明"""
    from backend.services.runtime_start_cleanup import runtime_start_cleanup_worker

    host, repository, plugin, _, calls, _ = environment(monkeypatch)
    assert len(repository.pending().items) == 1
    expected = repository.pending().items[0].request
    assert runtime_start_cleanup_worker(plugin, {}) == {'completed': 1, 'pending': 0, 'next_cursor': None}
    assert calls == [expected]
    assert not repository.pending().items
    assert host.gateway.declared_v3_models['WorkspaceOperation'].rows[0]['runtime_start_cleanup_state'] == 'complete'


def test_dispatched_pending_response_keeps_cleanup_retryable(monkeypatch):
    """验证派发的待处理响应保持清理可重试"""
    from backend.services.runtime_start_cleanup import runtime_start_cleanup_worker

    lease_id = str(uuid4())
    host, repository, plugin, response, _, revocations = environment(monkeypatch, state='pending', lease_id=lease_id)
    assert runtime_start_cleanup_worker(plugin, {}) == {'completed': 0, 'pending': 1, 'next_cursor': None}
    assert len(repository.pending().items) == 1
    assert revocations[0][1]['lease_id'] == lease_id
    assert host.gateway.declared_v3_models['WorkspaceOperation'].rows[0]['runtime_start_cleanup_state'] == 'pending'
    response['state'] = 'cancelled'
    assert runtime_start_cleanup_worker(plugin, {})['completed'] == 1


@pytest.mark.parametrize('changed', [
    {'workspace_id': str(uuid4())}, {'request_id': str(uuid4())}, {'unknown': True},
    {'state': 'ready'}, {'fencing_epoch': True}, {'state': 'pending', 'lease_id': None},
])
def test_malformed_or_foreign_response_cannot_complete_cleanup(monkeypatch, changed):
    """验证畸形或外部响应不能完成清理"""
    from backend.services.runtime_start_cleanup import runtime_start_cleanup_worker

    _, repository, plugin, response, _, _ = environment(monkeypatch)
    response.update(changed)
    with pytest.raises(RuntimeError, match='incomplete'):
        runtime_start_cleanup_worker(plugin, {})
    assert len(repository.pending().items) == 1


def test_cleanup_checkpoint_cannot_be_changed_to_another_start(monkeypatch):
    """验证清理检查点不能变更为另一启动"""
    host, repository, _, _, _, _ = environment(monkeypatch)
    operation = host.gateway.declared_v3_models['WorkspaceOperation'].rows[0]
    operation['result_json']['runtime_start_request']['request_id'] = str(uuid4())
    with pytest.raises(ValueError, match='differs'):
        repository.pending()


@pytest.mark.parametrize('payload', [None, [], {'actor_user_id': 1}, {'workspace_id': str(uuid4())}, {'after_id': 'bad'}])
def test_cleanup_worker_rejects_caller_identity_and_expanded_payload(payload):
    """验证清理 Worker 拒绝调用方身份和扩展载荷"""
    from backend.services.runtime_start_cleanup import runtime_start_cleanup_worker

    with pytest.raises(ValueError):
        runtime_start_cleanup_worker(None, payload)
