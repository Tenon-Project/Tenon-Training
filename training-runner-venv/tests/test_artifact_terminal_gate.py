import os,sys,importlib.util
from pathlib import Path
from unittest.mock import Mock
import pytest
kind='venv'
from backend import event_handlers as M
from backend.services import lifecycle,state_cache
@pytest.fixture
def f(monkeypatch):
 from types import SimpleNamespace as NS
 plugin=Mock();deps=Mock();cache={'handle':{'job_id':'job','node_uuid':'node','collect_artifacts':True,'actor_context':{},'last_known_state':'completed'}}
 monkeypatch.setattr(M,'_build_lifecycle_deps',lambda *_:deps);monkeypatch.setattr(M,'_delete_secret_redactions',lambda *_:None)
 monkeypatch.setattr(state_cache,'load_exec_state',lambda handle:cache.get(handle))
 monkeypatch.setattr(state_cache,'update_exec_state',lambda handle,**kw:cache[handle].update(kw))
 monkeypatch.setattr(state_cache,'save_exec_state',lambda handle,value:cache.update({handle:value}))
 order=[];cleaned=Mock(side_effect=lambda *a:(order.append(('cleanup',a[1])) or True));monkeypatch.setattr(lifecycle,'do_cleanup',cleaned)
 receipt={'index':0,'status':'missing'}
 result={'data':{'receipts':[receipt]}} if kind=='docker' else {'result':{'receipts':[receipt]}}
 deps.get_node_operation_result.return_value={'status':'completed','result':result}
 return NS(plugin=plugin,deps=deps,cache=cache,order=order,cleaned=cleaned)
@pytest.mark.parametrize('required_failed',[True,False])
def test_receipts_classify_before_reclaim(f,required_failed):
 def call(_,api,**kw):
  f.order.append((api,kw.get('finalize_only',False)))
  if api=='training.artifacts.prepare': return {'finalizing_receipts':[{'index':0,'status':'missing'}],'transfer_id':'transfer','files':[{'path':'best'}]}
  if api=='training.artifacts.finish': return {'finished':True,'failed_required':['best'] if required_failed else [],'failed_paths':['best'] if required_failed else []}
  return {'finalized':True}
 f.plugin.call_plugin_api.side_effect=call
 result=M.cleanup_task_handler(f.plugin,{'exec_handle_id':'handle','collection_request_id':'req','collection_transfer_id':'transfer'})
 assert result['cleaned'] and f.order==[('training.artifacts.prepare',False),('training.artifacts.finish',False),('training.artifacts.cleanup_done',True),('cleanup',False),('training.artifacts.cleanup_done',False)]
def test_finalization_error_no_reclaim(f):
 def call(_,api,**kw):
  if api=='training.artifacts.prepare':return {'files':[],'expired':True}
  raise RuntimeError('core unavailable')
 f.plugin.call_plugin_api.side_effect=call
 assert not M.cleanup_task_handler(f.plugin,{'exec_handle_id':'handle'})['cleaned']
 f.cleaned.assert_not_called()
def test_deadline_finalizes_not_recollect(f):
 def call(_,api,**kw):
  f.order.append((api,kw.get('finalize_only',False)))
  if api=='training.artifacts.prepare':return {'files':[],'expired':True}
  return {'finalized':True}
 f.plugin.call_plugin_api.side_effect=call
 assert M.cleanup_task_handler(f.plugin,{'exec_handle_id':'handle','collection_attempt':60})['cleaned']
 assert f.order==[('training.artifacts.prepare',False),('training.artifacts.cleanup_done',True),('cleanup',False),('training.artifacts.cleanup_done',False)]
def test_active_collection_retries_without_reclaim(f):
 f.plugin.call_plugin_api.return_value={'files':[],'pending':True}
 assert not M.cleanup_task_handler(f.plugin,{'exec_handle_id':'handle'})['cleaned']
 f.cleaned.assert_not_called();f.plugin.host_enqueue_task.assert_called_once()
def test_stale_restart_recovery(f):
 f.cache['handle']['collection_activity_at']=0
 f.plugin.call_plugin_api.return_value={'items':[{'exec_handle_id':'handle','job_id':'job','project_id':'project','node_uuid':'node','resource_id':'resource','state':'completed','actor_context':{},'process_terminal':True}]}
 assert M.recover_artifact_cleanup(f.plugin,{})['recovered']==1
 assert M.recover_artifact_cleanup(f.plugin,{})['recovered']==0
