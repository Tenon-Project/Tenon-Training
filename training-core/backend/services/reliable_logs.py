"""经过认证、持久化的正式进程日志帧：无轮询、无浏览器原始推送。"""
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
from .business_log_bridge import make_output_event_id
from ._auth import _current_caller_plugin_id, caller_required

FRAME_MAX_BYTES = 8192
OVERLAP_BYTES = 65536
METRIC_TAIL_BYTES = 65536
LOG_FRAME_EVENT = 'training.job.reliable_log.committed'
_HASH = re.compile(r'[0-9a-f]{64}')
_HANDLE = re.compile(r'[A-Za-z0-9_-]{1,128}')
_EMPTY = hashlib.sha256(b'').hexdigest()
_CURSOR_FIELDS = ('project_id','job_id','exec_handle_id','node_uuid','runner_kind','next_sequence',
                  'stdout_offset','stderr_offset','stdout_tail_digest','stderr_tail_digest','stdout_gap_end_offset','stderr_gap_end_offset',
                  'stdout_metric_tail','stdout_metric_discard','stdout_diagnostic_tail','stderr_diagnostic_tail','terminal_final_sequence','terminal_ack_sequence','capture_incomplete','old_last_seq','metric_next_sequence')
_RECEIPT_FIELDS = ('cursor_id','project_id','job_id','sequence','stream','stream_offset',
                   'byte_size','prefix_length','prefix_digest','tail_digest','raw_digest',
                   'redacted_digest','object_key','state','log_sequence','history_only')


def business_reference(project_id,job_id,handle,sequence):
    return "business-log:"+make_output_event_id(str(project_id),str(job_id),handle,sequence)


@dataclass(frozen=True, slots=True)
class PendingFrame:
    receipt_id: str
    reference: str


def _hash(value: bytes) -> str:
    """计算字节的 SHA-256 十六进制摘要。"""
    return hashlib.sha256(value).hexdigest()


def _stable_key(prefix, *parts):
    """由前缀与字段拼接的摘要生成确定性稳定键。"""
    return prefix+':'+_hash('\0'.join(map(str,parts)).encode())


def _int(value, field, *, max_value=2**63-1):
    """校验非负整数且在 max_value 范围内；非法抛 ValidationError。"""
    if type(value) is not int or not 0 <= value <= max_value:
        raise ValidationError(f'{field} 非法')
    return value


def _digest(value, field):
    """校验 64 位十六进制摘要字符串；非法抛 ValidationError。"""
    if type(value) is not str or _HASH.fullmatch(value) is None:
        raise ValidationError(f'{field} 非法')
    return value


def _one(repo, filters, fields):
    """按过滤条件读取单条记录；命中多条抛 Conflict，无命中返回 None。"""
    page=repo.list(DataQuery(filters=tuple(filters),select=fields,page_size=1))
    if page.total>1:
        raise Conflict('可靠输出身份不唯一')
    return page.records[0] if page.records else None


@dataclass(frozen=True, slots=True)
class ReliableFrame:
    """类型化可靠日志帧：身份、序号、流偏移、摘要与脱敏后字节。"""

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
        """严格校验帧各字段并解码 base64 数据；非法输入抛 ValidationError。

        Returns:
            构造完成的 ReliableFrame。
        """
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
        """按任务、句柄、流、脱敏摘要与偏移生成内容寻址的对象键。"""
        return reliable_log_key(self.job_id,self.exec_handle_id,self.stream,_hash(self.redacted),self.stream_offset)

    def receipt_fields(self, cursor):
        """生成写入回执所需的字段字典（关联游标与帧内容摘要）。"""
        return {'cursor_id':str(cursor.key.id),'project_id':str(cursor.fields['project_id']),
                'job_id':self.job_id,'sequence':self.sequence,'stream':self.stream,
                'stream_offset':self.stream_offset,'byte_size':len(self.redacted),
                'prefix_length':self.prefix_length,'prefix_digest':self.prefix_digest,
                'tail_digest':self.tail_digest,'raw_digest':self.raw_digest,
                'redacted_digest':_hash(self.redacted),'object_key':self.object_key}


@dataclass(frozen=True, slots=True)
class ReliableGap:
    """Authenticated report of an actually observed, uncaptured byte range."""
    job_id: str
    exec_handle_id: str
    node_uuid: str
    runner_kind: str
    sequence: int
    stream: str
    stream_offset: int
    gap_size: int
    observed_from_ms: int
    observed_to_ms: int

    redacted = b""

    @classmethod
    def parse(cls, job_id, exec_handle_id, node_uuid, runner_kind, *, sequence,
              stream, stream_offset, gap_size, observed_from_ms, observed_to_ms):
        if (type(job_id) is not str or not job_id or _HANDLE.fullmatch(job_id) is None or len(job_id)>64
                or type(exec_handle_id) is not str or _HANDLE.fullmatch(exec_handle_id) is None
                or type(node_uuid) is not str or not node_uuid or len(node_uuid)>128
                or runner_kind not in ("venv","docker") or stream not in ("stdout","stderr")):
            raise ValidationError("可靠日志缺口身份非法")
        offset=_int(stream_offset,"stream_offset",max_value=2**53-1)
        length=_int(gap_size,"gap_size",max_value=2**53-1)
        start=_int(observed_from_ms,"observed_from_ms",max_value=253402300799999)
        end=_int(observed_to_ms,"observed_to_ms",max_value=253402300799999)
        if not length or offset+length>2**53-1 or not start or end<start:
            raise ValidationError("可靠日志缺口范围非法")
        return cls(job_id,exec_handle_id,node_uuid,runner_kind,
                   _int(sequence,"sequence",max_value=2**53-1),stream,offset,length,start,end)


class _UnknownReliableOutputJob(NotFound):
    """The authenticated output references no current durable job."""


class ReliableLogStore:
    """先写回执再写外部存储，游标+日志块+回执同事务提交。

    存储端口在 ``data.transaction`` *之外* 调用：pending 回执使内容寻址
    对象可被发现，进程故障后可安全重放。原子最终提交前不发出任何 ACK。
    """
    def __init__(self,data,log_repository,dependencies):
        """初始化可靠日志存储。

        Args:
            data: 插件 SDK 数据客户端。
            log_repository: 日志摄取仓储。
            dependencies: 存储与推送依赖集合。
        """
        self.data=data
        self.logs=log_repository
        self.deps=dependencies

    @staticmethod
    def _current(job,frame):
        """判断帧身份是否与任务当前绑定的执行（句柄、节点、runner 类型）一致。"""
        facts=job.fields
        return (facts['runner_kind']==frame.runner_kind and str(facts['runner_exec_handle'] or '')==frame.exec_handle_id
                and tuple(str(x) for x in (facts['assigned_node_uuids_json'] or []))==(frame.node_uuid,))

    @classmethod
    def _job(cls,tx,frame,*,allow_historical=False):
        """读取并校验帧所属任务；历史帧须有已封存游标与终态尝试绑定。

        Args:
            tx: 当前事务。
            frame: 日志帧。
            allow_historical: 是否允许历史执行帧。

        Returns:
            任务记录。

        Raises:
            NotFound: 任务不存在时抛出。
            IDORError: 身份不匹配或历史凭证不足时抛出。
        """
        job=tx.repository('TrainingJob').get(key=RecordKey(frame.job_id),select=(
            'project_id','experiment_id','submitted_by_user_id','runner_kind','runner_exec_handle','assigned_node_uuids_json','state'))
        if job is None:
            raise _UnknownReliableOutputJob('训练任务不存在')
        if cls._current(job,frame):
            return job
        if not allow_historical:
            raise IDORError('日志帧与已绑定单节点执行身份不匹配')
        # 历史流量要求精确匹配一个*已存在且已封存*的游标和持久的终态
        # 尝试绑定，绝不接受猜测出的当前分配。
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
        """读取（或按需创建）可靠输出游标并校验归属。

        Args:
            tx: 当前事务。
            frame: 日志帧。
            job: 任务记录。
            create: 不存在时是否允许创建。

        Returns:
            游标记录。

        Raises:
            Conflict: create=False 且游标不存在时抛出。
            IDORError: 游标归属与任务不匹配时抛出。
        """
        repo=tx.repository('TrainingReliableOutputCursor')
        row=_one(repo,(DataFilter('job_id','eq',frame.job_id),DataFilter('exec_handle_id','eq',frame.exec_handle_id),
                  DataFilter('node_uuid','eq',frame.node_uuid)),_CURSOR_FIELDS)
        if row is None:
            if not create:
                raise Conflict('日志帧缺少持久游标')
            # 一次性的共享任务版本围栏：破坏性的项目/实验事务在检查游标
            # 之前先读取任务版本并按该版本删除，双方都无法孤儿化首个游标。
            updated_job=tx.repository('TrainingJob').update(job.key,
                UpdateRecord({'runner_exec_handle':frame.exec_handle_id}),
                expected_version=job.version,select=('runner_exec_handle',))
            from ..repositories.dispatch_ledger import record_advance
            record_advance(tx,job_id=frame.job_id,handle=frame.exec_handle_id,previous=job.version,updated=updated_job.version,source='reliable-open')
            row=repo.create(CreateRecord({
                'project_id':str(job.fields['project_id']),'job_id':frame.job_id,'exec_handle_id':frame.exec_handle_id,
                'node_uuid':frame.node_uuid,'runner_kind':frame.runner_kind,'next_sequence':0,
                'stdout_offset':0,'stderr_offset':0,'stdout_tail_digest':_EMPTY,'stderr_tail_digest':_EMPTY,
                'stdout_metric_tail':'','stdout_metric_discard':False,'stdout_diagnostic_tail':'','stderr_diagnostic_tail':'',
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
        """读取（游标, 序号）对应的写入回执；已存在但内容不一致时抛 Conflict。"""
        repo=tx.repository('TrainingReliableOutputReceipt')
        row=_one(repo,(DataFilter('cursor_id','eq',str(cursor.key.id)),
                       DataFilter('sequence','eq',frame.sequence)),_RECEIPT_FIELDS)
        if row is not None:
            expected=frame.receipt_fields(cursor)
            for key in expected:
                actual=row.fields.get(key)
                if key=='object_key' and actual==business_reference(cursor.fields['project_id'],frame.job_id,frame.exec_handle_id,frame.sequence):
                    continue
                if key in ('cursor_id','project_id','job_id'):
                    actual=str(actual)
                if actual!=expected[key]:
                    raise Conflict('同一签名日志帧重放内容不一致')
        return row

    @staticmethod
    def _expected(cursor,frame):
        """校验帧序号与游标期望一致：全局序号连续、流偏移与脱敏前缀连续。

        Raises:
            Conflict: 序号不连续或超出终态确认范围时抛出。
        """
        facts=cursor.fields
        final=facts.get('terminal_final_sequence')
        if final is not None and frame.sequence>final:
            raise Conflict('日志帧超出已确认终态采集序号')
        if frame.sequence!=facts['next_sequence']:
            raise Conflict('日志帧全局序号未连续')
        if frame.stream_offset!=facts[f'{frame.stream}_offset']:
            raise Conflict('日志流偏移不连续')
        if isinstance(frame,ReliableGap):
            return
        gap_end=facts.get(f'{frame.stream}_gap_end_offset')
        expected_length=min(frame.stream_offset-(gap_end or 0),OVERLAP_BYTES)
        if (expected_length<0 or frame.prefix_length!=expected_length
                or frame.prefix_digest!=facts[f'{frame.stream}_tail_digest']):
            raise Conflict('日志流偏移或脱敏重叠前缀不连续')

    @staticmethod
    def _ack(row,cursor,job):
        """构造 ACK 回执字典（全局序号、流偏移、日志序号与终态信息）。

        Raises:
            Conflict: 回执尚未完成持久化时抛出。
        """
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
        """认领日志帧：已提交则直接返回 ACK；否则创建 pending 回执占位。

        Args:
            frame: 日志帧。

        Returns:
            已提交时返回 ACK 字典；新认领时返回 None。
        """
        with self.data.transaction() as tx:
            job=self._job(tx,frame,allow_historical=True)
            cursor=self._cursor(tx,frame,job,create=False)
            if cursor.fields.get("old_last_seq") is not None:
                raise Conflict("可靠日志已切换批次协议，请重试")
            receipt=self._receipt(tx,cursor,frame)
            if receipt is not None and receipt.fields['state']=='committed':
                return self._ack(receipt,cursor,job)
            self._expected(cursor,frame)
            # 通过游标版本更新把认领与同游标的其他帧串行化。
            tx.repository('TrainingReliableOutputCursor').update(cursor.key,
                UpdateRecord({'next_sequence':cursor.fields['next_sequence']}),
                expected_version=cursor.version,select=('next_sequence',))
            reference=business_reference(cursor.fields['project_id'],frame.job_id,frame.exec_handle_id,frame.sequence)
            receipt_repo=tx.repository('TrainingReliableOutputReceipt')
            if receipt is None:
                receipt=receipt_repo.create(
                    CreateRecord({**frame.receipt_fields(cursor),'object_key':reference,
                                  'state':'pending','log_sequence':None,'history_only':False,'content_text':None}),
                    idempotency_key=_stable_key('reliable-receipt',str(cursor.key.id),frame.sequence),
                    select=('state','object_key'))
            elif receipt.fields['object_key']!=reference:
                # 旧 pending 帧尚未获得ACK，重传切到新正文链路；存量S3不自动删除。
                receipt=receipt_repo.update(receipt.key,UpdateRecord({'object_key':reference,'content_text':None}),
                    expected_version=receipt.version,select=('state','object_key'))
            return PendingFrame(str(receipt.key.id),reference)

    @staticmethod
    def _metrics_and_tail(cursor, frame):
        """从帧内容提取通用 JSON 指标、框架指标，并更新有界尾部窗口。

        Returns:
            (通用指标, 框架指标草稿, 游标尾部更新字段) 三元组。
        """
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
        # 持久化的有界窗口*只含脱敏后字节*。框架记录可能始于本帧之前
        # （如 SB3 表格或 Ultralytics CR 进度行）；只接受在本帧内完成的
        # 记录，绝不推断缺失的头部/步数，也绝不拼接另一次执行的内容。
        framework = (tuple(observed.draft for observed in parse_framework_metrics(
            window, start_offset=start_offset) if observed.anchor > frame.stream_offset)
            if b"\n" in frame.redacted or b"\r" in frame.redacted else ())
        # 通用 JSON 指标保持原有「完整 LF 行」语义：
        # 从被截断长行中间开始的窗口，不得让后缀看起来像新的有效指标行。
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
        """最终提交：写回执、推进游标；活动执行另写日志与 outbox 事件。

        Args:
            frame: 日志帧。

        Returns:
            ACK 字典；历史帧不含 push_event_id 等推送字段。

        Raises:
            Conflict: 回执缺失或状态不符时抛出。
        """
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
                # 迟到的旧尝试不写全局任务日志序号、当前指标或实时事件；
                # 已提交的回执本身就是受权的尝试级历史数据来源。
                log_sequence=-1
            else:
                if metrics or framework:
                    updated_job=tx.repository('TrainingJob').update(job.key,UpdateRecord({'runner_exec_handle':frame.exec_handle_id}),
                        expected_version=job.version,select=('runner_exec_handle',))
                    from ..repositories.dispatch_ledger import record_advance
                    record_advance(tx,job_id=frame.job_id,handle=frame.exec_handle_id,previous=job.version,updated=updated_job.version,source='reliable-metrics')
                result=self.logs.ingest_in_transaction(tx,job_id=frame.job_id,object_key=receipt.fields['object_key'],
                    byte_size=len(frame.redacted),lines_count=_line_count(frame.redacted),level=frame.stream,
                    metrics=metrics,content_text=None)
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

    def store_batch(self,frames):
        from .reliable_batches import ReliableBatchStore
        return ReliableBatchStore(self).store(tuple(frames))

    def store(self,frame):
        """完整存储流水线：认领（带重试）→ 不可变写 → 写后校验 → 提交。

        Args:
            frame: 日志帧。

        Returns:
            ACK 字典（含 push_event_id 等推送字段时由调用方消费）。

        Raises:
            Conflict: 认领、写入、校验或提交失败时抛出。
        """
        with self.data.transaction() as tx:
            job=self._job(tx,frame,allow_historical=True)
            current_cursor=self._cursor(tx,frame,job,create=False)
            batched=current_cursor.fields.get("old_last_seq") is not None
        if batched:
            return self.store_batch((frame,))
        acknowledgement=None
        for _ in range(3):
            try:
                acknowledgement=self.claim(frame);break
            except PluginConflictError:
                continue
        else:
            raise Conflict('日志帧保留记录并发冲突')
        if not isinstance(acknowledgement,PendingFrame):
            if acknowledgement is None:
                raise Conflict('日志帧缺少写入凭证')
            return acknowledgement
        if self.deps.business_commit_frame is None:
            raise Conflict('业务日志存储不可用')
        # 仅正式适配器或原子故障暂存确认后推进连续游标。入队、冲突、删除均不ACK。
        accepted=self.deps.business_commit_frame(acknowledgement.receipt_id,acknowledgement.reference,frame.redacted)
        if (not isinstance(accepted,Mapping) or accepted.get('event_id')!=acknowledgement.reference.removeprefix('business-log:')
                or accepted.get('status') not in ('accepted','duplicate','staged')):
            raise Conflict('业务日志帧未获得持久确认')
        confirmed=frame.redacted
        for _ in range(3):
            try:
                acknowledgement=self.finalize(frame);break
            except PluginConflictError:
                continue
        else:
            raise Conflict('日志帧持久化并发冲突')
        # 持久回执 outbox 是唯一的 SSE 发布方：立即认领可加速实时投递，
        # worker 会独立重试。提交之后（含并发重放）不允许裸推送。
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
        """查询输出范围信息：任务归属、终态序号与是否仅历史。"""
        with self.data.transaction() as tx:
            job=self._job(tx,scope,allow_historical=True)
            cursor=self._cursor(tx,scope,job,create=False)
            return {'job_id':scope.job_id,'exec_handle_id':scope.exec_handle_id,'node_uuid':scope.node_uuid,
                    'runner_kind':scope.runner_kind,'owner_user_id':int(job.fields['submitted_by_user_id']),
                    'terminal_final_sequence':cursor.fields.get('terminal_final_sequence'),
                    'history_only':not self._current(job,scope)}

    def existing_open_scope(self,scope,*,actor_user_id,project_id,project_ids=()):
        """只读恢复凭证：校验身份后返回已开启范围；绝不创建或重开游标。"""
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
        """在签名的 Node 启动/跟随调用*之前*持久化采集意图。"""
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
        """封存终态日志：确认最终序号、采集完整性与节点确认序号。

        Args:
            scope: 输出范围。
            final_sequence: 最终日志序号。
            capture_incomplete: 采集是否不完整。
            ack_sequence: 节点确认序号。
            allow_create: 是否允许创建（当前未用）。
            no_capture: 无采集模式。
            late_ack: 迟到确认模式。

        Returns:
            含封存结果与输出尾部的字典。

        Raises:
            Conflict: 终态序号已确认不可改、序号倒挂或并发冲突时抛出。
            ValidationError: 迟到确认但终态未确认时抛出。
        """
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
                    cleanup_id=None
                    gap_id=None
                    if incomplete:
                        from .reliable_batches import enqueue_gap
                        gap_id=enqueue_gap(tx,cursor)
                    if (cursor.fields.get("old_last_seq") is not None and durable_ack==final_sequence==cursor.fields['next_sequence']-1):
                        from .reliable_batches import enqueue_cleanup
                        cleanup_id=enqueue_cleanup(tx,cursor)
                    return {**({"cleanup_event_id":cleanup_id} if cleanup_id else {}),**({"gap_event_id":gap_id} if gap_id else {}),"sealed":True,"final_sequence":final_sequence,"capture_incomplete":incomplete,
                            "ack_global_seq":cursor.fields["next_sequence"]-1,"terminal_ack_sequence":durable_ack,
                            "stdout_tail":base64.b64decode(cursor.fields.get("stdout_diagnostic_tail") if cursor.fields.get("old_last_seq") is not None else cursor.fields.get("stdout_metric_tail") or "",validate=True)[-2048:].decode("utf-8","replace"),
                            "stderr_tail":base64.b64decode(cursor.fields.get("stderr_diagnostic_tail") or "",validate=True)[-2048:].decode("utf-8","replace")}
            except PluginConflictError:
                continue
        raise Conflict("终态日志确认并发冲突")

    def push_receipt(self,receipt_id,*,raw_bytes: bytes | None = None):
        """按回执推送日志块：校验归属与对象路径后推送并登记可观测任务。"""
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
        reference=business_reference(facts['project_id'],facts['job_id'],cursor.fields['exec_handle_id'],facts['sequence'])
        if facts['object_key'] not in (expected,reference):
            raise IDORError('日志推送对象路径非法')
        job=self.data.repository('TrainingJob').get(key=RecordKey(str(facts['job_id'])),
            select=('project_id','submitted_by_user_id','runner_exec_handle','assigned_node_uuids_json'))
        if job is None or str(job.fields['project_id'])!=str(facts['project_id']):
            raise IDORError('日志推送任务归属不匹配')
        if (str(job.fields['runner_exec_handle'] or '')!=cursor.fields['exec_handle_id']
                or tuple(str(x) for x in job.fields['assigned_node_uuids_json'] or ())!=(cursor.fields['node_uuid'],)):
            return  # 历史回执，绝不推入更新的活跃尝试
        expected_size=int(facts['byte_size'])
        expected_digest=facts['redacted_digest']
        if (type(raw_bytes) is bytes and len(raw_bytes)==expected_size
                and _hash(raw_bytes)==expected_digest):
            raw=raw_bytes
        else:
            if facts['object_key']==reference:
                if self.deps.business_read_frame is None:
                    raise Conflict('业务日志存储不可用')
                raw=self.deps.business_read_frame(str(facts['job_id']),reference).get('body')
            else:
                if self.deps.immutable_read is None:
                    raise Conflict('可靠日志保护存储不可用')
                raw=self.deps.immutable_read(expected,expected_digest,expected_size)
            if type(raw) is not bytes or len(raw)!=expected_size or _hash(raw)!=expected_digest:
                raise Conflict('日志推送对象尚未完成校验')
        if self.deps.push_reliable_log is not None:
            self.deps.push_reliable_log(str(facts['job_id']),int(job.fields['submitted_by_user_id']),facts['stream'],
                int(facts['stream_offset']),raw,int(facts['log_sequence']),cursor.fields['exec_handle_id'],facts['sequence'])
        else:
            self.deps.push_log(str(facts['job_id']),int(job.fields['submitted_by_user_id']),facts['stream'],
                               int(facts['stream_offset']),raw,int(facts['log_sequence']))
        self.deps.enqueue_observability(str(facts['job_id']),'runner.log_chunk')


@caller_required('training-runner-venv','training-runner-docker')
def api_commit_reliable_frame(job_id: str, *, exec_handle_id: str, sequence: int, stream: str,
                              stream_offset: int, prefix_length: int, prefix_digest: str,
                              tail_digest: str, raw_digest: str, data_base64: str) -> dict:
    """仅在已认证的 runner 所属 Node output_frame 事件内有效。

    Args:
        job_id: 任务 id。
        exec_handle_id: 执行句柄 id。
        sequence: 全局序号。
        stream: 输出流（stdout/stderr）。
        stream_offset: 流偏移。
        prefix_length: 脱敏重叠前缀长度。
        prefix_digest: 前缀摘要。
        tail_digest: 尾部摘要。
        raw_digest: 原始内容摘要。
        data_base64: base64 编码的帧数据。

    Returns:
        存储结果字典。

    Raises:
        IDORError: 缺少已认证节点事件来源时抛出。
        ValidationError: 帧字段非法时抛出。
    """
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
    try:
        return log_ingest_service_v3(_get_plugin()).store_reliable_frame(frame)
    except _UnknownReliableOutputJob:
        # This is not an ACK. A restored job may accept the next replay.
        return {'status': 'deferred', 'reason': 'unknown_job'}


@caller_required('training-runner-venv','training-runner-docker')
def api_commit_reliable_batch(job_id: str, *, exec_handle_id: str, frames: list[dict]) -> dict:
    caller=_current_caller_plugin_id()
    origin=get_node_action_origin()
    if origin is None or origin[1]!=f'plugin:{caller}:output_batch':
        raise IDORError('可靠日志批次缺少认证节点来源')
    if type(frames) is not list or not 1<=len(frames)<=8:
        raise ValidationError('可靠日志批次数量非法')
    exact={'sequence','stream','stream_offset','prefix_length','prefix_digest','tail_digest','raw_digest','data_base64'}
    kind={'training-runner-venv':'venv','training-runner-docker':'docker'}[caller]
    parsed=[]
    for raw in frames:
        if type(raw) is not dict or set(raw)!=exact:
            raise ValidationError('可靠日志批次字段非法')
        parsed.append(ReliableFrame.parse(job_id,exec_handle_id,origin[0],kind,**raw))
    from .. import _get_plugin
    from .workers_live_v3 import log_ingest_service_v3
    try:
        return log_ingest_service_v3(_get_plugin()).store_reliable_batch(tuple(parsed))
    except _UnknownReliableOutputJob:
        return {'status':'deferred','reason':'unknown_job'}

@caller_required('training-runner-venv','training-runner-docker')
def api_commit_reliable_gap(job_id: str, *, exec_handle_id: str, gap: dict) -> dict:
    caller=_current_caller_plugin_id()
    origin=get_node_action_origin()
    if origin is None or origin[1]!=f'plugin:{caller}:output_batch':
        raise IDORError('可靠日志缺口缺少认证节点来源')
    fields={'record_type','sequence','stream','stream_offset','gap_size','observed_from_ms','observed_to_ms'}
    if type(gap) is not dict or set(gap)!=fields or gap['record_type']!='gap':
        raise ValidationError('可靠日志缺口字段非法')
    kind={'training-runner-venv':'venv','training-runner-docker':'docker'}[caller]
    typed=ReliableGap.parse(job_id,exec_handle_id,origin[0],kind,
                            **{k:v for k,v in gap.items() if k!='record_type'})
    from .. import _get_plugin
    from .workers_live_v3 import log_ingest_service_v3
    try:
        return log_ingest_service_v3(_get_plugin()).store_reliable_batch((typed,))
    except _UnknownReliableOutputJob:
        return {'status':'deferred','reason':'unknown_job'}


@dataclass(frozen=True, slots=True)
class ReliableOutputScope:
    """可靠输出范围：任务、执行句柄、节点与 runner 类型的绑定。"""

    job_id: str
    exec_handle_id: str
    node_uuid: str
    runner_kind: str

@caller_required("training-runner-venv", "training-runner-docker")
def api_open_reliable_output(job_id: str, *, exec_handle_id: str, node_uuid: str) -> dict:
    """仅可信 runner 的精确执行绑定；不创建帧或 ACK。"""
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
    """查询已存在的可靠输出范围（Docker runner 恢复路径）。"""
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
    """查询可靠输出范围（须来自已认证节点输出动作）。"""
    caller=_current_caller_plugin_id()
    if get_node_action_origin() not in ((node_uuid,f'plugin:{caller}:output_frame'),(node_uuid,f'plugin:{caller}:output_batch')):
        raise IDORError('可靠日志范围查询必须来自已认证节点输出动作')
    if (type(job_id) is not str or _HANDLE.fullmatch(job_id) is None or len(job_id)>64
            or type(exec_handle_id) is not str or re.fullmatch(r'dispatch-[0-9a-f]{64}',exec_handle_id) is None
            or type(node_uuid) is not str or not node_uuid or len(node_uuid)>128):
        raise ValidationError('可靠日志范围身份非法')
    kind={'training-runner-venv':'venv','training-runner-docker':'docker'}[caller]
    from .. import _get_plugin
    from .workers_live_v3 import log_ingest_service_v3
    try:
        return log_ingest_service_v3(_get_plugin()).reliable_output_scope(ReliableOutputScope(job_id,exec_handle_id,node_uuid,kind))
    except _UnknownReliableOutputJob:
        return {'status': 'deferred', 'reason': 'unknown_job'}


@caller_required("training-runner-venv","training-runner-docker")
def api_seal_reliable_output(job_id: str, *, exec_handle_id: str, node_uuid: str,
                             final_sequence: int, capture_incomplete: bool, ack_sequence=None, no_capture=False,
                             terminal_process=None) -> dict:
    """封存可靠输出终态；可选携带可信 Venv 进程退出证明做可靠退出登记。

    Args:
        job_id: 任务 id。
        exec_handle_id: 执行句柄 id。
        node_uuid: 节点 uuid。
        final_sequence: 最终日志序号。
        capture_incomplete: 采集是否不完整。
        ack_sequence: 节点确认序号。
        no_capture: 无采集模式。
        terminal_process: 可选的进程退出证明（仅 Venv 可信探测）。

    Returns:
        封存结果字典；可靠退出时附 reliable_exit 字段。

    Raises:
        IDORError: 节点身份不匹配或退出证明来源非法时抛出。
        ValidationError: 终态字段非法或不一致时抛出。
    """
    caller=_current_caller_plugin_id()
    origin=get_node_action_origin()
    late=origin in ((node_uuid,f"plugin:{caller}:output_frame"),(node_uuid,f"plugin:{caller}:output_batch"))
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
    for field in ("cleanup_event_id","gap_event_id"):
        event_id=result.pop(field,None)
        if event_id:
            try:
                plugin.host_enqueue_task("default","training_core.publish_outbox_events",{"event_id":event_id},
                    idempotency_key=f"reliable-output-wake:{event_id}")
            except Exception:
                pass  # Durable outbox periodic retry covers enqueue failure.
    if terminal_process is not None:
        from .reliable_exit import record_exit
        result["reliable_exit"] = record_exit(plugin.ctx.data, scope,
            final_sequence=final_sequence, process=terminal_process)
    return result
