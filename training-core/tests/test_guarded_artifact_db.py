import base64,hashlib
from uuid import uuid4
import pytest
from test_runner_artifact_collection import _runner_job,_wire
import training_core_test_factories as F
pytestmark=pytest.mark.django_db(transaction=True)
@pytest.fixture(autouse=True)
def plugin(monkeypatch):return F.bind_declared_worker_plugin(monkeypatch)
class Storage:
    def __init__(self):self.data={};self.writes=0
    def write_immutable(self,key,data,*,expected_sha256):
        assert hashlib.sha256(data).hexdigest()==expected_sha256
        if key in self.data:assert self.data[key]==data; status="exists_same"
        else:self.data[key]=data;status="committed";self.writes+=1
        return {"status":status,"sha256":expected_sha256,"size_bytes":len(data)}
    def read_immutable(self,key,*,expected_sha256,expected_size):
        data=self.data[key];assert len(data)==expected_size and hashlib.sha256(data).hexdigest()==expected_sha256
        return data
def setup(monkeypatch,outputs=None):
    from backend.services import _auth
    job,handle,node=_runner_job(outputs=outputs or [("result","result.bin","other",True)],runner_kind="docker")
    storage=Storage();D=_wire(monkeypatch,storage)
    monkeypatch.setattr(D,"_log_collection_result",lambda *args,**kwargs:None)
    monkeypatch.setattr(_auth,"_current_caller_plugin_id",lambda:"training-runner-docker")
    monkeypatch.setattr(D,"_current_caller_plugin_id",lambda:"training-runner-docker")
    binding={"job_id":str(job.id),"exec_handle_id":handle,"node_uuid":node}
    return D,storage,job,binding
def test_real_db_guarded_plan_chunk_finish(monkeypatch):
    from backend.services import guarded_artifacts as G
    D,S,job,binding=setup(monkeypatch)
    plan=D.api_prepare_runner_artifacts(**binding)
    assert plan["protocol"]==G.PROTOCOL and not any("presigned_url" in f for f in plan["files"])
    raw=b"result";sha=G.hash_bytes(raw)
    args={**binding,"transfer_id":plan["transfer_id"],"index":0,"offset":0,"chunk_sha256":sha,"body_b64":base64.b64encode(raw).decode()}
    assert D.api_push_runner_artifact_chunk(**args)["next_offset"]==len(raw)
    assert D.api_push_runner_artifact_chunk(**args)["next_offset"]==len(raw)
    assert S.writes==1
    assert D.api_prepare_runner_artifacts(**binding)["files"][0]["next_offset"]==len(raw)
    result=D.api_finish_runner_artifacts(**binding,transfer_id=plan["transfer_id"],receipts=[{"index":0,"status":"ready","size_bytes":len(raw),"sha256":sha}])
    assert result["finished"] and result["failed_required"]==[]
    artifact=F.get_model("TrainingArtifact").objects.get(job_id=job.id)
    assert artifact.object_key.startswith("guarded/") and artifact.sha256==sha
    assert b"".join(G.iter_artifact(S,artifact.object_key,job=str(job.id),project=str(job.project_id),full_digest=sha,full_size=len(raw)))==raw
    assert not any("body_b64" in e.payload_json for e in F.get_model("JobOutboxEvent").objects.filter(aggregate_id=job.id,event_type=G.ARTIFACT_INTENT))
    assert D.api_finish_runner_artifacts(**binding,transfer_id=plan["transfer_id"],receipts=[{"index":0,"status":"ready","size_bytes":len(raw),"sha256":sha}])["finished"]

def test_expanded_manifest_freezes_independent_artifacts(monkeypatch):
    from backend.artifact_delivery import ArtifactOutput
    from backend.exceptions import Conflict
    from backend.services import guarded_artifacts as G
    D,S,job,binding=setup(monkeypatch,[ArtifactOutput("checkpoints",".","model",True,"files","run_*.pt","glob")])
    plan=D.api_prepare_runner_artifacts(**binding)
    assert plan["expansion"]=="guarded_artifact_expansion_v1"
    rows=[{"index":i,"rule_index":0,"path":f"run_{i}.pt","status":"ready","size_bytes":1,"sha256":G.hash_bytes(raw)}
          for i,raw in enumerate([b"A",b"B"])]
    accept={**binding,"transfer_id":plan["transfer_id"],"files":rows}
    first=D.api_accept_runner_artifact_manifest(**accept)
    assert first["accepted"] and first["offsets"]==[{"index":0,"next_offset":0},{"index":1,"next_offset":0}]
    with pytest.raises(Conflict):
        D.api_accept_runner_artifact_manifest(**{**accept,"files":[rows[0],{**rows[1],"sha256":G.hash_bytes(b"C")}]})
    for i,raw in enumerate([b"A",b"B"]):
        D.api_push_runner_artifact_chunk(**binding,transfer_id=plan["transfer_id"],index=i,offset=0,
                chunk_sha256=G.hash_bytes(raw),body_b64=base64.b64encode(raw).decode())
    assert D.api_accept_runner_artifact_manifest(**accept)["offsets"]==[{"index":0,"next_offset":1},{"index":1,"next_offset":1}]
    receipts=[{k:r[k] for k in ('index','status','size_bytes','sha256')} for r in rows]
    assert D.api_finish_runner_artifacts(**binding,transfer_id=plan["transfer_id"],receipts=receipts)["finished"]
    artifacts=list(F.get_model("TrainingArtifact").objects.filter(job_id=job.id).order_by("name"))
    assert len(artifacts)==2 and artifacts[0].id!=artifacts[1].id
    for artifact,raw in zip(artifacts,[b"A",b"B"],strict=True):
        assert b"".join(G.iter_artifact(S,artifact.object_key,job=str(job.id),project=str(job.project_id),full_digest=artifact.sha256,full_size=1))==raw

def test_artifact_training_log_contains_errors_only(monkeypatch):
    from types import SimpleNamespace
    from backend.artifact_delivery import ArtifactOutput
    from backend.services import artifact_delivery as D, log_ingest, workers_live_v3
    seen=[]
    monkeypatch.setattr(log_ingest,"_plugin",lambda:None)
    monkeypatch.setattr(workers_live_v3,"log_ingest_service_v3",lambda *_:SimpleNamespace(
        store_collection_result=lambda *args,**kwargs:seen.append(kwargs)))
    job=SimpleNamespace(id="job",runner_exec_handle="handle",runner_kind="venv")
    outputs=[ArtifactOutput(n,n,"other",required) for n,required in
             [("ready",True),("pending",True),("optional",False),("missing",True),("failed",False)]]
    D._log_collection_result(job,"event",outputs,{n:{"status":status} for n,status in
        [("ready","ready"),("pending","pending"),("optional","missing")]})
    assert seen==[]
    D._log_collection_result(job,"event",outputs,{"missing":{"status":"missing"},"failed":{"status":"failed"}})
    assert len(seen)==1 and seen[0]["failed"] is True
    assert seen[0]["lines"]==( "[产物收集] 必需产物文件不存在：missing", "[产物收集] 可选产物失败：failed")

def test_expanded_independent_and_zip_http_downloads(monkeypatch):
    import io,zipfile
    from django.test import Client
    from backend.artifact_delivery import ArtifactOutput
    from backend.services import guarded_artifacts as G
    from training_core_test_security import bootstrap_super_admin,post_json
    from src.apps.plugin.core import guarded_object_factory
    D,S,job,binding=setup(monkeypatch,[ArtifactOutput("weights",".","model",True,"files","run_*.pt","glob"),
        ArtifactOutput("metrics","results","archive",True,"directory",r".*\.csv","regex")])
    archive=io.BytesIO()
    with zipfile.ZipFile(archive,"w",compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("nested/metrics.csv",b"loss,0.1\n")
    blobs=[b"weights-one",b"weights-two",archive.getvalue()]
    plan=D.api_prepare_runner_artifacts(**binding)
    paths=["run_1.pt","run_2.pt","results"]
    rows=[{"index":i,"rule_index":0 if i<2 else 1,"path":paths[i],"status":"ready","size_bytes":len(raw),"sha256":G.hash_bytes(raw),
           **({"member_count":1} if i==2 else {})} for i,raw in enumerate(blobs)]
    D.api_accept_runner_artifact_manifest(**binding,transfer_id=plan["transfer_id"],files=rows)
    for i,raw in enumerate(blobs):
        D.api_push_runner_artifact_chunk(**binding,transfer_id=plan["transfer_id"],index=i,offset=0,
                chunk_sha256=G.hash_bytes(raw),body_b64=base64.b64encode(raw).decode())
    receipts=[{k:r[k] for k in ('index','status','size_bytes','sha256')} for r in rows]
    assert D.api_finish_runner_artifacts(**binding,transfer_id=plan["transfer_id"],receipts=receipts)["finished"]
    user,token=bootstrap_super_admin('expanded-http-admin')
    monkeypatch.setattr(guarded_object_factory,'guarded_storage_for_owner',lambda owner:S)
    # Use the authenticated production ticket route for every independent artifact.
    client=Client()
    artifacts={a.name:a for a in F.get_model("TrainingArtifact").objects.filter(job_id=job.id)}
    for name,raw in zip(["run_1.pt","run_2.pt","metrics"],blobs,strict=True):
        a=artifacts[name];path=f'/api/plugins/training-core/artifacts/{a.id}/download'
        ticket=post_json(client,path+'-url',{'expires_seconds':600},token=token)
        assert ticket.status_code==200,ticket.content
        resp=client.get(ticket.json()['data']['download_url'])
        assert resp.status_code==200 and resp.streaming
        content=b''.join(resp.streaming_content);assert content==raw
        if name=="metrics":
            assert 'metrics.zip' in resp['Content-Disposition'] and a.metadata_json['archive_member_count']==1
            with zipfile.ZipFile(io.BytesIO(content)) as z:assert z.read("nested/metrics.csv")==b"loss,0.1\n"
        resp.close()

def test_real_collection_history_is_error_only_and_structured_states_remain(monkeypatch):
    from backend.artifact_delivery import ArtifactOutput
    from backend.services import artifact_delivery as delivery,guarded_artifacts as G,log_ingest,workers_live_v3
    from backend.services.log_ingest_v3 import LogIngestDependencies, LogIngestV3Service
    from test_guarded_owned_purge_db import Ports
    actual_log=delivery._log_collection_result
    D,S,job,binding=setup(monkeypatch,[ArtifactOutput("good",".","model",True,"files","run_*.pt","glob"),
        ArtifactOutput("optional",".","other",False,"files","maybe*.txt","glob"),
        ArtifactOutput("bad","results","archive",True,"directory","","regex")])
    monkeypatch.setattr(D,"_log_collection_result",actual_log)
    ports=Ports();service=LogIngestV3Service(D._data(),ports.deps(LogIngestDependencies))
    monkeypatch.setattr(log_ingest,"_plugin",lambda:None)
    monkeypatch.setattr(workers_live_v3,"log_ingest_service_v3",lambda *_:service)
    plan=D.api_prepare_runner_artifacts(**binding)
    assert F.get_model("TrainingJobLogChunk").objects.filter(job_id=job.id).count()==0
    raw=b"actual data"
    rows=[{"index":0,"rule_index":0,"path":"run_1.pt","status":"ready","size_bytes":len(raw),"sha256":G.hash_bytes(raw)},
          {"index":1,"rule_index":1,"path":".","status":"missing","detail":"未找到声明产物"},
          {"index":2,"rule_index":2,"path":"results","status":"failed","detail":"匹配文件数量超过上限"}]
    D.api_accept_runner_artifact_manifest(**binding,transfer_id=plan["transfer_id"],files=rows)
    D.api_push_runner_artifact_chunk(**binding,transfer_id=plan["transfer_id"],index=0,offset=0,
            chunk_sha256=G.hash_bytes(raw),body_b64=base64.b64encode(raw).decode())
    receipts=[{k:r[k] for k in ("index","status","size_bytes","sha256") if k in r} for r in rows]
    result=D.api_finish_runner_artifacts(**binding,transfer_id=plan["transfer_id"],receipts=receipts)
    assert result["failed_required"]==["bad"]
    states={r["name"]:r for r in D.output_results(D._runner_job(**binding))}
    assert states["good"]["status"]=="ready" and len(states["good"]["artifact_ids"])==1
    assert states["optional"]["status"]=="missing" and states["bad"]["status"]=="failed"
    view=service.history(F.actor(7401,is_superuser=True),str(job.id),stream="all")
    assert len(view["chunks"])==1 and view["chunks"][0]["stream"]=="stderr"
    assert view["chunks"][0]["text"]=="[产物收集] 必需产物失败：results（匹配文件数量超过上限）\n"
    print("Actual log history:",view["chunks"][0]["text"].rstrip())
    print("Structured outcomes:",{name:state["status"] for name,state in states.items()})

def test_same_directory_distinct_required_rules_both_missing(monkeypatch):
    from backend.artifact_delivery import ArtifactOutput
    D,S,job,binding=setup(monkeypatch,[ArtifactOutput("weights","runs","model",True,"files","*.pt","glob"),
        ArtifactOutput("metrics","runs","metric",True,"files","*.csv","glob")])
    plan=D.api_prepare_runner_artifacts(**binding)
    rows=[{"index":i,"rule_index":i,"path":"runs","status":"missing","detail":"未找到声明产物"} for i in range(2)]
    D.api_accept_runner_artifact_manifest(**binding,transfer_id=plan["transfer_id"],files=rows)
    result=D.api_finish_runner_artifacts(**binding,transfer_id=plan["transfer_id"],receipts=[{"index":i,"status":"missing"} for i in range(2)])
    assert result=={"finished":True,"failed_required":["weights","metrics"],"failed_paths":["runs","runs"]}
    assert [(r["name"],r["status"]) for r in D.output_results(D._runner_job(**binding))]==[("weights","missing"),("metrics","missing")]
def test_chunk_gap_and_conflicting_replay(monkeypatch):
    from backend.services import guarded_artifacts as G
    from backend.exceptions import Conflict
    D,S,job,binding=setup(monkeypatch);plan=D.api_prepare_runner_artifacts(**binding);raw=b"part"
    args={**binding,"transfer_id":plan["transfer_id"],"index":0,"offset":0,"chunk_sha256":G.hash_bytes(raw),"body_b64":base64.b64encode(raw).decode()}
    with pytest.raises(Conflict):D.api_push_runner_artifact_chunk(**{**args,"offset":2})
    D.api_push_runner_artifact_chunk(**args)
    with pytest.raises(Conflict):D.api_push_runner_artifact_chunk(**{**args,"chunk_sha256":G.hash_bytes(b"other"),"body_b64":base64.b64encode(b"other").decode()})
    with pytest.raises(Conflict):D.api_finish_runner_artifacts(**binding,transfer_id=plan["transfer_id"],receipts=[{"index":0,"status":"ready","size_bytes":1,"sha256":G.hash_bytes(b"x")}])
def test_legacy_existing_transfer_never_reissues_url(monkeypatch):
    D,S,job,binding=setup(monkeypatch)
    F.get_model("TrainingJobAttempt").objects.filter(job_id=job.id).update(artifact_delivery_json={"transfer_id":uuid4().hex})
    result=D.api_prepare_runner_artifacts(**binding)
    assert result["legacy_unresolved"] and result["files"]==[]


def test_pending_receipt_retry_and_purge(monkeypatch):
    from backend.services import guarded_artifacts as G
    D,S,job,binding=setup(monkeypatch);plan=D.api_prepare_runner_artifacts(**binding);raw=b"part"
    args={**binding,"transfer_id":plan["transfer_id"],"index":0,"offset":0,"chunk_sha256":G.hash_bytes(raw),"body_b64":base64.b64encode(raw).decode()}
    original=G.commit
    def fail(*a,**k):raise RuntimeError("synthetic post-write crash")
    monkeypatch.setattr(G,"commit",fail)
    with pytest.raises(RuntimeError):D.api_push_runner_artifact_chunk(**args)
    claims=F.get_model("JobOutboxEvent").objects.filter(aggregate_id=job.id,event_type=G.ARTIFACT_INTENT)
    assert claims.get().payload_json["status"]=="pending" and S.writes==1
    monkeypatch.setattr(G,"commit",original)
    assert D.api_push_runner_artifact_chunk(**args)["next_offset"]==len(raw) and S.writes==1
    F.get_model("TrainingJobAttempt").objects.filter(job_id=job.id).update(state="completed",artifact_cleanup_pending=False)
    job.refresh_from_db()
    with D._data().transaction() as tx:
        version=G.purge_guarded_artifacts_for_job(tx,project_id=str(job.project_id),job_id=str(job.id),state="completed",version=job.version)
        assert version>job.version
    assert claims.get().payload_json["status"]=="retired"
    event=F.get_model("JobOutboxEvent").objects.get(aggregate_id=job.id,event_type="training.job.guarded_object.tombstone")
    assert event.payload_json["key"] in S.data and event.payload_json["digest"]==G.hash_bytes(raw)


def test_independent_tracking_reference_preserves_guarded_manifest_and_parts(monkeypatch):
    from backend.services import guarded_artifacts as G
    D,S,job,binding=setup(monkeypatch);plan=D.api_prepare_runner_artifacts(**binding);raw=b"tracked"
    sha=G.hash_bytes(raw);args={**binding,"transfer_id":plan["transfer_id"],"index":0,"offset":0,"chunk_sha256":sha,"body_b64":base64.b64encode(raw).decode()}
    D.api_push_runner_artifact_chunk(**args)
    D.api_finish_runner_artifacts(**binding,transfer_id=plan["transfer_id"],receipts=[{"index":0,"status":"ready","size_bytes":len(raw),"sha256":sha}])
    artifact=F.get_model("TrainingArtifact").objects.get(job_id=job.id)
    run=F.get_model("TrackingRun").objects.create(id=uuid4(),project_id=job.project_id,experiment_id=job.experiment_id,source="sdk",name="independent")
    F.get_model("TrackingArtifactRef").objects.create(id=uuid4(),run_id=run.id,project_id=job.project_id,experiment_id=job.experiment_id,artifact_id=artifact.id)
    F.get_model("TrainingJobAttempt").objects.filter(job_id=job.id).update(state="completed",artifact_cleanup_pending=False)
    job.refresh_from_db()
    with D._data().transaction() as tx:
        G.purge_guarded_artifacts_for_job(tx,project_id=str(job.project_id),job_id=str(job.id),state="completed",version=job.version)
    artifact.refresh_from_db()
    assert not artifact.deleted
    assert not F.get_model("JobOutboxEvent").objects.filter(aggregate_id=job.id,event_type="training.job.guarded_object.tombstone").exists()
    assert b"".join(G.iter_artifact(S,artifact.object_key,job=str(job.id),project=str(job.project_id),full_digest=sha,full_size=len(raw)))==raw


@pytest.mark.postgresql
def test_postgres_concurrent_exact_chunk_replay(monkeypatch):
    from backend.services import guarded_artifacts as G
    from backend.exceptions import Conflict
    from django.db import connection,close_old_connections
    from threading import Barrier,Thread
    from src.plugin_sdk.errors import PluginConflictError
    if connection.vendor!="postgresql":pytest.skip("requires PostgreSQL row locks")
    D,S,job,binding=setup(monkeypatch);plan=D.api_prepare_runner_artifacts(**binding);raw=b"parallel"
    args={**binding,"transfer_id":plan["transfer_id"],"index":0,"offset":0,"chunk_sha256":G.hash_bytes(raw),"body_b64":base64.b64encode(raw).decode()}
    barrier=Barrier(2);results=[];errors=[]
    def run():
        close_old_connections()
        try:
            barrier.wait()
            try:results.append(D.api_push_runner_artifact_chunk(**args))
            except (PluginConflictError,Conflict) as e:errors.append(type(e).__name__)
        finally:close_old_connections()
    threads=[Thread(target=run),Thread(target=run)]
    for t in threads:t.start()
    for t in threads:t.join(30)
    assert not any(t.is_alive() for t in threads) and len(results)+len(errors)==2
    assert D.api_push_runner_artifact_chunk(**args)["next_offset"]==len(raw)
    assert F.get_model("JobOutboxEvent").objects.filter(aggregate_id=job.id,event_type=G.ARTIFACT_INTENT).count()==1
    assert D.api_prepare_runner_artifacts(**binding)["files"][0]["next_offset"]==len(raw)


def test_exact_single_node_binding_after_plan(monkeypatch):
    from backend.services import guarded_artifacts as G
    from backend.exceptions import Conflict
    from backend.exceptions import Forbidden
    D,S,job,binding=setup(monkeypatch);plan=D.api_prepare_runner_artifacts(**binding)
    F.get_model("TrainingJob").objects.filter(pk=job.id).update(assigned_node_uuids_json=[binding["node_uuid"],str(uuid4())])
    raw=b"wrong rank";args={**binding,"transfer_id":plan["transfer_id"],"index":0,"offset":0,"chunk_sha256":G.hash_bytes(raw),"body_b64":base64.b64encode(raw).decode()}
    with pytest.raises((Forbidden,Conflict)):D.api_push_runner_artifact_chunk(**args)
    assert S.writes==0
    with pytest.raises(Forbidden):D.api_prepare_runner_artifacts(**binding)


def test_frozen_finalization_survives_upload_expiry_and_rejects_new_chunks(monkeypatch):
    from backend.services import guarded_artifacts as G
    from backend.exceptions import Conflict
    D,S,job,binding=setup(monkeypatch);plan=D.api_prepare_runner_artifacts(**binding);raw=b"frozen"
    sha=G.hash_bytes(raw);args={**binding,"transfer_id":plan["transfer_id"],"index":0,"offset":0,"chunk_sha256":sha,"body_b64":base64.b64encode(raw).decode()}
    D.api_push_runner_artifact_chunk(**args);receipts=[{"index":0,"status":"ready","size_bytes":len(raw),"sha256":sha}]
    original=G.build_manifest
    def stop(*a,**k):raise RuntimeError("synthetic crash after freeze")
    monkeypatch.setattr(G,"build_manifest",stop)
    with pytest.raises(RuntimeError):D.api_finish_runner_artifacts(**binding,transfer_id=plan["transfer_id"],receipts=receipts)
    monkeypatch.setattr(D,"_collection_expired",lambda *_:True)
    resumed=D.api_prepare_runner_artifacts(**binding)
    assert resumed["finalizing_receipts"]==receipts and resumed["protocol"]==G.PROTOCOL
    with pytest.raises(Conflict):D.api_push_runner_artifact_chunk(**args)
    monkeypatch.setattr(G,"build_manifest",original)
    assert D.api_finish_runner_artifacts(**binding,transfer_id=plan["transfer_id"],receipts=receipts)["finished"]


def test_finalization_deadline_explicit_failure(monkeypatch):
    from backend.services import guarded_artifacts as G
    from backend.exceptions import Conflict
    from django.utils import timezone
    from datetime import timedelta
    D,S,job,binding=setup(monkeypatch);plan=D.api_prepare_runner_artifacts(**binding);raw=b"expired"
    sha=G.hash_bytes(raw);args={**binding,"transfer_id":plan["transfer_id"],"index":0,"offset":0,"chunk_sha256":sha,"body_b64":base64.b64encode(raw).decode()}
    D.api_push_runner_artifact_chunk(**args)
    attempt=F.get_model("TrainingJobAttempt").objects.get(job_id=job.id)
    receipts=[{"index":0,"status":"ready","size_bytes":len(raw),"sha256":sha}]
    attempt.artifact_delivery_json={**attempt.artifact_delivery_json,"guarded_finalizing":receipts,
        "guarded_finalizing_started_at":(timezone.now()-timedelta(seconds=601)).isoformat()}
    attempt.save(update_fields=["artifact_delivery_json"])
    assert D.api_prepare_runner_artifacts(**binding)["finalization_expired"]
    with pytest.raises(Conflict):D.api_finish_runner_artifacts(**binding,transfer_id=plan["transfer_id"],receipts=receipts)
    assert not F.get_model("TrainingArtifact").objects.filter(job_id=job.id).exists()


def _authorized_delete_data(monkeypatch, allow_count=True):
    from src.apps.core.plugin_services.contracts import PluginInvocationIdentity
    from src.apps.plugin.core.manifest_v2 import normalize_api_v2_data_contract
    from src.apps.plugin.core.plugin_data import PluginDataGateway
    from src.apps.plugin.core.data_repository import PluginDataRepository
    from src.plugin_sdk.data import DataClient
    from training_core_manifest_utils import effective_manifest
    import src.apps.core.audit.actions as audit
    monkeypatch.setattr(PluginDataRepository,"_restricted_actor_authorized",lambda self,perm:self.identity.final_user_id==7401 and perm=="plugin.training-core.job.delete")
    audits=[]
    original=audit.write_registered_audit
    def record(**kwargs):
        if kwargs.get("action")=="plugin.data.restricted_count":audits.append(kwargs)
        return None
    monkeypatch.setattr(audit,"write_registered_audit",record)
    contract=normalize_api_v2_data_contract(effective_manifest())
    grants=contract.plugin_models
    if not allow_count:
        from dataclasses import replace
        grants=tuple(replace(g,named_queries=tuple(q for q in g.named_queries if q.restricted_count is None))
                     for g in grants)
    gateway=PluginDataGateway(plugin_id="training-core",identity=PluginInvocationIdentity(
        caller_plugin_id="training-core",final_user_id=7401,project_ids=(),invocation_id=str(uuid4()),source="http"),
        grants=grants)
    class Port:
        def call_data(self,repo,operation,request):return gateway.call(repo,operation,request)
    return DataClient(Port()),audits


def test_project_delete_retires_unshared_legacy_artifact_and_checkpoint(monkeypatch):
    from backend.repositories.project_management import ProjectManagementRepository
    job, _, _ = _runner_job(outputs=[], state="completed")
    artifact = F.make_artifact(job=job)
    checkpoint = F.make_checkpoint(artifact=artifact)
    data, _ = _authorized_delete_data(monkeypatch)
    repo = ProjectManagementRepository(data)
    from backend.services.job_deletion import Conflict
    with pytest.raises(Conflict, match="训练执行"):
        repo.delete_project_tree(repo.project(str(job.project_id)), approval_id=str(uuid4()),
                                 actor_user_id=7401, include_assets=True)
    F.get_model("TrainingJobAttempt").objects.filter(job_id=job.id).update(
        state="completed", artifact_cleanup_pending=False)
    F.get_model("TrainingJob").objects.filter(pk=job.id).update(actual_gpu_hours=0, reserved_gpu_hours=0)
    F.get_model("QueueEntry").objects.filter(job_id=job.id).update(state="cancelled")
    ghost = F.get_model("TrainingJobAttempt").objects.create(
        id=uuid4(), job_id=job.id, project_id=job.project_id,
        experiment_id=job.experiment_id, attempt_no=2, state="running",
        runner_exec_handle="", runner_resource_id="", assigned_node_uuids_json=[],
        assigned_gpu_alloc_ids_json=[], artifact_delivery_json={}, artifact_cleanup_pending=False,
        idempotency_key=f"attempt-{uuid4()}")
    repo.delete_project_tree(repo.project(str(job.project_id)), approval_id=str(uuid4()),
                             actor_user_id=7401, include_assets=True)
    artifact.refresh_from_db()
    assert artifact.deleted and artifact.deleted_at
    assert not type(checkpoint).objects.filter(pk=checkpoint.pk).exists()


@pytest.mark.parametrize("referenced",[False,True])
def test_scoped_profiler_count_and_guarded_purge_real_db(monkeypatch,referenced):
    from backend.services import guarded_artifacts as G
    D,S,job,binding=setup(monkeypatch);plan=D.api_prepare_runner_artifacts(**binding);raw=b"profile artifact";sha=G.hash_bytes(raw)
    D.api_push_runner_artifact_chunk(**binding,transfer_id=plan["transfer_id"],index=0,offset=0,chunk_sha256=sha,body_b64=base64.b64encode(raw).decode())
    D.api_finish_runner_artifacts(**binding,transfer_id=plan["transfer_id"],receipts=[{"index":0,"status":"ready","size_bytes":len(raw),"sha256":sha}])
    artifact=F.get_model("TrainingArtifact").objects.get(job_id=job.id)
    if referenced:
        F.get_model("ProfilerTraceSummary").objects.create(id=uuid4(),project_id=job.project_id,job_id=job.id,trace_artifact_id=artifact.id,rank=0)
    F.get_model("TrainingJobAttempt").objects.filter(job_id=job.id).update(state="completed",artifact_cleanup_pending=False);job.refresh_from_db()
    data,_=_authorized_delete_data(monkeypatch)
    with data.transaction() as tx:
        G.purge_guarded_artifacts_for_job(tx,project_id=str(job.project_id),job_id=str(job.id),state="completed",version=job.version)
    artifact.refresh_from_db()
    assert artifact.deleted is (not referenced)
    count=F.get_model("JobOutboxEvent").objects.filter(aggregate_id=job.id,event_type="training.job.guarded_object.tombstone").count()
    assert count==(0 if referenced else 2)


@pytest.mark.parametrize("allow_count",[False,True])
def test_single_job_logical_delete_guarded_bytes_pending(monkeypatch,allow_count):
    from backend.services import guarded_artifacts as G
    from backend.services import job_deletion as J,approval_gate
    from backend.dtos import ActorContext
    from types import SimpleNamespace as N
    D,S,job,binding=setup(monkeypatch);plan=D.api_prepare_runner_artifacts(**binding);raw=b"owned task";sha=G.hash_bytes(raw)
    D.api_push_runner_artifact_chunk(**binding,transfer_id=plan["transfer_id"],index=0,offset=0,chunk_sha256=sha,body_b64=base64.b64encode(raw).decode())
    D.api_finish_runner_artifacts(**binding,transfer_id=plan["transfer_id"],receipts=[{"index":0,"status":"ready","size_bytes":len(raw),"sha256":sha}])
    F.get_model("TrainingJobAttempt").objects.filter(job_id=job.id).update(state="completed",artifact_cleanup_pending=False)
    F.get_model("TrainingJob").objects.filter(pk=job.id).update(actual_gpu_hours=0,reserved_gpu_hours=0)
    F.get_model("QueueEntry").objects.filter(job_id=job.id).update(state="cancelled")
    F.get_model("JobOutboxEvent").objects.create(id=uuid4(),aggregate_id=job.id,project_id=job.project_id,
        event_type="training.observed.runner.cleanup.completed.verified",published=True,payload_json={"job_id":str(job.id),"project_id":str(job.project_id),"exec_handle_id":binding["exec_handle_id"],"runner_kind":"docker","node_uuid":binding["node_uuid"],"source_plugin":"training-runner-docker","verified_source_plugin":"training-runner-docker","retain_artifacts":False})
    data,_=_authorized_delete_data(monkeypatch,allow_count)
    actor=ActorContext(user_id=7401)
    holder={"data":data,"allowed":True}
    monkeypatch.setattr(J,"_plugin",lambda:N(ctx=N(data=holder["data"],users=N(check_permission=lambda **_:N(allowed=holder["allowed"])))))
    approval=str(uuid4())
    if not allow_count:
        from backend.exceptions import Forbidden
        monkeypatch.setattr(approval_gate,"request_approval",lambda **_:pytest.fail("missing scoped grant cannot reach Guard"))
        assert J.job_delete_eligibility(actor,str(job.id))==(False,"")
        with pytest.raises(Forbidden,match="关联计数权限"):
            J.request_job_delete(actor,str(job.id))
        assert F.get_model("TrainingJob").objects.filter(pk=job.id).exists()
        return
    assert J.job_delete_eligibility(actor,str(job.id))==(True,"")
    # Explicit safe legacy blocker is shown only to the authorized actor.
    blocker=F.get_model("JobOutboxEvent").objects.create(id=uuid4(),aggregate_id=job.id,
        project_id=job.project_id,event_type=J.EXTERNAL_WRITE_PENDING,published=True,payload_json={"kind":"runner_presign"})
    available,reason=J.job_delete_eligibility(actor,str(job.id))
    assert not available and "历史外部上传" in reason
    blocker.delete()
    # Actual pending producer -> registered Guard executor -> callback with
    # current permissions, exact grant and exact approved target.
    # Register exactly under training-core's trusted import identity, as the
    # real host loader does (bare test modules otherwise lack the owner).
    from src.apps.plugin.core.sandbox import enter_plugin_context, exit_plugin_context
    from pathlib import Path
    token=enter_plugin_context("training-core", [], str(Path(__file__).resolve().parents[1]), True)
    try:
        from backend import guard_handlers
    finally:
        exit_plugin_context(token)
    from backend.services import approval_callback
    from src.plugin_sdk.guard import ExecuteContext
    captured={}
    def pending(**kwargs):
        captured.update(kwargs)
        return N(approved=False, status=approval_gate.STATUS_PENDING, approval_id=approval)
    monkeypatch.setattr(approval_gate,"request_approval",pending)
    monkeypatch.setattr(approval_gate,"get_decision",lambda _:N(status=approval_gate.STATUS_APPROVED))
    monkeypatch.setattr(approval_callback,"_data_from_loaded_plugin",lambda:holder["data"])
    pending_result=J.request_job_delete(actor,str(job.id))
    assert pending_result["state"]=="pending_approval" and pending_result["approval_id"]==approval
    context=captured["pending_context"]
    assert context["job_id"]==str(job.id) and context["project_id"]==str(job.project_id) and isinstance(context["resource_name"],str)
    ctx=ExecuteContext(guard_id=approval,revision=1,kind_id="job_delete",
        payload={"operation":captured["operation"],"resource_id":captured["resource_id"],"context":context,"idempotency_token":captured["idempotency_token"]},
        payload_hash="fixture",actor_user_id=7401,approved_by=(7401,),idempotency_key="fixture")
    with pytest.raises(ValueError,match="任务审批对象与上下文不一致"):
        approval_callback.replay_approved_job_delete({"approval_id":approval,"subject_type":captured["operation"],"subject_id":str(uuid4()),"requester_id":7401,"decision":"approved","pending_context":context})
    holder["allowed"]=False
    assert not guard_handlers._execute_job_delete(ctx).ok
    assert F.get_model("TrainingJob").objects.filter(pk=job.id).exists()
    holder["allowed"]=True
    holder["data"],_=_authorized_delete_data(monkeypatch,False)
    assert not guard_handlers._execute_job_delete(ctx).ok
    assert F.get_model("TrainingJob").objects.filter(pk=job.id).exists()
    holder["data"]=data
    actual=guard_handlers._execute_job_delete(ctx)
    assert actual.ok and actual.status=="succeeded"
    result=actual.detail
    assert result["deleted"] and result["storage_cleanup_pending"] and result["preserved_references"]==0
    # The direct callback path can retain benign display metadata, but exact
    # subject and project IDs remain authoritative and replay is idempotent.
    replay=approval_callback.replay_approved_job_delete({"approval_id":approval,"subject_type":captured["operation"],"subject_id":str(job.id),"requester_id":7401,"decision":"approved","pending_context":context})
    assert replay["success"] and replay["state"]=="already_deleted" and replay["storage_cleanup_pending"]
    assert not F.get_model("TrainingJob").objects.filter(pk=job.id).exists()
    assert F.get_model("TrainingArtifact").objects.get(job_id=job.id).deleted
    assert F.get_model("JobOutboxEvent").objects.filter(aggregate_id=job.id,event_type="training.job.guarded_object.tombstone",published=False).count()==2
    assert S.data # logical deletion never falsely claims remote bytes already gone
