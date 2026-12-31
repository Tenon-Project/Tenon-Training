"""真实宿主、插件数据与日志适配器：正式帧切换、ACK、回放、删除规则。"""
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest
import training_core_test_factories as F
from backend.repositories.log_ingest import LogIngestRepository
from backend.services.reliable_logs import ReliableLogStore,ReliableOutputScope
from backend.exceptions import Conflict
from test_reliable_logs import Ports,frame
from src.apps.core.business_logs.contracts import LogQueryFilter,LogScope,LogDeletionSelector
from src.apps.core.business_logs.models import DjangoLogRecord,LogDelivery
from src.apps.core.business_logs.routing import ensure_default_routing,invalidate_routing_cache
from src.apps.core.business_logs.service import BusinessLogService
from src.apps.plugin.core.invocation import InvocationContextManager,create_invocation_context,bind_authenticated_node_action
from src.apps.plugin.core.sdk_adapter import PluginCapabilityGateway
from src.plugin_sdk.business_logs import BusinessLogsClient

pytestmark=pytest.mark.django_db(transaction=True)


@pytest.fixture
def setup(monkeypatch):
    plugin=F.bind_declared_worker_plugin(monkeypatch)
    project=F.make_project(owner_user_id=7);exp=F.make_experiment(project_id=project.id)
    env=F.make_env_preset_version(project_id=project.id)
    job=F.get_model('TrainingJob').objects.create(id=uuid4(),project_id=project.id,experiment_id=exp.id,
        submitted_by_user_id=7,state='running',runner_kind='venv',runner_exec_handle='execution-1',
        assigned_node_uuids_json=['node-1'],env_preset_version_id=env.id,gpu_request_json={'count':0,'kind':'cpu'},
        estimated_gpu_hours=Decimal(0),reserved_gpu_hours=Decimal(0),max_runtime_seconds=3600,
        entrypoint='train.py',idempotency_key=f'job-{uuid4()}')
    ensure_default_routing();invalidate_routing_cache()
    client=BusinessLogsClient(PluginCapabilityGateway(SimpleNamespace(plugin_id='training-core',context=None),{}))
    ports=Ports()
    def s3(*args,**kwargs): pytest.fail("new formal frame must never write/read S3")
    from backend.services.log_ingest_v3 import LogIngestDependencies
    deps=replace(ports.deps(LogIngestDependencies),immutable_write=s3,immutable_read=s3,
        business_commit_frame=lambda receipt_id,_ref,body:client.execution_commit_frame(receipt_id=receipt_id,body=body),
        business_commit_batch=lambda batch_id,bodies:client.execution_commit_batch(batch_id=batch_id,bodies=bodies),
        business_read_frame=lambda jid,reference:client.execution_read_frame(job_id=jid,reference=reference),
        business_export_fence=lambda jid:client.execution_export_fence(job_id=jid),
        business_read_export_range=lambda jid,handle,start,end,stream:client.execution_read_export_range(
            job_id=jid,execution_id=handle,start=start,end=end,stream=stream),
        business_read_history=lambda jid,handle,stream,limit,max_bytes:client.execution_read_history(
            job_id=jid,execution_id=handle,stream=stream,limit=limit,max_bytes=max_bytes))
    from backend.services.reliable_logs import ReliableLogStore as CurrentStore
    store=CurrentStore(plugin.ctx.data,LogIngestRepository(plugin.ctx.data),deps)
    store.open(ReliableOutputScope(str(job.id),"execution-1","node-1","venv"))
    invocation=create_invocation_context(caller_plugin_id="training-runner-venv",target_plugin_id="training-core",
        capability="plugin.api",callable_name="training.logs.commit_frame")
    return job,client,store,invocation,ports


def test_new_frames_only_business_storage_and_durable_ack(setup):
    from backend.services.reliable_logs import Conflict
    job,client,store,invocation,ports=setup
    a=frame(str(job.id),0,"stdout",0,b"epoch=1 loss=0.5\r")
    b=frame(str(job.id),1,"stderr",0,b"warn\n")
    with InvocationContextManager(invocation),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_frame"):
        ack=store.store(a);assert ack["ack_global_seq"]==0
        assert store.store(a)==ack
        assert store.store(b)["ack_global_seq"]==1
        with pytest.raises(Conflict):store.store(frame(str(job.id),0,"stdout",0,b"different"))
        store.push_receipt(ack["receipt_id"])
    assert ports.pushes[-1][4]==a.redacted
    receipts=F.get_model("TrainingReliableOutputReceipt").objects.filter(job_id=job.id)
    chunks=F.get_model("TrainingJobLogChunk").objects.filter(job_id=job.id)
    assert receipts.count()==chunks.count()==2
    assert all(r.object_key.startswith("business-log:") and r.content_text is None for r in receipts)
    assert all(r.object_key.startswith("business-log:") and r.content_text is None for r in chunks)
    assert DjangoLogRecord.objects.filter(owner="training-core",resource_id=str(job.id)).count()==2
    assert not LogDelivery.objects.filter(owner="training-core",resource_id=str(job.id)).exists()
    scope=LogScope("training-core",str(job.project_id),("output",))
    page=BusinessLogService().query(scope,LogQueryFilter(kinds=("output",),resource_id=str(job.id),
        execution_id="execution-1",direction="newer"),limit=10)
    assert [e.body for e in page.items]==[a.redacted,b.redacted]
    reference=receipts.get(sequence=0).object_key
    for invalid_origin in ("other-node","node-1"):
        with InvocationContextManager(invocation),bind_authenticated_node_action(invalid_origin,"plugin:training-runner-docker:output_frame"):
            with pytest.raises(PermissionError):client.execution_read_frame(job_id=str(job.id),reference=reference)
    with pytest.raises(PermissionError):client.execution_read_frame(job_id=str(job.id),reference=reference)
    BusinessLogService().delete_scope(scope,LogDeletionSelector(kind="output",selector_type="resource",
        resource_ref="training_job:"+str(job.id)),created_by="test")
    with InvocationContextManager(invocation),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_frame"):
        with pytest.raises(RuntimeError):client.execution_read_frame(job_id=str(job.id),reference=reference)
        # Replayed already committed ACK cannot recreate deleted body.
        assert store.store(a)["ack_global_seq"]==1
    assert not BusinessLogService().query(scope,LogQueryFilter(kinds=("output",),resource_id=str(job.id)),limit=10).items


def test_missing_or_queued_ack_does_not_advance_cursor(setup):
    from backend.services.reliable_logs import Conflict
    job,client,store,invocation,_=setup
    # Inject only the adapter result; actual claim/receipt is real PG.
    f=frame(str(job.id),0,"stdout",0,b"abc")
    original=store.deps
    store.deps=replace(original,business_commit_frame=lambda _id,ref,_body:{"event_id":ref.removeprefix("business-log:"),"status":"queued"})
    with InvocationContextManager(invocation),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_frame"):
        with pytest.raises(Conflict):store.store(f)
        cur=F.get_model("TrainingReliableOutputCursor").objects.get(job_id=job.id)
        receipt=F.get_model("TrainingReliableOutputReceipt").objects.get(job_id=job.id)
        assert cur.next_sequence==0 and receipt.state=="pending" and receipt.content_text is None
        store.deps=original
        assert store.store(f)["ack_global_seq"]==0

def test_staged_ack_after_durable_db_fallback(setup,monkeypatch):
    from src.apps.core.business_logs.adapters.base import AdapterUnavailableError
    job,client,store,invocation,_=setup
    class Offline:
        driver='django'
        def write_batch(self,*args,**kwargs):
            raise AdapterUnavailableError("WRITE_TIMEOUT","down")
        def query(self,*args,**kwargs):
            raise AdapterUnavailableError("BACKEND_UNAVAILABLE","down")
    monkeypatch.setattr(BusinessLogService,"_adapter",lambda *_:Offline())
    f=frame(str(job.id),0,"stdout",0,b"durable stage")
    with InvocationContextManager(invocation),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_frame"):
        assert store.store(f)["ack_global_seq"]==0
        receipt=F.get_model("TrainingReliableOutputReceipt").objects.get(job_id=job.id)
        assert receipt.content_text is None
        assert client.execution_read_frame(job_id=str(job.id),reference=receipt.object_key)["body"]==f.redacted
    assert LogDelivery.objects.filter(owner="training-core",resource_id=str(job.id)).count()==1
    assert not DjangoLogRecord.objects.filter(owner="training-core",resource_id=str(job.id)).exists()


def test_current_reference_history_export_and_worker_read(setup):
    from backend.services.log_ingest_v3 import LogIngestV3Service
    from backend.dtos import ActorContext
    job,client,store,invocation,_=setup
    jid=str(job.id); f0=frame(jid,0,"stdout",0,b"abc\n");f1=frame(jid,1,"stderr",0,b"warn\n")
    with InvocationContextManager(invocation),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_frame"):
        store.store(f0);store.store(f1)
    reference=F.get_model("TrainingReliableOutputReceipt").objects.get(job_id=job.id,sequence=0).object_key
    worker=create_invocation_context(caller_plugin_id="training-core",target_plugin_id="training-core",
        capability="plugin.worker",callable_name="publish_training_outbox_worker")
    with InvocationContextManager(worker):
        assert client.execution_read_frame(job_id=jid,reference=reference)["body"]==f0.redacted
    service=LogIngestV3Service(store.data,store.deps)
    actor=ActorContext(user_id=7,username="user",is_superuser=False)
    route=create_invocation_context(caller_plugin_id="system",target_plugin_id="training-core",
        capability="plugin.route",callable_name="_r_job_log_history",actor_user_id=7)
    with InvocationContextManager(route):
        for handle in ("","execution-1"):
            page=service.history(actor,jid,stream="all",exec_handle_id=handle)
            assert [row["exec_handle_id"] for row in page["chunks"]]==["execution-1","execution-1"]
            assert [row["offset"] for row in page["chunks"]]==[0,0]
            assert [row["execution_seq"] for row in page["chunks"]]==[0,1]
            assert [row["text"] for row in page["chunks"]]==["abc\n","warn\n"]
    route=create_invocation_context(caller_plugin_id="system",target_plugin_id="training-core",
        capability="plugin.route",callable_name="_r_job_log_export",actor_user_id=7)
    with InvocationContextManager(route):
        from backend.services.job_log_export import export_complete_logs
        output=export_complete_logs(store.data,LogIngestRepository(store.data),store.deps,
            service._authorize,service._read_log_chunk,actor,jid,stream="all")
        assert output==f0.redacted+f1.redacted


def test_retention_creates_single_resource_fence_after_approved_delete(setup):
    from django.utils import timezone
    from src.plugin_sdk.data import RecordKey
    from backend.repositories.reliable_output_retention import purge_reliable_output_for_job,BUSINESS_OUTPUT_DELETE_EVENT,GUARDED_PURGE_EVENT
    job,client,store,invocation,_=setup
    jid=str(job.id);proj=str(job.project_id)
    with InvocationContextManager(invocation),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_frame"):
        store.store(frame(jid,0,"stdout",0,b"delete"))
    store.seal(ReliableOutputScope(jid,"execution-1","node-1","venv"),0,False,0)
    jobs=F.get_model("TrainingJob");outbox=F.get_model("JobOutboxEvent")
    jobs.objects.filter(pk=job.id).update(state="completed")
    outbox.objects.filter(aggregate_id=job.id,event_type="training.job.reliable_log.committed").update(published=True)
    with store.data.transaction() as tx:
        row=tx.repository("TrainingJob").get(key=RecordKey(jid),select=("state",))
        purge_reliable_output_for_job(tx,project_id=proj,job_id=jid,state="completed",version=row.version)
    intent=outbox.objects.get(aggregate_id=job.id,event_type=BUSINESS_OUTPUT_DELETE_EVENT)
    assert not outbox.objects.filter(aggregate_id=job.id,event_type=GUARDED_PURGE_EVENT).exists()
    worker=create_invocation_context(caller_plugin_id="training-core",target_plugin_id="training-core",
        capability="plugin.worker",callable_name="publish_training_outbox_worker")
    outbox.objects.filter(pk=intent.pk).update(publish_claim_token="claim",publish_claimed_at=timezone.now())
    with InvocationContextManager(worker):
        with pytest.raises(PermissionError):client.execution_delete_output(outbox_id=str(intent.pk))
    # Simulate the independent approved deletion transaction's durable fact, not a UI approval.
    jobs.objects.filter(pk=job.id).delete()
    outbox.objects.create(aggregate_id=job.id,project_id=job.project_id,event_type="training.job.deleted",
        payload_json={"job_id":jid,"project_id":proj,"approval_id":str(uuid4())},
        idempotency_key=f"job-deleted:{jid}",published=False)
    with InvocationContextManager(worker):
        assert client.execution_delete_output(outbox_id=str(intent.pk))["logically_deleted"]
        assert client.execution_delete_output(outbox_id=str(intent.pk))["logically_deleted"]
    scope=LogScope("training-core",proj,("output",))
    assert not BusinessLogService().query(scope,LogQueryFilter(kinds=("output",),resource_id=jid),limit=10).items

def batch_invocation():
    return create_invocation_context(caller_plugin_id="training-runner-venv",target_plugin_id="training-core",
        capability="plugin.api",callable_name="training.logs.commit_batch")


def three_frames(job):
    jid=str(job.id)
    from backend.services.reliable_logs import ReliableFrame
    from dataclasses import fields
    def typed(*args):
        old=frame(*args)
        return ReliableFrame(**{field.name:getattr(old,field.name) for field in fields(old)})
    return (typed(jid,0,"stdout",0,b"one\n"),typed(jid,1,"stderr",0,b"warn\n"),
        typed(jid,2,"stdout",4,b"two\n",b"one\n"))


def test_batch_contiguous_single_receipt_cleanup_keeps_log_read(setup):
    from backend.services.reliable_batches import cleanup_batch_receipts, Conflict as ActiveBatchConflict
    job,client,store,_,ports=setup
    frames=three_frames(job);jid=str(job.id)
    with InvocationContextManager(batch_invocation()),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_batch"):
        ack=store.store_batch(frames)
        assert ack["ack_global_seq"]==2 and ack["status"]=="accepted",ack
        assert store.store_batch(frames)["ack_global_seq"]==2
        with pytest.raises(ActiveBatchConflict):store.store_batch((replace(frames[0],redacted=b"evil"),))
    batch=F.get_model("TrainingReliableOutputBatchReceipt")
    cur=F.get_model("TrainingReliableOutputCursor").objects.get(job_id=job.id)
    assert cur.next_sequence==3 and cur.old_last_seq==-1 and cur.metric_next_sequence==0
    row=batch.objects.get(cursor_id=cur.id)
    assert (row.first_seq,row.last_seq,row.frame_count)==(0,2,3)
    assert all(m["state"]=="committed" and "body" not in m and "content_text" not in m for m in row.frame_meta)
    assert not F.get_model("TrainingReliableOutputReceipt").objects.filter(job_id=job.id).exists()
    assert F.get_model("TrainingJobLogChunk").objects.filter(job_id=job.id).count()==3
    assert not F.get_model("TrainingJobMetric").objects.filter(job_id=job.id).exists()
    worker=create_invocation_context(caller_plugin_id="training-core",target_plugin_id="training-core",
        capability="plugin.worker",callable_name="publish_training_outbox_worker")
    refs=[m["reference"] for m in row.frame_meta]
    with InvocationContextManager(worker):
        assert client.execution_read_frame(job_id=jid,reference=refs[0])["body"]==frames[0].redacted
    store.seal(ReliableOutputScope(jid,"execution-1","node-1","venv"),2,False,2)
    assert cleanup_batch_receipts(store.data,str(cur.id),jid,str(job.project_id))=={"deleted":1,"remaining":0}
    assert not batch.objects.filter(cursor_id=cur.id).exists()
    from backend.repositories.archive_materialization import ArchiveMaterializationRepository
    with store.data.transaction() as tx:
        assert ArchiveMaterializationRepository._guarded_ready(tx,jid)==(True,True,False)
    assert ArchiveMaterializationRepository(store.data).log_chunks(jid,guarded=True)==()
    with InvocationContextManager(worker):
        assert client.execution_read_frame(job_id=jid,reference=refs[2])["body"]==frames[2].redacted
    with InvocationContextManager(batch_invocation()),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_batch"):
        assert store.store_batch(frames)["ack_global_seq"]==2
    assert not batch.objects.filter(cursor_id=cur.id).exists()


def test_batch_partial_prefix_retries_original_suffix(setup,monkeypatch):
    from src.apps.core.business_logs.contracts import BatchResult,BatchItemResult
    job,client,store,_,_=setup
    frames=three_frames(job)
    original=BusinessLogService.append_batch
    def failed_suffix(self,scope,events,**kw):
        accepted=original(self,scope,events[:1],**kw)
        return BatchResult(items=accepted.items+tuple(BatchItemResult(e.event_id,"failed",retryable=True) for e in events[1:]),
            backend_epoch=accepted.backend_epoch,driver=accepted.driver)
    monkeypatch.setattr(BusinessLogService,"append_batch",failed_suffix)
    with InvocationContextManager(batch_invocation()),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_batch"):
        ack=store.store_batch(frames)
        assert ack["ack_global_seq"]==0 and ack["status"]=="partial",ack
        cursor=F.get_model("TrainingReliableOutputCursor").objects.get(job_id=job.id)
        rows=F.get_model("TrainingReliableOutputBatchReceipt").objects.filter(cursor_id=cursor.id).order_by("first_seq")
        assert [(r.first_seq,r.last_seq,r.frame_meta[0]["state"]) for r in rows]==[(0,0,"committed"),(1,2,"pending")]
        stamp=rows[1].frame_meta[0]["occurred_at"]
        monkeypatch.setattr(BusinessLogService,"append_batch",original)
        assert store.store_batch(frames)["ack_global_seq"]==2
        final=list(rows)
        assert final[1].frame_meta[0]["occurred_at"]==stamp
    assert DjangoLogRecord.objects.filter(owner="training-core",resource_id=str(job.id)).count()==3


def test_batch_duplicate_after_backend_ack_before_cursor_commit(setup,monkeypatch):
    from backend.services.reliable_batches import ReliableBatchStore
    job,_,store,_,_=setup;frames=three_frames(job)
    real=ReliableBatchStore.finalize
    monkeypatch.setattr(ReliableBatchStore,"finalize",lambda *a,**k:(_ for _ in ()).throw(RuntimeError("crash after durable append")))
    with InvocationContextManager(batch_invocation()),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_batch"):
        with pytest.raises(RuntimeError,match="crash"):store.store_batch(frames)
        cursor=F.get_model("TrainingReliableOutputCursor").objects.get(job_id=job.id)
        assert cursor.next_sequence==0
        assert DjangoLogRecord.objects.filter(owner="training-core",resource_id=str(job.id)).count()==3
        monkeypatch.setattr(ReliableBatchStore,"finalize",real)
        assert store.store_batch(frames)["ack_global_seq"]==2
    assert DjangoLogRecord.objects.filter(owner="training-core",resource_id=str(job.id)).count()==3


def test_mixed_old_single_and_new_batch_keeps_legacy_receipt(setup):
    from backend.services.reliable_batches import cleanup_batch_receipts
    job,_,store,single_invocation,_=setup
    jid=str(job.id);frames=three_frames(job)
    with InvocationContextManager(single_invocation),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_frame"):
        assert store.store(frames[0])["ack_global_seq"]==0
    with InvocationContextManager(batch_invocation()),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_batch"):
        assert store.store_batch(frames[:2])["ack_global_seq"]==1
    # Downgraded legacy node transport can continue length-one batch, not S3.
    with InvocationContextManager(single_invocation),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_frame"):
        assert store.store(frames[2])["ack_global_seq"]==2
    cur=F.get_model("TrainingReliableOutputCursor").objects.get(job_id=job.id)
    assert cur.old_last_seq==0 and cur.metric_next_sequence==1
    assert F.get_model("TrainingReliableOutputReceipt").objects.filter(job_id=job.id).count()==1
    store.seal(ReliableOutputScope(jid,"execution-1","node-1","venv"),2,False,2)
    assert cleanup_batch_receipts(store.data,str(cur.id),jid,str(job.project_id))=={"deleted":2,"remaining":0}
    assert F.get_model("TrainingReliableOutputReceipt").objects.filter(job_id=job.id).count()==1


def test_pending_legacy_claim_promoted_to_new_batch_without_s3(setup):
    from backend.services.reliable_batches import Conflict as ActiveBatchConflict
    job,_,store,single_invocation,_=setup
    frames=three_frames(job)
    original=store.deps
    store.deps=replace(original,business_commit_frame=lambda *_:{"status":"failed"})
    with InvocationContextManager(single_invocation),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_frame"):
        with pytest.raises(ActiveBatchConflict):store.store(frames[0])
    receipt=F.get_model("TrainingReliableOutputReceipt").objects.get(job_id=job.id)
    assert receipt.state=="pending"
    store.deps=original
    with InvocationContextManager(batch_invocation()),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_batch"):
        assert store.store_batch(frames)["ack_global_seq"]==2
    assert not F.get_model("TrainingReliableOutputReceipt").objects.filter(job_id=job.id).exists()
    assert DjangoLogRecord.objects.filter(owner="training-core",resource_id=str(job.id)).count()==3


def test_batch_outbox_after_cleanup_and_approved_retention(setup):
    from backend.services.reliable_batches import cleanup_batch_receipts, push_committed_batch, BATCH_EVENT, CLEANUP_EVENT
    from backend.repositories.reliable_output_retention import purge_reliable_output_for_job, BUSINESS_OUTPUT_DELETE_EVENT
    from src.plugin_sdk.data import RecordKey
    job,client,store,_,ports=setup
    jid=str(job.id);proj=str(job.project_id);frames=three_frames(job)
    with InvocationContextManager(batch_invocation()),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_batch"):
        assert store.store_batch(frames)["ack_global_seq"]==2
    cursor=F.get_model("TrainingReliableOutputCursor").objects.get(job_id=job.id)
    outbox=F.get_model("JobOutboxEvent")
    batch_event=outbox.objects.get(aggregate_id=job.id,event_type=BATCH_EVENT)
    store.seal(ReliableOutputScope(jid,"execution-1","node-1","venv"),2,False,2)
    assert cleanup_batch_receipts(store.data,str(cursor.id),jid,proj)["remaining"]==0
    worker=create_invocation_context(caller_plugin_id="training-core",target_plugin_id="training-core",
        capability="plugin.worker",callable_name="publish_training_outbox_worker")
    with InvocationContextManager(worker):
        push_committed_batch(store,SimpleNamespace(payload=batch_event.payload_json,aggregate_id=jid,project_id=proj))
    assert [item[4] for item in ports.pushes]==[f.redacted for f in frames]
    outbox.objects.filter(aggregate_id=job.id,event_type__in=(BATCH_EVENT,CLEANUP_EVENT)).update(published=True)
    jobs=F.get_model("TrainingJob");jobs.objects.filter(pk=job.id).update(state="completed")
    with store.data.transaction() as tx:
        row=tx.repository("TrainingJob").get(key=RecordKey(jid),select=("state",))
        purge_reliable_output_for_job(tx,project_id=proj,job_id=jid,state="completed",version=row.version)
    assert outbox.objects.filter(aggregate_id=job.id,event_type=BUSINESS_OUTPUT_DELETE_EVENT).count()==1


def test_terminal_capture_gap_is_durable_no_invented_bytes_or_ack(setup):
    from backend.services.reliable_batches import GAP_EVENT, BATCH_EVENT, CLEANUP_EVENT
    from backend.repositories.reliable_output_retention import purge_reliable_output_for_job, BUSINESS_OUTPUT_DELETE_EVENT
    from src.plugin_sdk.data import RecordKey
    from django.utils import timezone
    job,client,store,_,_=setup
    jid=str(job.id);proj=str(job.project_id)
    scope=ReliableOutputScope(jid,"execution-1","node-1","venv")
    with InvocationContextManager(batch_invocation()),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_batch"):
        assert store.store_batch(three_frames(job))["ack_global_seq"]==2
    seal=store.seal(scope,2,True,2)
    assert seal["capture_incomplete"] is True and seal["ack_global_seq"]==2
    assert store.seal(scope,2,False,2)["gap_event_id"]==seal["gap_event_id"]
    outbox=F.get_model("JobOutboxEvent")
    gap=outbox.objects.get(aggregate_id=job.id,event_type=GAP_EVENT)
    worker=create_invocation_context(caller_plugin_id="training-core",target_plugin_id="training-core",
        capability="plugin.worker",callable_name="publish_training_outbox_worker")
    with InvocationContextManager(worker):
        with pytest.raises(PermissionError):client.execution_commit_gap(outbox_id=str(gap.pk))
    outbox.objects.filter(pk=gap.pk).update(publish_claim_token="claim",publish_claimed_at=timezone.now())
    with InvocationContextManager(worker):
        first=client.execution_commit_gap(outbox_id=str(gap.pk))
        assert first["status"]=="accepted"
        assert client.execution_commit_gap(outbox_id=str(gap.pk))["status"]=="duplicate"
    marker=DjangoLogRecord.objects.get(event_id=first["event_id"])
    assert marker.record_type=="gap" and marker.byte_len==0 and marker.seq is None and marker.stream is None
    assert marker.attrs=={"reason":"capture_incomplete","terminal_final_sequence":2}
    assert DjangoLogRecord.objects.filter(resource_id=jid,record_type="gap").count()==1
    with InvocationContextManager(batch_invocation()),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_batch"):
        with pytest.raises(PermissionError):client.execution_commit_gap(outbox_id=str(gap.pk))
    outbox.objects.filter(aggregate_id=job.id,event_type__in=(BATCH_EVENT,CLEANUP_EVENT,GAP_EVENT)).update(
        published=True,publish_claim_token="",publish_claimed_at=None)
    F.get_model("TrainingJob").objects.filter(pk=job.id).update(state="completed")
    with store.data.transaction() as tx:
        row=tx.repository("TrainingJob").get(key=RecordKey(jid),select=("state",))
        purge_reliable_output_for_job(tx,project_id=proj,job_id=jid,state="completed",version=row.version)
    assert outbox.objects.filter(aggregate_id=job.id,event_type=BUSINESS_OUTPUT_DELETE_EVENT).count()==1


def test_typed_gap_advances_exact_source_offsets_only_after_durable_gap(setup,monkeypatch):
    from backend.services.reliable_logs import ReliableGap,ReliableFrame,Conflict
    from backend.services.reliable_batches import cleanup_batch_receipts
    from dataclasses import fields
    job,client,store,_,_=setup
    jid=str(job.id);scope=ReliableOutputScope(jid,"execution-1","node-1","venv")
    before=three_frames(job)[0]
    gap=ReliableGap.parse(jid,"execution-1","node-1","venv",sequence=1,stream="stdout",
        stream_offset=4,gap_size=13,observed_from_ms=1760000000000,observed_to_ms=1760000000010)
    data=frame(jid,2,"stdout",17,b"new\n")
    following=ReliableFrame(**{f.name:getattr(data,f.name) for f in fields(data)})
    stale=frame(jid,2,"stdout",17,b"new\n",b"one\n")
    stale=ReliableFrame(**{f.name:getattr(stale,f.name) for f in fields(stale)})
    with InvocationContextManager(batch_invocation()),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_batch"):
        assert store.store_batch((before,))["ack_global_seq"]==0
    gap_call=create_invocation_context(caller_plugin_id="training-runner-venv",target_plugin_id="training-core",
        capability="plugin.api",callable_name="training.logs.commit_gap")
    with InvocationContextManager(gap_call),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_batch"):
        with pytest.raises(Conflict):store.store_batch((gap,following))
        with pytest.raises(Conflict):store.store_batch((replace(gap,stream_offset=5),))
        original=store.deps.business_commit_batch
        store.deps=replace(store.deps,business_commit_batch=lambda claim,bodies:[{
            "event_id":str(uuid4()),"status":"failed"}])
        ack=store.store_batch((gap,))
        assert ack["ack_global_seq"]==0 and ack["stdout_offset"]==4
        store.deps=replace(store.deps,business_commit_batch=original)
        ack=store.store_batch((gap,))
        assert ack["ack_global_seq"]==1 and ack["stdout_offset"]==17 and ack["capture_incomplete"]
        assert store.store_batch((gap,))["ack_global_seq"]==1
        with pytest.raises(Conflict):store.store_batch((replace(gap,gap_size=14),))
    with InvocationContextManager(batch_invocation()),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_batch"):
        with pytest.raises(Conflict):store.store_batch((stale,))
        ack=store.store_batch((following,))
        assert ack["ack_global_seq"]==2 and ack["stdout_offset"]==21
    cursor=F.get_model("TrainingReliableOutputCursor").objects.get(job_id=job.id)
    assert cursor.stdout_gap_end_offset==17 and cursor.stderr_gap_end_offset is None
    marker=DjangoLogRecord.objects.get(resource_id=jid,seq=1)
    assert marker.record_type=="gap" and marker.byte_len==0 and marker.stream=="stdout"
    assert marker.source_offset==marker.stored_offset==4
    assert marker.attrs=={"gap_size":13,"observed_from_ms":1760000000000,"observed_to_ms":1760000000010,
                          "history_only":False}
    assert F.get_model("TrainingJobLogChunk").objects.filter(job_id=job.id,byte_size__gt=0).count()==2
    assert F.get_model("TrainingJobLogChunk").objects.filter(job_id=job.id,byte_size=0).count()==1
    assert store.seal(scope,2,True,2)["ack_global_seq"]==2
    assert cleanup_batch_receipts(store.data,str(cursor.pk),jid,str(job.project_id))["remaining"]==0
    with InvocationContextManager(gap_call),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_batch"):
        assert store.store_batch((gap,))["ack_global_seq"]==2
    assert DjangoLogRecord.objects.filter(resource_id=jid,seq=1).count()==1
    from backend.services.log_ingest_v3 import LogIngestV3Service
    from backend.dtos import ActorContext
    service=LogIngestV3Service(store.data,store.deps)
    route=create_invocation_context(caller_plugin_id="system",target_plugin_id="training-core",
        capability="plugin.route",callable_name="_r_job_log_history",actor_user_id=7)
    with InvocationContextManager(route):
        for handle in ("","execution-1"):
            rows=service.history(ActorContext(user_id=7,username="user"),jid,stream="stdout",
                exec_handle_id=handle)["chunks"]
            assert [x["execution_seq"] for x in rows]==[0,1,2]
            gap_row=rows[1]
            assert gap_row["record_type"]=="gap" and gap_row["gap_size"]==13 and gap_row["text"]=="" and gap_row["available"]
            assert gap_row["byte_size"]==0 and gap_row["offset"]==4
    export_route=create_invocation_context(caller_plugin_id="system",target_plugin_id="training-core",
        capability="plugin.route",callable_name="_r_job_log_export",actor_user_id=7)
    with InvocationContextManager(export_route):
        rendered=b"".join(service.export_stream(ActorContext(user_id=7,username="user"),jid,stream="stdout"))
        assert rendered.startswith(before.redacted) and rendered.endswith(following.redacted)
        assert "丢失 13 字节".encode() in rendered


def test_confirmed_execution_history_mixed_batch_and_legacy_after_cleanup(setup):
    from backend.services.log_ingest_v3 import LogIngestV3Service
    from backend.services.reliable_batches import cleanup_batch_receipts
    from backend.dtos import ActorContext
    job,client,store,invocation,_=setup
    jid=str(job.id);project=str(job.project_id);f0,f1,f2=three_frames(job)
    with InvocationContextManager(invocation),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_frame"):
        assert store.store(f0)["ack_global_seq"]==0
    with InvocationContextManager(batch_invocation()),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_batch"):
        assert store.store_batch((f1,f2))["ack_global_seq"]==2
    cursor=F.get_model("TrainingReliableOutputCursor").objects.get(job_id=job.pk)
    store.seal(ReliableOutputScope(jid,"execution-1","node-1","venv"),2,False,2)
    assert cleanup_batch_receipts(store.data,str(cursor.pk),jid,project)["remaining"]==0
    assert F.get_model("TrainingReliableOutputReceipt").objects.filter(job_id=job.pk).count()==1
    actor=ActorContext(user_id=7,username="user",is_superuser=False)
    service=LogIngestV3Service(store.data,store.deps)
    route=create_invocation_context(caller_plugin_id="system",target_plugin_id="training-core",
        capability="plugin.route",callable_name="_r_job_log_history",actor_user_id=7)
    with InvocationContextManager(route):
        for stream,seqs in (("all",[0,1,2]),("stdout",[0,2]),("stderr",[1])):
            page=service.history(actor,jid,stream=stream,exec_handle_id="execution-1")
            assert [r["seq"] for r in page["chunks"]]==seqs
            assert [r["execution_seq"] for r in page["chunks"]]==seqs
            assert [r["text"] for r in page["chunks"]]==[(f0,f1,f2)[n].redacted.decode() for n in seqs]
            assert page["total_chunks"]==len(seqs) and page["total_chunks_exact"] is True
        limited=service.history(actor,jid,stream="all",exec_handle_id="execution-1",limit=1)
        assert [r["seq"] for r in limited["chunks"]]==[2] and limited["total_chunks"]==3
        assert limited["truncated"] is True
    outsider=create_invocation_context(caller_plugin_id="system",target_plugin_id="training-core",
        capability="plugin.route",callable_name="_r_job_log_history",actor_user_id=90878)
    with InvocationContextManager(outsider):
        with pytest.raises(PermissionError):client.execution_read_history(job_id=jid,execution_id="execution-1",
             stream="all",limit=3,max_bytes=1024)


@pytest.mark.parametrize("reassign_after_append",[False,True])
def test_export_historical_batch_after_cleanup_exactly_once(setup,reassign_after_append):
    from backend.services.log_ingest_v3 import LogIngestV3Service
    from backend.services.reliable_batches import cleanup_batch_receipts
    from backend.dtos import ActorContext
    job,client,store,_,_=setup
    jid=str(job.id);project=str(job.project_id);f0,f1,f2=three_frames(job)
    scope=ReliableOutputScope(jid,"execution-1","node-1","venv")
    with InvocationContextManager(batch_invocation()),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_batch"):
        assert store.store_batch((f0,))["ack_global_seq"]==0
    store.seal(scope,2,False,0)
    F.get_model("TrainingJobAttempt").objects.create(id=uuid4(),job_id=job.id,project_id=job.project_id,
        experiment_id=job.experiment_id,attempt_no=1,runner_kind="venv",runner_exec_handle="execution-1",
        assigned_node_uuids_json=["node-1"],state="failed",idempotency_key=f"attempt-{uuid4()}")
    def reassign():
        jobs=F.get_model("TrainingJob");current=jobs.objects.get(pk=job.pk)
        jobs.objects.filter(pk=job.pk).update(runner_exec_handle="execution-2",assigned_node_uuids_json=["node-2"],
            version=current.version+1)
    if reassign_after_append:
        original=store.deps.business_commit_batch
        def after_append(claim,bodies):
            result=original(claim,bodies);reassign();return result
        store.deps=replace(store.deps,business_commit_batch=after_append)
    else:reassign()
    with InvocationContextManager(batch_invocation()),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_batch"):
        assert store.store_batch((f1,f2))["ack_global_seq"]==2
    assert store.seal(scope,2,False,2,late_ack=True)["ack_global_seq"]==2
    cursor=F.get_model("TrainingReliableOutputCursor").objects.get(job_id=job.pk)
    assert cleanup_batch_receipts(store.data,str(cursor.pk),jid,project)["remaining"]==0
    assert F.get_model("TrainingJobLogChunk").objects.filter(job_id=job.pk).count()==1
    actor=ActorContext(user_id=7,username="user")
    service=LogIngestV3Service(store.data,store.deps)
    route=create_invocation_context(caller_plugin_id="system",target_plugin_id="training-core",
        capability="plugin.route",callable_name="_r_job_log_export",actor_user_id=7)
    with InvocationContextManager(route):
        assert [r["seq"] for r in client.execution_read_export_range(job_id=jid,execution_id="execution-1",
            start=0,end=3,stream="all")["items"]]==[1,2]
        output=b"".join(service.export_stream(actor,jid,stream="all"))
        assert output.count(f0.redacted)==output.count(f1.redacted)==output.count(f2.redacted)==1
        assert output.startswith(f0.redacted) and output.endswith(f1.redacted+f2.redacted)
        assert b"".join(service.export_stream(actor,jid,stream="stderr")).endswith(f1.redacted)
    outsider=create_invocation_context(caller_plugin_id="system",target_plugin_id="training-core",
        capability="plugin.route",callable_name="_r_job_log_export",actor_user_id=123456)
    with InvocationContextManager(outsider):
        with pytest.raises(PermissionError):client.execution_read_export_range(job_id=jid,execution_id="execution-1",start=0,end=3,stream="all")


def test_export_aborts_on_deletion_revision_change_after_read(setup):
    from backend.services.log_ingest_v3 import LogIngestV3Service
    from backend.dtos import ActorContext
    from backend.exceptions import UpstreamUnavailable
    job,client,store,_,_=setup
    jid=str(job.id);project=str(job.project_id)
    with InvocationContextManager(batch_invocation()),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_batch"):
        store.store_batch((three_frames(job)[0],))
    original=store.deps.business_read_frame
    def after_read(jid,reference):
        result=original(jid,reference)
        BusinessLogService().delete_scope(LogScope("training-core",project,("output",)),
            LogDeletionSelector(kind="output",selector_type="event",event_id=str(uuid4())),
            created_by="test")
        return result
    store.deps=replace(store.deps,business_read_frame=after_read)
    route=create_invocation_context(caller_plugin_id="system",target_plugin_id="training-core",
        capability="plugin.route",callable_name="_r_job_log_export",actor_user_id=7)
    with InvocationContextManager(route):
        with pytest.raises(UpstreamUnavailable):
            tuple(LogIngestV3Service(store.data,store.deps).export_stream(ActorContext(user_id=7,username="user"),jid))


@pytest.mark.parametrize("incomplete",[False,True])
def test_terminal_seal_reuses_published_outbox_and_never_requeues(setup,incomplete):
    from backend.services.reliable_batches import cleanup_batch_receipts,CLEANUP_EVENT,GAP_EVENT
    from backend.services.reliable_logs import Conflict
    from backend.repositories.outbox_publisher import OutboxPublisherRepository
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from django.db import connections
    from django.utils import timezone

    job,client,store,_,_=setup
    jid=str(job.id);project=str(job.project_id)
    scope=ReliableOutputScope(jid,"execution-1","node-1","venv")
    with InvocationContextManager(batch_invocation()),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_batch"):
        assert store.store_batch(three_frames(job))["ack_global_seq"]==2
    cursor=F.get_model("TrainingReliableOutputCursor").objects.get(job_id=job.pk)
    def concurrent_seals():
        barrier=Barrier(2)
        def run():
            try:
                barrier.wait(timeout=5)
                return store.seal(scope,2,incomplete,2)
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures=[pool.submit(run) for _ in range(2)]
            return [f.result(timeout=20) for f in futures]
    first,second=concurrent_seals()
    assert first==second and first["sealed"] and first["ack_global_seq"]==2
    events={CLEANUP_EVENT:first["cleanup_event_id"]}
    if incomplete:events[GAP_EVENT]=first["gap_event_id"]
    repo=OutboxPublisherRepository(store.data)
    outbox=F.get_model("JobOutboxEvent")
    for event_type,event_id in events.items():
        current=repo.get(event_id)
        token=("a" if event_type==CLEANUP_EVENT else "b")*64
        claimed=repo.claim(current,token=token,now=timezone.now())
        pending=store.seal(scope,2,incomplete,2)
        assert pending["cleanup_event_id" if event_type==CLEANUP_EVENT else "gap_event_id"]==event_id
        assert repo.get(event_id).version==claimed.version
        if event_type==CLEANUP_EVENT:
            assert cleanup_batch_receipts(store.data,str(cursor.pk),jid,project)=={"deleted":1,"remaining":0}
        else:
            worker=create_invocation_context(caller_plugin_id="training-core",target_plugin_id="training-core",
                capability="plugin.worker",callable_name="publish_training_outbox_worker")
            with InvocationContextManager(worker):
                assert client.execution_commit_gap(outbox_id=event_id)["status"] in ("accepted","duplicate")
        published=repo.succeed(claimed,token=token,now=timezone.now())
        assert published.published
    before={k:repo.get(v) for k,v in events.items()}
    a,b=concurrent_seals()
    assert a==b and a["sealed"] and a["terminal_ack_sequence"]==2 and a["ack_global_seq"]==2
    assert "cleanup_event_id" not in a and "gap_event_id" not in a
    assert {k:repo.get(v) for k,v in events.items()}==before
    for kind,event_id in events.items():
        assert outbox.objects.filter(aggregate_id=job.pk,event_type=kind).count()==1
        original=outbox.objects.get(pk=event_id)
        for field,wrong in (("aggregate_id",uuid4()),("project_id",uuid4()),
                            ("event_type","training.job.other"),("payload_json",{"cursor_id":str(uuid4())})):
            outbox.objects.filter(pk=event_id).update(**{field:wrong})
            try:
                with pytest.raises(Conflict,match="终态意图身份冲突"):
                    store.seal(scope,2,incomplete,2)
            finally:
                outbox.objects.filter(pk=event_id).update(**{field:getattr(original,field)})
    with pytest.raises(Conflict,match="终态日志帧序号已确认"):
        store.seal(scope,3,incomplete,2)
    cursor.refresh_from_db()
    assert cursor.terminal_final_sequence==cursor.terminal_ack_sequence==2 and cursor.next_sequence==3


def test_terminal_seal_does_not_reset_dead_lettered_intent(setup):
    from backend.repositories.outbox_publisher import OutboxPublisherRepository
    from django.utils import timezone
    job,_,store,_,_=setup
    jid=str(job.id);scope=ReliableOutputScope(jid,"execution-1","node-1","venv")
    with InvocationContextManager(batch_invocation()),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_batch"):
        store.store_batch(three_frames(job))
    sealed=store.seal(scope,2,False,2)
    event_id=sealed["cleanup_event_id"]
    repo=OutboxPublisherRepository(store.data)
    token="c"*64
    claim=repo.claim(repo.get(event_id),token=token,now=timezone.now())
    failed=repo.fail(claim,token=token,now=timezone.now(),error="fixture failure",max_attempts=1)
    assert failed.dead_lettered_at is not None and not failed.published
    replay=store.seal(scope,2,False,2)
    assert replay["sealed"] and replay["terminal_ack_sequence"]==2
    assert "cleanup_event_id" not in replay
    assert repo.get(event_id)==failed


def test_terminal_intent_waits_for_late_confirmed_prefix_and_never_releases_early(setup):
    from backend.services.reliable_batches import cleanup_batch_receipts,CLEANUP_EVENT
    from backend.services.reliable_logs import Conflict
    from backend.repositories.outbox_publisher import OutboxPublisherRepository
    from django.utils import timezone
    job,_,store,_,_=setup
    jid=str(job.id);proj=str(job.project_id);scope=ReliableOutputScope(jid,"execution-1","node-1","venv")
    first,second,third=three_frames(job)
    with InvocationContextManager(batch_invocation()),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_batch"):
        assert store.store_batch((first,))["ack_global_seq"]==0
    initial=store.seal(scope,2,False,0)
    assert initial["sealed"] and initial["ack_global_seq"]==0 and initial["final_sequence"]==2
    assert "cleanup_event_id" not in initial
    with pytest.raises(Conflict,match="超出已持久帧"):
        store.seal(scope,2,False,2,late_ack=True)
    assert not F.get_model("JobOutboxEvent").objects.filter(aggregate_id=job.pk,event_type=CLEANUP_EVENT).exists()
    with InvocationContextManager(batch_invocation()),bind_authenticated_node_action("node-1","plugin:training-runner-venv:output_batch"):
        assert store.store_batch((second,third))["ack_global_seq"]==2
    cursor=F.get_model("TrainingReliableOutputCursor").objects.get(job_id=job.pk)
    assert cursor.next_sequence==3 and cursor.terminal_ack_sequence==0
    from backend.services.reliable_batches import IDORError
    with pytest.raises(IDORError):
        cleanup_batch_receipts(store.data,str(cursor.pk),jid,proj)
    terminal=store.seal(scope,2,False,2,late_ack=True)
    assert terminal["terminal_ack_sequence"]==2
    event_id=terminal["cleanup_event_id"]
    publisher=OutboxPublisherRepository(store.data)
    token="d"*64
    claim=publisher.claim(publisher.get(event_id),token=token,now=timezone.now())
    assert cleanup_batch_receipts(store.data,str(cursor.pk),jid,proj)["remaining"]==0
    published=publisher.succeed(claim,token=token,now=timezone.now())
    delayed=store.seal(scope,2,False,1,late_ack=True)
    assert delayed["terminal_ack_sequence"]==2 and delayed["ack_global_seq"]==2
    assert "cleanup_event_id" not in delayed and publisher.get(event_id)==published
    assert F.get_model("JobOutboxEvent").objects.filter(aggregate_id=job.pk,event_type=CLEANUP_EVENT).count()==1
