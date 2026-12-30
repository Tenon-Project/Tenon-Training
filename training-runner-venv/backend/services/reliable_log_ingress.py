"""经认证的可靠 Venv 日志入口，仅在 Core 持久化提交成功后才回 ACK。"""
from __future__ import annotations
import base64
import hashlib
import re
from collections.abc import Mapping
from uuid import UUID

# 重叠区上限、单帧正文上限与帧字段白名单。
PREFIX_BYTES = 65536
FRAME_BYTES = 8192
FIELDS = frozenset({"request_id","job_id","phase","seq","stream","stream_offset",
                    "bytes_b64","overlap_b64","raw_digest","overlap_digest"})
DELTA_FIELDS = (FIELDS - {"overlap_b64"}) | {"tail_digest"}

def _digest(value):
    """计算字节的 SHA-256 十六进制摘要。"""
    return hashlib.sha256(value).hexdigest()

def _decode(value, limit):
    """解码受长度约束的 Base64 日志帧，并拒绝非规范化编码。

    Args:
        value: 待解码的 Base64 字符串。
        limit: 解码后允许的最大字节数。

    Returns:
        解码后的原始字节。

    Raises:
        ValueError: 类型非法、长度超限、解码失败或编码非规范化时抛出。
    """
    if not isinstance(value,str) or len(value)>4*((limit+2)//3):
        raise ValueError("invalid bounded encoded log frame")
    data=base64.b64decode(value,validate=True)
    if len(data)>limit or base64.b64encode(data).decode("ascii")!=value:
        raise ValueError("noncanonical log bytes")
    return data

def parse_frame(payload):
    """严格校验并解析单帧可靠日志，返回解构后的帧内容。

    Args:
        payload: 节点上行帧载荷，字段必须与白名单完全一致。

    Returns:
        由任务、派发句柄、流别、序号、流偏移、正文与重叠区组成的元组。

    Raises:
        ValueError: 字段集合、身份格式、位置范围、长度或摘要任一校验失败时抛出。
    """
    if not isinstance(payload,Mapping) or set(payload) not in (FIELDS, DELTA_FIELDS) or payload["phase"]!="launch":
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
    raw = _decode(payload["bytes_b64"], FRAME_BYTES)
    if not raw or _digest(raw) != payload["raw_digest"]:
        raise ValueError("source frame digest mismatch")
    prefix_length = min(offset, PREFIX_BYTES)
    if "overlap_b64" in payload:
        overlap = _decode(payload["overlap_b64"], PREFIX_BYTES)
        if len(overlap) != prefix_length or _digest(overlap) != payload["overlap_digest"]:
            raise ValueError("invalid source prefix")
        tail_digest = _digest((overlap + raw)[-PREFIX_BYTES:])
    else:
        overlap = b""
        tail_digest = payload["tail_digest"]
        for value in (tail_digest, payload["overlap_digest"]):
            if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
                raise ValueError("invalid stream digest")
        if offset == 0 and (payload["overlap_digest"] != _digest(b"") or tail_digest != _digest(raw)):
            raise ValueError("invalid initial stream digest")
    return job, handle, stream, seq, offset, raw, overlap, tail_digest

def on_output_frame(plugin,payload, *, origin, load_execution, load_redactor):
    """处理单帧可靠日志：校验来源与执行域，脱敏后提交 Core，再向节点回 ACK。

    Args:
        plugin: 插件宿主句柄，用于调用 plugin_api 与派发节点动作。
        payload: 节点上行的日志帧载荷。
        origin: 动作来源二元组，来源动作名必须是插件的 output_frame。
        load_execution: 按派发句柄与任务加载执行域信息的回调。
        load_redactor: 按派发句柄加载脱敏器的回调，不可用时返回 None。

    Returns:
        含全局确认序号 ack_global_seq 的字典。

    Raises:
        PermissionError: 来源动作、执行域或终态序号越界时抛出。
        RuntimeError: 脱敏不可用、提交回执非法或 ACK 未落定时抛出。
    """
    if not isinstance(origin,tuple) or len(origin)!=2 or origin[1]!="plugin:training-runner-venv:output_frame":
        raise PermissionError("authenticated Venv log action required")
    node_uuid=origin[0]
    job,handle,stream,seq,offset,raw,overlap,tail_digest=parse_frame(payload)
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
    redacted = redactor.redact(overlap + raw, skip=len(overlap)) if redactor.needles else raw
    if len(redacted)!=len(raw):
        raise RuntimeError("redaction changed byte positions")
    receipt=plugin.call_plugin_api("training-core","training.logs.commit_frame",job,
        exec_handle_id=handle,sequence=seq,stream=stream,stream_offset=offset,
        prefix_length=min(offset, PREFIX_BYTES),prefix_digest=payload["overlap_digest"],
        tail_digest=tail_digest,raw_digest=_digest(raw),
        data_base64=base64.b64encode(redacted).decode("ascii"))
    if (not isinstance(receipt,Mapping) or type(receipt.get("ack_global_seq")) is not int or
            receipt["ack_global_seq"]<seq):
        raise RuntimeError("invalid durable log commit receipt")
    # ACK 命令可借由重复的幂等帧提交重试。
    # 绝不在入队成功或 Core 提交失败时就确认。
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
