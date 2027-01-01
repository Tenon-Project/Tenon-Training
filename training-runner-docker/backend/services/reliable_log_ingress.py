"""已认证的可靠 Docker 日志入口：Core 持久化提交之后才回 ACK。"""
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
DELTA_FIELDS = (FIELDS - {"overlap_b64"}) | {"tail_digest"}

def _digest(value):
    """计算字节的 SHA-256 十六进制摘要。"""
    return hashlib.sha256(value).hexdigest()

def _decode(value, limit):
    """解码有界 base64 日志分片并核验规范编码与长度上限。"""
    if not isinstance(value,str) or len(value)>4*((limit+2)//3):
        raise ValueError("invalid bounded encoded log frame")
    data=base64.b64decode(value,validate=True)
    if len(data)>limit or base64.b64encode(data).decode("ascii")!=value:
        raise ValueError("noncanonical log bytes")
    return data

def parse_frame(payload):
    """解析并严格校验节点日志帧，返回七元组身份与字节。

    校验字段集合、launch 阶段、job/dispatch/stream 身份、序号与偏移
    边界、有界 base64 解码、重叠区长度以及原文与重叠区的摘要一致性。

    Args:
        payload: 节点 output_frame action 的载荷。

    Returns:
        (job_id, handle_id, stream, seq, offset, raw, overlap) 七元组。

    Raises:
        ValueError: 任一身份、位置、长度或摘要校验失败时。
    """
    if not isinstance(payload,Mapping) or set(payload) not in (FIELDS, DELTA_FIELDS) or payload["phase"]!="launch":
        raise ValueError("invalid Docker output frame")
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

def _verified_ack_response(result):
    """解包同步认证的节点控制应答（非 UI 回执），提取已确认序号。"""
    for _ in range(4):
        if (not isinstance(result,Mapping) or result.get("status")=="failed"
                or result.get("ok") is False):
            return None
        if result.get("acknowledged") is True and type(result.get("ack_seq")) is int:
            return result["ack_seq"]
        result=result.get("result",result.get("data"))
    return None

def on_output_frame(plugin,payload, *, origin, load_execution, load_redactor, batch=False):
    """处理节点日志帧：校验来源与作用域，脱敏后持久提交并向节点回 ACK。

    来源必须是本插件签名的 output_frame action；执行句柄的 job/node/
    handle 三重作用域核验后，用有界确定性脱敏器处理重叠区+原文（要求
    脱敏不改变字节位置），经 training-core commit_frame 持久化，收到
    合法持久回执后才向节点回 ACK。终帧场景下补做迟到封章并核验节点
    实际 ACK 边界。

    Args:
        plugin: 插件服务对象。
        payload: 节点日志帧载荷。
        origin: 派发来源二元组 (node_uuid, action)。
        load_execution: 执行状态加载回调 (handle_id)。
        load_redactor: 脱敏器加载回调 (handle_id)。

    Returns:
        含 ack_global_seq 的回执字典。

    Raises:
        PermissionError: 来源非法或执行作用域不匹配时。
        ValueError: 帧解析失败时。
        RuntimeError: 脱敏不可用、提交回执或封章确认非法时。
    """
    action = "plugin:training-runner-docker:" + ("output_batch" if batch else "output_frame")
    if not isinstance(origin,tuple) or len(origin)!=2 or origin[1]!=action:
        raise PermissionError("authenticated Docker log action required")
    node_uuid=origin[0]
    frames = payload.get("frames") if batch and isinstance(payload, Mapping) and set(payload)=={"frames"} else [payload] if not batch else None
    if not isinstance(frames, list) or not 1 <= len(frames) <= 8:
        raise ValueError("invalid reliable output batch size")
    parsed = [parse_frame(item) for item in frames]
    job, handle = parsed[0][:2]
    first = parsed[0][3]
    if any(row[:2] != (job, handle) or row[3] != first+i for i,row in enumerate(parsed)):
        raise ValueError("inconsistent output batch")
    seq = parsed[-1][3]
    execution=load_execution(handle)
    if execution == {'status': 'deferred', 'reason': 'unknown_job'}:
        return dict(execution)  # Keep the node journal unacknowledged.
    if (not isinstance(execution,Mapping) or execution.get("job_id")!=job or
            execution.get("node_uuid")!=node_uuid or execution.get("handle_id")!=handle):
        raise PermissionError("Docker execution scope mismatch")
    redactor=load_redactor(handle)
    if redactor is None or redactor.overlap>PREFIX_BYTES:
        raise RuntimeError("bounded deterministic log redaction unavailable")
    items = []
    for item, (_, _, stream, seq, offset, raw, overlap, tail_digest) in zip(frames, parsed):
        redacted = redactor.redact(overlap+raw, skip=len(overlap)) if redactor.needles else raw
        if redactor.needles and offset and "overlap_b64" not in item:
            redacted = redactor.protect_unknown_prefix(raw, redacted, offset)
        if len(redacted) != len(raw):
            raise RuntimeError("redaction changed byte positions")
        items.append(dict(sequence=seq, stream=stream, stream_offset=offset, prefix_length=min(offset,PREFIX_BYTES),
                          prefix_digest=item["overlap_digest"], tail_digest=tail_digest, raw_digest=_digest(raw),
                          data_base64=base64.b64encode(redacted).decode("ascii")))
    if batch:
        receipt = plugin.call_plugin_api("training-core","training.logs.commit_batch",job,exec_handle_id=handle,frames=items)
    else:
        receipt = plugin.call_plugin_api("training-core","training.logs.commit_frame",job,exec_handle_id=handle,**items[0])
    if receipt == {'status': 'deferred', 'reason': 'unknown_job'}:
        return dict(receipt)  # A durable commit did not occur.
    if (not isinstance(receipt,Mapping) or type(receipt.get("ack_global_seq")) is not int or
            receipt["ack_global_seq"]<first):
        raise RuntimeError("invalid durable log commit receipt")
    seq = min(seq, receipt["ack_global_seq"])
    # ACK 命令可经重复的幂等帧提交重试；入队或 Core 提交失败时
    # 绝不能回 ACK。
    control=plugin.host_dispatch_node_action(dict(execution.get("actor_context") or {}),
        node_uuid,"plugin:training-runner-docker:output_ack",{"request_id":f"{handle}-ack-{seq}","handle_id":handle,"job_id":job,
            "through_seq":seq})
    final=receipt.get("terminal_final_sequence")
    actual_ack=_verified_ack_response(control)
    if batch and (actual_ack is None or actual_ack < seq):
        raise RuntimeError("durable output acknowledgement deferred")
    if final is not None and actual_ack is not None:
        if (type(final) is not int or type(receipt.get("capture_incomplete")) is not bool
                or not seq<=actual_ack<=receipt["ack_global_seq"]<=final):
            raise RuntimeError("invalid actual Node ACK boundary")
        # 迟到封章不能为未封章的执行盖章，且证明 ACK 已送达已认证的
        # 节点，而非仅由 Panel 发出。
        sealed=plugin.call_plugin_api("training-core","training.logs.seal_output",job,
            exec_handle_id=handle,node_uuid=node_uuid,final_sequence=final,
            capture_incomplete=receipt["capture_incomplete"],ack_sequence=actual_ack)
        if (not isinstance(sealed,Mapping) or sealed.get("sealed") is not True
                or sealed.get("final_sequence")!=final
                or type(sealed.get("terminal_ack_sequence")) is not int
                or not actual_ack<=sealed["terminal_ack_sequence"]<=final):
            raise RuntimeError("invalid late Core seal ACK confirmation")
    return {"ack_global_seq":receipt["ack_global_seq"]}
