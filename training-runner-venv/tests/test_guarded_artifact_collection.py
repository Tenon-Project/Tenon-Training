"""受控产物采集适配器的断点续传、展开规则与异常脱敏测试。"""
import base64
import hashlib
from types import SimpleNamespace

import pytest

from backend.services import guarded_artifact_collection as adapter

JOB="22222222-2222-4222-8222-222222222222"
NODE="11111111-1111-4111-8111-111111111111"
TRACK="33333333-3333-4333-8333-333333333333"
HANDLE="dispatch-"+"a"*64
TRANSFER="b"*32


def test_chunk_resume_requires_exact_core_durable_receipt(monkeypatch):
    """分块续传严格按 Core 回执偏移推进，未确认的分块不得进入结算。"""
    raw=b"first-second-third"
    chunks=[];requests=[];finishes=[]
    execution={"actor_context":{"user_id":42},"node_uuid":NODE,"attempt_generation":7}
    binding={"job_id":JOB,"exec_handle_id":HANDLE,"node_uuid":NODE}
    plan={"protocol":"guarded_chunk_v1","transfer_id":TRANSFER,"attempt_id":TRACK,"attempt_generation":7,
          "max_chunk_bytes":524288,"working_dir":"workspace","files":[
              {"index":0,"path":"outputs/checkpoint.bin","max_size_bytes":1024,"next_offset":6},
              {"index":1,"path":"optional.txt","max_size_bytes":1024,"next_offset":0}]}
    def dispatch(actor,node,action,payload):
        """模拟节点侧 collect_manifest 与分块读取动作。"""
        assert node==NODE;requests.append((action,dict(payload)))
        exact={key:payload[key] for key in ("job_id","attempt_id","attempt_generation","artifact_attempt_id","transfer_id")}
        if action.endswith(":collect_manifest"):
            assert payload["directory"]=="workspace/outputs" and "next_offset" not in payload["files"][0]
            result={**exact,"protocol":"guarded_chunk_v1","files":[
                {"index":0,"status":"ready","size_bytes":len(raw),"sha256":hashlib.sha256(raw).hexdigest()},
                {"index":1,"status":"missing"}]}
        else:
            assert payload["offset"]==6
            content=raw[payload["offset"]:payload["offset"]+payload["length"]]
            result={**exact,"protocol":"guarded_chunk_v1","index":payload["index"],"offset":payload["offset"],
                    "size_bytes":len(content),"chunk_sha256":hashlib.sha256(content).hexdigest(),
                    "body_b64":base64.b64encode(content).decode()}
        return {"request_id":payload["request_id"],"status":"completed","result":{"ok":True,
            "plugin_id":"training-runner-venv","action":action,"request_id":payload["request_id"],"result":result}}
    def call(_target,api,**kwargs):
        """模拟 Core 侧的推块与结算调用。"""
        assert kwargs["job_id"]==JOB and kwargs["transfer_id"]==TRANSFER
        if api=="training.artifacts.push_chunk":
            chunks.append(kwargs)
            return {"accepted":True,"next_offset":len(raw),"chunk_sha256":kwargs["chunk_sha256"]}
        assert api=="training.artifacts.finish"
        finishes.append(kwargs["receipts"])
        return {"failed_required":[]}
    plugin=SimpleNamespace(call_plugin_api=call);deps=SimpleNamespace(dispatch_node_action=dispatch)
    result=adapter.collect_guarded_batch(plugin,deps,execution,binding,plan)
    assert result["pending"] is False and len(chunks)==1 and len(finishes)==1
    assert base64.b64decode(chunks[0]["body_b64"])==raw[6:]
    assert finishes[0]==[{"index":0,"status":"ready","size_bytes":len(raw),"sha256":hashlib.sha256(raw).hexdigest()},
                         {"index":1,"status":"missing"}]
    def reject(_target,api,**kwargs):
        """Core 拒收该分块时抛出未确认错误。"""
        assert api=="training.artifacts.push_chunk"
        return {"accepted":False,"next_offset":0,"chunk_sha256":kwargs["chunk_sha256"]}
    with pytest.raises(RuntimeError,match="未确认"):
        adapter.collect_guarded_batch(SimpleNamespace(call_plugin_api=reject),deps,execution,binding,plan)
    assert len(finishes)==1


def test_legacy_url_and_missing_generation_fail_before_node_dispatch():
    """遗留预签名 URL 计划与缺失派发世代都在派发节点前被拒绝。"""
    deps=SimpleNamespace(dispatch_node_action=lambda *_:pytest.fail("unbound artifact dispatched"))
    binding={"job_id":JOB,"exec_handle_id":HANDLE,"node_uuid":NODE}
    with pytest.raises(RuntimeError,match="直接上传"):
        adapter.collect_guarded_batch(None,deps,{},binding,{"files":[{"presigned_url":"https://objects.invalid"}]})
    with pytest.raises(RuntimeError,match="派发世代"):
        adapter.collect_guarded_batch(None,deps,{},binding,
            {"protocol":"guarded_chunk_v1","max_chunk_bytes":524288,"transfer_id":TRANSFER,"attempt_id":TRACK})


def test_expanded_artifact_batch_and_probe():
    """通配展开的产物批次先探测平台能力，再按 Core 回执逐文件续传。"""
    execution={"actor_context":{"user_id":42},"node_uuid":NODE,"attempt_generation":7}
    binding={"job_id":JOB,"exec_handle_id":HANDLE,"node_uuid":NODE}
    plan={"protocol":"guarded_chunk_v1","expansion":adapter.EXPANSION,"transfer_id":TRANSFER,"attempt_id":TRACK,
          "attempt_generation":7,"max_chunk_bytes":524288,"working_dir":"workspace","files":[
              {"index":0,"path":".","mode":"files","pattern_kind":"glob","pattern":"run_*.pt","max_size_bytes":1024,"next_offset":0}]}
    blobs=[b"one",b"two"]
    rows=[{"index":i,"rule_index":0,"path":f"run_{i}.pt","status":"ready","size_bytes":len(raw),
           "sha256":hashlib.sha256(raw).hexdigest()} for i,raw in enumerate(blobs)]
    def dispatch(actor,node,action,payload):
        """模拟节点侧的展开探测、清单与分块读取动作。"""
        if "expansion_probe" in payload:
            result={"expansion":adapter.EXPANSION,"supported":True}
        else:
            exact={key:payload[key] for key in ("job_id","attempt_id","attempt_generation","artifact_attempt_id","transfer_id")}
            if action.endswith(":collect_manifest"):
                assert payload["files"][0]["pattern"]=="run_*.pt"
                result={**exact,"protocol":"guarded_chunk_v1","expansion":adapter.EXPANSION,"files":rows}
            else:
                i=payload["index"];raw=blobs[i][payload["offset"]:]
                result={**exact,"protocol":"guarded_chunk_v1","index":i,"offset":payload["offset"],
                        "size_bytes":len(raw),"chunk_sha256":hashlib.sha256(raw).hexdigest(),"body_b64":base64.b64encode(raw).decode()}
        return {"request_id":payload["request_id"],"status":"completed","result":{"ok":True,
                "plugin_id":"training-runner-venv","action":action,"request_id":payload["request_id"],"result":result}}
    chunks=[]
    def call(target,api,**kwargs):
        """模拟 Core 侧的清单确认、推块与结算调用。"""
        if api.endswith("accept_manifest"):
            assert kwargs["files"]==rows
            return {"accepted":True,"expansion":adapter.EXPANSION,"offsets":[{"index":0,"next_offset":3},{"index":1,"next_offset":0}]}
        if api.endswith("push_chunk"):
            chunks.append((kwargs["index"],base64.b64decode(kwargs["body_b64"])))
            return {"accepted":True,"next_offset":3,"chunk_sha256":kwargs["chunk_sha256"]}
        assert [r["index"] for r in kwargs["receipts"]]==[0,1]
        return {"failed_required":[]}
    plugin=SimpleNamespace(call_plugin_api=call);deps=SimpleNamespace(dispatch_node_action=dispatch)
    adapter.probe_expansion(plugin,deps,execution["actor_context"],NODE,"probe")
    def unavailable_platform(*args):
        """节点回报平台不支持展开探测。"""
        response=dispatch(*args)
        response["result"]["result"]={"expansion":adapter.EXPANSION,"supported":False,"reason":"platform_unsupported"}
        return response
    with pytest.raises(ValueError,match="节点平台不支持"):
        adapter.probe_expansion(plugin,SimpleNamespace(dispatch_node_action=unavailable_platform),{},NODE,"probe")
    with pytest.raises(ValueError,match="升级节点"):
        adapter.probe_expansion(plugin,SimpleNamespace(dispatch_node_action=lambda *_:{"status":"failed"}),{},NODE,"probe")
    assert adapter.collect_guarded_batch(plugin,deps,execution,binding,plan)["pending"] is False
    assert chunks==[(1,b"two")]


def test_same_directory_two_failed_rules_are_validated_as_a_multiset():
    """同目录两条规则失败时按多重集校验回执，伪造失败项必须被拒。"""
    files=[{"index":0,"path":"runs"},{"index":1,"path":"runs"},{"index":2,"path":"other"}]
    result={"finished":True,"failed_required":["weights","metrics"],"failed_paths":["runs","runs"]}
    plugin=SimpleNamespace(call_plugin_api=lambda *_args,**_kwargs:result)
    assert adapter.finish_guarded_metadata(plugin,{},TRANSFER,[],files)["failed_paths"]==["runs","runs"]
    result["failed_required"].append("forged")
    result["failed_paths"].append("runs")
    with pytest.raises(RuntimeError,match="回执无效"):
        adapter.finish_guarded_metadata(plugin,{},TRANSFER,[],files)


# 刻意构造的不透明原文与编码金丝雀值。即使签名源或 Core 调用失败，
# 这些值也不得出现在真实的宿主崩溃转储中。
_CANARY_RAW=b"PRIVATE-OPAQUE-ARTIFACT-CANARY-72A39"
_CANARY_B64=base64.b64encode(_CANARY_RAW).decode()

@pytest.mark.parametrize('failure',['malformed','oversize','denied','timeout','finish','finish_echo','authentication','integrity','core_receipt'])
def test_raw_collection_exception_cannot_enter_real_host_crash_dump(failure,tmp_path,monkeypatch):
    """九类采集异常都映射到固定错误类型，且金丝雀值不进崩溃转储。"""
    import json
    from pathlib import Path
    from src.apps.plugin.core import crash_dump
    plugin_dir=str(Path(adapter.__file__).parents[2])
    monkeypatch.setattr(crash_dump,'_collect_plugin_metadata',lambda plugin:({'plugin_id':plugin},plugin_dir))
    monkeypatch.setattr(crash_dump,'get_recent_plugin_logs',lambda *a,**kw:[])
    execution={'actor_context':{'user_id':42},'node_uuid':NODE,'attempt_generation':7}
    binding={'job_id':JOB,'exec_handle_id':HANDLE,'node_uuid':NODE}
    plan={'protocol':'guarded_chunk_v1','transfer_id':TRANSFER,'attempt_id':TRACK,'attempt_generation':7,
          'max_chunk_bytes':524288,'working_dir':'workspace','files':[{'index':0,'path':'outputs/checkpoint.bin','max_size_bytes':1024,'next_offset':0}]}
    def dispatch(actor,node,action,payload):
        """按 failure 模式返回畸形、超大、超时或认证失败的节点响应。"""
        identity={k:payload[k] for k in ('job_id','attempt_id','attempt_generation','artifact_attempt_id','transfer_id')}
        if action.endswith(':collect_manifest'):
            result={**identity,'protocol':'guarded_chunk_v1','files':[{'index':0,'status':'ready','size_bytes':len(_CANARY_RAW),'sha256':hashlib.sha256(_CANARY_RAW).hexdigest()}]}
        else:
            result={**identity,'protocol':'guarded_chunk_v1','index':0,'offset':0,'size_bytes':len(_CANARY_RAW),'chunk_sha256':hashlib.sha256(_CANARY_RAW).hexdigest(),'body_b64':_CANARY_B64}
            if failure=='malformed':result['index']=99
            if failure=='oversize':result['body_b64']+= 'AAAA'*200000
            if failure=='timeout':raise TimeoutError(_CANARY_RAW.decode()+_CANARY_B64)
            if failure=='integrity':result['chunk_sha256']='0'*64
            if failure=='authentication':return {'request_id':payload['request_id'],'status':'failed','result':{'ok':False,'error':'guarded artifact response authentication failed'}}
        return {'request_id':payload['request_id'],'status':'completed','result':{'ok':True,'plugin_id':'training-runner-venv','action':action,'request_id':payload['request_id'],'result':result}}
    def call(target,api,**kwargs):
        """按 failure 模式模拟 Core 侧的拒收、异常或回声泄漏。"""
        if api=='training.artifacts.push_chunk':
            assert kwargs['body_b64']==_CANARY_B64
            if failure=='denied':raise PermissionError(_CANARY_RAW.decode()+_CANARY_B64)
            if failure=='core_receipt':return {'accepted':False,'detail':_CANARY_B64}
            return {'accepted':True,'next_offset':len(_CANARY_RAW),'chunk_sha256':kwargs['chunk_sha256']}
        if failure=='finish':raise RuntimeError(_CANARY_RAW.decode()+_CANARY_B64)
        if failure=='finish_echo':return {'finished':True,'failed_required':[_CANARY_B64],'failed_paths':[_CANARY_RAW.decode()]}
        return {'finished':True,'failed_required':[]}
    crash_dump.reset_crash_dump_state()
    with pytest.raises(RuntimeError) as caught:
        adapter.collect_guarded_batch(SimpleNamespace(call_plugin_api=call),SimpleNamespace(dispatch_node_action=dispatch),execution,binding,plan)
    error=caught.value
    expected={
        'malformed':adapter.GuardedNodeReceiptInvalid,
        'oversize':adapter.GuardedNodeReceiptInvalid,
        'denied':adapter.GuardedCoreChunkRejected,
        'timeout':adapter.GuardedNodeChunkUnavailable,
        'finish':adapter.GuardedArtifactFinishRejected,
        'finish_echo':adapter.GuardedArtifactFinishRejected,
        'authentication':adapter.GuardedChunkAuthenticationFailed,
        'integrity':adapter.GuardedChunkIntegrityFailed,
        'core_receipt':adapter.GuardedCoreReceiptInvalid,
    }[failure]
    assert type(error) is expected
    assert error.__cause__ is None and error.__context__ is None
    serialized=json.dumps({'frames':crash_dump._extract_frames(error,'training-runner-venv',plugin_dir),'trace':crash_dump._safe_format_exception(error),'causes':crash_dump._extract_cause_chain(error)},ensure_ascii=False)
    assert _CANARY_RAW.decode() not in serialized and _CANARY_B64 not in serialized
    dump_id=crash_dump.capture_plugin_error_dump('training-runner-venv',error,logs_dir=tmp_path)
    assert dump_id
    actual=json.dumps(crash_dump.get_plugin_dump('training-runner-venv',dump_id,logs_dir=tmp_path),ensure_ascii=False)
    assert _CANARY_RAW.decode() not in actual and _CANARY_B64 not in actual


@pytest.mark.parametrize("stage",["manifest","chunk"])
@pytest.mark.parametrize("code,expected",[
    ("source_unavailable",adapter.GuardedNodeSourceUnavailable),
    ("workload_not_stopped",adapter.GuardedNodeWorkloadNotStopped),
    ("source_changed",adapter.GuardedNodeSourceChanged),
    ("owner_busy",adapter.GuardedNodeOwnerBusy),
    ("plan_changed",adapter.GuardedNodePlanChanged),
    ("unknown/PRIVATE-OPAQUE-ARTIFACT-CANARY-72A39",None),
])
def test_fixed_node_codes_never_echo_unknown_source_text(stage,code,expected):
    """节点固定错误码映射为固定异常，未知码的源文本不回显。"""
    raw=b"isolated"
    execution={"actor_context":{"user_id":42},"node_uuid":NODE,"attempt_generation":7}
    binding={"job_id":JOB,"exec_handle_id":HANDLE,"node_uuid":NODE}
    plan={"protocol":"guarded_chunk_v1","transfer_id":TRANSFER,"attempt_id":TRACK,"attempt_generation":7,
          "max_chunk_bytes":524288,"working_dir":"workspace","files":[{"index":0,"path":"best.pt","max_size_bytes":1024,"next_offset":0}]}
    def dispatch(actor,node,action,payload):
        """返回带指定错误码的失败响应，清单阶段之外先放行清单。"""
        identity={k:payload[k] for k in ("job_id","attempt_id","attempt_generation","artifact_attempt_id","transfer_id")}
        if action.endswith(":collect_manifest") and stage=="chunk":
            result={**identity,"protocol":"guarded_chunk_v1","files":[{"index":0,"status":"ready","size_bytes":len(raw),"sha256":hashlib.sha256(raw).hexdigest()}]}
            return {"request_id":payload["request_id"],"status":"completed","result":{"ok":True,"plugin_id":"training-runner-venv","action":action,"request_id":payload["request_id"],"result":result}}
        return {"request_id":payload["request_id"],"status":"failed","result":{"ok":False,"error":f"guarded artifact {stage} unavailable","error_code":code}}
    if expected is None:
        expected=adapter.GuardedManifestUnavailable if stage=="manifest" else adapter.GuardedNodeChunkUnavailable
    with pytest.raises(expected) as caught:
        adapter.collect_guarded_batch(None,SimpleNamespace(dispatch_node_action=dispatch),execution,binding,plan)
    assert type(caught.value) is expected and caught.value.__context__ is None and caught.value.__cause__ is None
    assert "PRIVATE-OPAQUE-ARTIFACT-CANARY-72A39" not in str(caught.value)
