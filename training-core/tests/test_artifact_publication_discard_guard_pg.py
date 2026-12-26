"""Real host Guard approval dispatch protects the paused artifact scope."""
from datetime import timedelta
import pytest
from django.utils import timezone
from src.apps.core.guard.models import GuardConfirmation
from src.apps.core.guard.services import dispatch
from src.apps.core.guard.services.entry import GuardEntry
from src.apps.core.guard.presentation import confirmation_phrase
from src.apps.plugin.guard_delegation import delegation_guard_registry
from src.apps.plugin.core.manager import plugin_manager
from training_core_test_security import bootstrap_plain_user, grant_permissions
import training_core_test_factories as F
from test_reliable_exit_pg import _started,NODE
from backend.repositories.job_queries import JobQueryRepository
from backend.services.reliable_exit import record_exit
from backend.services.reliable_logs import ReliableOutputScope
from test_reliable_exit_pg import _receipt
from test_job_log_export_live import guarded
from backend.services.reliable_logs import ReliableLogStore
from backend.repositories.log_ingest import LogIngestRepository
from test_job_log_export_live import _frame

pytestmark=pytest.mark.django_db(transaction=True)

@pytest.mark.parametrize("prior_completed",[False,True])
def test_discard_requires_real_guard_confirmation_and_exact_pause_epoch(monkeypatch,guarded,prior_completed):
    import importlib, backend
    from src.apps.core.guard.contracts import GuardDenied
    from backend.scheduler.services import terminal_events_v3
    port,deps=guarded
    data,repo,job,p,started=_started(monkeypatch)
    if prior_completed:
        from backend.artifact_delivery import ArtifactOutput
        bundle=dict(job.repro_bundle_json or {})
        bundle["artifact_outputs"]=[ArtifactOutput("result","result.bin","other",False).to_payload()]
        F.get_model("TrainingJob").objects.filter(pk=job.id).update(repro_bundle_json=bundle)
        job.refresh_from_db()
    owner,_=bootstrap_plain_user("artifact-discard-owner")
    outsider,_=bootstrap_plain_user("artifact-discard-outsider")
    grant_permissions(owner,("plugin.training-core.job.delete","plugin.training-core.artifact.write"))
    grant_permissions(outsider,("plugin.training-core.job.delete",))
    F.get_model("Project").objects.filter(pk=job.project_id).update(owner_user_id=owner.id)
    handle=job.runner_exec_handle;jid=str(job.id)
    receipt=_receipt(job,p,started+100)
    scope=ReliableOutputScope(jid,handle,NODE,"venv")
    store=ReliableLogStore(data,LogIngestRepository(data),deps)
    first=_frame(job,handle,NODE,0,"stdout",0,b"first\n")
    last=_frame(job,handle,NODE,1,"stdout",len(first.redacted),b"final\n",first.redacted)
    assert store.store(first)["ack_global_seq"]==0
    assert store.store(last)["ack_global_seq"]==1
    assert store.seal(scope,1,False,1)["terminal_ack_sequence"]==1
    assert record_exit(data,scope,final_sequence=1,process=receipt)["released"]
    D=importlib.import_module("backend.services.artifact_delivery")
    from decimal import Decimal
    from backend.services.job_query import update_state
    from backend.repositories.settlement import SettlementUnitOfWork
    from backend.services import workers_live_v3
    from backend.services.log_ingest_v3 import LogIngestV3Service
    terminal=importlib.import_module("backend.scheduler.services.terminal_events_v3")
    monkeypatch.setattr(D,"_artifact_storage",lambda:port)
    monkeypatch.setattr(workers_live_v3,"log_ingest_service_v3",lambda _:LogIngestV3Service(data,deps))
    monkeypatch.setattr(backend._get_plugin(),"publish_event",lambda *_:None,raising=False)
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
    current=JobQueryRepository(data).get(jid)
    assert D.stage_process_terminal(current,{"job_id":jid,"node_uuid":NODE,"runner_kind":"venv","handle_id":handle,
        "started_at":started,"finished_at":started+100,"exit_code":0,"state":"completed"},data=data) is None
    bind={"job_id":jid,"exec_handle_id":handle,"node_uuid":NODE}
    with F.sdk_call_context(caller_plugin_id="training-runner-venv",target_plugin_id="training-core"):
        if prior_completed:
            plan=D.api_prepare_runner_artifacts(**bind)
            D.api_finish_runner_artifacts(**bind,transfer_id=plan["transfer_id"],
                receipts=[{"index":0,"status":"failed","detail":"fixture optional output unavailable"}])
            job.refresh_from_db();assert job.state=="completed"
            assert F.get_model("JobOutboxEvent").objects.filter(aggregate_id=job.id,event_type="training.job.settled").count()==1
        assert D.api_runner_artifact_cleanup_done(**bind,finalize_only=True,reason="timeout")["publication_paused"]
    monkeypatch.setattr("src.apps.core.guard.services.policy.get_preset",lambda:"personal")
    monkeypatch.setattr("src.apps.core.guard.services.routing.get_preset",lambda:"personal")
    # Actual host SDK user permission gateway, rather than a fixture allow boolean.
    plugin=backend._get_plugin()
    plugin.ctx.users.check_permission=lambda **kwargs:plugin_manager.registry.get_plugin("training-core")._bound_sdk_context().users.check_permission(**kwargs)
    def request(user,token):
        with F.sdk_call_context(caller_plugin_id="system",target_plugin_id="training-core",capability="plugin.route",actor_user_id=user.id):
            return D.request_publication_discard(F.actor(user.id),jid,request_token=token)
    with pytest.raises(Exception):
        request(outsider,"unauthorized")
    pending=request(owner,"first")
    assert pending["state"]=="pending" and request(owner,"first")==pending
    approval=GuardConfirmation.objects.get(pk=pending["approval_id"])
    registry=delegation_guard_registry()
    entry=GuardEntry(registry)
    assert approval.kind_id=="plugin:training-core/artifact_discard_unpublished"
    assert approval.risk=="critical" or int(approval.risk)==4
    # A wrong actor cannot confirm and cancel does not release the source.
    with pytest.raises(Exception):
        entry.confirm(str(approval.id),actor_user_id=outsider.id,phrase="wrong")
    entry.cancel_confirmation(str(approval.id),owner.id)
    with F.sdk_call_context(caller_plugin_id="training-runner-venv",target_plugin_id="training-core"):
        assert D.api_runner_artifact_cleanup_done(**bind,finalize_only=True)["publication_paused"]
    def approve(id):
        row=GuardConfirmation.objects.get(pk=id)
        kind=registry.get_kind(row.kind_id)
        receipt=entry.confirm(str(row.id),actor_user_id=owner.id,phrase=confirmation_phrase(kind,row.payload),step_up_method="totp",now=timezone.now()-timedelta(seconds=20))
        assert receipt.token
        dispatch.dispatch_due(limit=10)
        row.refresh_from_db()
        return row
    attempt=F.get_model("TrainingJobAttempt").objects.get(job_id=job.id)
    if prior_completed:
        prior_results=dict(attempt.artifact_delivery_json["results"])
        with pytest.raises(Exception):
            D.api_retry_artifact_collection(F.actor(owner.id),jid)
        epoch=1
    else:
        # Explicit new confirmation; while it remains pending an authorized resume
        # changes the epoch, making the previous approval unsafe even if approved.
        stale=request(owner,"second")
        with F.sdk_call_context(caller_plugin_id="system",target_plugin_id="training-core",capability="plugin.route",actor_user_id=owner.id):
            assert D.api_retry_artifact_collection(F.actor(owner.id),jid)["publication_epoch"]==1
        stale_row=approve(stale["approval_id"])
        assert stale_row.status=="failed"
        attempt=F.get_model("TrainingJobAttempt").objects.get(job_id=job.id)
        assert "publication_discard" not in attempt.artifact_delivery_json
        with F.sdk_call_context(caller_plugin_id="training-runner-venv",target_plugin_id="training-core"):
            assert D.api_runner_artifact_cleanup_done(**bind,finalize_only=True,publication_epoch=1,reason="timeout")["publication_paused"]
        epoch=2
    valid=request(owner,"third")
    approved=approve(valid["approval_id"])
    assert approved.status=="succeeded",approved.result
    attempt.refresh_from_db()
    marker=attempt.artifact_delivery_json["publication_discard"]
    assert marker["approval_id"]==str(approved.id)
    assert marker["preserve_result"] is prior_completed
    assert attempt.artifact_cleanup_pending and attempt.artifact_delivery_json["publication_epoch"]==epoch
    dispatch.dispatch_due(limit=10)
    attempt.refresh_from_db()
    assert attempt.artifact_delivery_json["publication_discard"]==marker
    assert F.get_model("GpuAllocation").objects.filter(job_id=job.id,state="released").count()==1

    with F.sdk_call_context(caller_plugin_id="training-runner-venv",target_plugin_id="training-core"):
        assert D.api_runner_artifact_cleanup_done(**bind,finalize_only=True,publication_epoch=epoch)["finalized"]
        job.refresh_from_db()
        assert job.state==("completed" if prior_completed else "failed")
        if not prior_completed: assert job.failure_type=="artifact_collection"
        assert job.actual_gpu_hours==Decimal("0.027778")
        assert D.api_runner_artifact_cleanup_done(**bind,publication_epoch=epoch)["cleaned"]
        assert D.api_runner_artifact_cleanup_done(**bind,publication_epoch=epoch)["cleaned"]
    assert F.get_model("JobOutboxEvent").objects.filter(aggregate_id=job.id,event_type="training.job.settled").count()==1

    if prior_completed:
        attempt.refresh_from_db();assert attempt.artifact_delivery_json["results"]==prior_results
