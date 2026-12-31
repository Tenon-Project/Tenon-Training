"""Immutable, contiguous reliable output batch claims and receipts."""
from __future__ import annotations

import base64
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Mapping

from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, DataSort, RecordKey, UpdateRecord
from src.plugin_sdk.errors import PluginConflictError

from ..exceptions import Conflict, IDORError
from .reliable_logs import ReliableFrame, ReliableGap, _EMPTY, _CURSOR_FIELDS, _hash, _stable_key, _one, business_reference

BATCH_MODEL="TrainingReliableOutputBatchReceipt"
BATCH_EVENT="training.job.reliable_batch.committed"
CLEANUP_EVENT="training.job.reliable_batch.cleanup"
GAP_EVENT="training.job.reliable_output.gap"
FIELDS=("cursor_id","first_seq","last_seq","frame_count","frame_meta","created_at")
MAX_BATCH_FRAMES=8
MAX_BATCH_BYTES=65536


def _metadata(frame,cursor,*,history_only,occurred_at):
    if isinstance(frame,ReliableGap):
        return {"sequence":frame.sequence,"stream":frame.stream,"stream_offset":frame.stream_offset,
            "record_type":"gap","gap_size":frame.gap_size,"observed_from_ms":frame.observed_from_ms,
            "observed_to_ms":frame.observed_to_ms,
            "reference":business_reference(cursor.fields["project_id"],frame.job_id,frame.exec_handle_id,frame.sequence),
            "occurred_at":occurred_at,"history_only":history_only,"state":"pending","log_sequence":None}
    return {"sequence":frame.sequence,"stream":frame.stream,"stream_offset":frame.stream_offset,
        "byte_size":len(frame.redacted),"prefix_length":frame.prefix_length,"prefix_digest":frame.prefix_digest,
        "tail_digest":frame.tail_digest,"raw_digest":frame.raw_digest,"redacted_digest":_hash(frame.redacted),
        "reference":business_reference(cursor.fields["project_id"],frame.job_id,frame.exec_handle_id,frame.sequence),
        "occurred_at":occurred_at,"history_only":history_only,"state":"pending","log_sequence":None}


def _matches(frame,cursor,meta):
    expected=_metadata(frame,cursor,history_only=meta["history_only"],occurred_at=meta["occurred_at"])
    return all(meta.get(key)==value for key,value in expected.items() if key not in {"state","log_sequence"})


def _batch_record(row):
    if row is None:return ()
    f=row.fields;meta=f["frame_meta"]
    if (type(meta) is not list or not 1<=len(meta)<=MAX_BATCH_FRAMES or f["frame_count"]!=len(meta)
            or f["last_seq"]!=f["first_seq"]+len(meta)-1
            or any(type(item) is not dict or item.get("sequence")!=f["first_seq"]+idx
                   or item.get("state") not in ("pending","committed") for idx,item in enumerate(meta))
            or len({item["state"] for item in meta})!=1):
        raise Conflict("可靠批次回执格式无效")
    return tuple(meta)


def _find(tx,cursor_id,sequence):
    return _one(tx.repository(BATCH_MODEL),(DataFilter("cursor_id","eq",cursor_id),
        DataFilter("first_seq","lte",sequence),DataFilter("last_seq","gte",sequence)),FIELDS)


def _create(tx,cursor_id,items):
    if not items:return None
    return tx.repository(BATCH_MODEL).create(CreateRecord({"cursor_id":cursor_id,
        "first_seq":items[0]["sequence"],"last_seq":items[-1]["sequence"],
        "frame_count":len(items),"frame_meta":list(items)}),
        idempotency_key=_stable_key("reliable-batch",cursor_id,items[0]["sequence"],items[-1]["sequence"],items[0]["state"]),select=FIELDS)


def _ack(cursor,job,*,status="accepted"):
    return {"status":status,"ack_global_seq":int(cursor.fields["next_sequence"])-1,
        "stdout_offset":int(cursor.fields["stdout_offset"]),"stderr_offset":int(cursor.fields["stderr_offset"]),
        "owner_user_id":int(job.fields["submitted_by_user_id"]),"project_id":str(job.fields["project_id"]),
        "terminal_final_sequence":cursor.fields.get("terminal_final_sequence"),
        "capture_incomplete":bool(cursor.fields.get("capture_incomplete"))}


def _completed(cursor):
    f=cursor.fields
    return (f.get("terminal_final_sequence") is not None
            and f.get("terminal_ack_sequence")==f["next_sequence"]-1==f["terminal_final_sequence"])


def _terminal_event(tx,cursor,event_type,key_prefix):
    """Reuse an immutable terminal intent without resetting publisher state."""
    cursor_id=str(cursor.key.id)
    job_id=str(cursor.fields["job_id"])
    project_id=str(cursor.fields["project_id"])
    key=_stable_key(key_prefix,cursor_id)
    payload={"cursor_id":cursor_id}
    repo=tx.repository("JobOutboxEvent")
    row=_one(repo,(DataFilter("idempotency_key","eq",key),),
             ("aggregate_id","project_id","event_type","payload_json","published","dead_lettered_at"))
    if row is not None:
        fields=row.fields
        if (str(fields["aggregate_id"])!=job_id or str(fields["project_id"])!=project_id
                or fields["event_type"]!=event_type or fields["payload_json"]!=payload
                or type(fields["published"]) is not bool):
            raise Conflict("可靠日志终态意图身份冲突")
        # The cursor's terminal sequence is separately frozen by seal/CAS.
        # Published or dead-lettered events are never reset or requeued here.
        if fields["published"] or fields["dead_lettered_at"] is not None:
            return None
        return str(row.key.id)
    # The durable unique idempotency key still protects concurrent creators.
    # A publisher winning the race causes the caller's existing CAS retry to
    # re-read this previously committed record rather than reset it.
    row=repo.create(CreateRecord({"aggregate_id":job_id,"project_id":project_id,"event_type":event_type,
        "payload_json":payload,"published":False}),idempotency_key=key,select=("event_type",))
    return str(row.key.id)


def enqueue_gap(tx,cursor):
    if cursor.fields.get("capture_incomplete") is not True or cursor.fields.get("terminal_final_sequence") is None:
        raise Conflict("可靠日志缺口尚未经终态证明")
    return _terminal_event(tx,cursor,GAP_EVENT,"reliable-output-gap")


def enqueue_cleanup(tx,cursor):
    if cursor.fields.get("old_last_seq") is None or not _completed(cursor):
        raise Conflict("可靠批次尚未终态确认")
    return _terminal_event(tx,cursor,CLEANUP_EVENT,"reliable-batch-cleanup")


def cleanup_batch_receipts(data,cursor_id,job_id,project_id,*,limit=200):
    """Delete only confirmed new batch metadata; old receipt history is retained."""
    with data.transaction() as tx:
        cursor=tx.repository("TrainingReliableOutputCursor").get(key=RecordKey(cursor_id),select=_CURSOR_FIELDS)
        if cursor is None:
            # Job deletion removed cursor and batch metadata in the same domain transaction.
            return {"deleted":0,"remaining":0}
        if (str(cursor.fields["job_id"])!=job_id or str(cursor.fields["project_id"])!=project_id
                or cursor.fields.get("old_last_seq") is None or not _completed(cursor)):
            raise IDORError("可靠批次清理范围未获得终态证明")
        repo=tx.repository(BATCH_MODEL)
        page=repo.list(DataQuery(filters=(DataFilter("cursor_id","eq",cursor_id),),page_size=limit,
                                 ordering=(DataSort("first_seq"),DataSort("id")),select=FIELDS))
        for row in page.records:
            meta=_batch_record(row)
            if (meta[0]["state"]!="committed" or row.fields["first_seq"]<=cursor.fields["old_last_seq"]
                    or row.fields["last_seq"]>cursor.fields["terminal_ack_sequence"]):
                raise Conflict("未确认批次不得清理")
            repo.delete(row.key)
        return {"deleted":len(page.records),"remaining":max(0,page.total-len(page.records))}



def push_committed_batch(legacy,record,inline_payloads=None):
    payload=record.payload
    if not isinstance(payload,Mapping):
        raise IDORError("可靠批次发布载荷非法")
    if set(payload)!={"cursor_id","frames"} or type(payload["frames"]) is not list:
        raise IDORError("可靠批次发布载荷非法")
    cursor=legacy.data.repository("TrainingReliableOutputCursor").get(key=RecordKey(str(payload["cursor_id"])),select=_CURSOR_FIELDS)
    job=legacy.data.repository("TrainingJob").get(key=RecordKey(str(record.aggregate_id)),
        select=("project_id","submitted_by_user_id","runner_exec_handle","assigned_node_uuids_json","runner_kind"))
    if (cursor is None or job is None or str(cursor.fields["job_id"])!=str(record.aggregate_id)
            or str(cursor.fields["project_id"])!=str(record.project_id) or str(job.fields["project_id"])!=str(record.project_id)):
        raise IDORError("可靠批次发布归属不匹配")
    c=cursor.fields
    if (job.fields["runner_exec_handle"]!=c["exec_handle_id"] or job.fields["runner_kind"]!=c["runner_kind"]
            or tuple(str(x) for x in job.fields["assigned_node_uuids_json"] or ())!=(c["node_uuid"],)):
        return
    frames=payload["frames"]
    if not 1<=len(frames)<=MAX_BATCH_FRAMES:
        raise Conflict("可靠批次发布大小非法")
    for idx,item in enumerate(frames):
        if (type(item) is not dict or item.get("state")!="committed" or item.get("history_only") is not False
                or type(item.get("sequence")) is not int or not c["old_last_seq"]<item["sequence"]<c["next_sequence"]
                or idx and item["sequence"]!=frames[idx-1]["sequence"]+1
                or item.get("stream") not in ("stdout","stderr") or type(item.get("log_sequence")) is not int
                or item["log_sequence"]<0
                or item.get("reference")!=business_reference(c["project_id"],c["job_id"],c["exec_handle_id"],item["sequence"])):
            raise IDORError("可靠批次发布元数据非法")
        if item.get("record_type")=="gap":
            if (len(frames)!=1 or type(item.get("gap_size")) is not int or not 0<item["gap_size"]<=2**53-1
                    or type(item.get("stream_offset")) is not int or not 0<=item["stream_offset"]<2**53-1
                    or item["stream_offset"]+item["gap_size"]>c[f'{item["stream"]}_offset']
                    or type(item.get("observed_from_ms")) is not int or type(item.get("observed_to_ms")) is not int
                    or not 0<item["observed_from_ms"]<=item["observed_to_ms"]<=253402300799999):
                raise IDORError("可靠缺口发布元数据非法")
            if legacy.deps.push_reliable_log is not None:
                legacy.deps.push_reliable_log(str(c["job_id"]),int(job.fields["submitted_by_user_id"]),item["stream"],
                    item["stream_offset"],b"",item["log_sequence"],c["exec_handle_id"],item["sequence"],
                    gap_size=item["gap_size"])
            continue
        if type(item.get("byte_size")) is not int or not 0<item["byte_size"]<=8192:
            raise IDORError("可靠正文发布元数据非法")
        raw=(inline_payloads or {}).get(str(item["sequence"]))
        if type(raw) is not bytes or len(raw)!=item["byte_size"] or _hash(raw)!=item["redacted_digest"]:
            if legacy.deps.business_read_frame is None:raise Conflict("业务批次日志读取不可用")
            info=legacy.deps.business_read_frame(str(c["job_id"]),item["reference"])
            raw=info.get("body")
        if type(raw) is not bytes or len(raw)!=item["byte_size"] or _hash(raw)!=item["redacted_digest"]:
            raise Conflict("可靠批次日志摘要非法")
        if legacy.deps.push_reliable_log:
            legacy.deps.push_reliable_log(str(c["job_id"]),int(job.fields["submitted_by_user_id"]),item["stream"],
                item["stream_offset"],raw,item["log_sequence"],c["exec_handle_id"],item["sequence"])
        else:
            legacy.deps.push_log(str(c["job_id"]),int(job.fields["submitted_by_user_id"]),item["stream"],
                item["stream_offset"],raw,item["log_sequence"])
    legacy.deps.enqueue_observability(str(c["job_id"]),"runner.log_chunk")

class ReliableBatchStore:
    def __init__(self,legacy):
        self.legacy=legacy;self.data=legacy.data;self.deps=legacy.deps;self.logs=legacy.logs

    @staticmethod
    def _validate(frames):
        if not 1<=len(frames)<=MAX_BATCH_FRAMES or any(type(frame) not in (ReliableFrame,ReliableGap) for frame in frames):
            raise Conflict("可靠批次帧数无效")
        first=frames[0]
        if any(isinstance(f,ReliableGap) for f in frames) and len(frames)!=1:
            raise Conflict("可靠日志缺口必须独立提交")
        if sum(len(f.redacted) for f in frames)>MAX_BATCH_BYTES:
            raise Conflict("可靠批次大小无效")
        for idx,f in enumerate(frames):
            if ((f.job_id,f.exec_handle_id,f.node_uuid,f.runner_kind)!=(first.job_id,first.exec_handle_id,first.node_uuid,first.runner_kind)
                    or f.sequence!=first.sequence+idx):
                raise Conflict("可靠批次身份或序号不连续")

    def _verify_replayed(self,tx,cursor,frame):
        cid=str(cursor.key.id)
        legacy=(self.legacy._receipt(tx,cursor,frame) if not isinstance(frame,ReliableGap) else
            _one(tx.repository("TrainingReliableOutputReceipt"),(DataFilter("cursor_id","eq",cid),
                DataFilter("sequence","eq",frame.sequence)),("state",)))
        if isinstance(frame,ReliableGap) and legacy is not None:
            raise Conflict("缺口不能替换旧正式日志帧")
        if legacy is not None:
            if legacy.fields["state"]!="committed":raise Conflict("前缀帧尚未提交")
            return
        row=_find(tx,cid,frame.sequence)
        if row is None:
            # 已有双方终态确认后只返回历史累计ACK，不重建正文或回执。
            if (cursor.fields.get("old_last_seq") is not None and frame.sequence>cursor.fields["old_last_seq"]
                    and _completed(cursor)):
                return "sealed"
            raise Conflict("可靠批次缺少已确认前缀")
        meta=_batch_record(row)[frame.sequence-row.fields["first_seq"]]
        if meta["state"]!="committed" or not _matches(frame,cursor,meta):
            raise Conflict("同一签名批次重放内容不一致")

    @staticmethod
    def _advance(shadow,frame,legacy):
        legacy._expected(SimpleNamespace(fields=shadow),frame)
        shadow["next_sequence"]=frame.sequence+1
        if isinstance(frame,ReliableGap):
            end=frame.stream_offset+frame.gap_size
            shadow[f"{frame.stream}_offset"]=end
            shadow[f"{frame.stream}_gap_end_offset"]=end
            shadow[f"{frame.stream}_tail_digest"]=_EMPTY
            shadow[f"{frame.stream}_diagnostic_tail"]=""
            shadow["capture_incomplete"]=True
            return
        shadow[f"{frame.stream}_offset"]=frame.stream_offset+len(frame.redacted)
        shadow[f"{frame.stream}_tail_digest"]=frame.tail_digest
        field=f"{frame.stream}_diagnostic_tail"
        old=base64.b64decode(shadow.get(field) or "",validate=True)
        if len(old)>2048:raise Conflict("可靠诊断尾超限")
        shadow[field]=base64.b64encode((old+frame.redacted)[-2048:]).decode("ascii")

    def claim(self,frames):
        first=frames[0]
        with self.data.transaction() as tx:
            job=self.legacy._job(tx,first,allow_historical=True)
            cursor=self.legacy._cursor(tx,first,job,create=False)
            next_seq=int(cursor.fields["next_sequence"])
            sealed=False
            for frame in frames:
                if frame.sequence>=next_seq:break
                sealed=self._verify_replayed(tx,cursor,frame)=="sealed" or sealed
            rest=tuple(f for f in frames if f.sequence>=next_seq)
            if not rest:return None,(),_ack(cursor,job,status="sealed" if sealed else "duplicate")
            if rest[0].sequence!=next_seq:raise Conflict("可靠批次全球序号不连续")
            # 未确认旧单帧在同一事务中转为批次认领；原始S3不自动删除。
            if isinstance(rest[0],ReliableGap):
                pending=_one(tx.repository("TrainingReliableOutputReceipt"),
                    (DataFilter("cursor_id","eq",str(cursor.key.id)),DataFilter("sequence","eq",next_seq)),("state",))
                if pending is not None:raise Conflict("缺口不能替换已认领正文")
            else:
                pending=self.legacy._receipt(tx,cursor,rest[0])
            original_stamp=None
            if pending is not None:
                if cursor.fields.get("old_last_seq") is not None or pending.fields["state"]!="pending":
                    raise Conflict("旧未提交回执越过批次切换边界")
                receipts=tx.repository("TrainingReliableOutputReceipt")
                stamp_row=receipts.get(key=pending.key,select=("created_at",))
                original_stamp=str(stamp_row.fields["created_at"])
                receipts.delete(pending.key,expected_version=pending.version)
            fields={"next_sequence":next_seq}
            if cursor.fields.get("old_last_seq") is None:
                fields.update(old_last_seq=next_seq-1,metric_next_sequence=next_seq,
                    stdout_diagnostic_tail=base64.b64encode(base64.b64decode(
                        cursor.fields.get("stdout_metric_tail") or "",validate=True)[-2048:]).decode("ascii"))
            cursor=tx.repository("TrainingReliableOutputCursor").update(cursor.key,UpdateRecord(fields),
                expected_version=cursor.version,select=_CURSOR_FIELDS)
            shadow=dict(cursor.fields)
            for frame in rest:self._advance(shadow,frame,self.legacy)
            cid=str(cursor.key.id)
            row=_find(tx,cid,next_seq)
            if row is None:
                stamp=datetime.now(timezone.utc).isoformat()
                meta=tuple(_metadata(frame,cursor,history_only=not self.legacy._current(job,frame),
                           occurred_at=original_stamp if idx==0 and original_stamp else stamp)
                           for idx,frame in enumerate(rest))
                row=_create(tx,cid,meta)
            else:
                meta=_batch_record(row)
                if meta[0]["state"]!="pending" or row.fields["first_seq"]!=next_seq:
                    raise Conflict("可靠批次认领状态无效")
                # One outstanding bounded batch per execution. New frames after an
                # existing partial batch wait until that persistent suffix is resolved.
                rest=rest[:len(meta)]
                if any(not _matches(frame,cursor,item) for frame,item in zip(rest,meta)):
                    raise Conflict("可靠批次重传内容不一致")
            return str(row.key.id),rest,_ack(cursor,job,status="partial")

    def finalize(self,claim_id,frames):
        first=frames[0]
        with self.data.transaction() as tx:
            job=self.legacy._job(tx,first,allow_historical=True)
            cursor=self.legacy._cursor(tx,first,job,create=False)
            if first.sequence!=cursor.fields["next_sequence"]:
                raise PluginConflictError("可靠批次游标已改变")
            repo=tx.repository(BATCH_MODEL);row=repo.get(key=RecordKey(claim_id),select=FIELDS)
            meta=_batch_record(row)
            if (row is None or str(row.fields["cursor_id"])!=str(cursor.key.id) or not meta
                    or meta[0]["state"]!="pending" or len(frames)>len(meta)
                    or any(not _matches(f,cursor,m) for f,m in zip(frames,meta))):
                raise Conflict("可靠批次持久确认范围无效")
            shadow=dict(cursor.fields);committed=[];push=[]
            history=not self.legacy._current(job,first)
            if not history:
                # Fence a concurrent reassignment before constructing active
                # global sequence indices. Late sealed attempts remain history.
                updated_job=tx.repository("TrainingJob").update(job.key,
                    UpdateRecord({"runner_exec_handle":first.exec_handle_id}),expected_version=job.version,
                    select=("runner_exec_handle",))
                from ..repositories.dispatch_ledger import record_advance
                record_advance(tx,job_id=first.job_id,handle=first.exec_handle_id,previous=job.version,
                    updated=updated_job.version,source="reliable-batch-index")
                from .log_ingest_v3 import _line_count
                indices=self.logs.ingest_reliable_batch_indices(tx,job_id=first.job_id,
                    items=tuple((m["reference"],m.get("byte_size",0),_line_count(frame.redacted),m["stream"])
                                for frame,m in zip(frames,meta)))
            else:indices=(-1,)*len(frames)
            for frame,m,log_sequence in zip(frames,meta,indices):
                self._advance(shadow,frame,self.legacy)
                item={**m,"state":"committed","history_only":history or m["history_only"],"log_sequence":log_sequence}
                committed.append(item)
                if not history:push.append(item)
            # Delete immutable pending record and replace by precisely committed
            # prefix + original pending suffix under the same cursor CAS transaction.
            repo.delete(row.key);_create(tx,str(cursor.key.id),tuple(committed))
            remainder=meta[len(frames):]
            _create(tx,str(cursor.key.id),remainder)
            changed={field:shadow[field] for field in ("next_sequence","stdout_offset","stderr_offset",
                "stdout_tail_digest","stderr_tail_digest","stdout_diagnostic_tail","stderr_diagnostic_tail",
                "stdout_gap_end_offset","stderr_gap_end_offset","capture_incomplete") if field in shadow}
            cursor=tx.repository("TrainingReliableOutputCursor").update(cursor.key,UpdateRecord(changed),
                expected_version=cursor.version,select=_CURSOR_FIELDS)
            event_id=None
            if push:
                event=tx.repository("JobOutboxEvent").create(CreateRecord({"aggregate_id":first.job_id,
                    "project_id":str(job.fields["project_id"]),"event_type":BATCH_EVENT,
                    "payload_json":{"cursor_id":str(cursor.key.id),"frames":push},"published":False}),
                    idempotency_key=_stable_key("reliable-batch-push",str(cursor.key.id),first.sequence,frames[-1].sequence),
                    select=("event_type",))
                event_id=str(event.key.id)
            if _completed(cursor):enqueue_cleanup(tx,cursor)
            return _ack(cursor,job),event_id,str(cursor.key.id)

    def store(self,frames):
        self._validate(frames)
        for _ in range(3):
            try:
                claim_id,rest,ack=self.claim(frames)
                if claim_id is None:return ack
                if self.deps.business_commit_batch is None:raise Conflict("业务批次日志存储不可用")
                result=self.deps.business_commit_batch(claim_id,tuple(f.redacted for f in rest))
                if type(result) is not list or len(result)!=len(rest):raise Conflict("业务批次确认格式无效")
                prefix=[]
                for item,frame in zip(result,rest):
                    if (not isinstance(item,Mapping) or item.get("status") not in ("accepted","duplicate","staged")
                            or item.get("event_id")!=business_reference(ack.get("project_id",""),frame.job_id,frame.exec_handle_id,frame.sequence).removeprefix("business-log:")):
                        break
                    prefix.append(frame)
                if not prefix:return ack
                final,event_id,cursor_id=self.finalize(claim_id,tuple(prefix))
                if self.deps.enqueue_metric_reconcile is not None:
                    try:self.deps.enqueue_metric_reconcile(cursor_id)
                    except Exception:pass  # periodic durable cursor scan is independent of ACK
                if final["ack_global_seq"]<frames[-1].sequence:final["status"]="partial"
                if event_id and (self.deps.publish_reliable_event_inline or self.deps.publish_reliable_event):
                    try:
                        if self.deps.publish_reliable_event_inline:
                            # Payloads keyed by stable reference inside persisted event, see worker.
                            self.deps.publish_reliable_event_inline(event_id,{str(f.sequence):f.redacted for f in prefix})
                        else:self.deps.publish_reliable_event(event_id)
                    except Exception:
                        from src.plugin_sdk import Log
                        Log.warning("reliable batch push deferred")
                return final
            except PluginConflictError:
                continue
        raise Conflict("可靠批次并发冲突")
