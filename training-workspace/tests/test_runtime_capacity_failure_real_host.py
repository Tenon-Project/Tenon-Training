from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.plugin_sdk.data import DataClient, RecordKey
from test_v3_lifecycle import _create_payload
from test_v3_lifecycle_real_host import _Gateway
from test_http_api import _request

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]
GIB = 1024**3


def test_live_capacity_failure_persists_and_private_editor_reports_only_current_owner(workspace_database, monkeypatch):
    from src.apps.core.runtime_control.tests.test_runtime_contracts import IMAGE_DIGEST, _create_pool, _create_inventory_host
    from src.apps.core.runtime_control.models import RuntimePoolHostMembership
    from src.apps.plugin.tests.ports.test_runtime_control_port import _gateway
    from backend.repositories import WorkspaceAccessRepository, WorkspaceLifecycleRepository, WorkspaceRuntimeOperationRepository, WorkspaceImageRolloutRepository
    from backend.repositories.runtime_start_cleanup import WorkspaceRuntimeStartCleanupRepository
    from backend.services.lifecycle import WorkspaceLifecycleService
    from backend.services.runtime_operations import WorkspaceRuntimeOperationService
    from backend.services.image_rollout import WorkspaceImageRolloutService
    from backend.services.access import WorkspaceAccessService
    from backend.api import _helpers as H, workspaces
    from backend.dtos import ActorContext

    pool = _create_pool(cpu_capacity_millicores=4000, memory_capacity_bytes=4*GIB,disk_capacity_bytes=50*GIB)
    host = _create_inventory_host(labels={'resource':'enabled'},allocated_cpu_millicores=1000,
        allocated_memory_bytes=4*GIB,allocated_disk_bytes=20*GIB,running_count=1)
    RuntimePoolHostMembership.objects.create(pool=pool,host=host)
    gateway = _gateway({'runtime.control','runtime.read'})
    list_pools = lambda actor: gateway.call('runtime.pools.list',actor)
    data = DataClient(_Gateway()); dispatch=[]
    life = WorkspaceLifecycleService(WorkspaceLifecycleRepository(data),dispatch.append)
    payload = _create_payload(datetime.now(timezone.utc))
    payload.update(name='private-editor-7',resource_class='private-editor-default',runtime_pool_id=str(pool.id),
        cpu_millicores=1000,memory_bytes=4*GIB,disk_bytes=20*GIB)
    created=life.create(payload); wid=created['workspace']['id']; pid=created['workspace']['project_id']
    provisioned=life.complete_create(operation_id=created['operation']['id'],workspace_id=wid,
        expected_version=created['workspace']['version'],result={'provisioned':True})
    scheduled=life.request_start(workspace_id=wid,project_id=pid,actor_user_id=7,
        expected_version=provisioned['workspace']['version'],operation_id=str(uuid4()),idempotency_key='isolated-real-capacity-start')
    old_id=scheduled['operation']['id']
    monkeypatch.setattr(WorkspaceImageRolloutService,'start_candidates',lambda *args,**kwargs:{
        'candidates':[{'architecture':'x86_64','image_digest':IMAGE_DIGEST}],
        'cpu_millicores':1000,'memory_bytes':4*GIB,'disk_bytes':20*GIB})
    def no_external(*args,**kwargs): pytest.fail('failed admission must not offer runtime or revoke unrelated credentials')
    runtime=WorkspaceRuntimeOperationService(WorkspaceRuntimeOperationRepository(data),lifecycle=life,
        image_rollout=WorkspaceImageRolloutService(WorkspaceImageRolloutRepository(data)),list_runtime_pools=list_pools,
        resolve_runtime_lease=no_external, resolve_runtime_absence=no_external,prepare_runtime=no_external,
        start_runtime=no_external,stop_runtime=no_external,cancel_runtime_start=no_external,
        choose_runtime_target=lambda value: gateway.call('runtime.placement.choose',{**value,'diagnose':True}),
        capability_service=SimpleNamespace(revoke_workspace=no_external),start_cleanup_repository=WorkspaceRuntimeStartCleanupRepository(data),
        require_code_access=lambda project,user:1,require_code_policy=lambda workspace,version:None)
    handled=runtime.process(dispatch[-1])
    op=handled['operation']; assert op['state']=='failed' and op['error_code']=='runtime_pool_capacity_unavailable'
    assert handled['workspace']['state']=='failed' and handled['workspace']['desired_state']=='running'
    details=op['result_json']['start_failure_details']
    assert details['requested']['memory_bytes']==4*GIB and details['available']['memory_bytes']==0
    assert details['scope']=='pool' and details['dimensions']==['memory']
    assert str(host.id) not in str(details)
    assert workspace_database['WorkspaceReservation'].objects.get(workspace_id=wid).state=='released'
    access=WorkspaceAccessService(WorkspaceAccessRepository(data),lifecycle=life,
        resolve_project_role=lambda actor,project:'admin' if actor.user_id==9 else 'member',
        list_runtime_pools=lambda actor:list_pools(actor.to_plugin_payload()),require_code_access=lambda *_:1)
    monkeypatch.setattr(H,'access_service',lambda:access)
    response=workspaces.get_private_editor(_request('GET',user_id=7),pid)
    assert response.status_code==200
    payload=json.loads(response.content)['data']
    assert payload['workspace']['id']==wid and payload['start_failure']=={'code':op['error_code'],'details':details}
    # Even a project admin sees only their own private editor, not another member's error.
    other=json.loads(workspaces.get_private_editor(_request('GET',user_id=9),pid).content)['data']
    assert other=={'workspace':None}
    foreign=json.loads(workspaces.get_private_editor(_request('GET',user_id=7),str(uuid4())).content)['data']
    assert foreign=={'workspace':None}
    # Explicit re-open gets one new operation; no stale failure on the new pending workspace.
    reopened=access.open_private_editor(ActorContext(user_id=7,username='user-7',is_superuser=False),project_id=pid)
    assert reopened['workspace']['state']=='queued' and 'start_failure' not in reopened
    assert dispatch[-1]['operation_id']!=old_id and workspace_database['WorkspaceOperation'].objects.filter(workspace_id=wid,kind='start').count()==2
    assert 'start_failure' not in access.get_private_editor(ActorContext(user_id=7,username='user-7',is_superuser=False),project_id=pid)
    # The old failure remains durable audit history; it cannot replace current operation state.
    assert data.repository('WorkspaceOperation').get(key=RecordKey(old_id)).fields['error_code']=='runtime_pool_capacity_unavailable'
    # A concurrent explicit start accepted during GET must not return a stale terminal failure.
    newer_id=dispatch[-1]['operation_id']
    second_failure=life.fail_operation(operation_id=newer_id,workspace_id=wid,error_code='runtime_pool_capacity_unavailable',
        error_message='capacity temporarily unavailable',error_details=details)
    original=WorkspaceAccessRepository.current_start_failure
    once=[]
    def concurrently_started(self, **kwargs):
        if not once:
            once.append(True)
            life.request_start(workspace_id=wid,project_id=pid,actor_user_id=7,
                expected_version=second_failure['workspace']['version'],operation_id=str(uuid4()),idempotency_key='isolated-capacity-concurrent-retry')
        return original(self,**kwargs)
    monkeypatch.setattr(WorkspaceAccessRepository,'current_start_failure',concurrently_started)
    raced=access.get_private_editor(ActorContext(user_id=7,username='user-7',is_superuser=False),project_id=pid)
    assert raced['workspace']['state']=='queued' and 'start_failure' not in raced and len(once)==1



@pytest.mark.parametrize(('pool_state','expected_code'), [('capacity','runtime_pool_placement_unavailable'),('down','runtime_pool_down'),('draining','runtime_pool_draining'),('missing','runtime_pool_missing')])
def test_first_editor_open_reports_status_without_allocating_storage(workspace_database,monkeypatch,pool_state,expected_code):
    from backend.repositories import WorkspaceAccessRepository, WorkspaceLifecycleRepository
    from backend.services.access import WorkspaceAccessService
    from backend.services.lifecycle import WorkspaceLifecycleService
    from backend.services.editor_repository import EditorRepository
    from backend.dtos import RuntimePoolPolicy
    from backend.api import _helpers as H,workspaces
    data=DataClient(_Gateway());pid=str(uuid4());pool_id=str(uuid4());repo_id=str(uuid4())
    pool={'id':pool_id,'name':'isolated','target_kind':'panel_local','storage_mode':'node_local','architectures':['x86_64'],
        'health':'unavailable' if pool_state=='down' else 'healthy','draining':pool_state=='draining','available':False}
    repo=EditorRepository.parse({'project_id':pid,'repository_id':repo_id,'user_id':7,'membership_version':1,
        'name':'isolated','url':'ssh://git@git.example.test/team/isolated.git','web_url':'https://git.example.test/team/isolated','default_branch':'main'},project_id=pid,user_id=7)
    access=WorkspaceAccessService(WorkspaceAccessRepository(data),lifecycle=WorkspaceLifecycleService(WorkspaceLifecycleRepository(data)),
        resolve_project_role=lambda *_:'member',list_runtime_pools=lambda actor:[] if pool_state=='missing' else [pool],
        require_code_access=lambda *_:1,resolve_editor_repository=lambda *_:repo,
        runtime_pool_policy=RuntimePoolPolicy(allowed_target_kinds=frozenset({'panel_local'}),default_pool_id=pool_id,allow_project_pool_selection=False))
    monkeypatch.setattr(H,'access_service',lambda:access)
    response=workspaces.ensure_private_editor(_request('POST',user_id=7),pid)
    assert response.status_code==409
    value=json.loads(response.content);assert value['code']=='training_workspace.'+expected_code and value['details']=={} and value['retryable'] is False
    for name in ('Workspace','WorkspaceOperation','WorkspaceReservation'):
        assert workspace_database[name].objects.count()==0
