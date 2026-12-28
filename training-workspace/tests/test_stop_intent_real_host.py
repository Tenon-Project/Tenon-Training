from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from src.plugin_sdk.data import CreateRecord, DataClient, RecordKey, UpdateRecord
from test_v3_lifecycle import _create_payload
from test_v3_lifecycle_real_host import _Gateway, _storage_report
from test_http_api import _request
from workspace_test_manifest import load_test_manifest

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


def _intent_setup(workspace_database, monkeypatch):
    from src.apps.core.runtime_control.models import RuntimePlacement, RuntimePoolHostMembership
    from src.apps.core.runtime_control.services import RuntimeLeaseService, LeaseResourceReservation
    from src.apps.core.runtime_control.tests.test_runtime_contracts import IMAGE_DIGEST, _create_pool, _create_inventory_host
    from src.apps.plugin.base import PluginContext as HostPluginContext
    from src.apps.plugin.core.capabilities import RuntimeCapabilitySet
    from src.apps.plugin.core.manifest_v2 import normalize_api_v2_data_contract
    from src.apps.plugin.core.sdk_adapter import PluginCapabilityGateway
    from src.plugin_sdk.context import PluginContext as SdkPluginContext
    from backend.repositories import WorkspaceAccessRepository, WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceLifecycleService
    from backend.services.access import WorkspaceAccessService
    from backend.services.stop_intent import WorkspaceStopIntentService
    from backend.runtime_identity import to_workspace_runtime_identity
    from backend.api import _helpers as H

    pool=_create_pool();host=_create_inventory_host(labels={'resource':'enabled'})
    RuntimePoolHostMembership.objects.create(pool=pool,host=host)
    data=DataClient(_Gateway());dispatch=[]
    lifecycle=WorkspaceLifecycleService(WorkspaceLifecycleRepository(data),dispatch.append)
    payload=_create_payload(datetime.now(timezone.utc));payload['runtime_pool_id']=str(pool.id)
    created=lifecycle.create(payload);wid=created['workspace']['id'];pid=created['workspace']['project_id']
    provisioned=lifecycle.complete_create(operation_id=created['operation']['id'],workspace_id=wid,
        expected_version=created['workspace']['version'],result={'provisioned':True})
    start=lifecycle.request_start(workspace_id=wid,project_id=pid,actor_user_id=7,expected_version=provisioned['workspace']['version'],
        operation_id=str(uuid4()),idempotency_key='real-confirm-start')
    starting=lifecycle.begin_operation(operation_id=start['operation']['id'],workspace_id=wid,expected_version=start['workspace']['version'])
    running=lifecycle.complete_start(operation_id=start['operation']['id'],workspace_id=wid,expected_version=starting['workspace']['version'],result={'runtime_ready':True})
    placement=RuntimePlacement.objects.create(resource_id=wid,owner_plugin_id='training-workspace',pool=pool,host=host,
        target_kind=pool.target_kind,host_instance_id=host.host_instance_id,architecture=host.architecture,storage_mode=pool.storage_mode,
        storage_location_ref=f'resource-volume://{wid}',image_digest=IMAGE_DIGEST,security_profile_version=pool.security_profile_version,
        proxy_endpoint_ref=f'runtime-endpoint://{host.id}/{wid}',version=1,is_current=True)
    leases=RuntimeLeaseService();lease=leases.acquire(resource_id=wid,placement_id=str(placement.id),holder_gateway_id='isolated-confirm-gateway',
        idempotency_key='isolated-confirm-active-lease',spec_sha256='7'*64,
        reservation=LeaseResourceReservation(cpu_millicores=1000,memory_bytes=1024,disk_bytes=4096)).lease
    lease=leases.activate(lease_id=str(lease.id),fencing_epoch=lease.fencing_epoch,placement_version=lease.placement_version,runtime_id='isolated-confirm-runtime')
    binding=data.repository('WorkspaceRuntimeBinding').create(CreateRecord({'workspace_id':wid,'pool_id':str(pool.id),
        'placement_id':str(placement.id),'lease_id':str(lease.id),'runtime_operation_id':start['operation']['id'],
        'pool_name':'isolated','pool_target_kind':pool.target_kind,'pool_storage_mode':pool.storage_mode,'placement_version':1,'runtime_state':'active'}),idempotency_key='confirm-active-binding')
    workspace_database['Workspace'].objects.filter(pk=wid).update(version=31)
    manifest=load_test_manifest();grants=normalize_api_v2_data_contract(manifest)
    ctx=HostPluginContext(plugin_id='training-workspace',event_bus=None,registry=None,permissions=['runtime.lease.read'],
        capability_set=RuntimeCapabilitySet(plugin_id='training-workspace',permissions=frozenset({'runtime.lease.read'}),cache_namespaces=grants.cache_namespaces),
        sandbox_disabled=True,plugin_dir='.')
    plugin=SimpleNamespace(plugin_id='training-workspace',context=ctx,plugin_dir='.')
    gateway=PluginCapabilityGateway(plugin,manifest);sdk=SdkPluginContext('training-workspace',gateway);plugin._bound_sdk_context=lambda:sdk
    cache=sdk.cache.namespace('stop_intents')
    resolve=lambda candidate:to_workspace_runtime_identity(gateway.call('runtime.lease.resolve',candidate))
    resolve_usage=lambda candidate,lease_id:to_workspace_runtime_identity(gateway.call('runtime.lease.resolve_usage',candidate,lease_id))
    now=[datetime.now(timezone.utc)]
    intents=WorkspaceStopIntentService(WorkspaceLifecycleRepository(data),cache=cache,resolve_lease=resolve,resolve_usage_lease=resolve_usage,now=lambda:now[0])
    access=WorkspaceAccessService(WorkspaceAccessRepository(data),lifecycle=lifecycle,resolve_project_role=lambda actor,project:'admin' if actor.user_id==9 else 'member',
        list_runtime_pools=lambda actor:[],stop_intents=intents)
    monkeypatch.setattr(H,'access_service',lambda:access)
    return data,dispatch,access,intents,now,wid,pid,lease,binding,resolve,resolve_usage


def _get(pid,wid,actor=9):
    from backend.api.workspaces import get_workspace
    response=get_workspace(_request('GET',user_id=actor),pid,wid)
    assert response.status_code==200 and 'no-store' in response['Cache-Control']
    return json.loads(response.content)['data']


def _post(pid,wid,body,actor=9):
    from backend.api.workspaces import stop_workspace
    response=stop_workspace(_request('POST',body,user_id=actor),pid,wid)
    return response.status_code,json.loads(response.content)


def _body(confirmed,token=True):
    value={'expected_version':confirmed['workspace_version'],'operation_id':str(uuid4()),'idempotency_key':'confirm-stop-'+uuid4().hex}
    if token:value['stop_intent']=confirmed['token']
    return value


def test_manager_confirmed_stop_requires_current_intent_and_matches_replay_mode(workspace_database,monkeypatch):
    data,dispatch,access,intents,now,wid,pid,lease,binding,resolve,usage=_intent_setup(workspace_database,monkeypatch)
    intent=_get(pid,wid)['stop_intent']
    body=_body(intent)
    assert _post(pid,wid,{**body,'allow_unsaved':True,'stop_intent':'bad'})[0]==409
    assert _post(pid,wid,{**{k:v for k,v in body.items() if k!='stop_intent'},'allow_unsaved':True})[0]==409
    status,result=_post(pid,wid,{**body,'allow_unsaved':True})
    assert status==202,result
    record=data.repository('WorkspaceOperation').get(key=RecordKey(body['operation_id']))
    assert record.fields['request_json']['stop_allow_unsaved'] is True
    assert _post(pid,wid,body)[0]==409
    assert _post(pid,wid,{**body,'allow_unsaved':True})[0]==202


def test_actual_stop_intent_admits_only_telemetry_drift_and_idempotent_replay(workspace_database,monkeypatch):
    from backend.api.workspaces import get_workspace
    data,dispatch,access,intents,now,wid,pid,lease,binding,resolve,usage=_intent_setup(workspace_database,monkeypatch)
    detail=_get(pid,wid);confirmed=detail['stop_intent'];assert confirmed['workspace_version']==detail['version']==31
    assert get_workspace(_request('GET',user_id=8),pid,wid).status_code==404
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(_storage_report,{'workspace_id':wid,'lease_id':str(lease.id),'placement_version':1},1).result(timeout=15)
    assert data.repository('Workspace').get(key=RecordKey(wid)).version==32
    assert _post(pid,wid,_body(confirmed,False))[0]==409
    wrong=_body(confirmed);wrong['stop_intent']='x'*43
    assert _post(pid,wid,wrong)[1]['code']=='training_workspace.stop_intent_stale'
    assert _post(pid,wid,_body(confirmed),actor=7)[1]['code']=='training_workspace.stop_intent_stale'
    assert workspace_database['WorkspaceOperation'].objects.filter(workspace_id=wid,kind='stop').count()==0
    body=_body(confirmed);status,result=_post(pid,wid,body)
    assert status==202 and result['data']['workspace']['state']=='stopping'
    assert result['data']['operation']['expected_workspace_version']==32
    assert dispatch[-1]['workspace_version']==33
    assert confirmed['token'] not in json.dumps(result)
    assert workspace_database['WorkspaceOperation'].objects.filter(workspace_id=wid,kind='stop').count()==1
    # An expired token still replays exactly the already accepted operation; never authorizes a new one.
    now[0]+=timedelta(seconds=121)
    assert _post(pid,wid,body)[0]==202
    assert _post(pid,wid,_body(confirmed))[1]['code']=='training_workspace.stop_intent_stale'
    assert workspace_database['WorkspaceOperation'].objects.filter(workspace_id=wid,kind='stop').count()==1


@pytest.mark.parametrize('mutation',('dirty','settings','owner','newer','lease_epoch','revoking','expiry','state','project'))
def test_actual_intent_requires_new_confirmation_for_changed_facts(workspace_database,monkeypatch,mutation):
    from src.apps.core.runtime_control.models import RuntimeLease
    from src.apps.core.runtime_control.services import RuntimeLeaseService
    data,dispatch,access,intents,now,wid,pid,lease,binding,resolve,usage=_intent_setup(workspace_database,monkeypatch)
    confirmed=_get(pid,wid)['stop_intent']
    if mutation in {'dirty','settings','owner','state','project'}:
        current=data.repository('Workspace').get(key=RecordKey(wid))
        fields={'dirty':{'unsaved_file_count':1,'dirty_state':'dirty'},'settings':{'idle_timeout_seconds':current.fields['idle_timeout_seconds']+1},
            'owner':{'owner_user_id':8},'state':{'state':'idle'},'project':{'project_id':str(uuid4())}}[mutation]
        data.repository('Workspace').update(current.key,UpdateRecord(fields),expected_version=current.version)
    elif mutation=='newer':
        data.repository('WorkspaceOperation').create(CreateRecord({'workspace_id':wid,'actor_user_id':7,'kind':'stop','state':'failed','expected_workspace_version':31}),idempotency_key='confirmed-other-stop')
    elif mutation=='lease_epoch':
        RuntimeLease.objects.filter(pk=lease.id).update(fencing_epoch=lease.fencing_epoch+1)
    elif mutation=='revoking':
        RuntimeLeaseService().begin_revoke(lease_id=str(lease.id),fencing_epoch=lease.fencing_epoch,placement_version=lease.placement_version,reason='user_requested')
    elif mutation=='expiry':
        now[0]+=timedelta(seconds=121)
    status,result=_post(pid,wid,_body(confirmed))
    assert status in {409,404}
    if status==409: assert result['code']=='training_workspace.stop_intent_stale'
    assert workspace_database['WorkspaceOperation'].objects.filter(workspace_id=wid,kind='stop').count()==(1 if mutation=='newer' else 0)


def test_require_new_stop_confirmation_after_cache_loss(workspace_database, monkeypatch):
    from hashlib import sha256

    data, dispatch, access, intents, now, wid, pid, lease, binding, resolve, usage = _intent_setup(workspace_database, monkeypatch)
    confirmed = _get(pid, wid)['stop_intent']
    lost_digest = sha256(confirmed['token'].encode()).hexdigest()
    original = intents._cache
    def get_after_loss(*, key):
        if key.fields['token_hash'] == lost_digest:
            return None
        return original.get(key=key)
    monkeypatch.setattr(intents, '_cache', SimpleNamespace(add=original.add, get=get_after_loss))
    status, result = _post(pid, wid, _body(confirmed))
    assert status == 409 and result['code'] == 'training_workspace.stop_intent_stale'
    assert workspace_database['WorkspaceOperation'].objects.filter(workspace_id=wid, kind='stop').count() == 0
    fresh = _get(pid, wid)['stop_intent']
    assert fresh['token'] != confirmed['token']
    status, result = _post(pid, wid, _body(fresh))
    assert status == 202, result
    assert workspace_database['WorkspaceOperation'].objects.filter(workspace_id=wid, kind='stop').count() == 1
