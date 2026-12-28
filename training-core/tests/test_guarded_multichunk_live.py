"""Real PG, RustFS, immutable Node collector, crypto and Venv batch path.

The remote RPC transport is wired locally to the exact Node collector/crypto
instead of a physical GPU. All artifact bytes and object writes are real.
"""
import base64
import hashlib
import importlib
import os
import sys
import types
from pathlib import Path
from src.tests.plugin_modules import REPOSITORY_ROOT, plugin_paths
from types import SimpleNamespace

import pytest
from django.utils import timezone
from django.db import connection
from test_reliable_exit_pg import _started, _receipt, NODE
from test_job_log_export_live import guarded, _frame
from backend.services.reliable_logs import ReliableLogStore, ReliableOutputScope
from backend.services.reliable_exit import record_exit
from backend.repositories.log_ingest import LogIngestRepository
from backend.artifact_delivery import ArtifactOutput
import training_core_test_factories as F

pytestmark=pytest.mark.django_db(transaction=True)


def _runner_module():
    root=plugin_paths("training-runner-venv").backend
    name="isolated_venv_backend"
    if name not in sys.modules:
        mod=types.ModuleType(name)
        mod.__path__=[str(root)]
        sys.modules[name]=mod
    return importlib.import_module(name+".services.guarded_artifact_collection")


@pytest.mark.parametrize("drop_third",[False,True])
def test_actual_multichunk_delivery(monkeypatch, guarded, tmp_path, drop_third):
    assert connection.vendor=="postgresql"
    from backend.services import artifact_delivery as D, guarded_artifacts as G
    from backend.scheduler.services import terminal_events_v3 as terminal
    from backend.services.job_query import update_state
    from backend.repositories.settlement import SettlementUnitOfWork
    from src.apps.plugin.core import port_adapters
    from src.apps.plugin.core.registry import PluginRegistry
    from src.apps.plugin.core.manager import plugin_manager
    from django.conf import settings
    from src.apps.node_manager.services.artifact_chunk_envelope import host_public_key
    from src.apps.plugin.models import Plugin
    from src.apps.plugin.permissions import get_manifest_approval_ids
    import yaml

    node_root=REPOSITORY_ROOT / "node"
    assert node_root.is_dir(), node_root
    sys.path.insert(0,str(node_root))
    try:
        from node_agent.plugins import guarded_artifact_collect as collector
        from node_agent.plugins import artifact_chunk_envelope as node_envelope
    finally:
        sys.path.remove(str(node_root))
    adapter=_runner_module()
    port,deps=guarded
    data,repo,job,dispatch,started=_started(monkeypatch)
    handle=job.runner_exec_handle; jid=str(job.id)
    generation=dispatch["intent"]["entry_version"]
    print("GENERATION",generation)
    bundle=dict(job.repro_bundle_json or {})
    paths=["native/weights/best.pt","native/weights/last.pt","native/results.csv"]
    names=["best-model","last-checkpoint","results-csv"]
    blobs=[os.urandom(5431635),os.urandom(5431635),b"epoch,metric\n"+b"1,0.25\n"*50]
    bundle["artifact_outputs"]=[ArtifactOutput(n,p,"other",True).to_payload() for n,p in zip(names,paths)]
    F.get_model("TrainingJob").objects.filter(pk=job.id).update(repro_bundle_json=bundle,working_dir="/workspace")
    scope=ReliableOutputScope(jid,handle,NODE,"venv")
    store=ReliableLogStore(data,LogIngestRepository(data),deps)
    first=_frame(job,handle,NODE,0,"stdout",0,b"first\n")
    last=_frame(job,handle,NODE,1,"stdout",len(first.redacted),b"final\n",first.redacted)
    assert store.store(first)["ack_global_seq"]==0
    assert store.store(last)["ack_global_seq"]==1
    assert store.seal(scope,1,False,1)["terminal_ack_sequence"]==1
    process=_receipt(job,dispatch,started+100)
    facts=record_exit(data,scope,final_sequence=1,process=process)
    assert facts["released"] and F.get_model("GpuAllocation").objects.filter(job_id=job.id,state="released").count()==1
    monkeypatch.setattr(D,"_artifact_storage",lambda:port)
    import backend
    monkeypatch.setattr(backend._get_plugin(),"publish_event",lambda *a,**kw:None,raising=False)
    def core_call(_plugin,api,**kw):
        if api=="training.job.update_state":
            kw.pop("actor_context",None)
            return update_state(caller_plugin_id="training-scheduler",**kw)
        if api=="training.budget.settle":
            result=SettlementUnitOfWork(data).settle(job_id=jid,actual_gpu_hours=kw["actual_gpu_hours"],outcome=kw["outcome"],actor_user_id=0,caller_plugin_id="training-scheduler",now=timezone.now())
            return {"final_state":result.result.final_state}
        raise AssertionError(api)
    monkeypatch.setattr(terminal,"_core_call",core_call)
    work=tmp_path/"work"; host=tmp_path/"host";host.mkdir(mode=0o700)
    for path,raw in zip(paths,blobs):
        target=work/"workspace"/"outputs"/path;target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(raw)
    bind={"job_id":jid,"exec_handle_id":handle,"node_uuid":NODE}
    execution={"actor_context":{"user_id":7},"node_uuid":NODE,"attempt_generation":generation}
    calls=[]; denied=False; manifest_denied=False
    # Real host adapter and matching signed action metadata. The test replaces
    # only remote invoke with in-process actual file collector and Node crypto.
    monkeypatch.setattr(PluginRegistry,"get_node_action",lambda *_:{"direction":"panel_to_node","needs_signature":True,"timeout_seconds":30})
    def invoke(node_uuid,**kw):
        nonlocal denied,manifest_denied
        payload=kw["payload"];action=kw["action"]
        ident={k:payload[k] for k in ("job_id","attempt_id","attempt_generation","artifact_attempt_id","transfer_id")}
        assert node_uuid==NODE and ident["job_id"]==jid and ident["attempt_generation"]==generation
        if action.endswith(":collect_manifest"):
            if drop_third and denied and not manifest_denied:
                manifest_denied=True
                return {"ok":False,"plugin_id":"training-runner-venv","action":action,"request_id":payload["request_id"],"error":"previous host operation is still draining; retry after completion"}
            result=collector.prepare_manifest(host,work,**ident,directory=payload["directory"],files=payload["files"])
        else:
            index,offset,length=(payload[k] for k in ("index","offset","length"))
            calls.append((index,offset,length))
            if drop_third and len(calls)==3 and not denied:
                denied=True
                return {"ok":False,"plugin_id":"training-runner-venv","action":action,"request_id":payload["request_id"],"error":"guarded artifact requires exact stopped current workload"}
            result=collector.read_chunk(host,work,**ident,index=index,offset=offset,length=length)
            assert payload["artifact_envelope_key"]==host_public_key(NODE,action,payload,secret=settings.SECRET_KEY)
            result=node_envelope.seal_chunk(NODE,action,payload,result,payload["artifact_envelope_key"])
        return {"ok":True,"plugin_id":"training-runner-venv","action":action,"request_id":payload["request_id"],"result":result}
    def invoke_checked(*a,**kw):
        try:
            return invoke(*a,**kw)
        except Exception as exc:
            import traceback
            print("FIXTURE_WIRE_ERROR",type(exc).__name__,[(Path(x.filename).name,x.name,x.lineno) for x in traceback.extract_tb(exc.__traceback__)])
            raise
    monkeypatch.setattr(port_adapters.default_plugin_rpc,"invoke",invoke_checked)
    hop=port_adapters.HostOpsPortAdapter("training-runner-venv")
    def dispatch_checked(*a):
        try:
            r=hop.dispatch_node_action(*a)
            print("HOST_ACTION",a[2],a[3].get("offset"),r.get("status"),r.get("result",{}).get("error") if r.get("status")!="completed" else "")
            return r
        except Exception as exc:
            import traceback
            print("HOST_ACTION_ERROR",type(exc).__name__,[(Path(x.filename).name,x.name,x.lineno) for x in traceback.extract_tb(exc.__traceback__)])
            raise
    runner_deps=SimpleNamespace(dispatch_node_action=dispatch_checked)
    # Real Core function via exact SDK invocation context. Real host registry
    # bulk schema validation is explicitly applied to every raw chunk.
    from src.apps.plugin.core.private_bulk_api import declared_bulk_api,validate_bulk_value
    manifest=plugin_manager.registry.get_context("training-core").manifest
    push_spec,_=declared_bulk_api(manifest,"training.artifacts.push_chunk")
    assert push_spec is not None
    functions={"training.artifacts.prepare":D.api_prepare_runner_artifacts,"training.artifacts.push_chunk":D.api_push_runner_artifact_chunk,"training.artifacts.finish":D.api_finish_runner_artifacts}
    def call(target,api,**kw):
        assert target=="training-core"
        if api.endswith("push_chunk"):validate_bulk_value(kw,push_spec)
        with F.sdk_call_context(caller_plugin_id="training-runner-venv",target_plugin_id="training-core",capability="plugin.api",callable_name=api):
            return functions[api](**kw)
    venv_plugin=SimpleNamespace(call_plugin_api=call)
    plan=call("training-core","training.artifacts.prepare",**bind)
    if drop_third:
        with pytest.raises(adapter.GuardedNodeWorkloadNotStopped):
            adapter.collect_guarded_batch(venv_plugin,runner_deps,execution,bind,plan)
        plan=call("training-core","training.artifacts.prepare",**bind)
        assert plan["files"][0]["next_offset"]==1048576
        assert calls[:3]==[(0,0,524288),(0,524288,524288),(0,1048576,524288)]
        assert all((work/"workspace"/"outputs"/p).read_bytes()==raw for p,raw in zip(paths,blobs))
        with pytest.raises(adapter.GuardedNodeOwnerBusy):
            adapter.collect_guarded_batch(venv_plugin,runner_deps,execution,bind,plan)
        plan=call("training-core","training.artifacts.prepare",**bind)
        assert plan["files"][0]["next_offset"]==1048576
    result=adapter.collect_guarded_batch(venv_plugin,runner_deps,execution,bind,plan)
    assert not result["pending"] and not result["finish"]["failed_required"],result
    artifacts=list(F.get_model("TrainingArtifact").objects.filter(job_id=job.id))
    assert len(artifacts)==3
    by_name={a.name:a for a in artifacts}
    for n,raw in zip(names,blobs):
        a=by_name[n];sha=hashlib.sha256(raw).hexdigest()
        assert a.sha256==sha and a.size_bytes==len(raw)
        assert b"".join(G.iter_artifact(port,a.object_key,job=jid,project=str(job.project_id),full_digest=sha,full_size=len(raw)))==raw
        print("ROUNDTRIP",n,len(raw),sha)
    print("CHUNKS",len(calls),"retry_third",drop_third)
