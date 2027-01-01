"""Actual PG transaction/ownership checks; host conditional storage modeled exactly.

Separate host RustFS integration tests exercise storage primitive itself; these
fixtures verify Core never invokes generic writes/deletes for protected bytes.
"""
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from threading import Event, Thread, current_thread
import tarfile
from uuid import uuid4

import pytest
from django.db import close_old_connections, connection
from django.utils import timezone
import training_core_test_factories as F
from training_core_manifest_utils import effective_manifest
from src.apps.core.plugin_services.contracts import PluginInvocationIdentity
from src.apps.plugin.core.manifest_v2 import normalize_api_v2_data_contract
from src.apps.plugin.core.plugin_data import PluginDataGateway
from src.plugin_sdk.data import DataClient
from src.plugin_sdk.errors import PluginConflictError, PluginNotFoundError
from backend.exceptions import Conflict, IDORError, NotFound
from backend.repositories import experiments, project_management
from backend.repositories.log_ingest import LogIngestRepository
from backend.repositories.reliable_output_retention import (GUARDED_PURGE_EVENT, ARCHIVE_INTENT_EVENT,
    consume_guarded_tombstone)
from backend.services.archival_v3 import ArchivalDependencies, ArchivalV3Service
from backend.services.guarded_archive import restore_archive_bundle
from backend.services.log_ingest_v3 import LogIngestV3Service
from backend.services.outbox_publisher_v3 import OutboxPublisherDependencies, OutboxPublisherV3Service, new_claim_token
from backend.services.reliable_logs import ReliableLogStore, ReliableOutputScope, LOG_FRAME_EVENT
from backend.dtos import ActorContext
from test_reliable_logs import Ports, frame

pytestmark=pytest.mark.django_db(transaction=True)

class Gateway:
    def __init__(self):
        self.gateway=PluginDataGateway(plugin_id='training-core',identity=PluginInvocationIdentity(
            caller_plugin_id='training-core',final_user_id=7,project_ids=(),invocation_id=str(uuid4()),source='worker'),
            grants=normalize_api_v2_data_contract(effective_manifest()).plugin_models)
    def call_data(self,repo,operation,request): return self.gateway.call(repo,operation,request)


def _client(): return DataClient(Gateway())
def _scope(job): return ReliableOutputScope(str(job.id),'execution-1','node-1','venv')
def _store(job,ports):
    data=_client(); return ReliableLogStore(data,LogIngestRepository(data),ports.deps())


def _facts(state='running', *, owner_user_id=7):
    project=F.make_project(owner_user_id=owner_user_id); exp=F.make_experiment(project_id=project.id)
    env=F.make_env_preset_version(project_id=project.id)
    job=F.get_model('TrainingJob').objects.create(id=uuid4(),project_id=project.id,experiment_id=exp.id,
        submitted_by_user_id=owner_user_id,state=state,runner_kind='venv',runner_exec_handle='execution-1',
        assigned_node_uuids_json=['node-1'],env_preset_version_id=env.id,gpu_request_json={'count':0,'kind':'cpu'},
        estimated_gpu_hours=Decimal(0),reserved_gpu_hours=Decimal(0),actual_gpu_hours=Decimal(0),
        max_runtime_seconds=3600,entrypoint='train.py',idempotency_key=f'job-{uuid4()}')
    return project,exp,job


def _complete(job):
    job.refresh_from_db(); job.state='completed';job.finished_at=timezone.now();job.version+=1
    job.save(update_fields=['state','finished_at','version'])


def _delete(kind,project,exp):
    data=_client()
    if kind=='project':
        repo=project_management.ProjectManagementRepository(data)
        repo.delete_project_tree(repo.project(str(project.id)),approval_id=str(uuid4()),actor_user_id=7,include_assets=True)
    else:
        repo=experiments.ExperimentRepository(data)
        repo.delete(repo.get(str(exp.id)),approval_id=str(uuid4()),actor_user_id=7)


def _publish(job,ports,event_type):
    store=_store(job,ports)
    def consume(record):
        if record.event_type==LOG_FRAME_EVENT: store.push_receipt(record.payload['receipt_id'])
        elif record.event_type==GUARDED_PURGE_EVENT: consume_guarded_tombstone(record,ports.tombstone)
        else: raise AssertionError('unexpected outbox event')
    service=OutboxPublisherV3Service(_client(),OutboxPublisherDependencies(
        publish=lambda *a:None,consume=consume,now=timezone.now,token=new_claim_token,audit_replay=lambda *a:None))
    events=F.get_model('JobOutboxEvent').objects.filter(aggregate_id=job.id,event_type=event_type,published=False)
    for event_id in list(events.values_list('id',flat=True)):
        assert service.publish_event(str(event_id))['published_count']==1


def _job_exists(job): return F.get_model('TrainingJob').objects.filter(pk=job.id).exists()
def _receipt_count(job): return F.get_model('TrainingReliableOutputReceipt').objects.filter(job_id=job.id).count()
def _cursor_count(job): return F.get_model('TrainingReliableOutputCursor').objects.filter(job_id=job.id).count()


@pytest.mark.parametrize('kind',['project','experiment'])
def test_complete_guarded_archive_and_failed_intent_purge(kind):
    project,exp,job=_facts(); ports=Ports();store=_store(job,ports)
    f0=frame(str(job.id),0,'stdout',0,b'{"step":1,"metrics":{"loss":0.125}}\nactual output\n')
    f1=frame(str(job.id),1,'stderr',0,b'actual warning\n')
    with pytest.raises(Conflict):store.store(f0)  # no prelaunch open, no external writes
    assert not ports.writes and _cursor_count(job)==0
    job.refresh_from_db(); old=job.version
    opened=store.open(_scope(job)); assert opened['opened'] and opened['next_sequence']==0
    assert store.open(_scope(job))==opened
    job.refresh_from_db(); assert job.version==old+1
    svc=LogIngestV3Service(_client(),ports.deps())
    import base64
    with pytest.raises(Conflict,match='禁止旧版'):
        svc.store(str(job.id),stream='stdout',offset=0,data_base64=base64.b64encode(b'legacy').decode(),
            exec_handle_id='execution-1',runner_kind='venv')
    legacy_key=f'jobs/{job.id}/executions/execution-1/logs/stdout/{sha256(b"legacy").hexdigest()}/{0:020d}.bin'
    with pytest.raises(Conflict,match='禁止旧版'):
        svc.ingest_event({'job_id':str(job.id),'stream':'stdout','object_key':legacy_key})
    assert not ports.writes
    store.store(f0);store.store(f1)
    assert all(k.startswith('guarded/jobs/') for k in ports.writes)
    terminal=store.seal(_scope(job),1,False,ack_sequence=0)
    assert terminal['stdout_tail'].endswith('actual output\n') and terminal['stderr_tail']=='actual warning\n'
    _complete(job)
    with pytest.raises(Conflict,match='节点最终确认'):_delete(kind,project,exp)
    assert store.seal(_scope(job),1,False,ack_sequence=1)['terminal_ack_sequence']==1
    with pytest.raises(Conflict,match='未完成发布'):_delete(kind,project,exp)
    _publish(job,ports,LOG_FRAME_EVENT)
    assert len(ports.pushes)==2
    # History and framework preview use protected read, not generic object port.
    history=LogIngestV3Service(_client(),ports.deps()).history(ActorContext(1,is_superuser=True),str(job.id),stream='all')
    assert 'actual output' in ''.join(x['text'] for x in history['chunks'])
    generic=[]
    archive=ArchivalV3Service(_client(),ArchivalDependencies(upload=lambda *a:generic.append(('upload',a)),
        read=lambda key:(_ for _ in ()).throw(AssertionError('generic read of guarded chunk')),
        delete=lambda key:generic.append(('delete',key)),retention_days=lambda:0,
        immutable_write=ports.immutable_write,immutable_read=ports.immutable_read))
    # Partial archive attempt must leave a durable intent and exact tombstones.
    ports.fail_after=len(ports.writes)+1
    failed=archive.archive({'job_id':str(job.id)},now=timezone.now())
    assert not failed['archived'] and failed['reason']=='archive_failed'
    assert F.get_model('JobOutboxEvent').objects.filter(aggregate_id=job.id,event_type=ARCHIVE_INTENT_EVENT).count()==1
    ports.fail_after=None
    result=archive.archive({'job_id':str(job.id)},now=timezone.now()+timedelta(seconds=1))
    assert result['archived'],result
    assert not generic
    bundle=restore_archive_bundle(key=result['bundle_object_key'],job=str(job.id),project=str(project.id),
        experiment=str(exp.id),digest=result['bundle_sha256'],size=result['bundle_size_bytes'],read=ports.immutable_read)
    with tarfile.open(fileobj=BytesIO(bundle),mode='r:gz') as tar:
        contents={name:tar.extractfile(name).read() for name in tar.getnames() if tar.extractfile(name) is not None}
    assert any(b'actual output' in data for data in contents.values())
    assert any(b'actual warning' in data for data in contents.values())
    assert F.get_model('TrainingJobLogChunk').objects.filter(job_id=job.id).count()==2
    owned=dict(ports.objects)
    _delete(kind,project,exp)
    assert not _job_exists(job) and _cursor_count(job)==0 and _receipt_count(job)==0
    assert F.get_model('JobOutboxEvent').objects.filter(aggregate_id=job.id,event_type=GUARDED_PURGE_EVENT,published=False).exists()
    _publish(job,ports,GUARDED_PURGE_EVENT)
    assert not ports.objects
    for key,data in owned.items():
        assert ports.immutable_write(key,data,sha256(data).hexdigest())['status']=='tombstoned'
    assert not ports.objects
    with pytest.raises((NotFound,PluginNotFoundError,Conflict)):_store(job,ports).store(f0)


def test_old_job_delete_and_guarded_no_capture_open_are_scoped():
    project,exp,job=_facts('completed')
    _delete('project',project,exp);assert not _job_exists(job)
    project,exp,job=_facts(); ports=Ports();store=_store(job,ports)
    with pytest.raises(IDORError):store.open(ReliableOutputScope(str(job.id),'execution-1','wrong','venv'))
    assert _cursor_count(job)==0
    store.open(_scope(job));_complete(job)
    with pytest.raises(Conflict):_delete('project',project,exp)
    store.seal(_scope(job),-1,False,ack_sequence=-1,no_capture=True)
    _delete('project',project,exp);assert _cursor_count(job)==0 and not ports.writes


@pytest.mark.postgresql
def test_postgres_delayed_duplicate_external_writer_cannot_resurrect_after_purge(monkeypatch):
    if connection.vendor!='postgresql':pytest.skip('PostgreSQL real race required')
    project,exp,job=_facts();ports=Ports();store=_store(job,ports);store.open(_scope(job))
    f=frame(str(job.id),0,'stdout',0,b'late writer payload\n');reached,release=Event(),Event();failures=[]
    under=ports.immutable_write
    def delayed(key,data,digest):
        if current_thread().name=='delayed-writer':
            reached.set();assert release.wait(20)
        return under(key,data,digest)
    monkeypatch.setattr(ports,'immutable_write',delayed)
    def worker():
        close_old_connections()
        try: _store(job,ports).store(f)
        except Exception as exc:failures.append(exc)
        finally:close_old_connections()
    thread=Thread(target=worker,name='delayed-writer',daemon=True);thread.start()
    try:
        assert reached.wait(15),failures
        assert _store(job,ports).store(f)['ack_global_seq']==0
        _complete(job);_store(job,ports).seal(_scope(job),0,False,ack_sequence=0)
        _publish(job,ports,LOG_FRAME_EVENT)
        _delete('experiment',project,exp);_publish(job,ports,GUARDED_PURGE_EVENT)
        assert f.object_key in ports.tombstones and not ports.objects
    finally:
        release.set();thread.join(25)
    assert not thread.is_alive() and len(failures)==1 and isinstance(failures[0],Conflict),failures
    assert not ports.objects and _receipt_count(job)==0 and _cursor_count(job)==0


def test_late_sealed_old_attempt_history_has_no_current_metric_or_live_push():
    project,exp,job=_facts();ports=Ports();store=_store(job,ports);old=_scope(job)
    store.open(old)
    f0=frame(str(job.id),0,'stdout',0,b'first actual frame\n')
    store.store(f0)
    store.seal(old,1,False,ack_sequence=0)
    F.get_model('TrainingJobAttempt').objects.create(id=uuid4(),job_id=job.id,project_id=project.id,
        experiment_id=exp.id,attempt_no=1,runner_kind='venv',runner_exec_handle='execution-1',
        assigned_node_uuids_json=['node-1'],state='failed',idempotency_key=f'attempt-{uuid4()}')
    job.refresh_from_db();job.runner_exec_handle='execution-2';job.assigned_node_uuids_json=['node-2'];job.version+=1
    job.save(update_fields=['runner_exec_handle','assigned_node_uuids_json','version'])
    scope=store.output_scope(old)
    assert scope['history_only'] and scope['terminal_final_sequence']==1
    f1=frame(str(job.id),1,'stdout',len(f0.redacted),b'{"step":999,"metrics":{"loss":9.9}}\n',f0.redacted)
    assert store.store(f1)['ack_global_seq']==1
    assert F.get_model('TrainingJobLogChunk').objects.filter(job_id=job.id).count()==1
    history=LogIngestV3Service(_client(),ports.deps()).history(ActorContext(1,is_superuser=True),str(job.id),stream='all',exec_handle_id='execution-1')
    assert history['history_only'] and [x['seq'] for x in history['chunks']]==[0,1] and history['chunks'][-1]['history_only']
    assert not F.get_model('TrainingJobMetric').objects.filter(job_id=job.id).exists()
    with pytest.raises(Conflict):store.store(frame(str(job.id),2,'stdout',len(f0.redacted+f1.redacted),b'wrong\n',f0.redacted+f1.redacted))
    with pytest.raises(IDORError):store.output_scope(ReliableOutputScope(str(job.id),'execution-1','wrong','venv'))
    assert store.seal(old,1,False,ack_sequence=1,late_ack=True)['terminal_ack_sequence']==1
    _publish(job,ports,LOG_FRAME_EVENT)
    assert not ports.pushes  # both old receipts retired without live SSE push
    _complete(job)
    arc=ArchivalV3Service(_client(),ArchivalDependencies(upload=lambda *a:None,read=lambda *a:b'',delete=lambda *a:None,
        retention_days=lambda:365,immutable_write=ports.immutable_write,immutable_read=ports.immutable_read))
    result=arc.archive({'job_id':str(job.id)},now=timezone.now()); assert result['archived'],result
    bundle=restore_archive_bundle(key=result['bundle_object_key'],job=str(job.id),project=str(project.id),
        experiment=str(exp.id),digest=result['bundle_sha256'],size=result['bundle_size_bytes'],read=ports.immutable_read)
    with tarfile.open(fileobj=BytesIO(bundle),mode='r:gz') as tar:
        assert b'step":999' not in tar.extractfile('stdout.log').read()
        assert b'step":999' in tar.extractfile('attempts/execution-1/late-stdout.log').read()
    owned=set(ports.objects)
    _delete('experiment',project,exp);_publish(job,ports,GUARDED_PURGE_EVENT)
    assert not ports.objects and owned<=set(ports.tombstones)


@pytest.mark.postgresql
def test_postgres_delayed_guarded_archive_writer_cannot_resurrect_after_owned_delete(monkeypatch):
    if connection.vendor!='postgresql':pytest.skip('PostgreSQL real race required')
    project,exp,job=_facts();ports=Ports();store=_store(job,ports);store.open(_scope(job))
    store.store(frame(str(job.id),0,'stdout',0,b'archive content\n'))
    _complete(job);store.seal(_scope(job),0,False,ack_sequence=0);_publish(job,ports,LOG_FRAME_EVENT)
    reached,release=Event(),Event();results=[];failures=[]
    underlying=ports.immutable_write
    def delayed(key,data,digest):
        if current_thread().name=='delayed-archive' and '/archives/' in key and not reached.is_set():
            reached.set();assert release.wait(20)
        return underlying(key,data,digest)
    def worker():
        close_old_connections()
        try:
            arc=ArchivalV3Service(_client(),ArchivalDependencies(
                upload=lambda *a:(_ for _ in ()).throw(AssertionError('generic upload forbidden')),
                read=lambda *a:(_ for _ in ()).throw(AssertionError('generic read forbidden')),
                delete=lambda *a:(_ for _ in ()).throw(AssertionError('generic delete forbidden')),
                retention_days=lambda:0,immutable_write=delayed,immutable_read=ports.immutable_read))
            results.append(arc.archive({'job_id':str(job.id)},now=timezone.now()))
        except Exception as exc:failures.append(exc)
        finally:close_old_connections()
    thread=Thread(target=worker,name='delayed-archive',daemon=True);thread.start()
    try:
        assert reached.wait(15),failures
        intent=F.get_model('JobOutboxEvent').objects.get(aggregate_id=job.id,event_type=ARCHIVE_INTENT_EVENT)
        reserved={item['key'] for item in intent.payload_json['objects']}
        assert reserved and not any(k in ports.objects for k in reserved)
        _delete('project',project,exp);_publish(job,ports,GUARDED_PURGE_EVENT)
        assert reserved<=set(ports.tombstones) and not ports.objects
    finally:
        release.set();thread.join(25)
    assert not thread.is_alive() and not failures and results and not results[0]['archived'],(results,failures)
    assert not ports.objects and not F.get_model('ExperimentArchive').objects.filter(job_id=job.id).exists()


def test_guarded_archive_multi_part_manifest_real_restore_and_corruption_rejected():
    from backend.services.guarded_archive import build_archive_plan
    from backend.reliable_log_keys import ARCHIVE_PART_LIMIT
    # Deterministic test bytes beyond one guarded PUT's configured chunk size.
    data=b'x'*ARCHIVE_PART_LIMIT+b'y'*12345
    job,project,exp,claim=map(str,(uuid4(),uuid4(),uuid4(),uuid4()))
    key,intent,writes=build_archive_plan(job=job,project=project,experiment=exp,claim_id=claim,claim_version=3,data=data)
    assert len(writes)==3 and all(len(body)<=ARCHIVE_PART_LIMIT for _,body in writes)
    ports=Ports()
    for item,body in writes:ports.immutable_write(item['key'],body,item['digest'])
    assert restore_archive_bundle(key=key,job=job,project=project,experiment=exp,digest=sha256(data).hexdigest(),size=len(data),read=ports.immutable_read)==data
    with pytest.raises(IDORError):restore_archive_bundle(key=key,job=str(uuid4()),project=project,experiment=exp,
        digest=sha256(data).hexdigest(),size=len(data),read=ports.immutable_read)
    ports.objects[writes[0][0]['key']]=b'corrupted'
    with pytest.raises(RuntimeError):restore_archive_bundle(key=key,job=job,project=project,experiment=exp,
        digest=sha256(data).hexdigest(),size=len(data),read=ports.immutable_read)


def _seed_legacy_platform_pending(data, ports, job, *, source, stream, offset, body, captured=True):
    """Construct an exact pre-cutover intent and optional already-written object."""
    from backend.services.guarded_platform_logs import GuardedPlatformLogStore
    from backend.reliable_log_keys import platform_log_key
    store=GuardedPlatformLogStore(data,LogIngestRepository(data),ports.deps())
    row=store._claim(job_id=str(job.id),handle=job.runner_exec_handle,runner_kind=job.runner_kind,
        source=source,stream=stream,offset=offset,body=body)
    intent=F.get_model('JobOutboxEvent').objects.get(pk=row.key.id)
    key=platform_log_key(str(job.id),job.runner_exec_handle,source,stream,sha256(body).hexdigest(),offset)
    payload={**intent.payload_json,'key':key}
    intent.payload_json=payload;intent.save(update_fields=['payload_json'])
    if captured:
        ports.objects[key]=body  # historical bytes, not a new production writer
    return store,str(intent.pk),payload


@pytest.mark.parametrize('kind',['project','experiment'])
def test_prep_failed_platform_only_logs_and_collection_failure_are_guarded_purgeable(kind):
    from backend.services.guarded_platform_logs import GuardedPlatformLogStore
    from backend.services.log_ingest_v3 import LogIngestV3Service,LogIngestDependencies
    from backend.services.archival_v3 import ArchivalV3Service,ArchivalDependencies
    from backend.reliable_log_keys import PLATFORM_LOG_INTENT_EVENT,PLATFORM_LOG_PUSH_EVENT
    project,exp,job=_facts('allocating');job.runner_exec_handle='dispatch-'+'a'*64;job.save(update_fields=['runner_exec_handle'])
    handle=job.runner_exec_handle; ports=Ports();data=_client();deps=ports.deps(LogIngestDependencies);service=LogIngestV3Service(data,deps)
    import base64
    statement=b'\x1b[32mInstalling dependency\x1b[0m\n'
    _seed_legacy_platform_pending(data,ports,job,source='prep',stream='stdout',offset=20_000_001,body=statement)
    prep=service.store(str(job.id),stream='stdout',offset=20_000_001,data_base64=base64.b64encode(statement).decode(),
        exec_handle_id=handle,runner_kind='venv',preparation=True)
    assert '/platform-logs/prep/' in prep['object_key']
    source='collection-'+sha256(f'{handle}:required-artifact-failure'.encode()).hexdigest()
    _seed_legacy_platform_pending(data,ports,job,source=source,stream='stderr',offset=0,body=b'required artifact collection failed\n')
    collection=service.store_collection_result(str(job.id),exec_handle_id=handle,runner_kind='venv',
        event_id='required-artifact-failure',lines=('required artifact collection failed',),failed=True)
    assert collection['created']
    duplicate=service.store_collection_result(str(job.id),exec_handle_id=handle,runner_kind='venv',
        event_id='required-artifact-failure',lines=('required artifact collection failed',),failed=True)
    assert not duplicate['created'] and duplicate['seq']==collection['seq']
    assert _cursor_count(job)==0 and not F.get_model('TrainingJobMetric').objects.filter(job_id=job.id).exists()
    assert F.get_model('TrainingJobLogChunk').objects.filter(job_id=job.id).count()==2
    view=service.history(ActorContext(1,is_superuser=True),str(job.id),stream='all')
    assert view['chunks'][0]['preparation'] and view['chunks'][0]['preparation_kind']=='installer'
    assert view['chunks'][0]['text']==statement.decode()
    assert not view['chunks'][1]['preparation'] and view['chunks'][1]['stream']=='stderr'
    _complete(job)
    with pytest.raises(Conflict):_delete(kind,project,exp)
    def consume(record):
        if record.event_type==PLATFORM_LOG_PUSH_EVENT:
            GuardedPlatformLogStore(_client(),LogIngestRepository(_client()),deps).push(record.payload['intent_id'])
        else:raise AssertionError('unexpected event')
    publisher=OutboxPublisherV3Service(_client(),OutboxPublisherDependencies(publish=lambda *a:None,consume=consume,
        now=timezone.now,token=new_claim_token,audit_replay=lambda *a:None))
    rows=F.get_model('JobOutboxEvent').objects.filter(aggregate_id=job.id,event_type=PLATFORM_LOG_PUSH_EVENT)
    for pk in rows.values_list('id',flat=True):assert publisher.publish_event(str(pk))['published_count']==1
    assert len(ports.pushes)==2
    arc=ArchivalV3Service(_client(),ArchivalDependencies(upload=lambda *a:(_ for _ in ()).throw(AssertionError('generic forbidden')),
        read=lambda *a:b'',delete=lambda *a:None,retention_days=lambda:0,immutable_write=ports.immutable_write,
        immutable_read=ports.immutable_read))
    result=arc.archive({'job_id':str(job.id)},now=timezone.now());assert result['archived'],result
    assert result['bundle_object_key'].startswith('guarded/jobs/')
    _delete(kind,project,exp);_publish(job,ports,GUARDED_PURGE_EVENT)
    assert not _job_exists(job) and not ports.objects and len(ports.tombstones)>=4


@pytest.mark.parametrize('source',['prep','collection'])
@pytest.mark.postgresql
def test_postgres_pending_platform_writer_cannot_resurrect_after_delete(source,monkeypatch):
    from backend.services.guarded_platform_logs import Conflict
    if connection.vendor!='postgresql':pytest.skip('PostgreSQL real race required')
    from backend.services.guarded_platform_logs import GuardedPlatformLogStore
    from backend.reliable_log_keys import PLATFORM_LOG_INTENT_EVENT
    project,exp,job=_facts('allocating');job.runner_exec_handle='dispatch-'+'b'*64;job.save(update_fields=['runner_exec_handle'])
    ports=Ports();reached,release=Event(),Event();failures=[];original=ports.immutable_write
    def delay(key,data,digest):
        if current_thread().name=='delayed-platform':reached.set();assert release.wait(20)
        return original(key,data,digest)
    monkeypatch.setattr(ports,'immutable_write',delay)
    # An old-version writer has already reserved the immutable key before cutover.
    body=b'pending prep\n' if source=='prep' else b'pending collection error\n'
    source_name='prep' if source=='prep' else 'collection-'+sha256(f'{job.runner_exec_handle}:required-artifact-failure'.encode()).hexdigest()
    stream='stdout' if source=='prep' else 'stderr';offset=20_000_000 if source=='prep' else 0
    _old_store,intent_id,payload=_seed_legacy_platform_pending(_client(),ports,job,source=source_name,stream=stream,offset=offset,body=body,captured=False)
    def worker():
        close_old_connections()
        try:
            result=ports.immutable_write(payload['key'],body,payload['digest'])
            if result['status']=='tombstoned':raise Conflict('pre-cutover platform writer fenced by tombstone')
            data=_client();GuardedPlatformLogStore(data,LogIngestRepository(data),ports.deps())._finalize(intent_id,payload,1,body=body)
        except Exception as exc:failures.append(exc)
        finally:close_old_connections()
    thread=Thread(target=worker,name='delayed-platform',daemon=True);thread.start()
    try:
        assert reached.wait(15),failures
        intent=F.get_model('JobOutboxEvent').objects.get(aggregate_id=job.id,event_type=PLATFORM_LOG_INTENT_EVENT)
        assert intent.payload_json['state']=='pending' and not ports.objects
        key=intent.payload_json['key'];_complete(job)
        _delete('project',project,exp);_publish(job,ports,GUARDED_PURGE_EVENT)
        assert key in ports.tombstones and not ports.objects
    finally:
        release.set();thread.join(25)
    assert not thread.is_alive() and len(failures)==1 and isinstance(failures[0],Conflict),failures
    assert not ports.objects and not F.get_model('TrainingJobLogChunk').objects.filter(job_id=job.id).exists()


@pytest.mark.parametrize('kind',['project','experiment'])
def test_independent_tracking_is_owned_by_project_but_not_experiment(kind):
    from backend.services.job_deletion import Conflict
    project,exp,job=_facts('completed')
    run=F.get_model('TrackingRun').objects.create(id=uuid4(),project_id=project.id,experiment_id=exp.id,
        job_id=None,name='independent SDK run',source='sdk',status='completed',created_by_user_id=7,
        idempotency_key=f'run-{uuid4()}')
    if kind == 'project':
        other = F.make_project(owner_user_id=7)
        other_run = F.get_model('TrackingRun').objects.create(id=uuid4(), project_id=other.id,
            experiment_id=uuid4(), status='completed', offline_resume_key=str(uuid4()), idempotency_key=f'run-{uuid4()}')
        _delete(kind,project,exp)
        assert not _job_exists(job) and not F.get_model('TrackingRun').objects.filter(pk=run.id).exists()
        assert F.get_model('TrackingRun').objects.filter(pk=other_run.id).exists()
        return
    with pytest.raises(Conflict,match='独立'):_delete(kind,project,exp)
    assert _job_exists(job) and F.get_model('TrackingRun').objects.filter(pk=run.id).exists()
    assert F.get_model('Experiment').objects.filter(pk=exp.id).exists()
    assert F.get_model('Project').objects.filter(pk=project.id).exists()
    other,other_exp,other_job=_facts('completed')
    _delete(kind,other,other_exp);assert not _job_exists(other_job)  # no global block


def test_project_legacy_approval_and_shared_artifact_leave_all_assets_intact():
    from backend.services.job_deletion import Conflict
    project, exp, job = _facts('completed')
    other, _, other_job = _facts('completed')
    artifact = F.make_artifact(job=job)
    shared = F.make_artifact(job=other_job, object_key=artifact.object_key)
    model = F.get_model('RegisteredModel').objects.create(id=uuid4(), project_id=project.id, name='shared')
    repo = project_management.ProjectManagementRepository(_client())
    for include_assets, message in ((False, '独立运行'), (True, '共享产物')):
        with pytest.raises(Conflict, match=message):
            repo.delete_project_tree(repo.project(str(project.id)), approval_id=str(uuid4()),
                                     actor_user_id=7, include_assets=include_assets)
        for row in (project, exp, job, model, artifact, other, other_job, shared):
            assert type(row).objects.filter(pk=row.pk).exists()


@pytest.mark.parametrize("blocker", ["workspace", "import", "external", "tracking"])
def test_project_asset_deletion_keeps_active_resources_and_outbox_untouched(blocker):
    from backend.services.job_deletion import Conflict
    project, exp, job = _facts('completed')
    if blocker == "workspace":
        row = F.get_model("StorageAllocation").objects.create(
            id=uuid4(), reservation_id=uuid4(), idempotency_key=f"ws-{uuid4()}",
            owner_plugin_id="training-workspace", project_id=project.id, user_id=7,
            workspace_id=uuid4(), resource_kind="workspace_volume", logical_bytes=1024,
            state="active",
        )
    elif blocker == "import":
        row = F.get_model("DatasetImportJob").objects.create(
            id=uuid4(), project_id=project.id, repo_id="test/dataset", created_by_id=7,
            state="running",
        )
    elif blocker == "external":
        row = F.get_model("DatasetExternalImportLease").objects.create(
            id=uuid4(), project_id=project.id, dataset_name="test-dataset", version="v1",
            caller_plugin_id="training-cvat", actor_user_id=7, source_uri="test",
            lease_token_hash=sha256(str(uuid4()).encode()).hexdigest(),
            expires_at=timezone.now() + timedelta(minutes=10), status="finalizing",
        )
    else:
        row = F.get_model("TrackingRun").objects.create(
            id=uuid4(), project_id=project.id, experiment_id=exp.id, status="running",
            name="active SDK run", source="sdk", created_by_user_id=7, idempotency_key=f"run-{uuid4()}",
        )
    with pytest.raises(Conflict, match="工作区|导入|运行记录"):
        _delete("project", project, exp)
    assert all(type(item).objects.filter(pk=item.pk).exists() for item in (project, exp, job, row))
    assert not F.get_model("JobOutboxEvent").objects.filter(project_id=project.id, event_type="training.project.deleted").exists()


def test_project_deletion_retires_only_own_dataset_file_references():
    from backend.services.job_deletion import Conflict
    project, exp, _ = _facts('completed')
    other, _, other_job = _facts('completed')
    version = F.make_dataset_version(project_id=project.id)
    other_version = F.make_dataset_version(project_id=other.id)
    blob = "b" * 64
    ref = F.get_model("DatasetBlobReference").objects.create(blob_hash=blob, size_bytes=16, ref_count=2)
    files = [F.get_model("DatasetFile").objects.create(id=uuid4(), version_id=item.id,
                 path="image.png", blob_hash=blob, size_bytes=16) for item in (version, other_version)]
    other_job.dataset_version_ids_json = [str(version.id)]
    other_job.save(update_fields=["dataset_version_ids_json"])
    with pytest.raises(Conflict, match="其他项目任务仍引用"):
        _delete("project", project, exp)
    ref.refresh_from_db()
    assert ref.ref_count == 2 and all(type(item).objects.filter(pk=item.pk).exists() for item in files)
    other_job.dataset_version_ids_json = [str(other_version.id)]
    other_job.save(update_fields=["dataset_version_ids_json"])
    _delete("project", project, exp)
    ref.refresh_from_db()
    assert ref.ref_count == 1
    assert not type(files[0]).objects.filter(pk=files[0].pk).exists()
    assert type(files[1]).objects.filter(pk=files[1].pk).exists()
    assert type(other_version).objects.filter(pk=other_version.pk).exists()


def test_quiescence_checks_one_thousand_jobs_in_batches():
    from django.test.utils import CaptureQueriesContext
    from backend.services.job_deletion import assert_project_quiescent

    project, _, job = _facts("completed")
    Job = type(job)
    attrs = {field.attname: field.value_from_object(job) for field in Job._meta.concrete_fields
             if not field.primary_key and field.name not in {"idempotency_key", "runner_exec_handle"}}
    Job.objects.bulk_create([
        Job(**attrs, id=uuid4(), idempotency_key=str(uuid4()), runner_exec_handle=str(uuid4()))
        for _ in range(999)
    ], batch_size=100)
    data = _client()
    with CaptureQueriesContext(connection) as queries:
        assert_project_quiescent(data, str(project.id))
    print("quiescence_sql_count", len(queries))
    assert len(queries) <= 100


def test_job_lookup_batches_uuid_spellings_and_keeps_exact_scope():
    from backend.repositories.job_queries import JobQueryRepository

    _, _, job = _facts("completed")
    ids = tuple(str(uuid4()) for _ in range(501))
    repo = JobQueryRepository(_client())
    found = repo.visible_existing((*ids, str(job.id), job.id.hex))
    assert [str(row.id) for row in found] == [str(job.id)]


def test_project_deletion_large_dataset_releases_every_file():
    project, exp, _ = _facts("completed")
    version = F.make_dataset_version(project_id=project.id)
    blob = "a" * 64
    ref = F.get_model("DatasetBlobReference").objects.create(
        blob_hash=blob, size_bytes=16, ref_count=10001)
    File = F.get_model("DatasetFile")
    File.objects.bulk_create([
        File(id=uuid4(), version_id=version.id, path=f"{i}.png", blob_hash=blob, size_bytes=16)
        for i in range(10001)
    ], batch_size=500)
    _delete("project", project, exp)
    ref.refresh_from_db()
    assert ref.ref_count == 0
    assert not File.objects.filter(version_id=version.id).exists()


def test_archive_large_verified_log_resume_and_metric_paging(monkeypatch):
    from types import SimpleNamespace
    from dataclasses import replace
    from backend.services import archival_v3
    from backend.services.archival_v3 import ArchivalV3Service, ArchivalDependencies
    from backend.reliable_log_keys import reliable_log_key

    project, exp, job = _facts()
    ports = Ports()
    store = _store(job, ports)
    store.open(_scope(job))
    store.seal(_scope(job), -1, False, ack_sequence=-1)
    _complete(job)
    Chunk = F.get_model("TrainingJobLogChunk")
    Metric = F.get_model("TrainingJobMetric")
    digest = sha256(b"a").hexdigest()
    chunks = []
    for seq in range(5001):
        key = reliable_log_key(str(job.id), "execution-1", "stdout", digest, seq)
        ports.objects[key] = b"a"
        chunks.append(Chunk(job_id=job.id, project_id=project.id, seq=seq,
                            object_key=key, level="stdout", byte_size=1))
    Chunk.objects.bulk_create(chunks, batch_size=500)
    Metric.objects.bulk_create([
        Metric(job_id=job.id, project_id=project.id, step=n, name="loss", value=1)
        for n in range(10001)
    ], batch_size=500)
    calls = []

    def read_many(specs, timeout):
        assert 0 < len(specs) <= 64
        calls.append(specs[0][0])
        if len(calls) == 9:
            raise RuntimeError("storage unavailable")
        return tuple(ports.immutable_read(*spec) for spec in specs)

    deps = ArchivalDependencies(upload=ports.write, read=ports.objects.get, delete=ports.objects.pop,
        retention_days=lambda: 30, immutable_write=ports.immutable_write,
        immutable_read=ports.immutable_read, immutable_read_many=read_many)
    payload = {"job_id": str(job.id)}
    first = ArchivalV3Service(_client(), deps).archive(payload, now=timezone.now())
    assert not first["archived"] and len(calls) == 9, first
    resumed = []
    with monkeypatch.context() as patch:
        clock = iter((0, 16))
        patch.setattr(archival_v3, "time", SimpleNamespace(monotonic=lambda: next(clock)))
        sliced = replace(deps, resume=lambda key, version: resumed.append(key))
        partial = ArchivalV3Service(_client(), sliced).archive(payload, now=timezone.now())
        assert partial["reason"] == "continuing", partial
        assert resumed == [str(job.id)]
        assert len(calls) == 17
    result = ArchivalV3Service(_client(), deps).archive(payload, now=timezone.now())
    assert result["archived"], result
    assert calls[9] == chunks[512].object_key
    assert calls[17] == chunks[1024].object_key
    bundle = restore_archive_bundle(key=result["bundle_object_key"], job=str(job.id),
        project=str(project.id), experiment=str(exp.id), digest=result["bundle_sha256"],
        size=result["bundle_size_bytes"], read=ports.immutable_read)
    with tarfile.open(fileobj=BytesIO(bundle)) as archive:
        assert archive.extractfile("stdout.log").read() == b"a" * 5001
        assert len(archive.extractfile("metrics.jsonl").readlines()) == 10001
    assert F.get_model('JobOutboxEvent').objects.filter(
        aggregate_id=job.id, event_type=GUARDED_PURGE_EVENT).exists()


def test_project_deletion_retires_grants_in_scope_only(monkeypatch):
    from backend.services import dataset
    monkeypatch.setattr(dataset, "_data", _client)
    project, exp, _ = _facts("completed")
    other = F.make_project(owner_user_id=8)
    Grant = F.get_model("DatasetBlobGrant")
    Grant.objects.bulk_create([
        Grant(id=uuid4(), project_id=project.id, blob_hash=f"{i:064x}", size_bytes=16,
              idempotency_key=str(uuid4())) for i in range(501)
    ])
    kept = Grant.objects.create(id=uuid4(), project_id=other.id, blob_hash="0" * 64,
                                size_bytes=16, idempotency_key=str(uuid4()))
    _delete("project", project, exp)
    from backend.services.job_deletion import Conflict as ProjectConflict
    with pytest.raises(ProjectConflict, match="项目不存在"):
        dataset._record_verified_blob(str(project.id), 'f' * 64, 16)
    assert not Grant.objects.filter(project_id=project.id).exists()
    assert Grant.objects.filter(pk=kept.pk).exists()


def test_project_asset_cleanup_failure_rolls_back_all_prior_deletes(monkeypatch):
    from backend.services import dataset as dataset_service

    project, exp, job = _facts("completed")
    version = F.make_dataset_version(project_id=project.id)
    blob = "d" * 64
    ref = F.get_model("DatasetBlobReference").objects.create(
        blob_hash=blob, size_bytes=16, ref_count=1)
    file = F.get_model("DatasetFile").objects.create(
        id=uuid4(), version_id=version.id, path="image.png", blob_hash=blob, size_bytes=16)
    before_version = project.version
    Outbox = F.get_model("JobOutboxEvent")
    before_events = set(Outbox.objects.filter(project_id=project.id).values_list("id", flat=True))
    original = dataset_service._release_external_blob_references
    called = []

    def fail_after_real_release(repository, batch):
        original(repository, batch)
        called.append(tuple(batch))
        assert not _job_exists(job)
        assert not type(file).objects.filter(pk=file.pk).exists()
        raise RuntimeError("injected late associated cleanup failure")

    monkeypatch.setattr(dataset_service, "_release_external_blob_references", fail_after_real_release)
    with pytest.raises(RuntimeError, match="injected late associated cleanup failure"):
        _delete("project", project, exp)
    assert called == [(str(version.id),)]
    for row in (project, exp, job, version, file):
        assert type(row).objects.filter(pk=row.pk).exists()
    project.refresh_from_db()
    ref.refresh_from_db()
    assert project.version == before_version and ref.ref_count == 1
    assert set(Outbox.objects.filter(project_id=project.id).values_list("id", flat=True)) == before_events


def _create_independent_under_scope_lock(project,exp,*,lock_event=None,release=None):
    from backend.services.job_deletion import touch_project_scope
    from src.plugin_sdk.data import CreateRecord
    data=_client()
    with data.transaction() as tx:
        touch_project_scope(tx,project_id=str(project.id),experiment_id=str(exp.id))
        if lock_event is not None:
            lock_event.set();assert release.wait(20)
        tx.repository('TrackingRun').create(CreateRecord({'project_id':str(project.id),'experiment_id':str(exp.id),
            'name':'independent scope writer','source':'sdk','status':'running','created_by_user_id':7}),
            idempotency_key=f'run-{uuid4()}')


def _background(name,call,failures):
    def run():
        close_old_connections()
        try:call()
        except Exception as exc:failures.append(exc)
        finally:close_old_connections()
    thread=Thread(target=run,name=name,daemon=True);thread.start();return thread


@pytest.mark.parametrize('kind',['project','experiment'])
@pytest.mark.postgresql
def test_postgres_independent_writer_wins_parent_lock_and_parent_delete_fails(monkeypatch,kind):
    if connection.vendor!='postgresql':pytest.skip('PostgreSQL actual row lock required')
    from backend.services import job_deletion
    project,exp,job=_facts('completed');locked,release,attempt=Event(),Event(),Event();writer_errors=[];delete_errors=[]
    actual=job_deletion.touch_project_scope
    def observing(*args,**kwargs):
        if current_thread().name=='parent-deleting':attempt.set()
        return actual(*args,**kwargs)
    monkeypatch.setattr(job_deletion,'touch_project_scope',observing)
    writer=_background('independent-writer',lambda:_create_independent_under_scope_lock(project,exp,lock_event=locked,release=release),writer_errors)
    assert locked.wait(15),writer_errors
    deleting=_background('parent-deleting',lambda:_delete(kind,project,exp),delete_errors)
    try:assert attempt.wait(15),delete_errors
    finally:release.set();writer.join(25);deleting.join(25)
    assert not writer.is_alive() and not deleting.is_alive() and not writer_errors
    assert len(delete_errors)==1 and isinstance(delete_errors[0],(Conflict,PluginConflictError)),delete_errors
    assert _job_exists(job) and F.get_model('TrackingRun').objects.filter(project_id=project.id,experiment_id=exp.id).count()==1


@pytest.mark.parametrize('kind',['project','experiment'])
@pytest.mark.postgresql
def test_postgres_parent_delete_wins_before_new_independent_scope_writer(monkeypatch,kind):
    from backend.services.job_deletion import Conflict
    if connection.vendor!='postgresql':pytest.skip('PostgreSQL actual row lock required')
    from backend.services import job_deletion
    project,exp,job=_facts('completed');checked,release,attempt=Event(),Event(),Event();writer_errors=[];delete_errors=[]
    real_check=job_deletion.assert_scope_independent_assets;real_touch=job_deletion.touch_project_scope
    def after_check(*args,**kwargs):
        result=real_check(*args,**kwargs)
        if current_thread().name=='parent-deleting':checked.set();assert release.wait(20)
        return result
    def observing(*args,**kwargs):
        if current_thread().name=='independent-writer':attempt.set()
        return real_touch(*args,**kwargs)
    monkeypatch.setattr(job_deletion,'assert_scope_independent_assets',after_check)
    monkeypatch.setattr(job_deletion,'touch_project_scope',observing)
    deleting=_background('parent-deleting',lambda:_delete(kind,project,exp),delete_errors)
    assert checked.wait(15),delete_errors
    writer=_background('independent-writer',lambda:_create_independent_under_scope_lock(project,exp),writer_errors)
    try:assert attempt.wait(15),writer_errors
    finally:release.set();deleting.join(25);writer.join(25)
    assert not deleting.is_alive() and not writer.is_alive() and not delete_errors
    assert len(writer_errors)==1 and isinstance(writer_errors[0],(Conflict,PluginConflictError,PluginNotFoundError)),writer_errors
    assert not _job_exists(job) and not F.get_model('TrackingRun').objects.filter(project_id=project.id,experiment_id=exp.id).exists()


@pytest.mark.parametrize('kind,writer',[('project','comparison'),('experiment','saved_view'),('experiment','report'),('project','tensorboard')])
def test_actual_reference_writer_fences_parent_delete(kind,writer):
    from backend.services.job_deletion import Conflict
    from backend.repositories.comparison_sets import ComparisonSetRepository, ComparisonSetDraft
    from backend.repositories.saved_views import SavedViewRepository, SavedViewDraft
    from backend.repositories.experiment_reports import ExperimentReportRepository, ExperimentReportDraft
    project,exp,job=_facts('completed'); data=_client(); p,e,j=map(str,(project.id,exp.id,job.id)); key=f'ref-{uuid4()}'
    old=project.version
    if writer=='comparison':
        run=F.get_model('TrackingRun').objects.create(id=uuid4(),project_id=project.id,experiment_id=exp.id,job_id=None,
            name='comparison source',source='sdk',status='completed',created_by_user_id=7,idempotency_key=f'run-{uuid4()}')
        ComparisonSetRepository(data).create(ComparisonSetDraft(p,7,'comparison',(str(run.id),)),idempotency_key=key)
    elif writer=='saved_view':
        SavedViewRepository(data).create(SavedViewDraft(p,7,'saved',{},('name',),{},experiment_id=e),idempotency_key=key)
    elif writer=='report':
        ExperimentReportRepository(data).create(ExperimentReportDraft(p,'report',{'markdown':'actual report'},7,experiment_id=e),idempotency_key=key)
    else:
        from backend.repositories.tensorboard_ingest import TensorBoardIngestRepository
        tensorboard_values={'job_id':j,'project_id':p,'run_id':None,'attempt_id':None,'node_uuid':'node-1','rank':0,
            'object_key':f'tb-events/{j}/events.out.tfevents.owned','size_bytes':10,'sha256':'','first_wall_time':None,'last_wall_time':None,'last_step':0,'parser_cursor':0,
            'status':'pending','error':'','metrics_ingested':0,'hparams_ingested':0,'profiler_ingested':0,'uploaded_at':timezone.now(),'parsed_at':None}
        TensorBoardIngestRepository(data).register(tensorboard_values,idempotency_key=key)
        foreign_project,_,foreign_job=_facts('completed')
        foreign_values={**tensorboard_values,'project_id':str(foreign_project.id),'job_id':str(foreign_job.id),
                        'object_key':f'tb-events/{foreign_job.id}/events.out.tfevents.foreign'}
        TensorBoardIngestRepository(data).register(foreign_values,idempotency_key=f'foreign-{uuid4()}')
    project.refresh_from_db(); assert project.version==old+1
    if kind == 'project':
        if writer == 'tensorboard':
            sessions=F.get_model('TensorBoardSession')
            session=sessions.objects.create(id=uuid4(),project_id=project.id,job_id=job.id,
                owner_user_id=7,status='active',expires_at=timezone.now()+timedelta(hours=1))
            foreign_session=sessions.objects.create(id=uuid4(),project_id=foreign_project.id,job_id=foreign_job.id,
                owner_user_id=7,status='active',expires_at=timezone.now()+timedelta(hours=1))
            with pytest.raises(Conflict,match='TensorBoard'):
                _delete(kind,project,exp)
            assert _job_exists(job) and sessions.objects.filter(pk=session.id).exists()
            sessions.objects.filter(pk=session.id).update(status='stopped')
        _delete(kind,project,exp)
        assert not _job_exists(job)
        assert not F.get_model('RunComparisonSet' if writer == 'comparison' else 'TensorBoardEventFile').objects.filter(project_id=project.id).exists()
        if writer == 'tensorboard':
            assert F.get_model('TensorBoardEventFile').objects.filter(
                project_id=foreign_project.id,job_id=foreign_job.id).count()==1
            assert not sessions.objects.filter(pk=session.id).exists()
            assert sessions.objects.filter(pk=foreign_session.id,status='active').exists()
            assert _job_exists(foreign_job)
        return
    with pytest.raises(Conflict,match='独立'):_delete(kind,project,exp)
    assert _job_exists(job)
