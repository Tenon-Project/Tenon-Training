from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from test_v3_lifecycle import _create_payload, _host


def environment():
    """构建运行时启动事实收敛的测试环境"""
    from backend.repositories.lifecycle import WorkspaceLifecycleRepository
    from backend.repositories.runtime_start_cleanup import WorkspaceRuntimeStartCleanupRepository
    from backend.services.lifecycle import WorkspaceLifecycleService

    host = _host()
    now = datetime(2026, 10, 24, 12, tzinfo=timezone.utc)
    data = host.context().data
    lifecycle = WorkspaceLifecycleService(WorkspaceLifecycleRepository(data), clock=lambda: now)
    created = lifecycle.create(_create_payload(now))
    workspace_id = created['workspace']['id']
    ready = lifecycle.complete_create(operation_id=created['operation']['id'], workspace_id=workspace_id,
        expected_version=created['workspace']['version'], result={'provisioned': True})
    queued = lifecycle.request_start(workspace_id=workspace_id, project_id=ready['workspace']['project_id'], actor_user_id=7,
        expected_version=ready['workspace']['version'], operation_id=str(uuid4()), idempotency_key=f'start:{uuid4()}')
    operation_id = queued['operation']['id']
    lifecycle.begin_operation(operation_id=operation_id, workspace_id=workspace_id, expected_version=queued['workspace']['version'])
    cleanup = WorkspaceRuntimeStartCleanupRepository(data)
    cleanup.reserve(operation_id=operation_id, workspace_id=workspace_id)
    lease_id = str(uuid4())
    models = host.gateway.declared_v3_models
    models['WorkspaceRuntimeBinding'].rows.append({'id': str(uuid4()), 'workspace_id': workspace_id,
        'runtime_operation_id': operation_id, 'lease_id': lease_id, 'runtime_state': 'acquiring',
        'pool_id': ready['workspace']['runtime_pool_id'], 'pool_name': 'Runtime pool', 'pool_target_kind': 'panel_local',
        'pool_storage_mode': 'shared', 'placement_id': str(uuid4()), 'sync_version': 1})
    for model, version in (('WorkspaceCredentialGrant', 1), ('WorkspaceCapabilityGrant', 0)):
        models[model].rows.extend([
            {'id': str(uuid4()), 'workspace_id': workspace_id, 'lease_id': lease_id, 'revoked_at': None, 'version': version},
            {'id': str(uuid4()), 'workspace_id': workspace_id, 'lease_id': str(uuid4()), 'revoked_at': None, 'version': version},
        ])
    return host, lifecycle, cleanup, workspace_id, operation_id, lease_id, now


def fail(lifecycle, workspace_id, operation_id):
    """标记操作为失败状态"""
    return lifecycle.fail_operation(operation_id=operation_id, workspace_id=workspace_id,
        error_code='start_failed', error_message='Runtime start failed')


def proof(workspace_id, operation_id, lease_id):
    """构建运行时启动撤销证明"""
    from backend.repositories.runtime_start_cleanup import RuntimeStartCancellation

    return RuntimeStartCancellation.parse({'workspace_id': workspace_id, 'request_id': operation_id,
        'state': 'cancelled', 'lease_id': lease_id, 'fencing_epoch': 1, 'placement_version': 1,
        'forced_with_unsaved_risk': False}, workspace_id=workspace_id, operation_id=operation_id)


def test_failed_prepared_start_keeps_reservation_until_cancellation_proof():
    """验证失败的准备启动在撤销证明前保留预订"""
    host, lifecycle, cleanup, workspace_id, operation_id, lease_id, now = environment()
    failed = fail(lifecycle, workspace_id, operation_id)
    models = host.gateway.declared_v3_models
    assert failed['workspace']['state'] == 'failed'
    assert models['WorkspaceReservation'].rows[0]['state'] == 'reserved'
    assert models['WorkspaceRuntimeBinding'].rows[0]['lease_id'] == lease_id
    for model in ('WorkspaceCredentialGrant', 'WorkspaceCapabilityGrant'):
        assert models[model].rows[0]['revoked_at'] == now
        assert models[model].rows[1]['revoked_at'] is None
    item = cleanup.pending().items[0]
    cleanup.complete(item, proof(workspace_id, operation_id, lease_id), now=now)
    assert models['WorkspaceReservation'].rows[0]['state'] == 'released'
    assert models['WorkspaceRuntimeBinding'].rows[0]['runtime_state'] == 'released'


def test_cleanup_cannot_release_another_operations_reservation_or_binding():
    """验证清理不能释放其他操作的预订或绑定"""
    host, lifecycle, cleanup, workspace_id, operation_id, lease_id, now = environment()
    fail(lifecycle, workspace_id, operation_id)
    item = cleanup.pending().items[0]
    models = host.gateway.declared_v3_models
    newer = str(uuid4())
    models['WorkspaceReservation'].rows[0]['operation_id'] = newer
    models['WorkspaceRuntimeBinding'].rows[0].update(runtime_operation_id=newer, lease_id=str(uuid4()), runtime_state='active')
    before = deepcopy(models['WorkspaceRuntimeBinding'].rows)
    cleanup.complete(item, proof(workspace_id, operation_id, lease_id), now=now)
    assert models['WorkspaceReservation'].rows[0]['state'] == 'reserved'
    assert models['WorkspaceRuntimeBinding'].rows == before


def test_late_failure_only_marks_old_operation_not_new_workspace():
    """验证迟到失败仅标记旧操作而非新工作区"""
    host, lifecycle, _, workspace_id, operation_id, _, now = environment()
    models = host.gateway.declared_v3_models
    old = next(row for row in models['WorkspaceOperation'].rows if row['id'] == operation_id)
    newer = str(uuid4())
    models['WorkspaceOperation'].rows.append({'id': newer, 'workspace_id': workspace_id, 'kind': 'start',
        'state': 'succeeded', 'expected_workspace_version': old['expected_workspace_version'] + 10, 'version': 1})
    models['Workspace'].rows[0].update(state='running', desired_state='running')
    models['WorkspaceReservation'].rows[0]['operation_id'] = newer
    models['WorkspaceRuntimeBinding'].rows[0].update(runtime_operation_id=newer, lease_id=str(uuid4()), runtime_state='active')
    before = deepcopy(models['Workspace'].rows[0])
    reservation = deepcopy(models['WorkspaceReservation'].rows[0])
    fail(lifecycle, workspace_id, operation_id)
    assert models['Workspace'].rows[0] == before
    assert models['WorkspaceReservation'].rows[0] == reservation
    assert next(row for row in models['WorkspaceOperation'].rows if row['id'] == operation_id)['state'] == 'failed'


def test_failed_runtime_retains_user_slot_and_blocks_restarting_same_workspace():
    """验证失败运行时保留用户槽位并阻止重启同一工作区"""
    from backend.repositories.runtime_start_facts import pending_failed_runtime_count
    from backend.services.lifecycle import WorkspaceConflict

    host, lifecycle, cleanup, workspace_id, operation_id, lease_id, now = environment()
    failed = fail(lifecycle, workspace_id, operation_id)
    assert pending_failed_runtime_count(host.context().data, owner_user_id=7) == 1
    with pytest.raises(WorkspaceConflict):
        lifecycle.request_start(workspace_id=workspace_id, project_id=failed['workspace']['project_id'], actor_user_id=7,
            expected_version=failed['workspace']['version'], operation_id=str(uuid4()), idempotency_key=f'retry:{uuid4()}')
    cleanup.complete(cleanup.pending().items[0], proof(workspace_id, operation_id, lease_id), now=now)
    assert pending_failed_runtime_count(host.context().data, owner_user_id=7) == 0
    retried = lifecycle.request_start(workspace_id=workspace_id, project_id=failed['workspace']['project_id'], actor_user_id=7,
        expected_version=failed['workspace']['version'], operation_id=str(uuid4()), idempotency_key=f'retry:{uuid4()}')
    assert retried['workspace']['state'] == 'queued'


def test_wrong_lease_proof_rolls_back_local_release():
    """验证错误租约证明回滚本地释放"""
    host, lifecycle, cleanup, workspace_id, operation_id, _, now = environment()
    fail(lifecycle, workspace_id, operation_id)
    before = deepcopy(host.gateway.declared_v3_models['WorkspaceReservation'].rows)
    with pytest.raises(ValueError, match='lease differs'):
        cleanup.complete(cleanup.pending().items[0], proof(workspace_id, operation_id, str(uuid4())), now=now)
    assert host.gateway.declared_v3_models['WorkspaceReservation'].rows == before
    assert len(cleanup.pending().items) == 1


def test_quota_snapshot_counts_failed_runtime_until_cleanup_ack(monkeypatch):
    """验证配额快照在清理确认前计数失败运行时"""
    from types import SimpleNamespace
    from backend.services.quota import quota_snapshot

    host, lifecycle, cleanup, workspace_id, operation_id, lease_id, now = environment()
    fail(lifecycle, workspace_id, operation_id)
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=host.context().data), get_setting=lambda _key, default: default)
    monkeypatch.setattr('backend.api._helpers.plugin_service', lambda: plugin)
    project_id = host.gateway.declared_v3_models['Workspace'].rows[0]['project_id']
    before = quota_snapshot({'user_id': 7, 'project_id': project_id})
    assert before['runtime_instances_used'] == before['workspace_concurrency_used'] == 1
    cleanup.complete(cleanup.pending().items[0], proof(workspace_id, operation_id, lease_id), now=now)
    after = quota_snapshot({'user_id': 7, 'project_id': project_id})
    assert after['runtime_instances_used'] == after['workspace_concurrency_used'] == 0
    assert after['storage_used_bytes'] == before['storage_used_bytes']


def test_stale_absence_cannot_release_a_new_start_reservation():
    """验证过期缺席不能释放新启动预订"""
    from test_v3_maintenance import _service

    host, _, _, workspace_id, _, _, now = environment()
    models = host.gateway.declared_v3_models
    newer = str(uuid4())
    models['WorkspaceOperation'].rows.append({'id': newer, 'workspace_id': workspace_id, 'kind': 'start',
        'state': 'pending', 'expected_workspace_version': 99, 'attempts': 0, 'version': 1})
    models['WorkspaceReservation'].rows[0]['operation_id'] = newer
    models['Workspace'].rows[0]['state'] = 'queued'
    before = deepcopy(models['WorkspaceReservation'].rows)
    reconciled = _service(host, resolve_runtime_absence=lambda candidate: {'workspace_id': candidate, 'absent': True}).run(now=now)
    assert reconciled['runtime_bindings_reconciled'] == 0
    assert models['WorkspaceReservation'].rows == before
    assert models['Workspace'].rows[0]['state'] == 'queued'


def test_unconfirmed_absence_keeps_expired_binding_facts():
    """验证未确认缺席保留过期绑定事实"""
    from test_v3_maintenance import _service

    host, _, _, _, _, lease_id, now = environment()
    reconciled = _service(host, resolve_runtime_absence=lambda candidate: {'workspace_id': candidate, 'absent': False}).run(now=now)
    assert reconciled['runtime_bindings_reconciled'] == 0
    assert host.gateway.declared_v3_models['WorkspaceRuntimeBinding'].rows[0]['lease_id'] == lease_id
    assert host.gateway.declared_v3_models['WorkspaceReservation'].rows[0]['state'] == 'reserved'
