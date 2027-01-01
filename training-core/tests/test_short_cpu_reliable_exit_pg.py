"""Exact CPU-only fast-exit before Job running projection, using real PG/RustFS."""
from datetime import timedelta
from decimal import Decimal
import subprocess,sys,time,os,base64
import pytest
from django.utils import timezone
import training_core_test_factories as F
from test_dispatch_ledger_pg import _prepare,_runner,deliver_prepared_single_entries
from test_job_log_export_live import guarded,_frame
from test_reliable_exit_pg import NODE
from backend.repositories import dispatch_ledger as ledger
from backend.repositories.job_queries import JobQueryRepository
from backend.repositories.log_ingest import LogIngestRepository
from backend.services.reliable_logs import ReliableLogStore,ReliableOutputScope
pytestmark=pytest.mark.django_db(transaction=True)

@pytest.mark.parametrize("race", [False, True])
def test_real_cpu_fast_exit_dispatching_before_running_projection(monkeypatch,guarded,race):
 import importlib,backend
 from backend.services import artifact_delivery as D, guarded_artifacts as G
 from backend.services.log_ingest_v3 import LogIngestV3Service
 from backend.repositories.settlement import SettlementUnitOfWork
 port,deps=guarded
 data,repo,job,batch,build,core=_prepare('venv',False,node=NODE)
 F.make_user_pool(user_id=7,total=None)
 from backend.artifact_delivery import ArtifactOutput
 bundle=dict(job.repro_bundle_json or {})
 bundle['artifact_outputs']=[ArtifactOutput('model','model.bin','other',True).to_payload()]
 F.get_model('TrainingJob').objects.filter(pk=job.id).update(repro_bundle_json=bundle,actual_gpu_hours=None)
 # Real local process exits immediately. Authenticated Node receipt shape
 # below is a controlled fixture of the production signed probe contract.
 command=[sys.executable,'-c','print("cpu fast exit")']
 proc=subprocess.Popen(command,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
 stdout,stderr=proc.communicate(timeout=5)
 assert proc.returncode==0 and stdout==b'cpu fast exit\n' and not stderr
 finished=int(time.time())
 resource=f'pid:{proc.pid}'
 launches=[]; core_commits=[]
 def runner(_,api,___,payload):
  launches.append(api)
  return {**_runner(job,'venv',payload,node=NODE),'resource_id':resource}
 def racing_core(api,payload):
  if api=='training.job.dispatch.commit.v3':
   core_commits.append(payload['expected_job_version'])
   if race and len(core_commits)==1:
    from backend.services.job_deletion import touch_job
    with data.transaction() as tx:
     touch_job(tx,str(job.id),str(job.project_id),dispatch_source='tracking-run')
  return core(api,payload)
 delivered=deliver_prepared_single_entries(batch,repo,build_envelope=build,deliver_core=racing_core,deliver_runner=runner,durable_dispatch=True)
 assert delivered.counts.acknowledged==1
 assert launches==['training.runner.dispatch.v3'] and len(core_commits)==(2 if race else 1)
 job.refresh_from_db()
 assert job.state=='dispatching' and job.started_at is None
 F.bind_declared_worker_plugin(monkeypatch)
 tracking=importlib.import_module('backend.services.tracking')
 with F.sdk_call_context(caller_plugin_id='training-runner-venv',target_plugin_id='training-core',capability='plugin.api',callable_name='training.runner.execution.register'):
  tracking.api_register_runner_execution(job_id=str(job.id),exec_handle_id=job.runner_exec_handle,resource_id=resource,node_uuid=NODE,runner_kind='venv')
 attempt=F.get_model('TrainingJobAttempt').objects.get(job_id=job.id)
 # Preserve the actual observed fractional-second ordering observed in the
 # canary (the DB registration follows the rounded Node finish second).
 at=timezone.datetime.fromtimestamp(finished+.755,tz=timezone.now().tzinfo)
 F.get_model('TrainingJobAttempt').objects.filter(pk=attempt.pk).update(started_at=at)
 attempt.refresh_from_db(); job.refresh_from_db()
 assert attempt.state=='running' and job.state=='dispatching' and job.started_at is None
 assert attempt.started_at.timestamp()==finished+.755
 assert not F.get_model('GpuAllocation').objects.filter(job_id=job.id).exists()
 assert F.get_model('NodeComputeReservation').objects.filter(job_id=job.id,active=True).count()==1
 handle=job.runner_exec_handle; jid=str(job.id)
 p=ledger._payload(ledger._lookup(data,handle))
 assert p['phase']=='done' and p['request']['allocation_ids']==[]
 scope=ReliableOutputScope(jid,handle,NODE,'venv')
 store=ReliableLogStore(data,LogIngestRepository(data),deps)
 first=_frame(job,handle,NODE,0,'stdout',0,b'cpu ')
 last=_frame(job,handle,NODE,1,'stdout',len(first.redacted),b'fast exit\n',first.redacted)
 assert store.store(first)['ack_global_seq']==0
 assert store.store(last)['ack_global_seq']==1
 assert store.seal(scope,1,False,1)['terminal_ack_sequence']==1
 process={'status':'completed','exit_code':0,'finished_at':finished,'pid':proc.pid}
 process['quiescence_receipt']={'version':1,'workload_id':jid,'exec_handle_id':handle,'attempt_id':handle,
    'generation':p['intent']['entry_version'],'pid':proc.pid,'finished_at':finished,'status':'completed','exit_code':0,'output_final_seq':1,'output_capture_incomplete':False}
 reliable_logs=importlib.import_module('backend.services.reliable_logs')
 workers_live=importlib.import_module('backend.services.workers_live_v3')
 monkeypatch.setattr(workers_live,'log_ingest_service_v3',lambda _:LogIngestV3Service(data,deps))
 with F.sdk_call_context(caller_plugin_id='training-runner-venv',target_plugin_id='training-core',capability='plugin.api',callable_name='training.logs.seal_output'):
  exit_service=importlib.import_module('backend.services.reliable_exit')
  real_attempt=exit_service._attempt
  observed=real_attempt(data,JobQueryRepository(data).get(jid)).fields['started_at']
  assert isinstance(observed,str) and '.755' in observed
  from src.plugin_sdk.data import RecordDTO
  from datetime import datetime,timezone as utc
  def malformed_start(value):
   def read(active,actual_job):
    row=real_attempt(active,actual_job)
    return RecordDTO(row.key,{**row.fields,'started_at':value},row.version,row.relations,row.created)
   return read
  for invalid in ('not-a-time','2026-12-25T19:34:31.755','2026-12-25','9999-99-99T99:99:99+00:00',
                  datetime.fromtimestamp(finished), datetime.fromtimestamp(finished+1,tz=utc.utc).isoformat(),None):
   with monkeypatch.context() as m:
    m.setattr(exit_service,'_attempt',malformed_start(invalid))
    with pytest.raises(Exception,match='可靠退出缺少真实开始及结束时间'):
     reliable_logs.api_seal_reliable_output(jid,exec_handle_id=handle,node_uuid=NODE,final_sequence=1,capture_incomplete=False,ack_sequence=1,terminal_process=process)
   assert F.get_model('NodeComputeReservation').objects.filter(job_id=job.id,active=True).count()==1
   attempt.refresh_from_db()
   assert 'reliable_exit' not in attempt.artifact_delivery_json
   assert not F.get_model('JobOutboxEvent').objects.filter(aggregate_id=job.id,event_type__startswith='training.job.reliable_exit.').exists()
  wrong={**process,'quiescence_receipt':{**process['quiescence_receipt'],'generation':p['intent']['entry_version']+1}}
  with pytest.raises(Exception,match='计算资源静止证明与原始派发不匹配'):
   reliable_logs.api_seal_reliable_output(jid,exec_handle_id=handle,node_uuid=NODE,final_sequence=1,capture_incomplete=False,ack_sequence=1,terminal_process=wrong)
  assert F.get_model('NodeComputeReservation').objects.filter(job_id=job.id,active=True).count()==1
  result=reliable_logs.api_seal_reliable_output(jid,exec_handle_id=handle,node_uuid=NODE,final_sequence=1,capture_incomplete=False,ack_sequence=1,terminal_process=process)
  assert result['reliable_exit']['released'] and Decimal(result['reliable_exit']['actual_gpu_hours'])==0
  assert reliable_logs.api_seal_reliable_output(jid,exec_handle_id=handle,node_uuid=NODE,final_sequence=1,capture_incomplete=False,ack_sequence=1,terminal_process=process)==result
 assert F.get_model('NodeComputeReservation').objects.filter(job_id=job.id,active=True).count()==0
 assert repo.get_queue_entry_by_job(jid).state=='dispatched'
 assert JobQueryRepository(data).get(jid).state=='dispatching'
 # Actual artifact collection and terminal completion are independent of a
 # running projection ever having become visible.
 D=importlib.import_module('backend.services.artifact_delivery')
 terminal=importlib.import_module('backend.scheduler.services.terminal_events_v3')
 monkeypatch.setattr(D,'_artifact_storage',lambda:port)
 monkeypatch.setattr(backend._get_plugin(),'publish_event',lambda *_:None,raising=False)
 from backend.services.job_query import update_state
 def core_call(_plugin,api,**kwargs):
  if api=='training.job.update_state':
   kwargs.pop('actor_context',None)
   return update_state(caller_plugin_id='training-scheduler',**kwargs)
  if api=='training.budget.settle':
   result=SettlementUnitOfWork(data).settle(job_id=jid,actual_gpu_hours=kwargs['actual_gpu_hours'],outcome=kwargs['outcome'],actor_user_id=0,caller_plugin_id='training-scheduler',now=timezone.now())
   return {'final_state':result.result.final_state}
  raise AssertionError(api)
 monkeypatch.setattr(terminal,'_core_call',core_call)
 bind={'job_id':jid,'exec_handle_id':handle,'node_uuid':NODE}
 with F.sdk_call_context(caller_plugin_id='training-runner-venv',target_plugin_id='training-core'):
  plan=D.api_prepare_runner_artifacts(**bind)
  raw=os.urandom(1024*1024+17)
  for offset in range(0,len(raw),G.CHUNK_LIMIT):
   part=raw[offset:offset+G.CHUNK_LIMIT]
   assert D.api_push_runner_artifact_chunk(**bind,transfer_id=plan['transfer_id'],index=0,offset=offset,chunk_sha256=G.hash_bytes(part),body_b64=base64.b64encode(part).decode())['next_offset']==offset+len(part)
  receipt=[{'index':0,'status':'ready','size_bytes':len(raw),'sha256':G.hash_bytes(raw)}]
  assert D.api_finish_runner_artifacts(**bind,transfer_id=plan['transfer_id'],receipts=receipt)['finished']
  assert D.api_runner_artifact_cleanup_done(**bind,finalize_only=True)['finalized']
  assert D.api_runner_artifact_cleanup_done(**bind)['cleaned']
 job.refresh_from_db()
 assert job.state=='completed' and job.actual_gpu_hours==0
 assert F.get_model('JobOutboxEvent').objects.filter(aggregate_id=job.id,event_type='training.job.settled').count()==1
 assert repo.get_queue_entry_by_job(jid).state=='done'
