from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from src.plugin_sdk.data import RecordKey, UpdateRecord
from test_stop_intent_real_host import _intent_setup
from test_v3_lifecycle_real_host import _storage_report

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


def _setup(workspace_database, monkeypatch):
    from backend.repositories import WorkspaceLifecycleRepository, WorkspaceRuntimeEventRepository
    from backend.services.lifecycle import WorkspaceLifecycleService
    from backend.services.runtime_events import WorkspaceRuntimeEventService
    from backend.services.runtime_self_stop import WorkspaceNativeStopService
    data,dispatch,access,intents,now,wid,pid,lease,binding,resolve,usage=_intent_setup(workspace_database,monkeypatch)
    workspace=data.repository('Workspace').get(key=RecordKey(wid))
    data.repository('Workspace').update(workspace.key,UpdateRecord({'name':'private-editor-7','resource_class':'private-editor-default'}),expected_version=workspace.version)
    lifecycle=WorkspaceLifecycleService(WorkspaceLifecycleRepository(data),dispatch.append)
    repository=WorkspaceRuntimeEventRepository(data)
    check=[]
    def require(project,owner):
        assert (project,owner)==(pid,7)
        check.append((project,owner));return 1
    native=WorkspaceNativeStopService(repository,lifecycle=lifecycle,intents=intents,require_code_access=require)
    ingress=WorkspaceRuntimeEventService(repository,resolve_runtime_lease=resolve,resolve_runtime_usage_lease=usage,native_stop_action=native.handle)
    def event(name,inputs,**updates):
        return {'workspace_id':wid,'lease_id':str(lease.id),'fencing_epoch':lease.fencing_epoch,
            'placement_version':lease.placement_version,'nonce':str(uuid4()),'deadline':int(datetime.now(timezone.utc).timestamp()*1000)+10000,
            'event_type':'action','payload':{'name':name,'input':inputs}, **updates}
    def activity(unsaved):
        status={'dirty_state':'dirty','unsaved_file_count':unsaved,'git_change_count':1,'active_terminal_count':1,'active_task_count':0,'debug_active':False}
        return ingress.handle(event('',{},event_type='activity',payload={'kind':'document','occurred_at':datetime.now(timezone.utc).isoformat().replace('+00:00','Z'),'status':status}))
    return data,dispatch,intents,wid,pid,lease,lifecycle,ingress,event,activity,check


def test_native_stop_real_event_authority_saved_ack_and_failed_status(workspace_database,monkeypatch):
    from backend.exceptions import WorkspaceConflictError, WorkspaceValidationError
    from backend.repositories import WorkspaceRuntimeOperationRepository
    data,dispatch,intents,wid,pid,lease,lifecycle,ingress,event,activity,check=_setup(workspace_database,monkeypatch)
    assert ingress.handle(event('workspace_stop_intent',{}))=={'ok':False,'error_code':'workspace_stop_save_required'}
    activity(1)
    assert ingress.handle(event('workspace_stop_intent',{}))=={'ok':False,'error_code':'workspace_stop_save_required'}
    activity(0)
    confirmed=ingress.handle(event('workspace_stop_intent',{}))
    assert confirmed['ok'] and confirmed['workspace']['unsaved_file_count']==0 and confirmed['workspace']['git_change_count']==1
    assert 'owner_user_id' not in confirmed['workspace'] and 'project_id' not in confirmed['workspace']
    body={'expected_version':confirmed['stop_intent']['workspace_version'],'operation_id':str(uuid4()),
          'idempotency_key':'native-stop-'+uuid4().hex,'stop_intent':confirmed['stop_intent']['token']}
    with pytest.raises(WorkspaceValidationError):
        ingress.handle(event('workspace_stop_request',{**body,'workspace_id':str(uuid4())}))
    with pytest.raises(WorkspaceConflictError):
        ingress.handle(event('workspace_stop_request',body,fencing_epoch=lease.fencing_epoch+1))
    with pytest.raises(WorkspaceValidationError, match='lease.lease_id'):
        ingress.handle(event('workspace_stop_request',body,workspace_id=str(uuid4())))
    # A manager token cannot be reused through the lower-privilege runtime channel.
    manager=intents.issue(workspace_id=wid,project_id=pid,actor_user_id=7,allow_project_admin=False,
        expected_version=confirmed['stop_intent']['workspace_version'])
    assert manager
    wrong={**body,'stop_intent':manager['token']}
    assert ingress.handle(event('workspace_stop_request',wrong))=={'ok':False,'error_code':'stop_intent_stale'}
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(_storage_report,{'workspace_id':wid,'lease_id':str(lease.id),'placement_version':lease.placement_version},1).result(timeout=10)
    result=ingress.handle(event('workspace_stop_request',body))
    assert result=={'ok':True,'accepted':True,'operation_id':body['operation_id'],'state':'pending'}
    operation=data.repository('WorkspaceOperation').get(key=RecordKey(body['operation_id']))
    assert operation.fields['request_json']['stop_intent_channel']=='runtime'
    assert operation.fields['expected_workspace_version']>body['expected_version']
    assert body['stop_intent'] not in str(operation.fields)
    assert dispatch[-1]['operation_id']==body['operation_id']
    assert ingress.handle(event('workspace_stop_request',body))==result
    assert workspace_database['WorkspaceOperation'].objects.filter(workspace_id=wid,kind='stop').count()==1
    assert ingress.handle(event('workspace_stop_status',{'operation_id':body['operation_id']}))=={'ok':True,'state':'pending'}
    assert ingress.handle(event('workspace_stop_status',{'operation_id':str(uuid4())}))=={'ok':False,'error_code':'workspace_stop_unavailable'}
    lifecycle.begin_operation(operation_id=body['operation_id'],workspace_id=wid,expected_version=dispatch[-1]['workspace_version'])
    assert ingress.handle(event('workspace_stop_status',{'operation_id':body['operation_id']}))=={'ok':True,'state':'running'}
    checkpoint={'lease_id':str(lease.id),'fencing_epoch':lease.fencing_epoch,'placement_version':lease.placement_version}
    WorkspaceRuntimeOperationRepository(data).checkpoint_stop_binding(operation_id=body['operation_id'],checkpoint=checkpoint)
    rejected=lifecycle.reject_save_blocked_stop(operation_id=body['operation_id'],workspace_id=wid,checkpoint=checkpoint)
    assert rejected['workspace']['state']=='running'
    assert ingress.handle(event('workspace_stop_status',{'operation_id':body['operation_id']}))=={'ok':True,'state':'failed','error_code':'runtime_stop_save_blocked'}
    activity(1)
    replay=ingress.handle(event('workspace_stop_request',body))
    assert replay=={'ok':True,'accepted':True,'operation_id':body['operation_id'],'state':'failed'}
    assert ingress.handle(event('workspace_stop_request',{**body,'operation_id':str(uuid4()),'idempotency_key':'different-native-'+uuid4().hex}))=={'ok':False,'error_code':'workspace_stop_save_required'}
    assert workspace_database['WorkspaceOperation'].objects.filter(workspace_id=wid,kind='stop').count()==1
    assert check and all(item==(pid,7) for item in check)


def test_native_confirmed_stop_allows_unsaved_with_explicit_intent_and_no_cross_mode_replay(workspace_database,monkeypatch):
    data,dispatch,intents,wid,pid,lease,lifecycle,ingress,event,activity,check=_setup(workspace_database,monkeypatch)
    activity(1)
    assert ingress.handle(event('workspace_stop_intent',{}))=={'ok':False,'error_code':'workspace_stop_save_required'}
    confirmed=ingress.handle(event('workspace_stop_intent',{'allow_unsaved':True}))
    assert confirmed['ok'] and confirmed['workspace']['unsaved_file_count']==1
    body={'expected_version':confirmed['stop_intent']['workspace_version'],'operation_id':str(uuid4()),
          'idempotency_key':'confirmed-native-stop-'+uuid4().hex,'stop_intent':confirmed['stop_intent']['token'],'allow_unsaved':True}
    assert ingress.handle(event('workspace_stop_request',{k:v for k,v in body.items() if k!='allow_unsaved'}))['ok'] is False
    result=ingress.handle(event('workspace_stop_request',body))
    assert result['ok'] and result['accepted']
    operation=data.repository('WorkspaceOperation').get(key=RecordKey(body['operation_id']))
    assert operation.fields['request_json']['stop_allow_unsaved'] is True
    assert ingress.handle(event('workspace_stop_request',body))==result
    assert ingress.handle(event('workspace_stop_request',{k:v for k,v in body.items() if k!='allow_unsaved'}))['ok'] is False


def test_native_stop_refuses_non_private_or_changed_owner_context(workspace_database,monkeypatch):
    data,dispatch,intents,wid,pid,lease,lifecycle,ingress,event,activity,check=_setup(workspace_database,monkeypatch)
    activity(0)
    workspace=data.repository('Workspace').get(key=RecordKey(wid))
    data.repository('Workspace').update(workspace.key,UpdateRecord({'owner_user_id':8}),expected_version=workspace.version)
    assert ingress.handle(event('workspace_stop_intent',{}))=={'ok':False,'error_code':'workspace_stop_unavailable'}
    assert workspace_database['WorkspaceOperation'].objects.filter(workspace_id=wid,kind='stop').count()==0


def test_actual_plugin_native_handler_enqueues_existing_worker_after_ack_window(workspace_database,monkeypatch):
    import backend
    from types import SimpleNamespace
    from backend.services import code_access
    data,dispatch,intents,wid,pid,lease,lifecycle,ingress,event,activity,check=_setup(workspace_database,monkeypatch)
    activity(0)
    queued=[]
    plugin=SimpleNamespace(ctx=SimpleNamespace(data=data,cache=SimpleNamespace(namespace=lambda name:intents._cache)),
        host_enqueue_task=lambda *args,**kwargs:queued.append((args,kwargs)))
    monkeypatch.setattr(backend,'get_plugin',lambda plugin_id:plugin)
    monkeypatch.setattr(backend,'workspace_runtime_host',lambda _:SimpleNamespace(resolve_runtime_lease=intents._resolve_lease,
        resolve_runtime_usage_lease=intents._resolve_usage_lease))
    monkeypatch.setattr(code_access,'require_code_access',lambda service,project,owner:1)
    details=backend.runtime_event_handler(event('workspace_stop_intent',{}))
    assert details['ok']
    operation_id=str(uuid4());body={'expected_version':details['stop_intent']['workspace_version'],'operation_id':operation_id,
        'idempotency_key':'wired-native-stop-'+uuid4().hex,'stop_intent':details['stop_intent']['token']}
    accepted=backend.runtime_event_handler(event('workspace_stop_request',body))
    assert accepted=={'ok':True,'accepted':True,'operation_id':operation_id,'state':'pending'}
    assert len(queued)==1
    args,kwargs=queued[0]
    assert args[:2]==('default','training_workspace.operation')
    assert args[2]['operation_id']==operation_id and args[2]['kind']=='stop'
    assert kwargs=={'idempotency_key':f'workspace-operation:{operation_id}','delay_seconds':2}
    assert body['stop_intent'] not in str(args)
    assert backend.runtime_event_handler(event('workspace_stop_status',{'operation_id':operation_id}))=={'ok':True,'state':'pending'}


def _unknown_status(ingress, event, *, unsaved=0, age=0):
    from datetime import timedelta
    timestamp=(datetime.now(timezone.utc)-timedelta(seconds=age)).isoformat().replace('+00:00','Z')
    status={'dirty_state':'unknown','unsaved_file_count':unsaved,'git_change_count':0,'active_terminal_count':1,
        'active_task_count':0,'debug_active':False}
    return ingress.handle(event('',{},event_type='activity',payload={'kind':'document','occurred_at':timestamp,'status':status}))


def _document_proof(wid,lease,**overrides):
    return {'version':1,'workspace_id':wid,'lease_id':str(lease.id),'fencing_epoch':lease.fencing_epoch,
        'checked_at':datetime.now(timezone.utc).isoformat().replace('+00:00','Z'),'unsaved_file_count':0,
        'dirty_documents_truncated':False,'document_collection_failed':False,'save_all_succeeded':True,'git_summary_state':'unknown',**overrides}


def test_git_unknown_requires_fresh_document_only_proof_and_binds_native_token(workspace_database,monkeypatch):
    from datetime import timedelta
    data,dispatch,intents,wid,pid,lease,lifecycle,ingress,event,activity,check=_setup(workspace_database,monkeypatch)
    _unknown_status(ingress,event)
    assert ingress.handle(event('workspace_stop_intent',{}))=={'ok':False,'error_code':'workspace_stop_save_required'}
    stale=(datetime.now(timezone.utc)-timedelta(seconds=30)).isoformat().replace('+00:00','Z')
    future=(datetime.now(timezone.utc)+timedelta(seconds=20)).isoformat().replace('+00:00','Z')
    invalid=[{'workspace_id':str(uuid4())},{'lease_id':str(uuid4())},{'fencing_epoch':lease.fencing_epoch+1},
        {'version':True},{'unsaved_file_count':1},{'unsaved_file_count':False},{'save_all_succeeded':False},
        {'document_collection_failed':True},{'dirty_documents_truncated':True},{'git_summary_state':'known'},
        {'checked_at':stale},{'checked_at':future},{'checked_at':'2026-12-99T00:00:00Z'},{'extra':True}]
    for change in invalid:
        proof=_document_proof(wid,lease,**change)
        assert ingress.handle(event('workspace_stop_intent',{'document_proof':proof}))=={'ok':False,'error_code':'workspace_stop_save_required'},change
    _unknown_status(ingress,event,unsaved=1)
    assert ingress.handle(event('workspace_stop_intent',{'document_proof':_document_proof(wid,lease)}))=={'ok':False,'error_code':'workspace_stop_save_required'}
    _unknown_status(ingress,event,age=20)
    assert ingress.handle(event('workspace_stop_intent',{'document_proof':_document_proof(wid,lease)}))=={'ok':False,'error_code':'workspace_stop_save_required'}
    _unknown_status(ingress,event)
    first=_document_proof(wid,lease)
    intent=ingress.handle(event('workspace_stop_intent',{'document_proof':first}))
    assert intent['ok'] and intent['workspace']['dirty_state']=='unknown' and intent['workspace']['unsaved_file_count']==0
    body={'expected_version':intent['stop_intent']['workspace_version'],'operation_id':str(uuid4()),
          'idempotency_key':'git-unknown-native-stop-'+uuid4().hex,'stop_intent':intent['stop_intent']['token']}
    assert ingress.handle(event('workspace_stop_request',body))=={'ok':False,'error_code':'workspace_stop_save_required'}
    assert ingress.handle(event('workspace_stop_request',{**body,'document_proof':_document_proof(wid,lease,lease_id=str(uuid4()))}))=={'ok':False,'error_code':'workspace_stop_save_required'}
    assert ingress.handle(event('workspace_stop_request',{**body,'document_proof':_document_proof(wid,lease,checked_at=stale)}))=={'ok':False,'error_code':'workspace_stop_save_required'}
    older=(datetime.fromisoformat(first['checked_at'].replace('Z','+00:00'))-timedelta(seconds=1)).isoformat().replace('+00:00','Z')
    assert ingress.handle(event('workspace_stop_request',{**body,'document_proof':_document_proof(wid,lease,checked_at=older)}))=={'ok':False,'error_code':'stop_intent_stale'}
    assert workspace_database['WorkspaceOperation'].objects.filter(workspace_id=wid,kind='stop').count()==0
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(_storage_report,{'workspace_id':wid,'lease_id':str(lease.id),'placement_version':lease.placement_version},1).result(timeout=10)
    accepted=ingress.handle(event('workspace_stop_request',{**body,'document_proof':_document_proof(wid,lease)}))
    assert accepted=={'ok':True,'accepted':True,'operation_id':body['operation_id'],'state':'pending'}
    row=data.repository('WorkspaceOperation').get(key=RecordKey(body['operation_id']))
    assert 'document_proof' not in row.fields['request_json'] and row.fields['expected_workspace_version']>body['expected_version']
    # Omit proof only for the exact committed idempotent replay, never another operation.
    assert ingress.handle(event('workspace_stop_request',body))==accepted
    second={**body,'operation_id':str(uuid4()),'idempotency_key':'new-unknown-stop-'+uuid4().hex}
    assert ingress.handle(event('workspace_stop_request',second))=={'ok':False,'error_code':'stop_intent_stale'}
    assert workspace_database['WorkspaceOperation'].objects.filter(workspace_id=wid,kind='stop').count()==1
