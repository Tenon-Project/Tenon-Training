import base64
import hashlib
import json

import pytest
from django.test import override_settings
from src.apps.node_manager.services import artifact_chunk_envelope as envelope
from src.apps.plugin.core import port_adapters
from src.apps.plugin.core.registry import PluginRegistry

NODE="11111111-1111-4111-8111-111111111111"
JOB="22222222-2222-4222-8222-222222222222"
TRACK="33333333-3333-4333-8333-333333333333"
HANDLE="dispatch-"+"a"*64
TRANSFER="b"*32
OWNER="training-runner-venv"
ACTION=f"plugin:{OWNER}:collect_chunk"
SECRET="isolated guarded artifact host secret 123456789"


@override_settings(SECRET_KEY=SECRET,SECRET_KEY_FALLBACKS=[])
def test_synchronous_artifact_response_decryption_without_generic_cache(monkeypatch):
    raw=b"protected artifact response canary"
    req={"request_id":"one-chunk","job_id":JOB,"attempt_id":HANDLE,"attempt_generation":7,
         "artifact_attempt_id":TRACK,"transfer_id":TRANSFER,"index":0,"offset":0,"length":len(raw)}
    calls=[]
    monkeypatch.setattr(PluginRegistry,"get_node_action",lambda *_:{"direction":"panel_to_node","needs_signature":True,"timeout_seconds":30})
    monkeypatch.setattr(port_adapters.cache,"set",lambda *_args,**_kwargs:pytest.fail("raw artifact operation must never enter Redis cache"))
    def invoke(node_uuid,**kwargs):
        payload=kwargs["payload"];calls.append(dict(payload))
        assert node_uuid==NODE and payload["artifact_envelope_key"]==envelope.host_public_key(NODE,ACTION,req,secret=SECRET)
        result={**{k:req[k] for k in ("job_id","attempt_id","attempt_generation","artifact_attempt_id","transfer_id","index","offset")},
                "protocol":"guarded_chunk_v1","size_bytes":len(raw),"chunk_sha256":hashlib.sha256(raw).hexdigest(),"body_b64":base64.b64encode(raw).decode()}
        sealed=envelope.seal_chunk(NODE,ACTION,payload,result,payload["artifact_envelope_key"])
        assert result["body_b64"] not in json.dumps(sealed)
        return {"ok":True,"plugin_id":OWNER,"action":ACTION,"request_id":req["request_id"],"result":sealed}
    monkeypatch.setattr(port_adapters.default_plugin_rpc,"invoke",invoke)
    adapter=port_adapters.HostOpsPortAdapter(OWNER)
    result=adapter.dispatch_node_action({"user_id":42},NODE,ACTION,req)
    assert result["status"]=="completed" and base64.b64decode(result["result"]["result"]["body_b64"])==raw
    with pytest.raises(PermissionError):
        adapter.dispatch_node_action({"user_id":42},NODE,ACTION,{**req,"artifact_envelope_key":"1"*64})
    assert len(calls)==1


@pytest.mark.parametrize("suffix",["collect_manifest","collect_chunk"])
@pytest.mark.parametrize("detail,expected,identity",[
    ("guarded artifact source unavailable","source_unavailable",True),
    ("guarded artifact requires exact stopped current workload","workload_not_stopped",True),
    ("guarded artifact transfer plan changed","plan_changed",True),
    ("guarded artifact identity changed","source_changed",True),
    ("previous host operation is still draining; retry after completion","owner_busy",True),
    ("guarded artifact source unavailable: /private/SECRET-CANARY","node_action_unavailable",True),
    ("unknown old node error with SECRET-CANARY","node_action_unavailable",True),
    ("guarded artifact source unavailable","node_action_unavailable",False),
])
@override_settings(SECRET_KEY=SECRET,SECRET_KEY_FALLBACKS=[])
def test_guarded_rpc_failure_fixed_codes_never_store_original_error(monkeypatch,suffix,detail,expected,identity):
    from src.gen.tenon_proto.tenon.node.v1 import plugin_pb2
    action=f"plugin:{OWNER}:{suffix}"
    req={"request_id":"exact-failure-rpc","job_id":JOB,"attempt_id":HANDLE,"attempt_generation":7,
         "artifact_attempt_id":TRACK,"transfer_id":TRANSFER}
    if suffix=="collect_chunk":
        req.update(index=0,offset=1048576,length=524288)
    else:
        req.update(directory="workspace/outputs",files=[{"index":0,"path":"best.pt","max_size_bytes":6*1024*1024}])
    monkeypatch.setattr(PluginRegistry,"get_node_action",lambda *_:{"direction":"panel_to_node","needs_signature":True,"timeout_seconds":30})
    monkeypatch.setattr(port_adapters.cache,"set",lambda *a,**kw:pytest.fail("guarded failure text must not enter generic cache"))
    def unary(node,method,wire,cls,**kw):
        # Actual RPC client protobuf request/response serialization. Simulate
        # Node 1.0.9's invoke_plugin error response; no real remote network.
        assert node==NODE and method.endswith("/Invoke")
        parsed=plugin_pb2.PluginInvokeRequest.FromString(wire.SerializeToString())
        assert parsed.plugin_id==OWNER and parsed.action==action and parsed.request_id==req["request_id"]
        payload=json.loads(parsed.payload_json)
        if suffix=="collect_chunk":
            assert payload["artifact_envelope_key"]==envelope.host_public_key(NODE,action,req,secret=SECRET)
        response=plugin_pb2.PluginInvokeResponse(plugin_id=OWNER,action=action,request_id=req["request_id"] if identity else "other",ok=False,error=detail)
        return cls.FromString(response.SerializeToString())
    monkeypatch.setattr(port_adapters.default_plugin_rpc,"_unary_sync",unary)
    result=port_adapters.HostOpsPortAdapter(OWNER).dispatch_node_action({"user_id":42},NODE,action,req)
    assert result["status"]=="failed" and result["result"]["error_code"]==expected
    serialized=json.dumps(result)
    assert "SECRET-CANARY" not in serialized and "/private" not in serialized
    assert detail not in serialized
