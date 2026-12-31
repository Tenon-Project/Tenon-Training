"""Real host + declared plugin tables: platform bodies, receipt checks and legacy reads."""
import base64
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest
import training_core_test_factories as F
from backend.dtos import ActorContext
from backend.exceptions import Conflict
from backend.reliable_log_keys import PLATFORM_LOG_INTENT_EVENT, PLATFORM_LOG_PUSH_EVENT, platform_log_key
from backend.repositories.log_ingest import LogIngestRepository
from backend.services.guarded_platform_logs import GuardedPlatformLogStore
from backend.services.log_ingest_v3 import LogIngestDependencies, LogIngestV3Service
from src.apps.core.business_logs.contracts import LogQueryFilter, LogScope
from src.apps.core.business_logs.models import DjangoLogRecord, LogDelivery, LogPendingPayload
from src.apps.core.business_logs.routing import ensure_default_routing, invalidate_routing_cache
from src.apps.core.business_logs.service import BusinessLogService
from src.apps.core.business_logs.staging import decode_pending_payload
from src.apps.core.business_logs.adapters.base import AdapterUnavailableError
from src.apps.plugin.core.invocation import InvocationContextManager, create_invocation_context
from src.apps.plugin.core.sdk_adapter import PluginCapabilityGateway
from src.plugin_sdk.business_logs import BusinessLogsClient
from test_reliable_logs import Ports

pytestmark=pytest.mark.django_db(transaction=True)


def inv(caller,capability,name,uid=None):
    return InvocationContextManager(create_invocation_context(caller_plugin_id=caller,target_plugin_id='training-core',
        capability=capability,callable_name=name,actor_user_id=uid))


@pytest.fixture
def setup_platform(monkeypatch):
    plugin=F.bind_declared_worker_plugin(monkeypatch)
    project=F.make_project(owner_user_id=7); exp=F.make_experiment(project_id=project.id);env=F.make_env_preset_version(project_id=project.id)
    job=F.get_model('TrainingJob').objects.create(id=uuid4(),project_id=project.id,experiment_id=exp.id,
        submitted_by_user_id=7,state='dispatching',runner_kind='venv',runner_exec_handle='dispatch-'+'a'*64,
        assigned_node_uuids_json=['node-1'],env_preset_version_id=env.id,gpu_request_json={'count':0,'kind':'cpu'},
        estimated_gpu_hours=Decimal(0),reserved_gpu_hours=Decimal(0),max_runtime_seconds=3600,
        entrypoint='train.py',idempotency_key=f'job-{uuid4()}')
    ensure_default_routing();invalidate_routing_cache()
    client=BusinessLogsClient(PluginCapabilityGateway(SimpleNamespace(plugin_id='training-core',context=None),{}))
    ports=Ports()
    def forbidden(*args,**kwargs):pytest.fail('new platform text touched S3')
    deps=replace(ports.deps(LogIngestDependencies),immutable_write=forbidden,immutable_read=forbidden,
        storage_write=forbidden,storage_read=forbidden,
        business_commit_platform=lambda iid,body:client.execution_commit_platform(intent_id=iid,body=body),
        business_export_fence=lambda jid:client.execution_export_fence(job_id=jid),
        business_read_frame=lambda jid,reference:client.execution_read_frame(job_id=jid,reference=reference))
    service=LogIngestV3Service(plugin.ctx.data,deps)
    return job,client,ports,service,plugin.ctx.data,deps


def prep(service,job,body,offset=20_000_001):
    return service.store(str(job.id),stream='stdout',offset=offset,data_base64=base64.b64encode(body).decode(),
        exec_handle_id=job.runner_exec_handle,runner_kind=job.runner_kind,preparation=True)


def test_new_platform_replay_authorization_history_sse_and_delete(setup_platform):
    job,client,ports,service,data,deps=setup_platform; jid=str(job.id); text=b'install package\n'
    with inv('training-runner-venv','plugin.api','training.logs.store_chunk'):
        first=prep(service,job,text); second=prep(service,job,text)
        assert first['ingest']['created'] and not second['ingest']['created'] and first['object_key']==second['object_key']
        from backend.services.guarded_platform_logs import Conflict as PlatformConflict
        with pytest.raises(PlatformConflict):prep(service,job,b'other\n')
    with inv('training-runner-venv','plugin.api','training.artifacts.finish'):
        collection=service.store_collection_result(jid,exec_handle_id=job.runner_exec_handle,runner_kind='venv',
            event_id='one',lines=('collection failure',),failed=True)
    rows=F.get_model('JobOutboxEvent').objects.filter(aggregate_id=job.id,event_type=PLATFORM_LOG_INTENT_EVENT).order_by('created_at','id')
    assert rows.count()==2
    intent=rows.get(payload_json__source='prep')
    reference=first['object_key'];assert reference.startswith('business-log:platform:')
    for caller,name in [('training-runner-docker','training.logs.store_chunk'),('training-runner-venv','training.logs.commit_frame')]:
        with inv(caller,'plugin.api',name),pytest.raises(PermissionError):client.execution_commit_platform(intent_id=str(intent.id),body=text)
    with inv('training-runner-venv','plugin.api','training.logs.store_chunk'),pytest.raises(PermissionError):
        client.execution_commit_platform(intent_id=str(intent.id),body=b'not matching')
    with inv('training-core','plugin.worker','publish_training_outbox_worker'):
        for row in rows:
            GuardedPlatformLogStore(data,LogIngestRepository(data),deps).push(str(row.id))
    assert [p[4] for p in ports.pushes]==[text,b'collection failure\n']
    chunks=F.get_model('TrainingJobLogChunk').objects.filter(job_id=job.id)
    assert chunks.count()==2 and all(c.content_text is None and c.object_key.startswith('business-log:platform:') for c in chunks)
    assert not F.get_model('TrainingJobMetric').objects.filter(job_id=job.id).exists()
    assert not F.get_model('TrainingReliableOutputCursor').objects.filter(job_id=job.id).exists()
    logs=DjangoLogRecord.objects.filter(resource_id=jid,owner='training-core')
    assert logs.count()==2 and len(set(logs.values_list('execution_id',flat=True)))==2
    actor=ActorContext(user_id=7,username='member',is_superuser=False)
    with inv('system','plugin.route','_r_job_log_history',7):
        page=service.history(actor,jid,stream='all')
        assert [(r['text'],r['preparation'],r['preparation_kind']) for r in page['chunks']]==[(text.decode(),True,'installer'),('collection failure\n',False,None)]
    with inv('system','plugin.route','_r_job_log_history',99999),pytest.raises(PermissionError):
        client.execution_read_frame(job_id=jid,reference=reference)
    with inv('system','plugin.route','_r_job_log_export',7):
        from backend.services.job_log_export import export_complete_logs
        assert export_complete_logs(data,LogIngestRepository(data),deps,service._authorize,service._read_log_chunk,actor,jid,stream='all')==text+b'collection failure\n'
    from backend.repositories.reliable_output_retention import purge_reliable_output_for_job,BUSINESS_OUTPUT_DELETE_EVENT,GUARDED_PURGE_EVENT
    from src.plugin_sdk.data import RecordKey
    F.get_model('JobOutboxEvent').objects.filter(aggregate_id=job.id,event_type=PLATFORM_LOG_PUSH_EVENT).update(published=True)
    F.get_model('TrainingJob').objects.filter(pk=job.id).update(state='completed')
    with data.transaction() as tx:
        version=tx.repository('TrainingJob').get(key=RecordKey(jid),select=('state',)).version
        purge_reliable_output_for_job(tx,project_id=str(job.project_id),job_id=jid,state='completed',version=version)
    assert F.get_model('JobOutboxEvent').objects.filter(aggregate_id=job.id,event_type=BUSINESS_OUTPUT_DELETE_EVENT).count()==1
    assert not F.get_model('JobOutboxEvent').objects.filter(aggregate_id=job.id,event_type=GUARDED_PURGE_EVENT).exists()


def test_platform_backend_failure_stages_full_body(setup_platform,monkeypatch):
    job,client,ports,service,data,deps=setup_platform; body=b'\xfffull stage\n'
    from src.apps.core.business_logs.adapters.django_db import DjangoDBLogAdapter
    def fail(*args,**kwargs):raise AdapterUnavailableError()
    monkeypatch.setattr(DjangoDBLogAdapter,'write_batch',fail)
    with inv('training-runner-venv','plugin.api','training.logs.store_chunk'):
        res=prep(service,job,body)
    assert res['ingest']['created']
    staged=LogDelivery.objects.get(resource_id=str(job.id),owner='training-core')
    assert decode_pending_payload(LogPendingPayload.objects.get(delivery=staged).payload).body==body
    with inv('training-core','plugin.worker','publish_training_outbox_worker'):
        assert client.execution_read_frame(job_id=str(job.id),reference=res['object_key'])['body']==body


def test_pre_cutover_intent_and_s3_body_remain_readable(setup_platform):
    job,client,ports,service,data,deps=setup_platform; body=b'legacy installer\n'; jid=str(job.id); offset=20_000_002
    store=GuardedPlatformLogStore(data,LogIngestRepository(data),deps)
    claim=store._claim(job_id=jid,handle=job.runner_exec_handle,runner_kind='venv',source='prep',stream='stdout',offset=offset,body=body)
    intent=F.get_model('JobOutboxEvent').objects.get(pk=claim.key.id)
    legacy_key=platform_log_key(jid,job.runner_exec_handle,'prep','stdout',sha256(body).hexdigest(),offset)
    intent.payload_json={**intent.payload_json,'key':legacy_key};intent.save(update_fields=['payload_json'])
    # Existing pre-cutover object's bytes are the fixture, not a new write.
    ports.objects[legacy_key]=body
    legacy_deps=replace(deps,immutable_read=ports.immutable_read)
    legacy_service=LogIngestV3Service(data,legacy_deps)
    with inv('training-runner-venv','plugin.api','training.logs.store_chunk'):
        result=prep(legacy_service,job,body,offset)
    assert result['object_key']==legacy_key and not ports.writes
    actor=ActorContext(user_id=7,username='member',is_superuser=False)
    with inv('system','plugin.route','_r_job_log_history',7):
        page=legacy_service.history(actor,jid,stream='all')
    assert page['chunks'][0]['text']==body.decode() and page['chunks'][0]['preparation']
    with inv('training-core','plugin.worker','publish_training_outbox_worker'):
        GuardedPlatformLogStore(data,LogIngestRepository(data),legacy_deps).push(str(intent.id))
    assert ports.pushes[-1][4]==body and not ports.writes


@pytest.mark.parametrize("delete_kind",["experiment","project"])
def test_missing_legacy_pending_migrates_exact_replay_and_fences_late_old_write(setup_platform,delete_kind):
    from src.plugin_sdk.errors import PluginUnavailableError
    from backend.repositories.reliable_output_retention import BUSINESS_OUTPUT_DELETE_EVENT,GUARDED_PURGE_EVENT
    from test_guarded_owned_purge_db import _delete,_publish,_complete
    from django.utils import timezone
    job,client,ports,service,data,deps=setup_platform; jid=str(job.id); body=b'old pending exact\n'; offset=20_000_003
    claim=GuardedPlatformLogStore(data,LogIngestRepository(data),deps)._claim(job_id=jid,handle=job.runner_exec_handle,
        runner_kind='venv',source='prep',stream='stdout',offset=offset,body=body)
    intent=F.get_model('JobOutboxEvent').objects.get(pk=claim.key.id)
    legacy_key=platform_log_key(jid,job.runner_exec_handle,'prep','stdout',sha256(body).hexdigest(),offset)
    intent.payload_json={**intent.payload_json,'key':legacy_key};intent.save(update_fields=['payload_json'])
    # A general outage is not proof of absence; the old intent remains untouched.
    def unavailable(*args):raise PluginUnavailableError('unreachable')
    with inv('training-runner-venv','plugin.api','training.logs.store_chunk'),pytest.raises(PluginUnavailableError):
        prep(LogIngestV3Service(data,replace(deps,immutable_read=unavailable)),job,body,offset)
    intent.refresh_from_db();assert intent.payload_json['key']==legacy_key
    # An authoritative missing result permits only an exact replay of that pending body.
    def missing(*args):raise PluginUnavailableError('absent',code='GUARDED_OBJECT_MISSING')
    migrated_deps=replace(deps,immutable_read=missing)
    migrated_service=LogIngestV3Service(data,migrated_deps)
    # An old writer began before cutover but its storage operation is delayed.
    from threading import Event,Thread
    reached,release=Event(),Event();late=[]
    def old_writer():
        reached.set()
        if release.wait(15):late.append(ports.immutable_write(legacy_key,body,sha256(body).hexdigest())['status'])
    thread=Thread(target=old_writer,daemon=True);thread.start()
    try:
        assert reached.wait(3)
        with inv('training-runner-venv','plugin.api','training.logs.store_chunk'):
            first=prep(migrated_service,job,body,offset);second=prep(migrated_service,job,body,offset)
        assert first['ingest']['created'] and not second['ingest']['created']
        intent.refresh_from_db();assert intent.payload_json['legacy_key']==legacy_key and intent.payload_json['key']==first['object_key']
    finally:
        release.set();thread.join(20)
    assert not thread.is_alive() and late==['committed']
    with inv('training-core','plugin.worker','publish_training_outbox_worker'):
        GuardedPlatformLogStore(data,LogIngestRepository(data),migrated_deps).push(str(intent.id))
    assert ports.pushes[-1][4]==body
    F.get_model('JobOutboxEvent').objects.filter(aggregate_id=job.id,event_type=PLATFORM_LOG_PUSH_EVENT).update(published=True)
    _complete(job)
    project=F.get_model('Project').objects.get(pk=job.project_id)
    exp=F.get_model('Experiment').objects.get(pk=job.experiment_id)
    _delete(delete_kind,project,exp)
    _publish(job,ports,GUARDED_PURGE_EVENT)
    assert legacy_key in ports.tombstones and legacy_key not in ports.objects
    assert ports.immutable_write(legacy_key,body,sha256(body).hexdigest())['status']=='tombstoned'
    deletion=F.get_model('JobOutboxEvent').objects.get(aggregate_id=job.id,event_type=BUSINESS_OUTPUT_DELETE_EVENT)
    outbox=F.get_model('JobOutboxEvent').objects.filter(pk=deletion.pk)
    outbox.update(publish_claim_token='isolated-claim',publish_claimed_at=timezone.now())
    original=deletion.payload_json
    assert original['deletion_scope']['type']==delete_kind
    for bad_scope in ({**original['deletion_scope'],'approval_id':str(uuid4())},
                      {**original['deletion_scope'],'id':str(uuid4())}):
        outbox.update(payload_json={**original,'deletion_scope':bad_scope})
        with inv('training-core','plugin.worker','publish_training_outbox_worker'),pytest.raises(PermissionError):
            client.execution_delete_output(outbox_id=str(deletion.pk))
    outbox.update(payload_json=original)
    parent=F.get_model('JobOutboxEvent').objects.get(aggregate_id=original['deletion_scope']['id'],event_type=f'training.{delete_kind}.deleted')
    parent_original=parent.payload_json
    F.get_model('JobOutboxEvent').objects.filter(pk=parent.pk).update(payload_json={**parent_original,'approval_id':str(uuid4())})
    with inv('training-core','plugin.worker','publish_training_outbox_worker'),pytest.raises(PermissionError):
        client.execution_delete_output(outbox_id=str(deletion.pk))
    F.get_model('JobOutboxEvent').objects.filter(pk=parent.pk).update(payload_json=parent_original)
    with inv('training-runner-venv','plugin.api','training.logs.store_chunk'),pytest.raises(PermissionError):
        client.execution_delete_output(outbox_id=str(deletion.pk))
    with inv('training-core','plugin.worker','publish_training_outbox_worker'):
        assert client.execution_delete_output(outbox_id=str(deletion.pk))['logically_deleted']
        assert client.execution_delete_output(outbox_id=str(deletion.pk))['logically_deleted']
    scope=LogScope('training-core',str(job.project_id),('output',),allowed_resource_ids=(jid,))
    assert not BusinessLogService().query(scope,LogQueryFilter(resource_id=jid),limit=10).items


def test_guarded_legacy_missing_error_requires_real_s3_not_found_response(monkeypatch):
    from botocore.exceptions import ClientError
    from src.apps.plugin.core.guarded_object_storage import GuardedObjectStorage
    from src.plugin_sdk.errors import PluginUnavailableError
    class S3:
        status=404;code='NoSuchKey'
        def get_object(self, **kwargs):
            raise ClientError({'ResponseMetadata':{'HTTPStatusCode':self.status},'Error':{'Code':self.code}},'GetObject')
    client=S3()
    port=object.__new__(GuardedObjectStorage);port.client=client;port.bucket='isolated'
    monkeypatch.setattr(port,'_prepare',lambda key,digest,size:(key,digest,size))
    gateway=PluginCapabilityGateway(SimpleNamespace(plugin_id='training-core',context=None),{})
    monkeypatch.setattr(gateway,'_guarded_storage',lambda permission:port)
    for status,code,expected in [(404,'NoSuchKey','GUARDED_OBJECT_MISSING'),(403,'AccessDenied','PLUGIN_UNAVAILABLE'),(503,'ServiceUnavailable','PLUGIN_UNAVAILABLE')]:
        client.status=status;client.code=code
        with pytest.raises(PluginUnavailableError) as error:
            gateway._object_storage_read_immutable('exact',expected_sha256='a'*64,expected_size=1)
        assert error.value.code==expected


def test_docker_platform_fixed_stage_and_cross_project_scope(setup_platform):
    job,client,ports,service,data,deps=setup_platform
    F.get_model('TrainingJob').objects.filter(pk=job.id).update(runner_kind='docker');job.refresh_from_db()
    body=b'[TENON_PREP_V1] {"stage":"docker_code_requested"}\n'
    with inv('training-runner-docker','plugin.api','training.logs.store_chunk'):
        result=prep(service,job,body,1_000_000)
        from backend.services.guarded_platform_logs import Conflict as PlatformConflict
        with pytest.raises(PlatformConflict):prep(service,job,b'[TENON_PREP_V1] {"stage":"fake"}\n',16_000_000)
    row=F.get_model('JobOutboxEvent').objects.get(aggregate_id=job.id,event_type=PLATFORM_LOG_INTENT_EVENT)
    wrong=create_invocation_context(caller_plugin_id='training-runner-docker',target_plugin_id='training-core',
        capability='plugin.api',callable_name='training.logs.store_chunk',project_ids=(str(uuid4()),))
    with InvocationContextManager(wrong),pytest.raises(PermissionError):client.execution_commit_platform(intent_id=str(row.id),body=body)
    assert result['object_key'].startswith('business-log:platform:')
    actor=ActorContext(user_id=7,username='member',is_superuser=False)
    with inv('system','plugin.route','_r_job_log_history',7):
        page=service.history(actor,str(job.id),stream='all')
    assert page['chunks'][0]['preparation_kind']=='stage' and page['chunks'][0]['text']==body.decode()
