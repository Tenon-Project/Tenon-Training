
import base64
import hashlib
import pytest
from backend.services.log_redactor import LogRedactor
from backend.services.reliable_log_ingress import on_output_frame

JOB="22222222-2222-2222-2222-222222222222"
HANDLE="dispatch-"+"a"*64
NODE="11111111-1111-1111-1111-111111111111"
OWNER="training-runner-venv"
ORIGIN=(NODE,f"plugin:{OWNER}:output_frame")
ACK=f"plugin:{OWNER}:output_ack"

def digest(raw):return hashlib.sha256(raw).hexdigest()

def frame(seq,raw,overlap=b""):
    return {"request_id":HANDLE,"job_id":JOB,"phase":"launch","seq":seq,"stream":"stdout",
            "stream_offset":len(overlap),"bytes_b64":base64.b64encode(raw).decode(),
            "overlap_b64":base64.b64encode(overlap).decode(),"raw_digest":digest(raw),"overlap_digest":digest(overlap)}

class Host:
    def __init__(self):
        self.commits=[];self.acks=[];self.seals=[];self.fail_core=False;self.fail_ack=False
    def call_plugin_api(self,plugin,api,job,**kwargs):
        assert plugin=="training-core" and job==JOB and kwargs["exec_handle_id"]==HANDLE
        if api=="training.logs.commit_frame":
            if self.fail_core:raise RuntimeError("durable commit unavailable")
            self.commits.append(kwargs)
            return {"ack_global_seq":kwargs["sequence"],"terminal_final_sequence":1,"capture_incomplete":False}
        assert api=="training.logs.seal_output"
        self.seals.append(kwargs)
        return {"sealed":True}
    def host_dispatch_node_action(self,actor,node,action,payload):
        assert actor=={"user_id":7} and node==NODE and action==ACK
        self.acks.append(payload)
        request=payload["request_id"]
        return {"status":"completed","action":ACK,"request_id":request,"result":{
              "ok":True,"plugin_id":OWNER,"action":ACK,"request_id":request,
              "result":{"ack_global_seq":payload["through_seq"] if not self.fail_ack else -1}}}

def invoke(host,value,origin=ORIGIN,execution=None):
    state={"handle_id":HANDLE,"job_id":JOB,"node_uuid":NODE,"reliable_output":True,
           "reliable_output_ack_pending":True,"reliable_output_final_seq":1,"actor_context":{"user_id":7}}
    return on_output_frame(host,value,origin=origin,load_execution=lambda *_:state if execution is None else execution,
          load_redactor=lambda _:LogRedactor((b"secret-token",)))

def test_real_redactor_keeps_ansi_cr_and_masks_split_secret_before_commit_ack():
    host=Host()
    first=b"\x1b[31msecret-"
    second=b"token\r\x1b[0m"
    invoke(host,frame(0,first))
    invoke(host,frame(1,second,first))
    assert len(host.commits)==len(host.acks)==len(host.seals)==2
    result=b"".join(base64.b64decode(c["data_base64"]) for c in host.commits)
    assert result.startswith(b"\x1b[31m") and result.endswith(b"\r\x1b[0m")
    assert b"secret-token" not in result and len(result)==len(first)+len(second)
    assert host.seals[-1]["final_sequence"]==1 and host.seals[-1]["ack_sequence"]==1

def test_exact_authenticated_scope_gap_and_ack_proof_fail_closed():
    host=Host()
    p=frame(0,b"hello")
    with pytest.raises(PermissionError):invoke(host,p,origin=None)
    with pytest.raises(PermissionError):invoke(host,p,origin=("other",ORIGIN[1]))
    with pytest.raises(ValueError):invoke(host,{**p,"raw_digest":"0"*64})
    with pytest.raises(PermissionError):invoke(host,frame(2,b"x",b"ab"))
    assert not host.commits and not host.acks
    host.fail_core=True
    with pytest.raises(RuntimeError):invoke(host,p)
    assert not host.acks
    host.fail_core=False;host.fail_ack=True
    with pytest.raises(RuntimeError):invoke(host,p)
    assert len(host.commits)==1 and len(host.acks)==1 and not host.seals

def test_historical_exact_final_cap_and_no_current_authority_from_missing_state():
    host=Host();p=frame(1,b"late",b"x")
    with pytest.raises(PermissionError):invoke(host,p,execution={})
    assert not host.commits
    history={"handle_id":HANDLE,"job_id":JOB,"node_uuid":NODE,"reliable_output":True,
             "reliable_output_ack_pending":True,"reliable_output_final_seq":1,"actor_context":{"user_id":7}}
    invoke(host,p,execution=history)
    assert host.seals[0]["ack_sequence"]==1
