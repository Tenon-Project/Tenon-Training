"""Authenticated, durable formal process log frames. No polling or raw browser push."""
from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import dataclass
from typing import Mapping

from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, RecordKey, UpdateRecord
from src.plugin_sdk.errors import PluginConflictError
from src.plugin_sdk.runtime import get_node_action_origin

from ..exceptions import Conflict, IDORError, NotFound, ValidationError
from ..reliable_log_keys import reliable_log_key
from ._auth import _current_caller_plugin_id, caller_required

FRAME_MAX_BYTES = 8192
OVERLAP_BYTES = 65536
METRIC_TAIL_BYTES = 65536
LOG_FRAME_EVENT = 'training.job.reliable_log.committed'
_HASH = re.compile(r'[0-9a-f]{64}')
_HANDLE = re.compile(r'[A-Za-z0-9_-]{1,128}')
_EMPTY = hashlib.sha256(b'').hexdigest()
_CURSOR_FIELDS = ('project_id','job_id','exec_handle_id','node_uuid','runner_kind','next_sequence',
                  'stdout_offset','stderr_offset','stdout_tail_digest','stderr_tail_digest',
                  'stdout_metric_tail','stdout_metric_discard','stderr_diagnostic_tail','terminal_final_sequence','terminal_ack_sequence','capture_incomplete')
_RECEIPT_FIELDS = ('cursor_id','project_id','job_id','sequence','stream','stream_offset',
                   'byte_size','prefix_length','prefix_digest','tail_digest','raw_digest',
                   'redacted_digest','object_key','state','log_sequence','history_only')


def _hash(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _stable_key(prefix, *parts):
    return prefix+':'+_hash('\0'.join(map(str,parts)).encode())


def _int(value, field, *, max_value=2**63-1):
    if type(value) is not int or not 0 <= value <= max_value:
        raise ValidationError(f'{field} 非法')
    return value


def _digest(value, field):
    if type(value) is not str or _HASH.fullmatch(value) is None:
        raise ValidationError(f'{field} 非法')
    return value


def _one(repo, filters, fields):
    page=repo.list(DataQuery(filters=tuple(filters),select=fields,page_size=1))
    if page.total>1:
        raise Conflict('可靠输出身份不唯一')
    return page.records[0] if page.records else None


@dataclass(frozen=True, slots=True)
class ReliableFrame:
    job_id: str
    exec_handle_id: str
    node_uuid: str
    runner_kind: str
    sequence: int
    stream: str
    stream_offset: int
    prefix_length: int
    prefix_digest: str
    tail_digest: str
    raw_digest: str
    redacted: bytes

    @classmethod
    def parse(cls, job_id, exec_handle_id, node_uuid, runner_kind, *, sequence,
              stream, stream_offset, prefix_length, prefix_digest, tail_digest,
              raw_digest, data_base64):
        if type(job_id) is not str or not job_id or len(job_id)>64 or _HANDLE.fullmatch(job_id) is None:
            raise ValidationError('任务 ID 非法')
        if type(exec_handle_id) is not str or _HANDLE.fullmatch(exec_handle_id) is None:
            raise ValidationError('执行句柄非法')
        if type(node_uuid) is not str or not node_uuid or len(node_uuid)>128:
            raise ValidationError('节点身份非法')
        if runner_kind not in ('venv','docker') or stream not in ('stdout','stderr'):
            raise ValidationError('Runner 或输出流非法')
        try:
            if type(data_base64) is not str or len(data_base64)>4*((FRAME_MAX_BYTES+2)//3):
                raise ValueError
            data=base64.b64decode(data_base64.encode('ascii'),validate=True)
        except (ValueError,TypeError,UnicodeError) as exc:
            raise ValidationError('日志帧编码非法') from exc
        if not 0 < len(data) <= FRAME_MAX_BYTES:
            raise ValidationError('日志帧为空或超过大小限制')
        offset=_int(stream_offset,'stream_offset')
        if offset>2**63-1-len(data):
            raise ValidationError('日志字节游标溢出')
        return cls(job_id,exec_handle_id,node_uuid,runner_kind,_int(sequence,'sequence',max_value=2**63-2),
                   stream,offset,_int(prefix_length,'prefix_length',max_value=OVERLAP_BYTES),
                   _digest(prefix_digest,'prefix_digest'),_digest(tail_digest,'tail_digest'),
                   _digest(raw_digest,'raw_digest'),data)

    @property
    def object_key(self):
        return reliable_log_key(self.job_id,self.exec_handle_id,self.stream,_hash(self.redacted),self.stream_offset)

    def receipt_fields(self, cursor):
        return {'cursor_id':str(cursor.key.id),'project_id':str(cursor.fields['project_id']),
                'job_id':self.job_id,'sequence':self.sequence,'stream':self.stream,
                'stream_offset':self.stream_offset,'byte_size':len(self.redacted),
                'prefix_length':self.prefix_length,'prefix_digest':self.prefix_digest,
                'tail_digest':self.tail_digest,'raw_digest':self.raw_digest,
                'redacted_digest':_hash(self.redacted),'object_key':self.object_key}


class ReliableLogStore:
    """Receipt before external storage, cursor+log chunk+receipt transaction.

    The storage port is called *outside* data.transaction. A pending receipt
    makes the exact content-addressed object discoverable for a safe replay
    after a process failure. No ACK is issued until the atomic final commit.
    """
    def __init__(self,data,log_repository,dependencies):
        self.data=data
        self.logs=log_repository
        self.deps=dependencies

    @staticmethod
    def _current(job,frame):
        facts=job.fields
        return (facts['runner_kind']==frame.runner_kind and str(facts['runner_exec_handle'] or '')==frame.exec_handle_id
                and tuple(str(x) for x in (facts['assigned_node_uuids_json'] or []))==(frame.node_uuid,))

    @classmethod
    def _job(cls,tx,frame,*,allow_historical=False):
        job=tx.repository('TrainingJob').get(key=RecordKey(frame.job_id),select=(
            'project_id','experiment_id','submitted_by_user_id','runner_kind','runner_exec_handle','assigned_node_uuids_json','state'))
        if job is None:
            raise NotFound('训练任务不存在')
        if cls._current(job,frame):
            return job
        if not allow_historical:
            raise IDORError('日志帧与已绑定单节点执行身份不匹配')
        # Historical traffic requires an exact *existing sealed* cursor and a
        # durable terminal attempt binding, never a guessed current assignment.
        try:
            cursor=cls._cursor(tx,frame,job,create=False)
        except Conflict as exc:
            raise IDORError('旧执行日志缺少与任务所属节点匹配的可靠游标') from exc
        if cursor.fields.get('terminal_final_sequence') is None:
            raise IDORError('旧执行日志尚未获得可靠终态证明')
        project,experiment=str(job.fields['project_id']),str(job.fields['experiment_id'])
        attempt=_one(tx.repository('TrainingJobAttempt'),(
            DataFilter('job_id','eq',frame.job_id),DataFilter('project_id','eq',project),
            DataFilter('experiment_id','eq',experiment),DataFilter('runner_exec_handle','eq',frame.exec_handle_id),
            DataFilter('runner_kind','eq',frame.runner_kind)),('job_id','project_id','experiment_id','runner_exec_handle',
            'runner_kind','assigned_node_uuids_json','state'))
        if (attempt is None or str(attempt.fields['job_id'])!=frame.job_id
                or str(attempt.fields['project_id'])!=project or str(attempt.fields['experiment_id'])!=experiment
                or attempt.fields['runner_exec_handle']!=frame.exec_handle_id or attempt.fields['runner_kind']!=frame.runner_kind
                or tuple(str(x) for x in attempt.fields['assigned_node_uuids_json'] or ())!=(frame.node_uuid,)
                or attempt.fields['state'] not in ('completed','failed','cancelled','preempted')):
            raise IDORError('旧执行日志与真实终态任务尝试不匹配')
        return job

    @staticmethod
    def _cursor(tx,frame,job,*,create):
        repo=tx.repository('TrainingReliableOutputCursor')
        row=_one(repo,(DataFilter('job_id','eq',frame.job_id),DataFilter('exec_handle_id','eq',frame.exec_handle_id),
                  DataFilter('node_uuid','eq',frame.node_uuid)),_CURSOR_FIELDS)
        if row is None:
            if not create:
                raise Conflict('日志帧缺少持久游标')
            # One-time shared job version fence: destructive project/experiment
            # transactions read job versions before checking for cursors and
            # delete by that version. Neither side can orphan a first cursor.
            updated_job=tx.repository('TrainingJob').update(job.key,
                UpdateRecord({'runner_exec_handle':frame.exec_handle_id}),
                expected_version=job.version,select=('runner_exec_handle',))
            from ..repositories.dispatch_ledger import record_advance
            record_advance(tx,job_id=frame.job_id,handle=frame.exec_handle_id,previous=job.version,updated=updated_job.version,source='reliable-open')
            row=repo.create(CreateRecord({
                'project_id':str(job.fields['project_id']),'job_id':frame.job_id,'exec_handle_id':frame.exec_handle_id,
                'node_uuid':frame.node_uuid,'runner_kind':frame.runner_kind,'next_sequence':0,
                'stdout_offset':0,'stderr_offset':0,'stdout_tail_digest':_EMPTY,'stderr_tail_digest':_EMPTY,
                'stdout_metric_tail':'','stdout_metric_discard':False,'stderr_diagnostic_tail':'',
                'terminal_final_sequence':None,'terminal_ack_sequence':None,'capture_incomplete':False,
            }),idempotency_key=_stable_key('reliable-output',frame.job_id,frame.exec_handle_id,frame.node_uuid),
                select=_CURSOR_FIELDS)
        if (str(row.fields['project_id'])!=str(job.fields['project_id']) or str(row.fields['job_id'])!=frame.job_id
                or row.fields['exec_handle_id']!=frame.exec_handle_id or row.fields['node_uuid']!=frame.node_uuid
                or row.fields['runner_kind']!=frame.runner_kind):
            raise IDORError('日志游标归属不匹配')
        return row

    @staticmethod
    def _receipt(tx,cursor,frame):
        repo=tx.repository('TrainingReliableOutputReceipt')
        row=_one(repo,(DataFilter('cursor_id','eq',str(cursor.key.id)),
                       DataFilter('sequence','eq',frame.sequence)),_RECEIPT_FIELDS)
        if row is not None:
            expected=frame.receipt_fields(cursor)
            for key in expected:
                actual=row.fields.get(key)
                if key in ('cursor_id','project_id','job_id'):
                    actual=str(actual)
                if actual!=expected[key]:
                    raise Conflict('同一签名日志帧重放内容不一致')
        return row

    @staticmethod
    def _expected(cursor,frame):
        facts=cursor.fields
        final=facts.get('terminal_final_sequence')
        if final is not None and frame.sequence>final:
            raise Conflict('日志帧超出已确认终态采集序号')
        if frame.sequence!=facts['next_sequence']:
            raise Conflict('日志帧全局序号未连续')
        if (frame.stream_offset!=facts[f'{frame.stream}_offset']
                or frame.prefix_length!=min(frame.stream_offset,OVERLAP_BYTES)
                or frame.prefix_digest!=facts[f'{frame.stream}_tail_digest']):
            raise Conflict('日志流偏移或脱敏重叠前缀不连续')

    @staticmethod
    def _ack(row,cursor,job):
        if row.fields['state']!='committed' or row.fields['log_sequence'] is None:
            raise Conflict('日志帧尚未完成持久化')
        return {'ack_global_seq':int(cursor.fields['next_sequence'])-1,
                'stdout_offset':int(cursor.fields['stdout_offset']),
                'stderr_offset':int(cursor.fields['stderr_offset']),
                'log_sequence':int(row.fields['log_sequence']),
                'receipt_id':str(row.key.id), 'owner_user_id':int(job.fields['submitted_by_user_id']),
                'terminal_final_sequence':cursor.fields.get('terminal_final_sequence'),
                'capture_incomplete':bool(cursor.fields.get('capture_incomplete'))}

    def claim(self,frame):
        with self.data.transaction() as tx:
            job=self._job(tx,frame,allow_historical=True)
            cursor=self._cursor(tx,frame,job,create=False)
            receipt=self._receipt(tx,cursor,frame)
            if receipt is not None and receipt.fields['state']=='committed':
                return self._ack(receipt,cursor,job)
            self._expected(cursor,frame)
            # Serialize the claim against another frame for this cursor.
            tx.repository('TrainingReliableOutputCursor').update(cursor.key,
                UpdateRecord({'next_sequence':cursor.fields['next_sequence']}),
                expected_version=cursor.version,select=('next_sequence',))
            if receipt is None:
                from .log_ingest_v3 import encode_hot_log_text
                tx.repository('TrainingReliableOutputReceipt').create(
                    CreateRecord({**frame.receipt_fields(cursor),'state':'pending','log_sequence':None,
                                  'history_only':False,'content_text':encode_hot_log_text(frame.redacted)}),
                    idempotency_key=_stable_key('reliable-receipt',str(cursor.key.id),frame.sequence),
                    select=('state',))
            return None

    @staticmethod
    def _metrics_and_tail(cursor, frame):
        from .log_ingest_v3 import _metrics
        from .framework_log_metrics import parse_framework_metrics
        if frame.stream != 'stdout':
            previous=base64.b64decode(cursor.fields.get('stderr_diagnostic_tail') or '',validate=True)
            if len(previous)>2048:
                raise Conflict('日志诊断尾部超出限制')
            return (), (), {'stderr_diagnostic_tail':base64.b64encode((previous+frame.redacted)[-2048:]).decode('ascii')}
        old = base64.b64decode(cursor.fields.get('stdout_metric_tail') or '', validate=True)
        if len(old) > min(frame.stream_offset, METRIC_TAIL_BYTES):
            raise Conflict('日志指标尾部超出限制')
        window = old + frame.redacted
        start_offset = frame.stream_offset - len(old)
        # The persisted bounded window contains *only redacted bytes*. A
        # framework record can begin before this frame (e.g. an SB3 table or
        # Ultralytics CR progress row); accept only records completed in this
        # frame, never infer a missing header/step or join another execution.
        framework = (tuple(observed.draft for observed in parse_framework_metrics(
            window, start_offset=start_offset) if observed.anchor > frame.stream_offset)
            if b"\n" in frame.redacted or b"\r" in frame.redacted else ())
        # Generic JSON metrics retain their original complete-LF-line semantics.
        # A window beginning inside a truncated long line must not make a
        # suffix look like a new valid metric line.
        prior_tail = old.rsplit(b'\n', 1)[-1]
        generic = prior_tail + frame.redacted
        discard = bool(cursor.fields.get('stdout_metric_discard'))
        if discard:
            _, newline, generic = generic.partition(b'\n')
            if not newline:
                generic = b''
            else:
                discard = False
        complete, newline, trailing = generic.rpartition(b'\n')
        metrics = _metrics(complete + newline, {}) if newline else ()
        if len(trailing) > METRIC_TAIL_BYTES:
            discard = True
        return metrics, framework, {
            'stdout_metric_tail': base64.b64encode(window[-METRIC_TAIL_BYTES:]).decode('ascii'),
            'stdout_metric_discard': discard,
        }

    def finalize(self,frame):
        from .log_ingest_v3 import _line_count
        with self.data.transaction() as tx:
            job=self._job(tx,frame,allow_historical=True)
            cursor=self._cursor(tx,frame,job,create=False)
            receipt=self._receipt(tx,cursor,frame)
            if receipt is None:
                raise Conflict('日志帧没有持久写入凭证')
            if receipt.fields['state']=='committed':
                return self._ack(receipt,cursor,job)
            self._expected(cursor,frame)
            metrics,framework,tail=self._metrics_and_tail(cursor,frame)
            historical=not self._current(job,frame)
            if historical:
                # No global job-log sequence, current metrics or live event for
                # a late prior attempt. The exact committed receipt itself is
                # the authorized attempt-scoped history source.
                log_sequence=-1
            else:
                if metrics or framework:
                    updated_job=tx.repository('TrainingJob').update(job.key,UpdateRecord({'runner_exec_handle':frame.exec_handle_id}),
                        expected_version=job.version,select=('runner_exec_handle',))
                    from ..repositories.dispatch_ledger import record_advance
                    record_advance(tx,job_id=frame.job_id,handle=frame.exec_handle_id,previous=job.version,updated=updated_job.version,source='reliable-metrics')
                from .log_ingest_v3 import encode_hot_log_text
                result=self.logs.ingest_in_transaction(tx,job_id=frame.job_id,object_key=frame.object_key,
                    byte_size=len(frame.redacted),lines_count=_line_count(frame.redacted),level=frame.stream,
                    metrics=metrics,content_text=encode_hot_log_text(frame.redacted))
                framework_count=self.logs.record_framework_metrics_in_transaction(tx,frame.job_id,frame.exec_handle_id,framework)
                telemetry_metrics_created=int(result.metrics_created or 0)+int(framework_count or 0)
                log_sequence=result.seq
            receipt=tx.repository('TrainingReliableOutputReceipt').update(receipt.key,
                UpdateRecord({'state':'committed','log_sequence':log_sequence,'history_only':historical}),
                expected_version=receipt.version,select=_RECEIPT_FIELDS)
            cursor=tx.repository('TrainingReliableOutputCursor').update(cursor.key,
                UpdateRecord({'next_sequence':frame.sequence+1,
                              f'{frame.stream}_offset':frame.stream_offset+len(frame.redacted),
                              f'{frame.stream}_tail_digest':frame.tail_digest,**tail}),
                expected_version=cursor.version,select=_CURSOR_FIELDS)
            if historical:
                return self._ack(receipt,cursor,job)
            event=tx.repository('JobOutboxEvent').create(CreateRecord({
                'aggregate_id':frame.job_id,'project_id':str(job.fields['project_id']),
                'event_type':LOG_FRAME_EVENT,'payload_json':{'receipt_id':str(receipt.key.id)},
                'published':False,
            }),idempotency_key=_stable_key('reliable-log-push',str(receipt.key.id)),select=('event_type',))
            return {
                **self._ack(receipt,cursor,job),
                'push_event_id':str(event.key.id),
                'telemetry_metrics_created':telemetry_metrics_created,
                'telemetry_owner_user_id':int(job.fields.get('submitted_by_user_id') or 0),
            }

    def store(self,frame):
        acknowledgement=None
        for _ in range(3):
            try:
                acknowledgement=self.claim(frame);break
            except PluginConflictError:
                continue
        else:
            raise Conflict('日志帧保留记录并发冲突')
        if acknowledgement is not None:
            # Committed duplicate is only an ACK replay. Never re-push output
            # after an authenticated terminal capture can be purged.
            return acknowledgement
        # Competing pending workers may attempt the same write. The dedicated
        # guarded bucket's immutable conditional PUT and persistent tombstone
        # fence prevent a delayed writer from resurrecting purged log bytes.
        digest = _hash(frame.redacted)
        if self.deps.immutable_write is None or self.deps.immutable_read is None:
            raise Conflict('可靠日志保护存储不可用')
        result = self.deps.immutable_write(frame.object_key,frame.redacted,digest)
        if (not isinstance(result,Mapping) or result.get('status') not in ('committed','exists_same')
                or result.get('size_bytes')!=len(frame.redacted) or result.get('sha256')!=digest):
            raise Conflict('可靠日志对象未获得不可变写入凭证')
        confirmed = self.deps.immutable_read(frame.object_key,digest,len(frame.redacted))
        if type(confirmed) is not bytes or len(confirmed)!=len(frame.redacted) or _hash(confirmed)!=digest:
            raise Conflict('日志对象尚未通过写后校验')
        for _ in range(3):
            try:
                acknowledgement=self.finalize(frame);break
            except PluginConflictError:
                continue
        else:
            raise Conflict('日志帧持久化并发冲突')
        # The durable receipt outbox is the sole SSE publisher. Its immediate
        # claim accelerates realtime delivery; the worker retries independently.
        # No bare push is permitted after commit, including concurrent replay.
        event_id = acknowledgement.pop('push_event_id',None)
        telemetry_metrics_created = int(acknowledgement.pop('telemetry_metrics_created', 0) or 0)
        telemetry_owner_user_id = int(acknowledgement.pop('telemetry_owner_user_id', 0) or 0)
        if event_id is not None and (self.deps.publish_reliable_event_inline is not None or self.deps.publish_reliable_event is not None):
            receipt_id = str(acknowledgement.get('receipt_id') or '')
            inline_payloads = {receipt_id: confirmed} if receipt_id else None
            try:
                if self.deps.publish_reliable_event_inline is not None:
                    self.deps.publish_reliable_event_inline(event_id, inline_payloads)
                else:
                    self.deps.publish_reliable_event(event_id)
            except Exception:
                from src.plugin_sdk import Log
                Log.warning('[training-core] reliable log outbox push deferred')
        if telemetry_metrics_created > 0:
            try:
                from .job_telemetry_stream import publish_job_telemetry_update
                publish_job_telemetry_update(
                    frame.job_id,
                    owner_user_id=telemetry_owner_user_id,
                    kind='job_metric',
                )
            except Exception:
                pass
        return acknowledgement

    def output_scope(self,scope):
        with self.data.transaction() as tx:
            job=self._job(tx,scope,allow_historical=True)
            cursor=self._cursor(tx,scope,job,create=False)
            return {'job_id':scope.job_id,'exec_handle_id':scope.exec_handle_id,'node_uuid':scope.node_uuid,
                    'runner_kind':scope.runner_kind,'owner_user_id':int(job.fields['submitted_by_user_id']),
                    'terminal_final_sequence':cursor.fields.get('terminal_final_sequence'),
                    'history_only':not self._current(job,scope)}

    def existing_open_scope(self,scope,*,actor_user_id,project_id,project_ids=()):
        """Read-only recovery proof; never create or reopen a cursor."""
        with self.data.transaction() as tx:
            job=self._job(tx,scope)
            if (job.fields['state'] not in ('allocating','dispatching','running')
                or type(actor_user_id) is not int or actor_user_id!=int(job.fields['submitted_by_user_id'])
                or type(project_id) is not str or project_id!=str(job.fields['project_id'])
                or (project_ids and tuple(project_ids)!=(project_id,))):
                raise IDORError('可靠日志恢复身份不匹配')
            from ..repositories.dispatch_ledger import active
            found=active(tx,scope.exec_handle_id)
            if found is None:raise IDORError('可靠日志恢复缺少当前派发凭据')
            proof=found[1];binding=proof['request']
            if (binding['job_id']!=scope.job_id or binding['project_id']!=project_id or binding['node_uuid']!=scope.node_uuid
                or binding['runner_kind']!=scope.runner_kind or proof['actor_user_id']!=actor_user_id):
                raise IDORError('可靠日志恢复派发凭据不匹配')
            cursor=self._cursor(tx,scope,job,create=False)
            if cursor.fields.get('terminal_final_sequence') is not None:raise Conflict('可靠日志范围已经封存')
            return {'exists':True,'job_id':scope.job_id,'exec_handle_id':scope.exec_handle_id,'node_uuid':scope.node_uuid,
                    'cursor_id':str(cursor.key.id),'next_sequence':int(cursor.fields['next_sequence'])}

    def open(self, scope):
        """Durable capture intent *before* the signed Node launch/follow call."""
        for _ in range(3):
            try:
                with self.data.transaction() as tx:
                    job = self._job(tx, scope)
                    if job.fields['state'] not in ('allocating', 'dispatching', 'running'):
                        raise Conflict('当前任务状态不允许打开可靠日志采集')
                    cursor = self._cursor(tx, scope, job, create=True)
                    if cursor.fields.get('terminal_final_sequence') is not None:
                        raise Conflict('终态可靠日志采集不能重新打开')
                    return {'opened': True, 'job_id': scope.job_id,
                            'exec_handle_id': scope.exec_handle_id, 'node_uuid': scope.node_uuid,
                            'cursor_id': str(cursor.key.id), 'next_sequence': int(cursor.fields['next_sequence'])}
            except PluginConflictError:
                continue
        raise Conflict('可靠日志采集意图并发冲突')

    def seal(self, scope, final_sequence: int, capture_incomplete: bool, ack_sequence=None, *, allow_create=False, no_capture=False, late_ack=False):
        for _ in range(3):
            try:
                with self.data.transaction() as tx:
                    job=self._job(tx,scope,allow_historical=late_ack)
                    if no_capture:
                        existing=_one(tx.repository("TrainingReliableOutputCursor"),(
                            DataFilter("job_id","eq",scope.job_id),DataFilter("exec_handle_id","eq",scope.exec_handle_id),
                            DataFilter("node_uuid","eq",scope.node_uuid)),_CURSOR_FIELDS)
                        if existing is None:
                            return {"sealed":False,"not_opened":True,"final_sequence":-1,
                                    "terminal_ack_sequence":-1,"capture_incomplete":False,"ack_global_seq":-1}
                    cursor=self._cursor(tx,scope,job,create=False)
                    current=cursor.fields.get("terminal_final_sequence")
                    if late_ack and current is None:
                        raise Conflict("日志终态尚未由受信证明确认")
                    if current is not None and current!=final_sequence:
                        raise Conflict("终态日志帧序号已确认且不可修改")
                    if final_sequence<cursor.fields["next_sequence"]-1:
                        raise Conflict("终态日志序号小于已持久帧")
                    incomplete=bool(cursor.fields.get("capture_incomplete") or capture_incomplete)
                    prior_ack=cursor.fields.get("terminal_ack_sequence")
                    if ack_sequence is not None and (ack_sequence>final_sequence or ack_sequence>cursor.fields["next_sequence"]-1):
                        raise Conflict("节点日志确认序号超出已持久帧")
                    durable_ack=prior_ack if ack_sequence is None else max(prior_ack if prior_ack is not None else -1,ack_sequence)
                    if current is None or incomplete!=cursor.fields.get("capture_incomplete") or durable_ack!=prior_ack:
                        cursor=tx.repository("TrainingReliableOutputCursor").update(cursor.key,
                            UpdateRecord({"terminal_final_sequence":final_sequence,"capture_incomplete":incomplete,
                                          "terminal_ack_sequence":durable_ack}),
                            expected_version=cursor.version,select=_CURSOR_FIELDS)
                    return {"sealed":True,"final_sequence":final_sequence,"capture_incomplete":incomplete,
                            "ack_global_seq":cursor.fields["next_sequence"]-1,"terminal_ack_sequence":durable_ack,
                            "stdout_tail":base64.b64decode(cursor.fields.get("stdout_metric_tail") or "",validate=True)[-2048:].decode("utf-8","replace"),
                            "stderr_tail":base64.b64decode(cursor.fields.get("stderr_diagnostic_tail") or "",validate=True)[-2048:].decode("utf-8","replace")}
            except PluginConflictError:
                continue
        raise Conflict("终态日志确认并发冲突")

    def push_receipt(self,receipt_id,*,raw_bytes: bytes | None = None):
        receipt=self.data.repository('TrainingReliableOutputReceipt').get(
            key=RecordKey(str(receipt_id)),select=_RECEIPT_FIELDS)
        if receipt is None or receipt.fields['state']!='committed':
            raise Conflict('日志推送凭证不存在或未完成')
        facts=receipt.fields
        cursor=self.data.repository('TrainingReliableOutputCursor').get(
            key=RecordKey(str(facts['cursor_id'])),select=_CURSOR_FIELDS)
        if (cursor is None or str(cursor.fields['job_id'])!=str(facts['job_id'])
                or str(cursor.fields['project_id'])!=str(facts['project_id'])):
            raise IDORError('日志推送凭证归属不匹配')
        expected=reliable_log_key(str(facts['job_id']),cursor.fields['exec_handle_id'],facts['stream'],
                                  facts['redacted_digest'],int(facts['stream_offset']))
        if facts['object_key']!=expected:
            raise IDORError('日志推送对象路径非法')
        job=self.data.repository('TrainingJob').get(key=RecordKey(str(facts['job_id'])),
            select=('project_id','submitted_by_user_id','runner_exec_handle','assigned_node_uuids_json'))
        if job is None or str(job.fields['project_id'])!=str(facts['project_id']):
            raise IDORError('日志推送任务归属不匹配')
        if (str(job.fields['runner_exec_handle'] or '')!=cursor.fields['exec_handle_id']
                or tuple(str(x) for x in job.fields['assigned_node_uuids_json'] or ())!=(cursor.fields['node_uuid'],)):
            return  # historical receipt, never push into a newer live attempt
        expected_size=int(facts['byte_size'])
        expected_digest=facts['redacted_digest']
        if (type(raw_bytes) is bytes and len(raw_bytes)==expected_size
                and _hash(raw_bytes)==expected_digest):
            raw=raw_bytes
        else:
            if self.deps.immutable_read is None:
                raise Conflict('可靠日志保护存储不可用')
            raw=self.deps.immutable_read(expected,expected_digest,expected_size)
            if type(raw) is not bytes or len(raw)!=expected_size or _hash(raw)!=expected_digest:
                raise Conflict('日志推送对象尚未完成校验')
        self.deps.push_log(str(facts['job_id']),int(job.fields['submitted_by_user_id']),facts['stream'],
                           int(facts['stream_offset']),raw,int(facts['log_sequence']))
        self.deps.enqueue_observability(str(facts['job_id']),'runner.log_chunk')


@caller_required('training-runner-venv','training-runner-docker')
def api_commit_reliable_frame(job_id: str, *, exec_handle_id: str, sequence: int, stream: str,
                              stream_offset: int, prefix_length: int, prefix_digest: str,
                              tail_digest: str, raw_digest: str, data_base64: str) -> dict:
    """Valid only inside the authenticated runner-owned Node output_frame event."""
    caller=_current_caller_plugin_id()
    origin=get_node_action_origin()
    if origin is None or origin[1]!=f'plugin:{caller}:output_frame':
        raise IDORError('可靠日志帧缺少对应已认证节点事件来源')
    kind={'training-runner-venv':'venv','training-runner-docker':'docker'}[caller]
    frame=ReliableFrame.parse(job_id,exec_handle_id,origin[0],kind,sequence=sequence,
        stream=stream,stream_offset=stream_offset,prefix_length=prefix_length,prefix_digest=prefix_digest,
        tail_digest=tail_digest,raw_digest=raw_digest,data_base64=data_base64)
    from .. import _get_plugin
    from .workers_live_v3 import log_ingest_service_v3
    return log_ingest_service_v3(_get_plugin()).store_reliable_frame(frame)

@dataclass(frozen=True, slots=True)
class ReliableOutputScope:
    job_id: str
    exec_handle_id: str
    node_uuid: str
    runner_kind: str

@caller_required("training-runner-venv", "training-runner-docker")
def api_open_reliable_output(job_id: str, *, exec_handle_id: str, node_uuid: str) -> dict:
    """Trusted runner-only exact execution binding; no frame or ACK is created."""
    caller = _current_caller_plugin_id()
    if get_node_action_origin() is not None:
        raise IDORError('可靠日志采集意图必须由可信 Runner 启动路径创建')
    if (type(job_id) is not str or _HANDLE.fullmatch(job_id) is None or len(job_id) > 64
            or type(exec_handle_id) is not str or re.fullmatch(r'dispatch-[0-9a-f]{64}', exec_handle_id) is None
            or type(node_uuid) is not str or not node_uuid or len(node_uuid) > 128):
        raise ValidationError('可靠日志采集身份非法')
    kind = {'training-runner-venv': 'venv', 'training-runner-docker': 'docker'}[caller]
    scope = ReliableOutputScope(job_id, exec_handle_id, node_uuid, kind)
    from .. import _get_plugin
    from .workers_live_v3 import log_ingest_service_v3
    return log_ingest_service_v3(_get_plugin()).open_reliable_output(scope)


@caller_required("training-runner-docker")
def api_existing_output_scope(job_id: str,*,exec_handle_id: str,node_uuid: str,project_id: str) -> dict:
    from src.plugin_sdk.runtime import get_actor_user_id,get_invocation_project_ids
    if (get_node_action_origin() is not None or type(job_id) is not str or _HANDLE.fullmatch(job_id) is None or len(job_id)>64
        or type(exec_handle_id) is not str or re.fullmatch(r'dispatch-[0-9a-f]{64}',exec_handle_id) is None
        or type(node_uuid) is not str or not node_uuid or len(node_uuid)>128):raise IDORError('可靠日志恢复身份非法')
    from .. import _get_plugin
    from .workers_live_v3 import log_ingest_service_v3
    scope=ReliableOutputScope(job_id,exec_handle_id,node_uuid,'docker')
    return log_ingest_service_v3(_get_plugin()).existing_reliable_output_scope(scope,
        actor_user_id=get_actor_user_id(default=None),project_id=project_id,project_ids=get_invocation_project_ids())


@caller_required("training-runner-venv", "training-runner-docker")
def api_reliable_output_scope(job_id: str, *, exec_handle_id: str, node_uuid: str) -> dict:
    caller=_current_caller_plugin_id()
    if get_node_action_origin()!=(node_uuid,f'plugin:{caller}:output_frame'):
        raise IDORError('可靠日志范围查询必须来自已认证节点输出动作')
    if (type(job_id) is not str or _HANDLE.fullmatch(job_id) is None or len(job_id)>64
            or type(exec_handle_id) is not str or re.fullmatch(r'dispatch-[0-9a-f]{64}',exec_handle_id) is None
            or type(node_uuid) is not str or not node_uuid or len(node_uuid)>128):
        raise ValidationError('可靠日志范围身份非法')
    kind={'training-runner-venv':'venv','training-runner-docker':'docker'}[caller]
    from .. import _get_plugin
    from .workers_live_v3 import log_ingest_service_v3
    return log_ingest_service_v3(_get_plugin()).reliable_output_scope(ReliableOutputScope(job_id,exec_handle_id,node_uuid,kind))


@caller_required("training-runner-venv","training-runner-docker")
def api_seal_reliable_output(job_id: str, *, exec_handle_id: str, node_uuid: str,
                             final_sequence: int, capture_incomplete: bool, ack_sequence=None, no_capture=False,
                             terminal_process=None) -> dict:
    caller=_current_caller_plugin_id()
    origin=get_node_action_origin()
    late=origin==(node_uuid,f"plugin:{caller}:output_frame")
    if origin is not None and not late and origin!=(node_uuid,f"plugin:{caller}:state_changed"):
        raise IDORError("终态日志证明节点身份不匹配")
    if late and ack_sequence is None:
        raise ValidationError("迟到日志仅允许确认已封存帧")
    if (type(job_id) is not str or _HANDLE.fullmatch(job_id) is None or len(job_id)>64
            or type(exec_handle_id) is not str or re.fullmatch(r"dispatch-[0-9a-f]{64}",exec_handle_id) is None
            or type(node_uuid) is not str or not node_uuid or len(node_uuid)>128
            or type(final_sequence) is not int or not -1<=final_sequence<=2**53-1
            or type(capture_incomplete) is not bool or type(no_capture) is not bool
            or (ack_sequence is not None and (type(ack_sequence) is not int or not -1<=ack_sequence<=final_sequence))):
        raise ValidationError("终态日志证明非法")
    if no_capture and (late or final_sequence!=-1 or ack_sequence!=-1 or capture_incomplete):
        raise ValidationError("无采集证明与终态字段不一致")
    kind={"training-runner-venv":"venv","training-runner-docker":"docker"}[caller]
    scope=ReliableOutputScope(job_id,exec_handle_id,node_uuid,kind)
    from .. import _get_plugin
    from .workers_live_v3 import log_ingest_service_v3
    if terminal_process is not None and (caller != "training-runner-venv" or origin is not None or no_capture):
        raise IDORError("可靠退出必须来自可信Venv控制探测")
    plugin = _get_plugin()
    result = log_ingest_service_v3(plugin).seal_reliable_output(scope,final_sequence,capture_incomplete,ack_sequence,
        allow_create=False,no_capture=no_capture,late_ack=late)
    if terminal_process is not None:
        from .reliable_exit import record_exit
        result["reliable_exit"] = record_exit(plugin.ctx.data, scope,
            final_sequence=final_sequence, process=terminal_process)
    return result
