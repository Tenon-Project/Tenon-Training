from __future__ import annotations
from datetime import datetime,timedelta,timezone
from types import SimpleNamespace
from uuid import uuid4
import pytest
from src.plugin_sdk.errors import PluginConflictError
from test_v3_capability_reads import OPERATION_ID,_host,_start,_workspace


def test_progress_marker_is_owned_bounded_and_does_not_resurrect_cancelled_start():
    """验证进度标记有归属、有界且不复活已取消的启动"""
    from backend.repositories.runtime_start_cleanup import WorkspaceRuntimeStartCleanupRepository
    from backend.repositories.access import WorkspaceAccessRepository
    host=_host();project_id=str(uuid4());workspace_id=str(_workspace(host,project_id=project_id,owner_user_id=21).id)
    _start(host,workspace_id,str(uuid4()))
    data=host.context().data;cleanup=WorkspaceRuntimeStartCleanupRepository(data);access=WorkspaceAccessRepository(data)
    cleanup.reserve(operation_id=OPERATION_ID,workspace_id=workspace_id)
    now=datetime.now(timezone.utc)
    params=dict(operation_id=OPERATION_ID,workspace_id=workspace_id)
    cleanup.set_image_preparation_pending(**params,pending=True,now=now)
    cleanup.set_image_preparation_pending(**params,pending=True,now=now+timedelta(seconds=50))
    query=dict(workspace_id=workspace_id,project_id=project_id,owner_user_id=21,expected_version=1)
    marker=access.current_image_preparation(**query)
    assert marker=={'started_at':now.isoformat(),'deadline_at':(now+timedelta(seconds=720)).isoformat()}
    assert access.current_image_preparation(**{**query,'owner_user_id':22}) is None
    assert access.current_image_preparation(**{**query,'expected_version':2}) is None
    cleanup.set_image_preparation_pending(**params,pending=False,now=now)
    assert access.current_image_preparation(**query) is None
    operation=host.gateway.declared_v3_models['WorkspaceOperation'].rows[0]
    assert operation['result_json']['runtime_start_request']['request_id']==OPERATION_ID
    operation['state']='cancelled'
    cleanup.set_image_preparation_pending(**params,pending=True,now=now)
    assert access.current_image_preparation(**query) is None and 'image_preparation_started_at' not in operation['result_json']


from security.test_environment_preview import setup,Host,uid

def test_preview_pending_keeps_same_resource_no_lease_and_retries_only_original_preview(setup,monkeypatch):
    """验证预览待处理保持同一资源、无租约且仅重试原始预览"""
    from backend.services import environment_preview as module
    repo,attempt,_=setup;now=datetime.now(timezone.utc);created=repo.create(1,attempt,uid(),now=now)
    host=Host();original=host.prepare_runtime
    def pending(request):
        host.calls.append(('prepare',request))
        raise PluginConflictError(code='RUNTIME_IMAGE_PREPARATION_PENDING',retryable=True,retry_after=10)
    host.prepare_runtime=pending
    monkeypatch.setattr(module,'workspace_runtime_host',lambda _:host)
    plugin=SimpleNamespace(ctx=SimpleNamespace(data=repo.data))
    payload={'preview_id':created['id']}
    assert module.process_preview(plugin,payload,kind='operation')=={'processed':0}
    current=repo.owned(1,created['id']);assert current.fields['state']=='starting' and not current.fields.get('lease_id')
    assert [kind for kind,_ in host.calls]==['prepare']
    host.prepare_runtime=original
    assert module.process_preview(plugin,payload,kind='operation')=={'processed':1}
    assert repo.view(1,created['id'])['state']=='running'
    assert [kind for kind,_ in host.calls]==['prepare','prepare','start']


def test_preview_expired_pending_does_not_resurrect(setup,monkeypatch):
    """验证预览过期待处理不复活"""
    from backend.services import environment_preview as module
    repo,attempt,_=setup;created=repo.create(1,attempt,uid(),now=datetime.now(timezone.utc))
    host=Host()
    def pending(request):
        current=repo.owned(1,created['id']);repo.update(current,{'expires_at':datetime.now(timezone.utc)-timedelta(seconds=1)})
        raise PluginConflictError(code='RUNTIME_IMAGE_PREPARATION_PENDING',retryable=True,retry_after=10)
    host.prepare_runtime=pending;monkeypatch.setattr(module,'workspace_runtime_host',lambda _:host)
    plugin=SimpleNamespace(ctx=SimpleNamespace(data=repo.data))
    module.process_preview(plugin,{'preview_id':created['id']},kind='operation')
    assert repo.owned(1,created['id']).fields['state']=='deleting'
