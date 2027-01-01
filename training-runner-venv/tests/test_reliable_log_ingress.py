
"""可靠日志入站的帧认证、重叠脱敏与失败关闭测试。"""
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

def digest(raw):
    """计算原始字节的 SHA-256 十六进制摘要，供帧认证使用。"""
    return hashlib.sha256(raw).hexdigest()

def frame(seq,raw,overlap=b""):
    """构造一个带摘要与重叠段的日志帧。"""
    return {"request_id":HANDLE,"job_id":JOB,"phase":"launch","seq":seq,"stream":"stdout",
            "stream_offset":len(overlap),"bytes_b64":base64.b64encode(raw).decode(),
            "overlap_b64":base64.b64encode(overlap).decode(),"raw_digest":digest(raw),"overlap_digest":digest(overlap)}

class Host:
    """记录 training-core 提交、封口与节点 ACK 调用的测试宿主，可按开关注入失败。"""
    def __init__(self):
        """初始化调用记录列表与两处失败开关。"""
        self.commits=[];self.acks=[];self.seals=[];self.fail_core=False;self.fail_ack=False
    def call_plugin_api(self,plugin,api,job,**kwargs):
        """模拟 training-core 的帧持久化与输出封口调用。"""
        assert plugin=="training-core" and job==JOB and kwargs["exec_handle_id"]==HANDLE
        if api=="training.logs.commit_frame":
            if self.fail_core:raise RuntimeError("durable commit unavailable")
            self.commits.append(kwargs)
            return {"ack_global_seq":kwargs["sequence"],"terminal_final_sequence":1,"capture_incomplete":False}
        assert api=="training.logs.seal_output"
        self.seals.append(kwargs)
        return {"sealed":True}
    def host_dispatch_node_action(self,actor,node,action,payload):
        """模拟节点侧 ACK 动作，可按开关返回失败的确认序号。"""
        assert actor=={"user_id":7} and node==NODE and action==ACK
        self.acks.append(payload)
        request=payload["request_id"]
        return {"status":"completed","action":ACK,"request_id":request,"result":{
              "ok":True,"plugin_id":OWNER,"action":ACK,"request_id":request,
              "result":{"ack_global_seq":payload["through_seq"] if not self.fail_ack else -1}}}

def invoke(host,value,origin=ORIGIN,execution=None):
    """以固定执行态与脱敏器驱动一次 output_frame 入站处理。"""
    state={"handle_id":HANDLE,"job_id":JOB,"node_uuid":NODE,"reliable_output":True,
           "reliable_output_ack_pending":True,"reliable_output_final_seq":1,"actor_context":{"user_id":7}}
    return on_output_frame(host,value,origin=origin,load_execution=lambda *_:state if execution is None else execution,
          load_redactor=lambda _:LogRedactor((b"secret-token",)))

def test_real_redactor_keeps_ansi_cr_and_masks_split_secret_before_commit_ack():
    """真实脱敏器保留 ANSI 与回车，跨帧切分的密钥在提交与 ACK 前已遮蔽。"""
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
    """来源、摘要、序号缺口与 ACK 证明任一不合规都失败关闭，不落提交。"""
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
    """历史帧按原序号封口，执行态缺失时不得获得当前处理权限。"""
    host=Host();p=frame(1,b"late",b"x")
    with pytest.raises(PermissionError):invoke(host,p,execution={})
    assert not host.commits
    history={"handle_id":HANDLE,"job_id":JOB,"node_uuid":NODE,"reliable_output":True,
             "reliable_output_ack_pending":True,"reliable_output_final_seq":1,"actor_context":{"user_id":7}}
    invoke(host,p,execution=history)
    assert host.seals[0]["ack_sequence"]==1


def test_authenticated_unknown_job_retains_journal_without_redacting_or_acknowledging():
    host = Host()
    deferred = {"status": "deferred", "reason": "unknown_job"}
    value = frame(0, b"unacked frame")
    def no_redactor(_handle):
        pytest.fail("unknown output cannot read redaction context")
    assert on_output_frame(host, value, origin=ORIGIN,
        load_execution=lambda *_: deferred, load_redactor=no_redactor) == deferred
    assert not host.commits and not host.acks and not host.seals
    with pytest.raises(ValueError):
        on_output_frame(host, {**value, "raw_digest": "0"*64}, origin=ORIGIN,
            load_execution=lambda *_: deferred, load_redactor=no_redactor)
    host.call_plugin_api = lambda *_a, **_kw: deferred
    assert invoke(host, value) == deferred
    assert not host.acks and not host.seals
