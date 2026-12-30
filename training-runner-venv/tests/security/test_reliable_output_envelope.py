
import base64, hashlib, importlib.util, json, os
from pathlib import Path
import pytest
from src.apps.node_manager.services.output_envelope import host_public_key, open_output, OutputEnvelopeError
from src.apps.node_manager.workers.gateway_events import _QUARANTINE_FAILED_EVENT

NODE="11111111-1111-1111-1111-111111111111"
JOB="22222222-2222-2222-2222-222222222222"
HANDLE="dispatch-"+"a"*64
ACTION="plugin:training-runner-venv:output_frame"
SECRET="isolated-test-host-root-secret-1234567890"
CANARY=b"V8_REAL_SECRET_CANARY__ANSI\x1b[31m\r"

def node_seal():
    root=os.environ.get("TENON_TEST_NODE_ROOT")
    if not root:
        pytest.skip("Node source root required for cross-module interoperability")
    spec=importlib.util.spec_from_file_location("node_output_envelope",Path(root)/"node_agent/plugins/output_envelope.py")
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module.seal_output

def payload():
    return {"job_id":JOB,"request_id":HANDLE,"seq":0,"stream":"stdout","stream_offset":0,"phase":"launch",
            "bytes_b64":base64.b64encode(CANARY).decode(),"tail_digest":hashlib.sha256(CANARY).hexdigest(),
            "raw_digest":hashlib.sha256(CANARY).hexdigest(),"overlap_digest":hashlib.sha256(b"").hexdigest()}

def test_real_node_panel_crypto_scope_rotation_and_tamper():
    seal=node_seal();pub=host_public_key(NODE,ACTION,JOB,HANDLE,secret=SECRET)
    first=seal(NODE,ACTION,payload(),pub);second=seal(NODE,ACTION,payload(),pub)
    assert first["nonce"]!=second["nonce"] and first["ephemeral_public"]!=second["ephemeral_public"]
    assert CANARY.decode() not in json.dumps(first) and payload()["bytes_b64"] not in json.dumps(first)
    assert open_output(NODE,ACTION,first,secrets=[SECRET])==payload()
    assert open_output(NODE,ACTION,first,secrets=["new host root rotated key abcdef0123456789",SECRET])==payload()
    for field,value in (("seq",1),("stream","stderr"),("stream_offset",100),("job_id",NODE),
                        ("request_id","dispatch-"+"b"*64),("key_id","0"*64)):
        with pytest.raises(OutputEnvelopeError):
            open_output(NODE,ACTION,{**first,field:value},secrets=[SECRET])
    with pytest.raises(OutputEnvelopeError):
        open_output(JOB,ACTION,first,secrets=[SECRET])
    with pytest.raises(OutputEnvelopeError):
        open_output(NODE,"plugin:training-runner-docker:output_frame",first,secrets=[SECRET])
    with pytest.raises(OutputEnvelopeError):
        open_output(NODE,ACTION,first,secrets=["new host root rotated key abcdef0123456789"])
    counterfeit=host_public_key(NODE,ACTION,JOB,HANDLE,secret="other synthetic root secret 123456789")
    with pytest.raises(OutputEnvelopeError):
        open_output(NODE,ACTION,seal(NODE,ACTION,payload(),counterfeit),secrets=[SECRET])
    path=os.environ.get("TENON_TEST_ENVELOPE_PATH")
    if path: Path(path).write_text(json.dumps(first,separators=(",",":")))

def test_actual_go_redis_and_failure_quarantine_contains_only_ciphertext():
    import redis
    socket=os.environ.get("TENON_TEST_REDIS_SOCKET")
    if not socket:
        pytest.skip("isolated Redis unix socket required")
    r=redis.Redis(unix_socket_path=socket)
    stream="sm:gateway:events";failed=stream+":v8-test-failed";group="v8-test-quarantine"
    rows=r.xrange(stream)
    output_rows=[(id,fields) for id,fields in rows if ACTION.encode() in fields[b"payload"]]
    assert output_rows
    event,fields=output_rows[-1]
    raw=fields[b"payload"]
    assert CANARY not in raw and base64.b64encode(CANARY) not in raw and b"bytes_b64" not in raw and b"overlap_b64" not in raw
    inner=json.loads(raw)["plugin_node_action"]
    assert open_output(NODE,ACTION,json.loads(inner["payload_json"]),secrets=[SECRET])==payload()
    # Actual Redis consumer group, repeated deliveries, production quarantine Lua.
    r.xgroup_create(stream,group,id="0")
    while r.xreadgroup(group,"consumer",{stream:">"},count=100): pass
    for _ in range(5): r.xclaim(stream,group,"consumer",0,[event])
    assert r.eval(_QUARANTINE_FAILED_EVENT,2,stream,failed,group,event,"consumer","SyntheticError")==1
    failure=r.xrange(failed)[-1][1]
    assert CANARY not in failure[b"payload"] and base64.b64encode(CANARY) not in failure[b"payload"]
    assert failure[b"payload"]==raw
