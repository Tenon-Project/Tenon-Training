"""Real dispatch ledger, protected RustFS objects, and two-stage terminal settlement."""
from datetime import timedelta
from decimal import Decimal
import base64
from types import SimpleNamespace

import pytest
from django.utils import timezone
from src.plugin_sdk.events import PluginEvent
import training_core_test_factories as F
from test_dispatch_ledger_pg import _prepare, _runner
from test_job_log_export_live import guarded, _frame
from backend.repositories import dispatch_ledger as ledger
from backend.repositories.job_queries import JobQueryRepository
from backend.repositories.log_ingest import LogIngestRepository
from backend.scheduler.services.scheduler_delivery_v3 import deliver_prepared_single_entries
from backend.services.reliable_logs import ReliableLogStore, ReliableOutputScope
from backend.services.reliable_exit import record_exit, current_exit, recover_terminal_receipt, delivery_complete
from backend.services import artifact_delivery, guarded_artifacts as G
from backend.exceptions import Conflict, Forbidden

pytestmark=pytest.mark.django_db(transaction=True)
NODE="20000000-0000-4000-8000-000000000001"


def _started(monkeypatch, *, outputs=True):
    data,repo,job,batch,build,core=_prepare('venv',True,node=NODE)
    F.make_user_pool(user_id=7,total=None)
    F.get_model("TrainingJob").objects.filter(pk=job.id).update(actual_gpu_hours=None)
    if outputs:
        from backend.artifact_delivery import ArtifactOutput
        bundle=dict(job.repro_bundle_json or {})
        bundle["artifact_outputs"]=[ArtifactOutput("result","result.bin","other",True).to_payload()]
        F.get_model("TrainingJob").objects.filter(pk=job.id).update(repro_bundle_json=bundle)
    def runner(_,__,___,payload):
        return {**_runner(job,'venv',payload,node=NODE),"resource_id":"pid:123"}
    delivered=deliver_prepared_single_entries(batch,repo,build_envelope=build,deliver_core=core,
            deliver_runner=runner,durable_dispatch=True)
    assert delivered.counts.acknowledged==1
    job.refresh_from_db()
    started=int((timezone.now()-timedelta(seconds=120)).timestamp())
    F.bind_declared_worker_plugin(monkeypatch)
    from backend.services import tracking
    with F.sdk_call_context(caller_plugin_id="training-runner-venv",target_plugin_id="training-core",
                            capability="plugin.api",callable_name="training.runner.execution.register"):
        tracking.api_register_runner_execution(job_id=str(job.id),exec_handle_id=job.runner_exec_handle,
          resource_id="pid:123",node_uuid=NODE,runner_kind="venv",started_at_ts=started)
    core("training.job.update_state",{"job_id":str(job.id),"new_state":"running",
        "runner_exec_handle":job.runner_exec_handle,"runner_kind":"venv","started_at_ts":started})
    job.refresh_from_db()
    assert job.state=="running"
    attempt=F.get_model("TrainingJobAttempt").objects.get(job_id=job.id)
    assert attempt.runner_resource_id=="pid:123"
    p=ledger._payload(ledger._lookup(data,job.runner_exec_handle))
    assert p["phase"]=="done"
    return data,repo,job,p,started


def _receipt(job,p,finished,*,capture=False,quiescent=True):
    handle=job.runner_exec_handle
    proof={"version":1,"workload_id":str(job.id),"exec_handle_id":handle,"attempt_id":handle,
           "generation":p["intent"]["entry_version"],"pid":123,"finished_at":finished,
           "status":"completed","exit_code":0,"output_final_seq":1,"output_capture_incomplete":capture}
    return {"status":"completed","exit_code":0,"finished_at":finished,"pid":123,
            "quiescence_receipt":proof if quiescent else None}


@pytest.mark.parametrize("capture_incomplete,resume_upload",[(False,False),(True,False),(False,True)])
def test_real_pg_rustfs_early_gpu_release_waits_for_logs_and_artifacts(monkeypatch, guarded, capture_incomplete, resume_upload):
    import backend
    from backend.services import _auth
    from backend.scheduler.services import terminal_events_v3 as terminal
    from backend.services.job_query import update_state
    from backend.repositories.settlement import SettlementUnitOfWork
    port,deps=guarded
    data,repo,job,p,started=_started(monkeypatch)
    handle=job.runner_exec_handle; jid=str(job.id)
    if resume_upload:
        from backend.artifact_delivery import ArtifactOutput
        bundle=dict(job.repro_bundle_json or {})
        bundle["artifact_outputs"].append(ArtifactOutput("second","second.bin","other",True).to_payload())
        F.get_model("TrainingJob").objects.filter(pk=job.id).update(repro_bundle_json=bundle)
        job.refresh_from_db()
    scope=ReliableOutputScope(jid,handle,NODE,"venv")
    store=ReliableLogStore(data,LogIngestRepository(data),deps)
    first=_frame(job,handle,NODE,0,"stdout",0,b"first\n")
    last=_frame(job,handle,NODE,1,"stdout",len(first.redacted),b"final\n",first.redacted)
    assert store.store(first)["ack_global_seq"]==0
    assert store.seal(scope,1,capture_incomplete,0)["terminal_ack_sequence"]==0
    finished=started+100
    process=_receipt(job,p,finished,capture=capture_incomplete)
    # A real valid receipt has exact generation and PID; an incorrect one
    # cannot release an active GPU/compute reservation.
    wrong={**process,"quiescence_receipt":{**process["quiescence_receipt"],"generation":p["intent"]["entry_version"]+1}}
    with pytest.raises(Forbidden):record_exit(data,scope,final_sequence=1,process=wrong)
    assert F.get_model("GpuAllocation").objects.filter(job_id=job.id,state__in=["reserved","active"]).count()==1
    legacy=record_exit(data,scope,final_sequence=1,process={**process,"quiescence_receipt":None})
    assert not legacy["released"]
    from backend.scheduler.repositories import SchedulerDataRepository
    with monkeypatch.context() as m:
        def fail_after_compute(*_):
            raise RuntimeError("injected transaction failure after compute release")
        m.setattr(SchedulerDataRepository,"_release_active_job_gpu_allocations",staticmethod(fail_after_compute))
        with pytest.raises(RuntimeError,match="injected"):
            record_exit(data,scope,final_sequence=1,process=process)
    assert F.get_model("GpuAllocation").objects.filter(job_id=job.id,state__in=["reserved","active"]).count()==1
    assert F.get_model("NodeComputeReservation").objects.filter(job_id=job.id,active=True).count()==1
    assert not current_exit(data,JobQueryRepository(data).get(jid))["released"]
    facts=record_exit(data,scope,final_sequence=1,process=process)
    assert facts["released"] and Decimal(facts["actual_gpu_hours"])==Decimal(100)/3600
    assert record_exit(data,scope,final_sequence=1,process=process)==facts
    assert F.get_model("GpuAllocation").objects.filter(job_id=job.id,state="released").count()==1
    assert F.get_model("NodeComputeReservation").objects.filter(job_id=job.id,active=True).count()==0
    assert repo.get_queue_entry_by_job(jid).state=="dispatched"
    assert not delivery_complete(data,JobQueryRepository(data).get(jid),facts)
    assert recover_terminal_receipt(data,JobQueryRepository(data).get(jid))["output_ack_seq"]==0
    from backend.services.execution_phase import execution_phase_projection
    projection=execution_phase_projection(JobQueryRepository(data).get(jid),data=data)
    assert projection["execution_phase"]=="finalizing" and projection["compute_released"] is True
    assert int(__import__("datetime").datetime.fromisoformat(projection["actual_finished_at"]).timestamp())==finished
    assert F.get_model("JobOutboxEvent").objects.filter(aggregate_id=job.id,event_type="training.job.reliable_exit.recorded").count()==1
    assert F.get_model("JobOutboxEvent").objects.filter(aggregate_id=job.id,event_type="training.job.reliable_exit.compute_released").count()==1
    # Actual registered caller API returns the durable exit after loss of
    # worker cache; legacy callers do not get a schema extension by default.
    from backend.services import tracking, reliable_logs, workers_live_v3
    from backend.services.log_ingest_v3 import LogIngestV3Service
    with F.sdk_call_context(caller_plugin_id="training-runner-venv",target_plugin_id="training-core",
                            capability="plugin.api",callable_name="training.logs.seal_output"):
        monkeypatch.setattr(workers_live_v3,"log_ingest_service_v3",lambda _:LogIngestV3Service(data,deps))
        replay=reliable_logs.api_seal_reliable_output(jid,exec_handle_id=handle,node_uuid=NODE,
            final_sequence=1,capture_incomplete=capture_incomplete,ack_sequence=0,terminal_process=process)
        assert replay["reliable_exit"]==facts
        old=tracking.api_list_active_runner_executions()
        restored=tracking.api_list_active_runner_executions(include_terminal_receipt=True)
        assert "reliable_terminal_receipt" not in old["items"][0]
        proof=restored["items"][0]["reliable_terminal_receipt"]
        assert proof["output_ack_seq"]==0 and proof["quiescence_receipt"]==process["quiescence_receipt"]
    with pytest.raises(Exception,match="退出"):repo.requeue_queue_entry(job_id=jid)
    with pytest.raises(Exception,match="退出"):repo.cancel_queue_entry(job_id=jid)
    from backend.repositories.cancellation import CancellationUnitOfWork
    with pytest.raises(Exception,match="退出"):
        CancellationUnitOfWork(data).cancel(jid,actor_user_id=7,now=timezone.now())
    # The pre-existing collector can protect artifacts before the last ACK,
    # but finalization must not settle or reclaim the source execution.
    import importlib
    artifact_delivery=importlib.import_module("backend.services.artifact_delivery")
    terminal=importlib.import_module("backend.scheduler.services.terminal_events_v3")
    monkeypatch.setattr(artifact_delivery,"_artifact_storage",lambda:port)
    published=[]
    monkeypatch.setattr(backend._get_plugin(),"publish_event",lambda name,data:published.append((name,data)),raising=False)
    def core_call(_plugin,api,**kwargs):
        if api=="training.job.update_state":
            kwargs.pop("actor_context",None)
            return update_state(caller_plugin_id="training-scheduler",**kwargs)
        if api=="training.budget.settle":
            result=SettlementUnitOfWork(data).settle(job_id=jid,actual_gpu_hours=kwargs["actual_gpu_hours"],
              outcome=kwargs["outcome"],actor_user_id=0,caller_plugin_id="training-scheduler",now=timezone.now())
            return {"final_state":result.result.final_state}
        raise AssertionError(api)
    monkeypatch.setattr(terminal,"_core_call",core_call)
    bind={"job_id":jid,"exec_handle_id":handle,"node_uuid":NODE}
    with F.sdk_call_context(caller_plugin_id="training-runner-venv",target_plugin_id="training-core",
                           capability="plugin.api",callable_name="training.artifacts.prepare"):
        plan=artifact_delivery.api_prepare_runner_artifacts(**bind)
        import os
        raws=[os.urandom(6*1024*1024+137),os.urandom(2*1024*1024+29)] if resume_upload else [b"actual isolated model artifact"]
        raw=raws[0]; sha=G.hash_bytes(raw)
        transfer=plan["transfer_id"]
        def push(index,offset,part):
            return artifact_delivery.api_push_runner_artifact_chunk(**bind,transfer_id=transfer,
                index=index,offset=offset,chunk_sha256=G.hash_bytes(part),body_b64=base64.b64encode(part).decode())
        if resume_upload:
            assert push(0,0,raw[:G.CHUNK_LIMIT])["next_offset"]==G.CHUNK_LIMIT
            def fail_write(*_):raise RuntimeError("injected object write failure")
            with monkeypatch.context() as m:
                m.setattr(artifact_delivery.guarded,"write_verified",fail_write)
                with pytest.raises(RuntimeError,match="injected object"):
                    push(0,G.CHUNK_LIMIT,raw[G.CHUNK_LIMIT:2*G.CHUNK_LIMIT])
            assert artifact_delivery.api_runner_artifact_cleanup_done(**bind,finalize_only=True,reason="upload timeout")["publication_paused"]
            assert artifact_delivery.api_runner_artifact_cleanup_done(**bind)["publication_paused"]
            assert artifact_delivery.api_prepare_runner_artifacts(**bind)["publication_paused"]
            assert not artifact_delivery.api_runner_artifact_recovery()["items"]
            job.refresh_from_db(); assert job.state=="running" and job.actual_gpu_hours is None
            attempt=F.get_model("TrainingJobAttempt").objects.get(job_id=job.id)
            saved=attempt.artifact_delivery_json
            assert "results" not in saved and attempt.artifact_cleanup_pending
            assert saved["guarded_offsets"]["0"]["next_offset"]==G.CHUNK_LIMIT
            with pytest.raises(Exception):
                artifact_delivery.api_retry_artifact_collection(F.actor(999),jid)
            # A real project member is downgraded between the first check and
            # the transaction. The transaction's fresh role check must reject.
            member=F.get_model("ProjectMember").objects.create(project_id=job.project_id,user_id=811,role="developer")
            from backend.repositories.project_access import ProjectAccessRepository
            from django.db.models import F as DBF
            can_edit=ProjectAccessRepository.can_edit_code
            changed=[]
            def downgrade_after_check(self, project_id, *, user_id):
                allowed=can_edit(self,project_id,user_id=user_id)
                if user_id==811 and not changed:
                    assert allowed
                    F.get_model("ProjectMember").objects.filter(pk=member.pk).update(role="viewer")
                    F.get_model("Project").objects.filter(pk=job.project_id).update(membership_version=DBF("membership_version")+1)
                    changed.append(True)
                return allowed
            with monkeypatch.context() as m:
                m.setattr(ProjectAccessRepository,"can_edit_code",downgrade_after_check)
                with pytest.raises(Exception,match="重新收集产物的权限"):
                    artifact_delivery.api_retry_artifact_collection(F.actor(811),jid)
            assert changed
            attempt.refresh_from_db();assert "publication_pause" in attempt.artifact_delivery_json
            assert artifact_delivery.api_retry_artifact_collection(F.actor(7),jid)["publication_epoch"]==1
            with pytest.raises(Exception):
                artifact_delivery.api_runner_artifact_cleanup_done(**bind,finalize_only=True,reason="old pending retry")
            plan=artifact_delivery.api_prepare_runner_artifacts(**bind)
            assert plan["transfer_id"]==transfer and plan["publication_epoch"]==1
            assert plan["files"][0]["next_offset"]==G.CHUNK_LIMIT
        for index,content in enumerate(raws):
            start=G.CHUNK_LIMIT if resume_upload and index==0 else 0
            for offset in range(start,len(content),G.CHUNK_LIMIT):
                part=content[offset:offset+G.CHUNK_LIMIT]
                assert push(index,offset,part)["next_offset"]==offset+len(part)
        receipts=[{"index":i,"status":"ready","size_bytes":len(content),"sha256":G.hash_bytes(content)} for i,content in enumerate(raws)]
        epoch={"publication_epoch":1} if resume_upload else {}
        pending=artifact_delivery.api_finish_runner_artifacts(**bind,transfer_id=plan["transfer_id"],receipts=receipts)
        assert pending["finished"] and pending["delivery_pending"]
        assert artifact_delivery.api_runner_artifact_cleanup_done(**bind,finalize_only=True,**epoch)=={
            "cleaned":False,"finalized":False,"delivery_pending":True}
        job.refresh_from_db(); assert job.state=="running" and job.actual_gpu_hours is None
        artifacts=list(F.get_model("TrainingArtifact").objects.filter(job_id=job.id))
        assert {a.sha256 for a in artifacts}=={G.hash_bytes(content) for content in raws}
        for artifact in artifacts:
            content=next(content for content in raws if G.hash_bytes(content)==artifact.sha256)
            assert b"".join(G.iter_artifact(port,artifact.object_key,job=jid,project=str(job.project_id),full_digest=artifact.sha256,full_size=len(content)))==content
        assert store.store(last)["ack_global_seq"]==1
        assert store.store(last)["ack_global_seq"]==1
        assert store.seal(scope,1,capture_incomplete,1)["terminal_ack_sequence"]==1
        # Replaying the collector and terminal receipt must be idempotent.
        assert artifact_delivery.api_finish_runner_artifacts(**bind,transfer_id=plan["transfer_id"],receipts=receipts)["finished"]
        assert artifact_delivery.api_runner_artifact_cleanup_done(**bind,finalize_only=True,**epoch)["finalized"]
        job.refresh_from_db(); assert job.state==("failed" if capture_incomplete else "completed")
        if capture_incomplete: assert job.failure_type=="logs_incomplete"
        assert job.actual_gpu_hours==Decimal("0.027778")
        assert repo.get_queue_entry_by_job(jid).state=="done"
        assert F.get_model("TrainingArtifact").objects.filter(job_id=job.id).count()==len(raws)
        assert F.get_model("TrainingReliableOutputReceipt").objects.filter(job_id=job.id,state="committed").count()==2
        assert F.get_model("JobOutboxEvent").objects.filter(aggregate_id=job.id,event_type="training.job.settled").count()==1
        assert len([event for event in published if event[0]==("training.scheduler.job.failed" if capture_incomplete else "training.scheduler.job.completed")])==1
        # Confirm cleanup only after both protected streams were complete.
        assert artifact_delivery.api_runner_artifact_cleanup_done(**bind,**epoch)["cleaned"]
        assert artifact_delivery.api_runner_artifact_cleanup_done(**bind,**epoch)["cleaned"]
        if resume_upload:
            absent_handle="dispatch-"+"f"*64
            F.get_model("TrainingJob").objects.filter(pk=job.id).update(runner_exec_handle=absent_handle)
            with pytest.raises(Exception,match="缺少产物执行记录"):
                artifact_delivery.api_runner_artifact_cleanup_done(**{**bind,"exec_handle_id":absent_handle},finalize_only=True)
            F.get_model("TrainingJob").objects.filter(pk=job.id).update(runner_exec_handle=handle)
        # A new allocating generation cannot inherit the completed old attempt.
        from backend.services.reliable_exit import current_exit_for_id
        assert current_exit_for_id(data,jid) is None
        F.get_model("TrainingJob").objects.filter(pk=job.id).update(state="allocating")
        assert current_exit_for_id(data,jid) is None
        # Independent DB fixture: establish a fresh current generation on the
        # same logical job with its own reserved device and exact cancellation
        # fence; the old immutable receipt remains in the historic attempt.
        from uuid import uuid4
        from backend.repositories.cancellation_fence import pending_fence
        generation_handle="dispatch-"+"b"*64
        previous=F.get_model("TrainingJobAttempt").objects.get(job_id=job.id)
        F.get_model("TrainingJobAttempt").objects.create(job_id=job.id,project_id=job.project_id,
            experiment_id=job.experiment_id,attempt_no=previous.attempt_no+1,runner_kind="venv",
            runner_exec_handle=generation_handle,runner_resource_id="pid:456",state="running",
            assigned_node_uuids_json=[NODE],idempotency_key=f"new-generation-{uuid4()}")
        old_alloc=F.get_model("GpuAllocation").objects.get(job_id=job.id,state="released")
        new_alloc=F.get_model("GpuAllocation").objects.create(job_id=job.id,gpu_device=old_alloc.gpu_device,state="reserved")
        F.get_model("TrainingJob").objects.filter(pk=job.id).update(runner_exec_handle=generation_handle,
            assigned_gpu_alloc_ids_json=[str(new_alloc.id)],state="allocating")
        queue=repo.get_queue_entry_by_job(jid)
        F.get_model("QueueEntry").objects.filter(id=queue.id).update(state="allocating",last_error="",version=queue.version+1)
        queue=repo.get_queue_entry_by_job(jid)
        repo.record_venv_dispatch_identity(entry_id=queue.id,job_id=jid,project_id=str(job.project_id),
            dispatch_id=generation_handle[9:],node_uuid=NODE,queue_entry_version=queue.version)
        repo.mark_queue_entry_dispatched(queue.id)
        F.get_model("TrainingJob").objects.filter(pk=job.id).update(state="running")
        assert current_exit_for_id(data,jid) is None
        with pytest.raises(Forbidden):
            record_exit(data,scope,final_sequence=1,process=process)
        assert F.get_model("GpuAllocation").objects.get(id=new_alloc.id).state=="reserved"
        cancelled=CancellationUnitOfWork(data).cancel(jid,actor_user_id=7,now=timezone.now())
        assert cancelled.event_type=="training.job.cancel_requested"
        assert pending_fence(data,jid)["exec_handle"]==generation_handle
        assert F.get_model("GpuAllocation").objects.get(id=new_alloc.id).state=="reserved"
