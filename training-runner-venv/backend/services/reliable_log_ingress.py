"""Authenticated reliable Venv log ingress; ACK only after Core durable commit."""
from __future__ import annotations
import base64
import hashlib
import re
from collections.abc import Mapping
from uuid import UUID

PREFIX_BYTES = 65536
FRAME_BYTES = 8192
FIELDS = frozenset({"request_id","job_id","phase","seq","stream","stream_offset",
                    "bytes_b64","overlap_b64","raw_digest","overlap_digest"})

def _digest(value):
    return hashlib.sha256(value).hexdigest()

def _decode(value, limit):
    if not isinstance(value,str) or len(value)>4*((limit+2)//3):
        raise ValueError("invalid bounded encoded log frame")
    data=base64.b64decode(value,validate=True)
    if len(data)>limit or base64.b64encode(data).decode("ascii")!=value:
        raise ValueError("noncanonical log bytes")
    return data

def parse_frame(payload):
    if not isinstance(payload,Mapping) or set(payload)!=FIELDS or payload["phase"]!="launch":
        raise ValueError("invalid Venv output frame")
    job,handle,stream=payload["job_id"],payload["request_id"],payload["stream"]
    if not isinstance(job,str) or str(UUID(job))!=job:
        raise ValueError("invalid job identity")
    if not isinstance(handle,str) or not re.fullmatch(r"dispatch-[0-9a-f]{64}",handle):
        raise ValueError("invalid dispatch identity")
    if stream not in ("stdout","stderr"):
        raise ValueError("invalid output stream")
    seq,offset=payload["seq"],payload["stream_offset"]
    if (type(seq) is not int or type(offset) is not int or
            not 0<=seq<=2**53-1 or not 0<=offset<=2**53-1):
        raise ValueError("invalid frame position")
    raw,overlap=_decode(payload["bytes_b64"],FRAME_BYTES),_decode(payload["overlap_b64"],PREFIX_BYTES)
    if not raw or len(overlap)!=min(offset,PREFIX_BYTES):
        raise ValueError("missing source bytes or prior overlap")
    if (_digest(raw)!=payload["raw_digest"] or _digest(overlap)!=payload["overlap_digest"]):
        raise ValueError("source frame digest mismatch")
    return job,handle,stream,seq,offset,raw,overlap

def on_output_frame(plugin,payload, *, origin, load_execution, load_redactor):
    if not isinstance(origin,tuple) or len(origin)!=2 or origin[1]!="plugin:training-runner-venv:output_frame":
        raise PermissionError("authenticated Venv log action required")
    node_uuid=origin[0]
    job,handle,stream,seq,offset,raw,overlap=parse_frame(payload)
    execution=load_execution(handle,job,node_uuid)
    if (not isinstance(execution,Mapping) or execution.get("job_id")!=job or
            execution.get("node_uuid")!=node_uuid or execution.get("handle_id")!=handle
            or execution.get("reliable_output") is not True):
        raise PermissionError("Venv execution scope mismatch")
    if execution.get("reliable_output_ack_pending") is True:
        final_seq = execution.get("reliable_output_final_seq")
        if type(final_seq) is not int or seq > final_seq:
            raise PermissionError("Venv output exceeds terminal captured sequence")
    redactor=load_redactor(handle)
    if redactor is None or redactor.overlap>PREFIX_BYTES:
        raise RuntimeError("bounded deterministic log redaction unavailable")
    redacted=redactor.redact(overlap+raw,skip=len(overlap))
    if len(redacted)!=len(raw):
        raise RuntimeError("redaction changed byte positions")
    receipt=plugin.call_plugin_api("training-core","training.logs.commit_frame",job,
        exec_handle_id=handle,sequence=seq,stream=stream,stream_offset=offset,
        prefix_length=len(overlap),prefix_digest=_digest(overlap),
        tail_digest=_digest((overlap+raw)[-PREFIX_BYTES:]),raw_digest=_digest(raw),
        data_base64=base64.b64encode(redacted).decode("ascii"))
    if (not isinstance(receipt,Mapping) or type(receipt.get("ack_global_seq")) is not int or
            receipt["ack_global_seq"]<seq):
        raise RuntimeError("invalid durable log commit receipt")
    # An ACK command may be retried via the duplicate, idempotent frame commit.
    # Never acknowledge on enqueue or on a failed Core commit.
    result=plugin.host_dispatch_node_action(dict(execution.get("actor_context") or {}),
        node_uuid,"plugin:training-runner-venv:output_ack",{"request_id":f"{handle}-ack-{seq}","job_id":job,
            "handle_id":handle,"through_seq":seq})
    rpc=result.get("result") if isinstance(result, Mapping) else None
    proof=rpc.get("result") if isinstance(rpc,Mapping) else None
    request_id=f"{handle}-ack-{seq}"
    action="plugin:training-runner-venv:output_ack"
    if (not isinstance(result, Mapping) or result.get("status")!="completed" or result.get("action")!=action
            or result.get("request_id")!=request_id or not isinstance(rpc,Mapping) or rpc.get("ok") is not True
            or rpc.get("plugin_id")!="training-runner-venv" or rpc.get("action")!=action or rpc.get("request_id")!=request_id
            or not isinstance(proof,Mapping) or type(proof.get("ack_global_seq")) is not int or proof["ack_global_seq"]<seq):
        raise RuntimeError("durable output acknowledgement deferred")
    final=receipt.get("terminal_final_sequence")
    if type(final) is int and final>=-1 and proof["ack_global_seq"]<=final:
        plugin.call_plugin_api("training-core","training.logs.seal_output",job,
            exec_handle_id=handle,node_uuid=node_uuid,final_sequence=final,
            capture_incomplete=bool(receipt.get("capture_incomplete")),ack_sequence=proof["ack_global_seq"])
    return {"ack_global_seq":receipt["ack_global_seq"]}
