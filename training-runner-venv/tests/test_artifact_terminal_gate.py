"""产物清理任务的终态门控：先分类回执再回收工作区，超时只结算不重采。"""
import os,sys,importlib.util
from pathlib import Path
from unittest.mock import Mock
import pytest
kind='venv'
from backend import event_handlers as M
from backend.services import lifecycle,state_cache
@pytest.fixture
def f(monkeypatch):
 """装配内存版缓存与桩依赖，返回清理任务处理器所需的夹具集合。"""
 from types import SimpleNamespace as NS
 import importlib
 services=importlib.import_module(M.__package__+'.services')
 # 运行时函数通过真实包属性做导入，该属性可能已被插件测试装载流程重载。
 state_cache=importlib.import_module(M.__package__+".services.state_cache")
 lifecycle=importlib.import_module(M.__package__+".services.lifecycle")
 monkeypatch.setattr(services,"state_cache",state_cache,raising=False)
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
 """回执分类先于工作区回收：必需产物失败时暂停发布，成功才回收。"""
 def call(_,api,**kw):
  """按产物接口返回结算回执与失败清单，并记录调用顺序。"""
  f.order.append((api,kw.get('finalize_only',False)))
  if api=='training.artifacts.prepare': return {'finalizing_receipts':[{'index':0,'status':'missing'}],'transfer_id':'transfer','files':[{'path':'best'}]}
  if api=='training.artifacts.finish': return {'finished':True,'failed_required':['best'] if required_failed else [],'failed_paths':['best'] if required_failed else []}
  return {'finalized':True}
 f.plugin.call_plugin_api.side_effect=call
 result=M.cleanup_task_handler(f.plugin,{'exec_handle_id':'handle','collection_request_id':'req','collection_transfer_id':'transfer'})
 if required_failed:
  assert result['publication_paused']; f.cleaned.assert_not_called()
  assert f.order==[('training.artifacts.prepare',False),('training.artifacts.finish',False),('training.artifacts.cleanup_done',True)]
 else:
  assert result['cleaned'] and f.order==[('training.artifacts.prepare',False),('training.artifacts.finish',False),('training.artifacts.cleanup_done',True),('cleanup',False),('training.artifacts.cleanup_done',False)]
def test_finalization_error_no_reclaim(f):
 """结算阶段抛异常时不得回收工作区，避免丢失未结算的产物。"""
 def call(_,api,**kw):
  """准备阶段返回已过期，其余 Core 调用一律抛错。"""
  if api=='training.artifacts.prepare':return {'files':[],'expired':True}
  raise RuntimeError('core unavailable')
 f.plugin.call_plugin_api.side_effect=call
 assert not M.cleanup_task_handler(f.plugin,{'exec_handle_id':'handle'})['cleaned']
 f.cleaned.assert_not_called()
def test_deadline_finalizes_not_recollect(f):
 """超过采集期限只做结算，不再重新采集，也不回收工作区。"""
 def call(_,api,**kw):
  """准备阶段返回已过期，其余调用返回结算完成并记录顺序。"""
  f.order.append((api,kw.get('finalize_only',False)))
  if api=='training.artifacts.prepare':return {'files':[],'expired':True}
  return {'finalized':True}
 f.plugin.call_plugin_api.side_effect=call
 assert M.cleanup_task_handler(f.plugin,{'exec_handle_id':'handle','collection_attempt':60})['publication_paused']
 assert f.order==[('training.artifacts.prepare',False),('training.artifacts.cleanup_done',True)]
 f.cleaned.assert_not_called()
def test_active_collection_retries_without_reclaim(f):
 """采集仍在进行中时只重排队列，不回收工作区。"""
 f.plugin.call_plugin_api.return_value={'files':[],'pending':True}
 assert not M.cleanup_task_handler(f.plugin,{'exec_handle_id':'handle'})['cleaned']
 f.cleaned.assert_not_called();f.plugin.host_enqueue_task.assert_called_once()
@pytest.mark.parametrize("state", [
    {"last_known_state": "running"},
    {"terminal_delivery_pending": True},
    {"terminal_flush_pending": True},
])
def test_cleanup_waits_for_terminal_logs_and_delivery(f, state):
    """进程仍在运行或终态日志/投递未完成时，清理必须挂起等待。"""
    f.cache["handle"].update(state)
    result = M.cleanup_task_handler(f.plugin, {"exec_handle_id": "handle"})
    assert result["delivery_pending"] and not result["cleaned"]
    f.cleaned.assert_not_called()
    f.plugin.call_plugin_api.assert_not_called()


def test_recovery_rejects_stale_generation_and_pending_logs(f):
    """恢复流程拒绝过期 attempt 世代与仍有待投递日志的执行句柄。"""
    item = {"exec_handle_id": "handle", "job_id": "job", "node_uuid": "node",
            "attempt_generation": 1, "process_terminal": True}
    f.plugin.call_plugin_api.return_value = {"items": [item]}
    f.cache["handle"]["attempt_generation"] = 2
    assert M.recover_artifact_cleanup(f.plugin, {})["recovered"] == 0
    f.cache["handle"].update(attempt_generation=1, terminal_flush_pending=True)
    assert M.recover_artifact_cleanup(f.plugin, {})["recovered"] == 0
    f.plugin.host_enqueue_task.assert_not_called()


def test_stale_restart_recovery(f):
 """重启后的陈旧清理可被恢复入队，且重复恢复不会重复投递。"""
 f.cache['handle']['collection_activity_at']=0
 f.plugin.call_plugin_api.return_value={'items':[{'exec_handle_id':'handle','job_id':'job','project_id':'project','node_uuid':'node','resource_id':'resource','state':'completed','actor_context':{},'process_terminal':True}]}
 assert M.recover_artifact_cleanup(f.plugin,{})['recovered']==1
 assert M.recover_artifact_cleanup(f.plugin,{})['recovered']==0


def test_sixty_real_retry_callbacks_preserve_original_on_exhaustion_and_pause(f,tmp_path):
 """60 次真实重试耗尽后暂停发布且保留原始产物，后续重入不改变结论。"""
 source=tmp_path/"arbitrary-declared-path.bin"
 source.write_bytes(b"unique original")
 f.cleaned.side_effect=lambda *_: (source.unlink() or True)
 def call(_, api, **kw):
  """准备阶段返回待采集文件，清理阶段断言只结算并返回暂停发布。"""
  if api=='training.artifacts.prepare':
   return {'files':[{'path':'model.bin'}]}
  if api=='training.artifacts.cleanup_done':
   assert kw['finalize_only'] is True
   return {'publication_paused': True, 'finalized': False}
  raise AssertionError(api)
 f.plugin.call_plugin_api.side_effect=call
 payload={'exec_handle_id':'handle'}
 for index in range(60):
  assert not M.cleanup_task_handler(f.plugin,payload)['cleaned']
  payload=f.plugin.host_enqueue_task.call_args.args[2]
  assert payload['collection_attempt']==index+1
 assert M.cleanup_task_handler(f.plugin,payload)['publication_paused']
 assert f.plugin.host_enqueue_task.call_count==60
 assert source.read_bytes()==b"unique original"
 f.cleaned.assert_not_called()
 f.plugin.call_plugin_api.return_value={'files':[],'publication_paused':True}
 f.plugin.call_plugin_api.side_effect=None
 assert M.cleanup_task_handler(f.plugin,payload)['publication_paused']
 f.cleaned.assert_not_called()

def test_old_queued_cleanup_generation_cannot_pause_resumed_publication(f):
 """旧世代排队的清理任务只能标记为陈旧，不得暂停已恢复的发布。"""
 f.plugin.call_plugin_api.return_value={'files':[],'expired':True,'publication_epoch':1}
 assert M.cleanup_task_handler(f.plugin,{'exec_handle_id':'handle','collection_attempt':60})['stale_collection']
 f.cleaned.assert_not_called(); f.plugin.host_enqueue_task.assert_not_called()

def test_durable_confirmed_bytes_reset_stall_after_partial_batch_exception(f):
 """批次中途异常后，已持久化的确认字节数把停滞的采集重试重置为新的一轮。"""
 f.cache['handle']['collection_progress_bytes']=524288
 f.plugin.call_plugin_api.return_value={'files':[{'path':'large.bin'}],'publication_progress_bytes':1048576}
 result=M.cleanup_task_handler(f.plugin,{'exec_handle_id':'handle','collection_attempt':60})
 assert not result['cleaned']
 next_payload=f.plugin.host_enqueue_task.call_args.args[2]
 assert next_payload['collection_attempt']==0
 assert f.cache['handle']['collection_progress_bytes']==1048576
 f.cleaned.assert_not_called()
