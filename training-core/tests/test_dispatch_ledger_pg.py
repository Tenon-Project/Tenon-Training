"""Actual PostgreSQL dispatch state/queue/receipt chain; only remote runner transport stubbed."""
from datetime import timedelta
from types import SimpleNamespace
import pytest
from django.db import connection
from django.utils import timezone
from test_guarded_owned_purge_db import _facts,_client,_store,Conflict as StoreConflict,IDORError as StoreIDORError
from test_reliable_logs import Ports
import training_core_test_factories as F
from backend.repositories import dispatch_ledger as ledger
from backend.repositories.training_job_states import TrainingJobDispatchStateRepository
from backend.services.v3_scheduler_job_state import SchedulerJobStateV3Service
from backend.services.v3_scheduler_job_api import _request,_response
from backend.scheduler.repositories import SchedulerDataRepository,SingleEntryDispatchCandidate
from backend.scheduler.services.scheduler_tick_v3 import (AuthoritativeSingleNodeJob,RunnerSelection,prepare_single_entry_dispatch)
from backend.scheduler.services.scheduler_preparation_v3 import SchedulerPreparationBatch,SchedulerPreparationCounts
from backend.scheduler.services.scheduler_delivery_v3 import deliver_prepared_single_entries,_core_request
from backend.scheduler.services.scheduler_runner_envelope_v3 import build_single_entry_runner_envelope,RunnerGpuIndexBinding
from backend.scheduler.services.dispatch_reconcile import run_due_dispatch_reconciles,API
from backend.services.reliable_logs import ReliableOutputScope
from backend.services.job_deletion import touch_job
from src.plugin_sdk.workload import JobSpecForRunner
from src.plugin_sdk.runner_dispatch import RunnerDispatchUncertainError
from src.plugin_sdk.errors import PluginConflictError

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.postgresql]


def _prepare(kind='docker',gpu=False,*,node='node-1'):
    project,exp,job=_facts('queued');job.runner_kind=kind;job.runner_exec_handle='';job.assigned_node_uuids_json=[]
    if gpu:
        job.gpu_request_json={'kind':'gpu','count':1,'vendor':'nvidia','min_memory_gb':0}
    job.save(update_fields=['runner_kind','runner_exec_handle','assigned_node_uuids_json','gpu_request_json'])
    if gpu:
        F.get_model('GpuDevice').objects.create(node_uuid=node,accelerator_id='gpu-0',vendor='nvidia',model='P4',total_memory_bytes=8*1024**3)
    data=_client();repo=SchedulerDataRepository(data);q=repo.enqueue_queue_entry(job_id=str(job.id),priority=0)
    candidate=SingleEntryDispatchCandidate(q.id,q.job_id,q.priority,q.submitted_at,q.state,q.attempts,q.last_error,q.state_changed_at,q.version)
    from backend.scheduler.compute_resources import ComputePlacement,ComputeResources
    compute=ComputePlacement(ComputeResources(2,1024**3),((node,ComputeResources(8,8*1024**3)),))
    def resolve(_):return AuthoritativeSingleNodeJob(str(job.id),str(project.id),job.version,'queued',kind,1,'nvidia' if gpu else 'cpu',0,(node,),gpu_request_kind='gpu' if gpu else 'cpu',compute=compute)
    outcome=prepare_single_entry_dispatch(repo,candidate=candidate,resolve_job=resolve,
        resolve_runner=lambda j:RunnerSelection(j.job_id,kind,'training-runner-'+kind))
    batch=SchedulerPreparationBatch((candidate,),(outcome,),SchedulerPreparationCounts(1,1,0,0,0,0,0))
    assert outcome.intent is not None
    def build(intent):
        env={'kind':'docker','image':'python:3.12'} if kind=='docker' else {'kind':'venv','python_version':'3.12','packages':['pytest']}
        spec=JobSpecForRunner(job_id=str(job.id),project_id=str(project.id),env_preset_version_spec=env,entrypoint='python',args=('-m','test'),
            env_vars=(),working_dir='/workspace',timeout_seconds=300,repro_bundle={},dataset_version_refs=(),secret_refs=(),code_repo_ref={},submitted_by_user_id=7)
        bindings=tuple(RunnerGpuIndexBinding(a.allocation_id,a.gpu_device_id,a.mig_slice_id,intent.node_uuid,index) for index,a in enumerate(intent.allocations))
        return build_single_entry_runner_envelope(intent,spec,bindings,7)
    def core(api,payload):
        if api=='training.job.update_state':
            from backend.services.job_query import update_state
            return update_state(
                caller_plugin_id='training-scheduler',
                job_id=payload['job_id'],
                new_state=payload['new_state'],
                runner_exec_handle=payload.get('runner_exec_handle'),
                runner_kind=payload.get('runner_kind'),
                started_at_ts=payload.get('started_at_ts'),
            )
        service=SchedulerJobStateV3Service(data,caller_plugin_id='training-scheduler')
        binding=_request(payload)
        if api=='training.job.dispatch.ensure.v3':return _response(service.ensure_dispatch(binding),delegation_reference='initial-delegation')
        assert api=='training.job.dispatch.commit.v3';return _response(service.commit_dispatch(binding))
    return data,repo,job,batch,build,core


def _runner(job,kind,payload,*,lose=False,node='node-1'):
    data=_client();handle='dispatch-'+payload['dispatch_id'];scope=ReliableOutputScope(str(job.id),handle,node,kind)
    from backend.services.tracking import _repo,_ensure_attempt_row
    with data.transaction() as tx:
        touch_job(tx,str(job.id),str(job.project_id),dispatch_source='tracking-run')
        _ensure_attempt_row(_repo(tx),job,runner_exec_handle=handle,runner_kind=kind,assigned_node_uuids=(node,))
    store=_store(job,Ports());assert store.open(scope)['opened'];assert store.open(scope)['opened']
    if lose:raise RunnerDispatchUncertainError('synthetic lost response after actual durable V8 open')
    return _receipt(payload,kind,node=node)


def _receipt(payload,kind,*,node='node-1'):return {'dispatch_id':payload['dispatch_id'],'job_id':payload['job_id'],'runner_kind':kind,
    'runner_plugin_id':'training-runner-'+kind,'exec_handle_id':'dispatch-'+payload['dispatch_id'],'node_uuid':node,'resource_id':'verified-runner-resource'}


@pytest.mark.parametrize('kind,gpu',[('docker',False),('venv',False),('docker',True),('venv',True)])
def test_real_pg_normal_v8_ensure_open_commit_ack(kind,gpu):
    assert connection.vendor=='postgresql'
    data,repo,job,batch,build,core=_prepare(kind,gpu)
    calls=[]
    def runner(plugin,api,ref,payload):
        calls.append(api);return _runner(job,kind,payload)
    result=deliver_prepared_single_entries(batch,repo,build_envelope=build,deliver_core=core,deliver_runner=runner,durable_dispatch=True)
    assert result.counts.acknowledged==1 and calls==['training.runner.dispatch.v3'],result.items
    job.refresh_from_db();assert job.state=='dispatching';assert repo.get_queue_entry_by_job(str(job.id)).state=='dispatched'
    row=ledger._lookup(data,job.runner_exec_handle);p=ledger._payload(row)
    assert p['phase']=='done' and [x[1] for x in p['advances']]==['tracking-run','reliable-open']
    assert job.version==p['last_job_version']+1
    assert len(p['compute'])==1 and p['compute'][0]['cpu_count']==2
    assert len(p['intent']['allocations'])==int(gpu)
    assert F.get_model('TrainingJobAttempt').objects.filter(job_id=job.id,runner_exec_handle=job.runner_exec_handle).count()==1


def test_real_pg_unknown_cas_blocks_commit():
    data,repo,job,batch,build,core=_prepare()
    def runner(plugin,api,ref,payload):
        receipt=_runner(job,'docker',payload);current=F.get_model('TrainingJob').objects.get(pk=job.id)
        F.get_model('TrainingJob').objects.filter(pk=job.id).update(version=current.version+1)
        return receipt
    result=deliver_prepared_single_entries(batch,repo,build_envelope=build,deliver_core=core,deliver_runner=runner,durable_dispatch=True)
    assert result.counts.core_commit_retryable==1
    job.refresh_from_db();assert job.state=='allocating' and repo.get_queue_entry_by_job(str(job.id)).state=='allocating'


@pytest.mark.parametrize("kind", ["docker", "venv"])
def test_real_pg_trusted_advance_between_rebase_and_commit_retries_only_core(kind):
    data,repo,job,batch,build,core=_prepare(kind)
    launches=[];commit_versions=[]
    def runner(_plugin,api,_ref,payload):
        launches.append(api)
        return _runner(job,kind,payload)
    def racing_core(api,payload):
        if api=='training.job.dispatch.commit.v3':
            commit_versions.append(payload['expected_job_version'])
            if len(commit_versions) <= 2:
                # A genuine Runner ingress CAS lands after Scheduler's rebase.
                with data.transaction() as tx:
                    touch_job(tx,str(job.id),str(job.project_id),dispatch_source='tracking-run')
        return core(api,payload)
    result=deliver_prepared_single_entries(batch,repo,build_envelope=build,deliver_core=racing_core,
        deliver_runner=runner,durable_dispatch=True)
    assert result.counts.acknowledged==1,result.items
    assert launches==['training.runner.dispatch.v3']
    assert len(commit_versions)==3 and commit_versions==list(range(commit_versions[0],commit_versions[0]+3))
    job.refresh_from_db()
    assert job.state=='dispatching' and repo.get_queue_entry_by_job(str(job.id)).state=='dispatched'
    p=ledger._payload(ledger._lookup(data,job.runner_exec_handle))
    assert p['phase']=='done' and p['last_job_version']+1==job.version
    assert F.get_model('TrainingJobAttempt').objects.filter(job_id=job.id,runner_exec_handle=job.runner_exec_handle).count()==1


def test_real_pg_venv_exhausted_commit_race_is_due_and_reconciles_without_relaunch():
    data,repo,job,batch,build,core=_prepare('venv')
    launches=[];commit_versions=[]
    def runner(_plugin,api,_ref,payload):
        launches.append(api)
        receipt=_runner(job,'venv',payload)
        F.get_model('TrainingJobAttempt').objects.filter(job_id=job.id,runner_exec_handle=receipt['exec_handle_id']).update(
            runner_resource_id=receipt['resource_id'],state='running')
        return receipt
    def racing_core(api,payload):
        if api=='training.job.dispatch.commit.v3':
            commit_versions.append(payload['expected_job_version'])
            with data.transaction() as tx:
                touch_job(tx,str(job.id),str(job.project_id),dispatch_source='tracking-run')
        return core(api,payload)
    result=deliver_prepared_single_entries(batch,repo,build_envelope=build,deliver_core=racing_core,
        deliver_runner=runner,durable_dispatch=True)
    assert result.counts.core_commit_retryable==1
    assert len(commit_versions)==3 and launches==['training.runner.dispatch.v3']
    job.refresh_from_db(); handle=job.runner_exec_handle
    row=ledger._lookup(data,handle)
    assert ledger._payload(row)['phase']=='issued' and ledger.parse_datetime_value(row.fields['publish_claimed_at']) <= timezone.now()
    assert job.state=='allocating'
    probes=[]
    class Plugin:
        ctx=SimpleNamespace(data=data)
        def host_issue_invocation_delegation(self,**kwargs):
            assert kwargs['api_name']==API
            return SimpleNamespace(reference='fresh-exact-reconcile')
    class Adapter:
        def build_envelope(self,intent):return build(intent)
        def deliver_core(self,api,payload):return core(api,payload)
        def deliver_runner(self,plugin,api,ref,payload):
            assert api==API and ref=='fresh-exact-reconcile'
            probes.append(payload['dispatch_id'])
            return _receipt(payload,'venv')
    # No artificial due-time change: the same ledger is already eligible.
    assert run_due_dispatch_reconciles(Plugin(),Adapter(),repo)==1
    assert launches==['training.runner.dispatch.v3'] and probes==[handle[9:]]
    job.refresh_from_db()
    assert job.state=='running' and repo.get_queue_entry_by_job(str(job.id)).state=='dispatched'
    assert ledger._payload(ledger._lookup(data,handle))['phase']=='done'
    assert F.get_model('TrainingJobAttempt').objects.filter(job_id=job.id,runner_exec_handle=handle).count()==1
    assert run_due_dispatch_reconciles(Plugin(),Adapter(),repo)==0


def test_real_pg_expedite_does_not_steal_claim_or_touch_stale_dispatch():
    data,repo,job,batch,build,core=_prepare('venv')
    result=deliver_prepared_single_entries(batch,repo,build_envelope=build,deliver_core=core,
        deliver_runner=lambda _a,_b,_c,p:_runner(job,'venv',p,lose=True),durable_dispatch=True)
    assert result.counts.uncertain==1
    job.refresh_from_db();handle=job.runner_exec_handle
    model=F.get_model('JobOutboxEvent')
    event=model.objects.get(aggregate_id=job.id,event_type=ledger.EVENT)
    future=timezone.now()+timedelta(minutes=5)
    model.objects.filter(pk=event.pk).update(publish_claim_token='dispatch-reconcile:active',publish_claimed_at=future)
    repo.expedite_dispatch_reconcile(handle)
    event.refresh_from_db()
    assert event.publish_claim_token=='dispatch-reconcile:active' and event.publish_claimed_at==future
    model.objects.filter(pk=event.pk).update(publish_claim_token='')
    F.get_model('TrainingJob').objects.filter(pk=job.id).update(runner_exec_handle='dispatch-'+'b'*64)
    repo.expedite_dispatch_reconcile(handle)
    event.refresh_from_db()
    assert event.publish_claimed_at==future
    F.get_model('TrainingJob').objects.filter(pk=job.id).update(runner_exec_handle=handle)
    repo.expedite_dispatch_reconcile(handle)
    event.refresh_from_db()
    assert event.publish_claimed_at<=timezone.now() and event.publish_claim_token==''
    assert ledger._payload(ledger._lookup(data,handle))['phase']=='issued'


@pytest.mark.parametrize("kind", ["docker", "venv"])
def test_real_pg_lost_response_restart_readonly_reconcile(kind):
    data,repo,job,batch,build,core=_prepare(kind);launch=[]
    def runner(plugin,api,ref,payload):
        launch.append(api);return _runner(job,kind,payload,lose=True)
    result=deliver_prepared_single_entries(batch,repo,build_envelope=build,deliver_core=core,deliver_runner=runner,durable_dispatch=True)
    assert result.counts.uncertain==1 and launch==['training.runner.dispatch.v3']
    job.refresh_from_db();handle=job.runner_exec_handle
    if kind == "venv":
        F.get_model("TrainingJobAttempt").objects.filter(job_id=job.id, runner_exec_handle=handle).update(
            runner_resource_id="verified-runner-resource", state="running")
    grants=[];probes=[]
    class Plugin:
        ctx=SimpleNamespace(data=data)
        def host_issue_invocation_delegation(self,**kw):grants.append(kw);return SimpleNamespace(reference='fresh-exact-reconcile')
    class Adapter:
        def __init__(self,available=False):self.available=available
        def build_envelope(self,intent):return build(intent)
        def deliver_core(self,api,payload):return core(api,payload)
        def deliver_runner(self,plugin,api,ref,payload):
            probes.append((api,ref,payload['dispatch_id']))
            assert api==API and ref=='fresh-exact-reconcile'
            if not self.available:raise RunnerDispatchUncertainError('node unavailable')
            return _receipt(payload,kind)
    def due():F.get_model('JobOutboxEvent').objects.filter(aggregate_id=job.id,event_type=ledger.EVENT).update(publish_claimed_at=timezone.now()-timedelta(seconds=1))
    due();assert run_due_dispatch_reconciles(Plugin(),Adapter(False),repo)==0
    job.refresh_from_db();assert job.state=='allocating' and repo.get_queue_entry_by_job(str(job.id)).state=='allocating'
    due();assert run_due_dispatch_reconciles(Plugin(),Adapter(True),repo)==1
    job.refresh_from_db();assert job.state=='running' and repo.get_queue_entry_by_job(str(job.id)).state=='dispatched'
    assert all(g['api_name']==API and g['final_user_id']==7 for g in grants)
    assert probes==[(API,'fresh-exact-reconcile',handle[9:])]*2
    assert ledger._payload(ledger._lookup(data,handle))['phase']=='done'
    assert F.get_model('TrainingJobAttempt').objects.filter(job_id=job.id,runner_exec_handle=handle).count()==1
    assert run_due_dispatch_reconciles(Plugin(),Adapter(True),repo)==0


@pytest.mark.parametrize('kind',['docker','venv'])
def test_real_pg_issued_cancel_release_guards(kind):
    from backend.repositories.cancellation import CancellationUnitOfWork
    data,repo,job,batch,build,core=_prepare(kind,True)
    result=deliver_prepared_single_entries(batch,repo,build_envelope=build,deliver_core=core,
        deliver_runner=lambda _a,_b,_c,p:_runner(job,kind,p,lose=True),durable_dispatch=True)
    assert result.counts.uncertain==1
    job.refresh_from_db();dispatch=job.runner_exec_handle[9:]
    if kind=='docker':
        with pytest.raises(PluginConflictError,match='[Dd]ocker'):CancellationUnitOfWork(data).cancel(str(job.id),actor_user_id=7,now=timezone.now())
        with pytest.raises(PluginConflictError,match='[Dd]ocker'):repo.cancel_queue_entry(job_id=str(job.id))
    else:
        result=CancellationUnitOfWork(data).cancel(str(job.id),actor_user_id=7,now=timezone.now());assert result.state=='allocating'
        assert repo.cancel_queue_entry(job_id=str(job.id)).released_allocations==0
    with pytest.raises((PluginConflictError,ValueError)):repo.release_job_gpu_allocations(str(job.id))
    with pytest.raises((PluginConflictError,ValueError)):repo.requeue_queue_entry(job_id=str(job.id))
    with pytest.raises((PluginConflictError,ValueError)):repo.retry_compensated_queue_entry(job_id=str(job.id),error_message='unproven',retry_limit=5)
    with pytest.raises(PluginConflictError):repo.require_dispatch_reset_safe(str(job.id),dispatch)
    with pytest.raises(PluginConflictError):repo.require_dispatch_reset_safe(str(job.id),'b'*64)
    assert F.get_model('GpuAllocation').objects.filter(job_id=job.id,state='reserved').count()==1
    assert F.get_model('NodeComputeReservation').objects.filter(job_id=job.id,active=True).count()==1


def test_real_pg_existing_cursor_scope_readonly_actor_project_and_no_create():
    data,repo,job,batch,build,core=_prepare()
    def runner(_a,_b,_c,p):
        handle='dispatch-'+p['dispatch_id'];scope=ReliableOutputScope(str(job.id),handle,'node-1','docker');store=_store(job,Ports())
        with pytest.raises(StoreConflict):store.existing_open_scope(scope,actor_user_id=7,project_id=str(job.project_id),project_ids=(str(job.project_id),))
        assert not F.get_model('TrainingReliableOutputCursor').objects.filter(job_id=job.id).exists()
        receipt=_runner(job,'docker',p);job.refresh_from_db();before=job.version
        assert store.existing_open_scope(scope,actor_user_id=7,project_id=str(job.project_id),project_ids=(str(job.project_id),))['exists']
        with pytest.raises(StoreIDORError):store.existing_open_scope(scope,actor_user_id=8,project_id=str(job.project_id),project_ids=(str(job.project_id),))
        with pytest.raises(StoreIDORError):store.existing_open_scope(scope,actor_user_id=7,project_id="wrong-project",project_ids=())
        assert store.existing_open_scope(scope,actor_user_id=7,project_id=str(job.project_id),project_ids=())["exists"]
        job.refresh_from_db();assert job.version==before
        return receipt
    unexpected = []
    def tracked_runner(*args):
        try:
            return runner(*args)
        except Exception as exc:
            unexpected.append(exc)
            raise
    result=deliver_prepared_single_entries(batch,repo,build_envelope=build,deliver_core=core,deliver_runner=tracked_runner,durable_dispatch=True)
    # Delivery intentionally turns unexpected remote failures into uncertainty.
    # In this integration test, surface the original unexpected exception.
    if unexpected:
        raise unexpected[0]
    assert result.counts.acknowledged==1


def test_real_pg_compensation_crash_after_durable_proof_no_runner_relaunch(monkeypatch):
    from src.plugin_sdk.runner_dispatch import RunnerDispatchCompensatedError
    from src.plugin_sdk.data import RecordKey,UpdateRecord
    data,repo,job,batch,build,core=_prepare('docker',True);calls=[]
    original=SchedulerDataRepository.retry_compensated_queue_entry
    def crash(*a,**kw):raise RuntimeError('synthetic restart after durable proven compensation')
    monkeypatch.setattr(SchedulerDataRepository,'retry_compensated_queue_entry',crash)
    def runner(plugin,api,ref,payload):
        calls.append(api);raise RunnerDispatchCompensatedError('actual fixture confirmed no runtime admitted')
    result=deliver_prepared_single_entries(batch,repo,build_envelope=build,deliver_core=core,deliver_runner=runner,durable_dispatch=True)
    assert result.counts.uncertain==1
    job.refresh_from_db();handle=job.runner_exec_handle;p=ledger._payload(ledger._lookup(data,handle));assert p['phase']=='compensating'
    assert F.get_model('GpuAllocation').objects.filter(job_id=job.id,state='reserved').count()==1
    assert F.get_model('NodeComputeReservation').objects.filter(job_id=job.id,active=True).count()==1
    with pytest.raises(PluginConflictError):repo.requeue_queue_entry(job_id=str(job.id))
    with pytest.raises(PluginConflictError):repo.release_job_gpu_allocations(str(job.id))
    monkeypatch.setattr(SchedulerDataRepository,'retry_compensated_queue_entry',original)
    def recovery_core(api,payload):
        assert api=='training.job.update_state' and payload['new_state']=='queued'
        tx=payload['transaction'];rr=tx.repository('TrainingJob');j=rr.get(key=RecordKey(str(job.id)))
        rr.update(j.key,UpdateRecord({'state':'queued','runner_exec_handle':'','runner_kind':'','assigned_node_uuids_json':[],
            'assigned_gpu_alloc_ids_json':[],'state_changed_at':timezone.now()}),expected_version=j.version)
    class Plugin:ctx=SimpleNamespace(data=data)
    class Adapter:
        def deliver_core(self,api,payload):return recovery_core(api,payload)
        def deliver_runner(self,*a):raise AssertionError('compensation must not call runner')
    F.get_model('JobOutboxEvent').objects.filter(aggregate_id=job.id,event_type=ledger.EVENT).update(publish_claimed_at=timezone.now()-timedelta(seconds=1))
    assert run_due_dispatch_reconciles(Plugin(),Adapter(),repo)==1
    job.refresh_from_db();assert job.state=='queued' and not job.runner_exec_handle
    assert repo.get_queue_entry_by_job(str(job.id)).state=='waiting'
    assert F.get_model('GpuAllocation').objects.filter(job_id=job.id,state='released').count()==1
    assert not F.get_model('NodeComputeReservation').objects.filter(job_id=job.id,active=True).exists()
    assert ledger._payload(ledger._lookup(data,handle))['phase']=='compensated' and calls==['training.runner.dispatch.v3']
    assert run_due_dispatch_reconciles(Plugin(),Adapter(),repo)==0


def test_real_pg_commit_lost_ack_then_fast_terminal_retires_exact_cleaned_attempt(monkeypatch):
    from backend.repositories.scheduler_observations import SchedulerObservationRepository
    data,repo,job,batch,build,core=_prepare('docker');original=SchedulerDataRepository.acknowledge_single_entry_dispatch
    def crash(*a,**kw):raise RuntimeError('synthetic lost queue ACK')
    monkeypatch.setattr(SchedulerDataRepository,'acknowledge_single_entry_dispatch',crash)
    result=deliver_prepared_single_entries(batch,repo,build_envelope=build,deliver_core=core,
        deliver_runner=lambda _a,_b,_c,p:_runner(job,'docker',p),durable_dispatch=True)
    assert result.counts.ack_retryable==1
    job.refresh_from_db();handle=job.runner_exec_handle;assert job.state=='dispatching'
    assert ledger._payload(ledger._lookup(data,handle))['phase']=='committed'
    monkeypatch.setattr(SchedulerDataRepository,'acknowledge_single_entry_dispatch',original)
    # External runner/settlement fixture establishes actual durable terminal facts, not synthetic scheduler ACK.
    F.get_model('TrainingJob').objects.filter(id=job.id).update(state='completed',finished_at=timezone.now(),actual_gpu_hours=0)
    F.get_model('TrainingJobAttempt').objects.filter(job_id=job.id,runner_exec_handle=handle).update(state='completed',finished_at=timezone.now())
    repo.complete_terminal_queue_entry(job_id=str(job.id))
    store=_store(job,Ports());scope=ReliableOutputScope(str(job.id),handle,'node-1','docker')
    store.seal(scope,-1,False,ack_sequence=-1,no_capture=True)
    class Plugin:ctx=SimpleNamespace(data=data)
    class Adapter:
        def deliver_runner(self,*a):raise AssertionError('committed ledger must never probe or launch')
        def deliver_core(self,*a):raise AssertionError('terminal retirement must not mutate state')
    def due():F.get_model('JobOutboxEvent').objects.filter(aggregate_id=job.id,event_type=ledger.EVENT).update(publish_claimed_at=timezone.now()-timedelta(seconds=1))
    due();assert run_due_dispatch_reconciles(Plugin(),Adapter(),repo)==0
    assert ledger._payload(ledger._lookup(data,handle))['phase']=='committed'
    SchedulerObservationRepository(data).record('runner.cleanup.completed.verified',{'job_id':str(job.id),'project_id':str(job.project_id),
        'exec_handle_id':handle,'handle_id':handle,'node_uuid':'node-1','runner_kind':'docker','source_plugin':'training-runner-docker',
        'verified_source_plugin':'training-runner-docker','container_id':'a'*64})
    due();assert run_due_dispatch_reconciles(Plugin(),Adapter(),repo)==1
    job.refresh_from_db();assert job.state=='completed' and repo.get_queue_entry_by_job(str(job.id)).state=='done'
    assert ledger._payload(ledger._lookup(data,handle))['phase']=='done'
    assert run_due_dispatch_reconciles(Plugin(),Adapter(),repo)==0


@pytest.mark.parametrize("gpu,blocker", [(False, "none"), (True, "none"),
                                        (False, "identity"), (False, "historical"),
                                        (False, "cancel")])
def test_real_pg_preissue_witness_allows_only_unissued_requeue(gpu, blocker):
    from dataclasses import replace
    from backend.services.job_query import update_state
    from backend.repositories.cancellation_fence import _PREPARED_EVENT

    data, repo, job, batch, build, core = _prepare("venv", gpu)
    initial = batch.outcomes[0].intent
    old_envelope = build(initial)
    original = _core_request(intent=initial, envelope=old_envelope)
    core("training.job.dispatch.ensure.v3", original)
    job.refresh_from_db()
    old_handle = job.runner_exec_handle
    assert old_handle == "dispatch-" + old_envelope.dispatch_id
    assert F.get_model("JobOutboxEvent").objects.filter(
        aggregate_id=job.id, event_type=_PREPARED_EVENT, published=True,
    ).count() == 1

    if blocker == "identity":
        repo.record_venv_dispatch_identity(entry_id=initial.entry_id, job_id=initial.job_id,
            project_id=initial.project_id, dispatch_id=old_envelope.dispatch_id,
            node_uuid=initial.node_uuid, queue_entry_version=initial.entry_version)
    elif blocker == "historical":
        F.get_model("JobOutboxEvent").objects.filter(aggregate_id=job.id, event_type=_PREPARED_EVENT).delete()
    elif blocker == "cancel":
        repo.cancel_queue_entry(job_id=str(job.id))

    # Simulate a legacy queue update between the prepared transaction and RPC.
    F.get_model("QueueEntry").objects.filter(pk=initial.entry_id).update(version=initial.entry_version + 1)
    replay = replace(initial, entry_version=initial.entry_version + 1)
    new_envelope = build(replay)
    assert new_envelope.dispatch_id != old_envelope.dispatch_id
    resets = []

    def reset(transaction):
        resets.append(True)
        update_state(caller_plugin_id="training-scheduler", job_id=str(job.id),
            new_state="queued", runner_exec_handle="", runner_kind="",
            assigned_node_uuids=(), assigned_gpu_alloc_ids=(),
            version_expected=initial.job_version + 1, transaction=transaction)

    repaired = repo.recover_venv_preissue_dispatch(intent=replay,
        dispatch_id=new_envelope.dispatch_id, sync_job=reset)
    job.refresh_from_db()
    queue = repo.get_queue_entry_by_job(str(job.id))
    if blocker == "none":
        assert repaired and resets == [True]
        assert job.state == "queued" and job.runner_exec_handle == "" and queue.state == "waiting"
        assert not job.assigned_node_uuids_json and not job.assigned_gpu_alloc_ids_json
        assert all(item.state == "released" for item in repo.list_job_gpu_allocations(str(job.id)))
        assert repo.recover_venv_preissue_dispatch(intent=replay, dispatch_id=new_envelope.dispatch_id, sync_job=reset) is False
        assert resets == [True] and ledger._lookup(data, old_handle) is None
    else:
        assert repaired is False and resets == []
        assert job.state == "allocating" and job.runner_exec_handle == old_handle and queue.state == "allocating"
