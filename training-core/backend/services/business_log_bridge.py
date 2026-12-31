"""训练日志业务存储桥接层（通过 ctx.business_logs 写入，不再向 S3 写入新正文副本）。

核心契约（transport.md / dictionary.md）：
- 连续确认区间只写一条 ``TrainingReliableOutputBatchReceipt``，保留各帧摘要与偏移，不保存正文。
- 仅 ``accepted`` / ``duplicate`` / ``staged`` 可推进连续确认游标。
- 满足 ``terminal_final_sequence is not None and terminal_ack_sequence == next_sequence - 1 == terminal_final_sequence``
  时立即触发分批清理该执行的批次回执（不设额外保留期，不删除游标或正式日志）。
- 指标进度 ``metric_next_sequence`` 与日志确认分离，异常后按 ``[metric_next_sequence, next_sequence)`` 补读。
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
from hashlib import sha256
from typing import Any, Mapping, Sequence
import uuid


def make_output_event_id(project_id: str, job_id: str, exec_handle_id: str, seq: int) -> str:
    """按不可变执行键和跨流全局序号生成跨重试稳定的 UUID。"""
    return str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"tenon:training_output:{project_id}:{job_id}:{exec_handle_id}:{seq}",
        )
    )


def build_frame_event(
    *,
    project_id: str,
    job_id: str,
    exec_handle_id: str,
    seq: int,
    stream: str,
    source_offset: int,
    stored_offset: int,
    body: bytes,
    record_type: str = "fragment",
    occurred_at: datetime | None = None,
    attrs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """构造可通过 ``ctx.business_logs.append_batch`` 发送的事件信封。"""
    ts = (occurred_at or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    digest = sha256(body).hexdigest()
    return {
        "schema_version": 1,
        "event_id": make_output_event_id(project_id, job_id, exec_handle_id, seq),
        "owner": "training-core",
        "scope_id": str(project_id),
        "kind": "output",
        "occurred_at": ts,
        "accepted_at": ts,
        "resource_type": "training_job",
        "resource_id": str(job_id),
        "execution_id": str(exec_handle_id),
        "stream": stream,
        "seq": str(seq),
        "source_offset": str(source_offset),
        "stored_offset": str(stored_offset),
        "record_type": record_type,
        "body_b64": base64.b64encode(body).decode("ascii"),
        "byte_len": len(body),
        "digest": digest,
        "attrs": dict(attrs or {}),
    }


def validate_batch_frame_meta(first_seq: int, last_seq: int, frame_meta: Sequence[Mapping[str, Any]]) -> None:
    """校验批次回执 metadata 长度与连续性，禁止塞入正文副本。"""
    if first_seq < 0 or last_seq < first_seq:
        raise ValueError("invalid batch receipt sequence range")
    expected_count = last_seq - first_seq + 1
    if len(frame_meta) != expected_count:
        raise ValueError("frame_meta length must equal last_seq - first_seq + 1")
    for idx, item in enumerate(frame_meta):
        if "body" in item or "body_b64" in item or "content_text" in item:
            raise ValueError("batch receipt frame_meta must not store log body")
        if "seq" in item and int(item["seq"]) != first_seq + idx:
            raise ValueError("frame_meta sequence must be contiguous")


def can_cleanup_batch_receipts(cursor: Mapping[str, Any]) -> bool:
    """判定执行是否满足终态确认与立即清理批次回执的全部条件。"""
    final_seq = cursor.get("terminal_final_sequence")
    ack_seq = cursor.get("terminal_ack_sequence")
    next_seq = cursor.get("next_sequence")
    if final_seq is None or ack_seq is None or next_seq is None:
        return False
    final_i = int(final_seq)
    ack_i = int(ack_seq)
    next_i = int(next_seq)
    return ack_i == next_i - 1 and ack_i == final_i


def pending_metric_range(cursor: Mapping[str, Any]) -> tuple[int, int] | None:
    """返回仍需异步补读提取指标的左闭右开序号区间 ``[metric_next, next)``。"""
    metric_next = int(cursor.get("metric_next_sequence") or 0)
    next_seq = int(cursor.get("next_sequence") or 0)
    if metric_next < next_seq:
        return (metric_next, next_seq)
    return None
