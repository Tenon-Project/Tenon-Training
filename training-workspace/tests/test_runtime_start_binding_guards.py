from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from test_v3_capability_reads import OPERATION_ID, _host, _start, _workspace


def environment():
    """构建运行时启动绑定守卫的测试环境"""
    from backend.repositories.runtime_operations import WorkspaceRuntimeOperationRepository

    host = _host()
    workspace_id = str(_workspace(host, project_id=str(uuid4()), owner_user_id=21).id)
    lease_id, pool_id = str(uuid4()), str(uuid4())
    _start(host, workspace_id, lease_id)
    host.gateway.declared_v3_models['Workspace'].rows[0]['runtime_pool_id'] = pool_id
    repository = WorkspaceRuntimeOperationRepository(host.context().data)
    workspace, operation = repository.facts(workspace_id=workspace_id, operation_id=OPERATION_ID, kind='start')
    pool = {'id': pool_id, 'name': 'Runtime pool', 'target_kind': 'panel_local', 'storage_mode': 'shared'}
    summary = {'workspace_id': workspace_id, 'placement_id': str(uuid4()), 'lease_id': lease_id,
        'placement_version': 1, 'fencing_epoch': 1, 'state': 'acquiring', 'expires_at': '2026-10-24T10:00:00+00:00'}
    return host, repository, {'workspace': workspace, 'operation': operation, 'pool': pool, 'summary': summary,
        'now': datetime(2026, 10, 24, 9, tzinfo=timezone.utc)}


@pytest.mark.parametrize('changed', ['operation_cancelled', 'operation_succeeded', 'workspace_stopping', 'pool_changed', 'different_operation', 'different_lease'])
def test_late_binding_write_cannot_replace_current_runtime(changed):
    """验证迟到的绑定写入不能替换当前运行时"""
    host, repository, request = environment()
    models = host.gateway.declared_v3_models
    if changed == 'operation_cancelled':
        models['WorkspaceOperation'].rows[0]['state'] = 'cancelled'
    elif changed == 'operation_succeeded':
        models['WorkspaceOperation'].rows[0]['state'] = 'succeeded'
    elif changed == 'workspace_stopping':
        models['Workspace'].rows[0]['state'] = 'stopping'
    elif changed == 'pool_changed':
        models['Workspace'].rows[0]['runtime_pool_id'] = str(uuid4())
    elif changed == 'different_operation':
        models['WorkspaceRuntimeBinding'].rows[0]['runtime_operation_id'] = str(uuid4())
    else:
        models['WorkspaceRuntimeBinding'].rows[0]['lease_id'] = str(uuid4())
    before = deepcopy(models['WorkspaceRuntimeBinding'].rows)
    with pytest.raises(ValueError):
        repository.sync_binding(**request)
    assert models['WorkspaceRuntimeBinding'].rows == before


def test_same_start_can_advance_prepared_binding_to_active_without_workspace_version_change():
    """验证同一启动可在不改变工作区版本的情况下推进绑定到活动"""
    host, repository, request = environment()
    workspace_version = host.gateway.declared_v3_models['Workspace'].rows[0]['version']
    prepared = repository.sync_binding(**request)
    active = repository.sync_binding(**{**request, 'summary': {**request['summary'], 'state': 'active'}})
    assert prepared['runtime_operation_id'] == active['runtime_operation_id'] == OPERATION_ID
    assert prepared['lease_id'] == active['lease_id'] == request['summary']['lease_id']
    assert host.gateway.declared_v3_models['Workspace'].rows[0]['version'] == workspace_version
