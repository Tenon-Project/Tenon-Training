"""Small scoped command client: control acknowledgements, never node log reads."""
from __future__ import annotations
import time

def follow_request(execution,action):
    payload={"request_id": execution["handle_id"],"job_id":execution["job_id"]}
    if action=="follow":
        payload.update(project_id=execution["project_id"],container_id=execution["container_id"])
    return payload

DEFAULT_COMMAND_TIMEOUT_SECONDS = 15.0
RUNNING_FOLLOW_TIMEOUT_SECONDS = 2.5

def command(dispatch,get_result,execution,action,*,clock=time.monotonic,sleep=time.sleep,timeout_seconds: float = DEFAULT_COMMAND_TIMEOUT_SECONDS):
    if action not in ("follow","follow_status","follow_stop"):
        raise ValueError("unsupported Docker follow control")
    if type(timeout_seconds) not in (int, float) or timeout_seconds <= 0:
        raise ValueError("invalid Docker follow control timeout")
    actor=dict(execution.get("actor_context") or {})
    result=dispatch(actor,execution["node_uuid"],f"plugin:training-runner-docker:{action}",follow_request(execution,action))
    deadline=clock()+timeout_seconds
    while isinstance(result,dict) and result.get("status") in ("pending","running"):
        request=result.get("request_id")
        if not isinstance(request,str) or not request or clock()>=deadline:
            raise RuntimeError("Docker log control acknowledgement unavailable")
        sleep(0.2)
        polled=get_result(actor,request)
        if not isinstance(polled,dict):
            raise RuntimeError("invalid Docker action result")
        result={**polled,"request_id":request}
    for _ in range(4):
        if not isinstance(result,dict) or result.get("status")=="failed" or result.get("success") is False:
            raise RuntimeError("Docker log control failed")
        if {"capture_status","receipt"}<=set(result) or "released" in result or "accepted" in result:
            return result
        result=result.get("data",result.get("result"))
    raise RuntimeError("missing Docker log control result")

def receipt_state(result):
    receipt=result.get("receipt")
    if not isinstance(receipt,dict):
        return False,False
    closed,ack,final,incomplete=(receipt.get(k) for k in ("capture_closed","ack_seq","final_seq","logs_incomplete"))
    if type(closed) is not bool or type(ack) is not int or type(final) is not int or type(incomplete) is not bool:
        raise RuntimeError("invalid reliable output receipt")
    if not -1<=ack<=final<=2**53-1:
        raise RuntimeError("invalid reliable output acknowledgement")
    return closed and ack==final,incomplete

def capture_state(result):
    ready,incomplete=receipt_state(result)
    receipt=result.get("receipt") or {}
    return receipt.get("capture_closed") is True,ready,incomplete

def seal_capture(plugin,execution,result):
    closed,_,_=capture_state(result)
    if not closed:
        raise RuntimeError("cannot seal open Docker capture")
    receipt=result["receipt"]
    if type(receipt.get("capture_incomplete")) is not bool:
        raise RuntimeError("missing immutable capture integrity result")
    sealed=plugin.call_plugin_api("training-core","training.logs.seal_output",
        execution["job_id"],exec_handle_id=execution["handle_id"],node_uuid=execution["node_uuid"],
        final_sequence=receipt["final_seq"],capture_incomplete=receipt["capture_incomplete"],
        ack_sequence=receipt["ack_seq"])
    if (not isinstance(sealed,dict) or sealed.get("sealed") is not True
            or type(sealed.get("final_sequence")) is not int
            or sealed["final_sequence"]!=receipt["final_seq"]
            or type(sealed.get("capture_incomplete")) is not bool
            or receipt["capture_incomplete"] and not sealed["capture_incomplete"]
            or type(sealed.get("ack_global_seq")) is not int
            or not -1<=sealed["ack_global_seq"]<=receipt["final_seq"]
            or type(sealed.get("terminal_ack_sequence")) is not int
            or not receipt["ack_seq"]<=sealed["terminal_ack_sequence"]<=sealed["ack_global_seq"]):
        raise RuntimeError("invalid Core seal receipt")
    return sealed
