"""有界、全有或全错的授权任务日志与迟到执行日志导出。"""
from __future__ import annotations

import hashlib
import re
from time import monotonic

from src.plugin_sdk import Log
from src.plugin_sdk.data import DataFilter, DataQuery, DataSort

from ..exceptions import IDORError, TrainingCoreError, UpstreamUnavailable, ValidationError
from ..reliable_log_keys import is_guarded_key, parse_guarded_log_key, parse_reliable_log_key


MAX_LOG_EXPORT_BYTES = 16 * 1024 * 1024
MAX_LOG_EXPORT_CHUNKS = 6000
MAX_LOG_EXPORT_SECONDS = 90
_EXPORT_READ_BATCH_SECONDS = 15
_EXPORT_PAGE_CHUNKS = 100
_EXPORT_READ_BATCH = 64
_MAX_CURSOR_COUNT = 100
_MAX_CHUNK_SIZE = 2 * 1024 * 1024
_TOO_LARGE = "日志超过单次导出上限，请缩小日志范围"
_UNAVAILABLE = "日志暂不可完整导出，请稍后重试"


def _too_large():
    """构造超限错误（413）。"""
    return TrainingCoreError(_TOO_LARGE, code="training.log.export_too_large", http_status=413)


def _unavailable():
    """构造日志暂不可完整导出的上游不可用错误。"""
    return UpstreamUnavailable(_UNAVAILABLE, code="training.log.export_unavailable")


def _legacy_digest(key: str, job_id: str, stream: str) -> str | None:
    """从旧式对象键推导可信摘要；旧键无摘要时返回 None。

    仅认规范的任务/日志流路径；其它键一律视为归属不匹配。
    """
    # 旧式纯偏移日志键从未记录内容摘要；其精确的规范任务/日志流
    # 路径与持久化字节大小仍然必须校验。
    base = re.escape(f"jobs/{job_id}/")
    original = re.fullmatch(base + r"logs/" + re.escape(stream) + r"/[0-9]{1,20}\.bin", key)
    if original:
        return None
    authenticated = re.fullmatch(
        base + r"executions/[A-Za-z0-9_-]{1,128}/logs/" + re.escape(stream)
        + r"/([0-9a-f]{64})/[0-9]{20}\.bin", key,
    )
    if authenticated:
        return authenticated.group(1)
    raise IDORError("日志导出对象任务或日志流不匹配")


def _validate_global(row, job_id: str, stream: str) -> str | None:
    """校验任务全局日志行的流、大小与对象键身份，返回可信摘要。"""
    if row.level not in ("stdout", "stderr") or (stream != "all" and row.level != stream):
        raise IDORError("日志导出日志流不匹配")
    if type(row.byte_size) is not int or row.byte_size < 0:
        raise _unavailable()
    if row.byte_size > _MAX_CHUNK_SIZE:
        raise _too_large()
    if row.object_key.startswith("business-log:"):
        return None  # exact host reference read verifies the receipt digest and identity
    if not is_guarded_key(row.object_key):
        return _legacy_digest(row.object_key, job_id, row.level)
    try:
        stored_job, _handle, _source, stored_stream, digest, _offset = parse_guarded_log_key(row.object_key)
    except ValueError as exc:
        raise _unavailable() from exc
    if stored_job != job_id or stored_stream != row.level:
        raise IDORError("可靠日志导出对象身份不匹配")
    return digest


def export_complete_logs(data, repository, dependencies, authorize, read_chunk, actor, job_id: str,
                         *, stream: str, max_bytes: int = MAX_LOG_EXPORT_BYTES) -> bytes:
    """完整导出任务的授权日志：先全量校验元数据，再批量读取对象。

    先扫描任务全局序列与历史执行补录回执，全部通过预算、归属与
    身份校验后才读存储；任何一步失败即整体失败，绝不返回部分附件。

    Args:
        data: 数据客户端。
        repository: 任务日志仓储。
        dependencies: 外部依赖（不可变批量读等）。
        authorize: 授权回调 ``authorize(actor, project_id)``。
        read_chunk: 普通对象读取回调。
        actor: 调用身份。
        job_id: 任务 ID。
        stream: ``all`` / ``stdout`` / ``stderr``。
        max_bytes: 单次导出字节上限。

    Returns:
        完整日志字节。

    Raises:
        ValidationError: 流或上限参数非法。
        TrainingCoreError: 超过单次导出上限。
        UpstreamUnavailable: 日志暂不可完整导出。
        IDORError: 归属或身份不匹配。
    """
    if stream not in ("all", "stdout", "stderr"):
        raise ValidationError("日志流参数无效")
    if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_LOG_EXPORT_BYTES:
        raise ValidationError("max_bytes 范围无效")
    deadline = monotonic() + MAX_LOG_EXPORT_SECONDS
    project_id, _owner = repository.job_identity(job_id)
    authorize(actor, project_id)
    def backend_fence():
        if dependencies.business_export_fence is None:
            return None
        try:
            return dependencies.business_export_fence(job_id)
        except Exception as exc:
            raise _unavailable() from exc
    fence=backend_fence()

    def check_budget():
        """检查导出时间预算是否耗尽，耗尽则抛不可用。"""
        if monotonic() >= deadline:
            raise _unavailable()

    def reauthorize():
        """复核时间预算、任务归属未变并重新鉴权。"""
        check_budget()
        current_project, _ = repository.job_identity(job_id)
        if current_project != project_id:
            raise IDORError("日志导出任务归属已变化")
        authorize(actor, project_id)

    total_size = 0
    object_count = 0
    plan = []

    def reserve(size: int, *, object_required: bool = False):
        """为单个日志对象预留导出预算，超出字节或分块上限则抛过大。"""
        nonlocal total_size, object_count
        if type(size) is not int or size < 0:
            raise _unavailable()
        if object_required:
            object_count += 1
        total_size += size
        if total_size > max_bytes or object_count > MAX_LOG_EXPORT_CHUNKS:
            raise _too_large()

    # 取已提交任务全局序列的高水位；并发追加不在本请求快照内，
    # 旧序列保持有序。
    tail, _ = repository.history(job_id, level=stream, limit=1, project_id=project_id)
    check_budget()
    if tail:
        high = tail[0].seq
        if type(high) is not int or high < 0:
            raise _unavailable()
        after = -1
        while after < high:
            reauthorize()
            candidates, count = repository.history(
                job_id, level=stream, limit=_EXPORT_PAGE_CHUNKS, project_id=project_id,
                after_seq=after, before_seq=high + 1,
            )
            if count > MAX_LOG_EXPORT_CHUNKS - object_count:
                raise _too_large()
            rows = candidates[:_EXPORT_PAGE_CHUNKS]
            if not rows:
                raise _unavailable()
            for row in rows:
                if type(row.seq) is not int or not after < row.seq <= high:
                    raise _unavailable()
                digest = _validate_global(row, job_id, stream)
                reserve(row.byte_size, object_required=True)
                plan.append(("global", row, digest))
                after = row.seq
            check_budget()

    # 上一次执行迟到落盘的帧故意没有任务全局序列；按执行分组
    # 恰好补录一次。
    from .reliable_logs import ReliableLogStore, ReliableOutputScope

    reauthorize()
    cursors = data.repository("TrainingReliableOutputCursor").list(DataQuery(
        filters=(DataFilter("job_id", "eq", job_id), DataFilter("project_id", "eq", project_id)),
        ordering=(DataSort("id"),), page_size=_MAX_CURSOR_COUNT,
        select=("job_id", "project_id", "exec_handle_id", "node_uuid", "runner_kind","old_last_seq","next_sequence"),
    ))
    if cursors.total > _MAX_CURSOR_COUNT:
        raise _too_large()
    if cursors.total != len(cursors.records):
        raise _unavailable()
    group_no = 0
    scanned_new = 0
    receipt_fields = ("cursor_id", "job_id", "project_id", "sequence", "stream", "stream_offset",
                      "byte_size", "redacted_digest", "object_key", "state", "log_sequence", "history_only")
    for cursor in cursors.records:
        reauthorize()
        facts = cursor.fields
        if str(facts["job_id"]) != job_id or str(facts["project_id"]) != project_id:
            raise IDORError("日志导出可靠执行归属不匹配")
        cursor_id = str(cursor.key.id)
        filters = (DataFilter("cursor_id", "eq", cursor_id), DataFilter("job_id", "eq", job_id),
                   DataFilter("project_id", "eq", project_id), DataFilter("state", "eq", "committed"),
                   DataFilter("history_only", "eq", True))
        if stream != "all":
            filters += (DataFilter("stream", "eq", stream),)
        receipt_repo = data.repository("TrainingReliableOutputReceipt")
        group_open=False
        page_no, expected_total, seen, previous = 1, None, 0, -1
        while expected_total is None or seen < expected_total:
            check_budget()
            page = receipt_repo.list(DataQuery(
                filters=filters, ordering=(DataSort("sequence"), DataSort("id")),
                page=page_no, page_size=_EXPORT_PAGE_CHUNKS, select=receipt_fields,
            ))
            if expected_total is None:
                expected_total = page.total
                if expected_total > MAX_LOG_EXPORT_CHUNKS - object_count:
                    raise _too_large()
                if expected_total == 0:
                    break
                binding = ReliableLogStore(data, repository, dependencies).output_scope(
                    ReliableOutputScope(job_id, facts["exec_handle_id"], facts["node_uuid"], facts["runner_kind"]),
                )
                if binding.get("history_only") is not True:
                    raise IDORError("日志导出历史执行证明不匹配")
                group_open=True
                group_no += 1
                heading = f"\n[此前执行补录日志（分组 {group_no}）]\n".encode("utf-8")
                reserve(len(heading))
                plan.append(("heading", heading, None))
            if page.total < expected_total:
                raise _unavailable()
            rows = page.records[:expected_total - seen]
            if not rows:
                raise _unavailable()
            for receipt in rows:
                frame = receipt.fields
                if (str(frame["cursor_id"]) != cursor_id or str(frame["job_id"]) != job_id
                        or str(frame["project_id"]) != project_id or frame["state"] != "committed"
                        or frame["history_only"] is not True or frame["log_sequence"] != -1):
                    raise IDORError("日志导出历史回执归属不匹配")
                seq, level, size = frame["sequence"], frame["stream"], frame["byte_size"]
                if type(seq) is not int or seq <= previous:
                    raise _unavailable()
                if level not in ("stdout", "stderr") or (stream != "all" and level != stream):
                    raise IDORError("日志导出历史回执日志流不匹配")
                if type(size) is not int or size < 0:
                    raise _unavailable()
                if size > _MAX_CHUNK_SIZE:
                    raise _too_large()
                try:
                    if frame["object_key"].startswith("business-log:"):
                        from .reliable_logs import business_reference
                        if frame["object_key"]!=business_reference(project_id,job_id,facts["exec_handle_id"],seq):
                            raise ValueError("invalid business log reference")
                        key_facts=(job_id,facts["exec_handle_id"],level,frame["redacted_digest"],frame["stream_offset"])
                    else:
                        key_facts = parse_reliable_log_key(frame["object_key"])
                except ValueError as exc:
                    raise _unavailable() from exc
                expected = (job_id, facts["exec_handle_id"], level,
                            frame["redacted_digest"], frame["stream_offset"])
                if key_facts != expected:
                    raise IDORError("日志导出历史对象身份不匹配")
                reserve(size, object_required=True)
                plan.append(("receipt", frame, frame["redacted_digest"]))
                previous, seen = seq, seen + 1
            page_no += 1
        boundary=facts.get("old_last_seq")
        count=facts.get("next_sequence")
        if boundary is not None and type(count) is int and count>boundary+1:
            binding=ReliableLogStore(data,repository,dependencies).output_scope(
                ReliableOutputScope(job_id,facts["exec_handle_id"],facts["node_uuid"],facts["runner_kind"]))
            if binding.get("history_only") is not True:
                continue
            scanned_new+=count-boundary-1
            if scanned_new>MAX_LOG_EXPORT_CHUNKS:raise _too_large()
            if dependencies.business_read_export_range is None:raise _unavailable()
            for start in range(boundary+1,count,_EXPORT_PAGE_CHUNKS):
                reauthorize()
                end=min(start+_EXPORT_PAGE_CHUNKS,count)
                try:
                    rows=dependencies.business_read_export_range(job_id,facts["exec_handle_id"],start,end,stream)["items"]
                    if type(rows) is not list or len(rows)>end-start:raise ValueError("invalid export range")
                    last=start-1
                    for row in rows:
                        seq=row["seq"];body=row["body"];digest=row["digest"]
                        from .reliable_logs import business_reference
                        if (type(seq) is not int or not last<seq<end or
                                row["reference"]!=business_reference(project_id,job_id,facts["exec_handle_id"],seq)
                                or type(body) is not bytes or hashlib.sha256(body).hexdigest()!=digest
                                or row["stream"] not in ("stdout","stderr") or stream not in ("all",row["stream"])):
                            raise ValueError("invalid export historical record")
                        last=seq
                        if not group_open:
                            group_open=True;group_no+=1
                            heading=f"\n[此前执行补录日志（分组 {group_no}）]\n".encode("utf-8")
                            reserve(len(heading));plan.append(("heading",heading,None))
                        reserve(len(body),object_required=True)
                        plan.append(("business_history",row,digest))
                except TrainingCoreError:raise
                except Exception as exc:raise _unavailable() from exc

    # 全部元数据、范围与上限检查都在返回任何字节之前完成。
    # 出错或授权撤销时绝不返回成功的部分附件。
    output = bytearray()
    rendered_gap_bytes=0
    for batch_start in range(0, len(plan), _EXPORT_READ_BATCH):
        reauthorize()
        batch = plan[batch_start:batch_start + _EXPORT_READ_BATCH]
        protected = []
        if dependencies.immutable_read_many is not None:
            for kind, row, digest in batch:
                if kind == "global" and is_guarded_key(row.object_key):
                    protected.append((row.object_key, digest, row.byte_size))
                elif kind == "receipt" and not row["object_key"].startswith("business-log:"):
                    protected.append((row["object_key"], digest, row["byte_size"]))
        payloads = ()
        try:
            if protected:
                check_budget()
                payloads = dependencies.immutable_read_many(tuple(protected), min(_EXPORT_READ_BATCH_SECONDS, deadline - monotonic()))
                if type(payloads) not in (list, tuple) or len(payloads) != len(protected):
                    raise _unavailable()
                reauthorize()
            protected_index = 0
            for kind, row, digest in batch:
                check_budget()
                if kind == "heading":
                    output.extend(row)
                    continue
                gap_size=0
                gap_stream=None
                gap_offset=None
                if kind=="business_history":
                    payload=row["body"]
                    if hashlib.sha256(payload).hexdigest()!=digest:raise _unavailable()
                    if row.get("record_type")=="gap":
                        gap_size=row.get("gap_size");gap_stream=row["stream"];gap_offset=row["offset"]
                    if not gap_size:
                        output.extend(payload)
                        continue
                    size=0
                else:
                    size = row.byte_size if kind == "global" else row["byte_size"]
                guarded = (kind == "receipt" and not row["object_key"].startswith("business-log:")) or (kind == "global" and is_guarded_key(row.object_key))
                if kind=="business_history":
                    pass
                elif protected and guarded:
                    payload = payloads[protected_index]
                    protected_index += 1
                elif kind == "global":
                    if row.object_key.startswith("business-log:"):
                        if dependencies.business_read_frame is None:
                            raise _unavailable()
                        info=dependencies.business_read_frame(job_id,row.object_key)
                        payload=info.get("body")
                        if info.get("record_type")=="gap":
                            gap_size=info.get("gap_size");gap_stream=info.get("stream");gap_offset=info.get("offset")
                        if (type(payload) is not bytes or info.get("stream")!=row.level
                                or hashlib.sha256(payload).hexdigest()!=info.get("digest")):
                            raise _unavailable()
                    else:
                        payload = read_chunk(row)
                elif row["object_key"].startswith("business-log:"):
                    if dependencies.business_read_frame is None:
                        raise _unavailable()
                    payload=dependencies.business_read_frame(job_id,row["object_key"]).get("body")
                else:
                    if dependencies.immutable_read is None:
                        raise _unavailable()
                    payload = dependencies.immutable_read(row["object_key"], digest, size)
                if (type(payload) is not bytes or len(payload) != size
                        or (digest is not None and hashlib.sha256(payload).hexdigest() != digest)):
                    raise _unavailable()
                check_budget()
                if gap_size:
                    if (type(gap_size) is not int or gap_size<=0 or size!=0 or gap_stream not in ("stdout","stderr")
                            or type(gap_offset) is not int or gap_offset<0):raise _unavailable()
                    marker=f"\n[日志缺口：{gap_stream}，偏移 {gap_offset}，丢失 {gap_size} 字节]\n".encode("utf-8")
                    rendered_gap_bytes+=len(marker)
                    if total_size+rendered_gap_bytes>max_bytes:raise _too_large()
                    output.extend(marker)
                else:
                    output.extend(payload)
        except TrainingCoreError:
            raise
        except IDORError:
            raise
        except Exception as exc:
            Log.warning(f"[training-core] log export read unavailable job={job_id} error={type(exc).__name__}")
            raise _unavailable() from exc
    reauthorize()
    if backend_fence()!=fence:raise _unavailable()
    if len(output) != total_size+rendered_gap_bytes:
        raise _unavailable()
    return bytes(output)
