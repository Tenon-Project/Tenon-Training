"""产物批量采集适配器与节点扩展协议探测的回归测试。"""
import base64
import hashlib
from types import SimpleNamespace

import pytest

from backend.services import guarded_artifact_delivery as adapter


def test_expanded_artifact_batch_and_probe():
    """验证扩展协议探测的拒绝分支，以及按 manifest 偏移增量拉取产物分块的采集流程。"""
    execution={"actor_context":{"user_id":42},"node_uuid":"11111111-1111-4111-8111-111111111111",
        "job_id":"22222222-2222-4222-8222-222222222222","project_id":"33333333-3333-4333-8333-333333333333",
        "handle_id":"dispatch-"+"a"*64,"container_id":"b"*64}
    plan={"protocol":adapter.PROTOCOL,"expansion":adapter.EXPANSION,"transfer_id":"c"*32,
        "attempt_id":"44444444-4444-4444-8444-444444444444","max_chunk_bytes":adapter.MAX_CHUNK,
        "files":[{"index":0,"path":".","mode":"files","pattern_kind":"glob","pattern":"run_*.pt","max_size_bytes":1024,"next_offset":0}]}
    blobs=[b"one",b"two"]
    rows=[{"index":i,"rule_index":0,"path":f"run_{i}.pt","status":"ready","size_bytes":len(raw),
           "sha256":hashlib.sha256(raw).hexdigest()} for i,raw in enumerate(blobs)]
    def dispatch(actor,node,action,payload):
        """模拟节点侧受控采集动作，返回展开探测、清单或分块结果。"""
        if "expansion_probe" in payload:
            result={"expansion":adapter.EXPANSION,"supported":True}
        else:
            exact={key:payload[key] for key in ("job_id","handle_id","artifact_attempt_id","transfer_id")}
            if action.endswith(":collect_manifest"):
                assert payload["files"][0]["pattern"]=="run_*.pt"
                result={**exact,"protocol":adapter.PROTOCOL,"expansion":adapter.EXPANSION,"files":rows}
            else:
                i=payload["index"];raw=blobs[i][payload["offset"]:]
                result={**exact,"protocol":adapter.PROTOCOL,"index":i,"offset":payload["offset"],
                        "size_bytes":len(raw),"chunk_sha256":hashlib.sha256(raw).hexdigest(),"body_b64":base64.b64encode(raw).decode()}
        return {"action":action,"request_id":payload["request_id"],"status":"completed","result":{"ok":True,
                "plugin_id":"training-runner-docker","action":action,"request_id":payload["request_id"],"result":result}}
    chunks=[]
    def call(target,api,**kwargs):
        """模拟 training-core 的清单受理、分块推送与回执提交。"""
        if api.endswith("accept_manifest"):
            assert kwargs["files"]==rows
            return {"accepted":True,"expansion":adapter.EXPANSION,"offsets":[{"index":0,"next_offset":3},{"index":1,"next_offset":0}]}
        if api.endswith("push_chunk"):
            chunks.append((kwargs["index"],base64.b64decode(kwargs["body_b64"])))
            return {"accepted":True,"next_offset":3,"chunk_sha256":kwargs["chunk_sha256"]}
        assert [r["index"] for r in kwargs["receipts"]]==[0,1]
        return {"failed_required":[]}
    plugin=SimpleNamespace(call_plugin_api=call,host_dispatch_node_action=dispatch)
    adapter.probe_expansion(plugin,execution["actor_context"],execution["node_uuid"],"probe")
    def unavailable_platform(*args):
        """把展开探测响应改成平台不支持。"""
        response=dispatch(*args)
        response["result"]["result"]={"expansion":adapter.EXPANSION,"supported":False,"reason":"platform_unsupported"}
        return response
    with pytest.raises(ValueError,match="节点平台不支持"):
        adapter.probe_expansion(SimpleNamespace(host_dispatch_node_action=unavailable_platform),{},execution["node_uuid"],"probe")
    with pytest.raises(ValueError,match="升级节点"):
        adapter.probe_expansion(SimpleNamespace(host_dispatch_node_action=lambda *_:{"status":"failed"}),{},execution["node_uuid"],"probe")
    assert adapter.collect_batch(plugin,execution,plan)["pending"] is False
    assert chunks==[(1,b"two")]
