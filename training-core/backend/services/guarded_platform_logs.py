"""受保护的准备与可信采集日志：以持久化写入意图保证幂等投递。

非正式平台日志绝不能经旧式无条件对象桶发送。它们有各自的精确
来源锚点，而不是正式进程帧游标。
"""
from __future__ import annotations
from collections.abc import Mapping
import hashlib
from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, RecordKey, UpdateRecord
from src.plugin_sdk.errors import PluginConflictError, PluginUnavailableError
from ..exceptions import Conflict, IDORError, NotFound
from ..reliable_log_keys import (PLATFORM_LOG_INTENT_EVENT, PLATFORM_LOG_PUSH_EVENT,
    DOCKER_PREPARATION_STAGES, platform_business_reference, validate_platform_intent)

_FIELDS=('aggregate_id','project_id','event_type','payload_json','published')
def _sha(data):
    """计算字节的 SHA-256 十六进制摘要。"""
    return hashlib.sha256(data).hexdigest()
def _key(prefix,*parts):
    """以 NUL 连接部件哈希生成确定性幂等键。"""
    return prefix+':'+_sha('\0'.join(map(str,parts)).encode())


def _one(repo,identity):
    """按幂等键读取唯一意图记录；不唯一抛冲突，无命中返回 None。"""
    page=repo.list(DataQuery(filters=(DataFilter('idempotency_key','eq',identity),),page_size=1,select=_FIELDS))
    if page.total>1:raise Conflict('平台日志写入意图不唯一')
    return page.records[0] if page.records else None


class GuardedPlatformLogStore:
    """平台日志的持久化意图、统一业务日志确认与 outbox 推送。

    历史对象保持只读兼容，新的正文不再写入对象存储。
    """

    def __init__(self,data,logs,deps):
        """注入数据客户端、日志摄入服务与外部依赖。"""
        self.data=data;self.logs=logs;self.deps=deps

    @staticmethod
    def _job(tx,job_id,handle,runner_kind):
        """按 ID 读取任务并校验执行 handle 与 runner 类型匹配。"""
        row=tx.repository('TrainingJob').get(key=RecordKey(job_id),select=(
            'project_id','submitted_by_user_id','runner_exec_handle','runner_kind'))
        if row is None:raise NotFound('训练任务不存在')
        if row.fields['runner_exec_handle']!=handle or row.fields['runner_kind']!=runner_kind:
            raise IDORError('平台日志与当前执行身份不匹配')
        return row

    def _claim(self,*,job_id,handle,runner_kind,source,stream,offset,body):
        """登记或重放平台日志写入意图（事务内 CAS 幂等）。

        首次调用时推进任务 handle 并创建意图记录；重放时核对内容
        一致，偏移相同但内容不同则抛冲突。

        Args:
            job_id: 任务 ID。
            handle: 执行 handle。
            runner_kind: runner 类型。
            source: 日志来源（如 ``prep``）。
            stream: 日志流标识。
            offset: 日志偏移。
            body: 日志内容字节。

        Returns:
            写入意图的 outbox 记录。

        Raises:
            Conflict: 同偏移内容不一致或意图不唯一。
            NotFound: 任务不存在。
            IDORError: 任务归属或意图身份不匹配。
        """
        digest=_sha(body)
        identity=_key('guarded-platform-log',job_id,handle,source,stream,offset)
        with self.data.transaction() as tx:
            job=self._job(tx,job_id,handle,runner_kind);project=str(job.fields['project_id'])
            key=platform_business_reference(project,job_id,handle,source,stream,digest,offset)
            expected={'job_id':job_id,'project_id':project,'handle':handle,'runner_kind':runner_kind,
                'source':source,'stream':stream,'offset':offset,'digest':digest,'size':len(body),'key':key,
                'state':'pending','log_sequence':None,'chunk_id':None}
            validate_platform_intent(expected,job=job_id,project=project)
            repo=tx.repository('JobOutboxEvent');row=_one(repo,identity)
            if row is None:
                updated_job=tx.repository('TrainingJob').update(job.key,UpdateRecord({'runner_exec_handle':handle}),
                    expected_version=job.version,select=('runner_exec_handle',))
                from ..repositories.dispatch_ledger import record_advance
                record_advance(tx,job_id=job_id,handle=handle,previous=job.version,updated=updated_job.version,source='platform-log')
                row=repo.create(CreateRecord({'aggregate_id':job_id,'project_id':project,
                    'event_type':PLATFORM_LOG_INTENT_EVENT,'payload_json':expected,'published':True}),
                    idempotency_key=identity,select=_FIELDS)
            else:
                self._validate_row(row,job_id,project)
                actual=row.fields['payload_json']
                if any(actual[k]!=value for k,value in expected.items() if k not in ('state','log_sequence','chunk_id','key')):
                    raise Conflict('同一平台日志偏移的写入内容不一致')
            return row

    @staticmethod
    def _validate_row(row,job,project):
        """校验意图记录的归属与载荷完整性。"""
        f=row.fields
        if (str(f['aggregate_id'])!=job or str(f['project_id'])!=project or f['event_type']!=PLATFORM_LOG_INTENT_EVENT
                or f['published'] is not True):raise IDORError('平台日志写入意图归属不匹配')
        try:return validate_platform_intent(f['payload_json'],job=job,project=project)
        except ValueError as exc:raise IDORError('平台日志写入意图非法') from exc

    @staticmethod
    def _result(payload,created,lines):
        """组装写入意图的对外结果字典。"""
        return {'object_key':payload['key'],'byte_size':payload['size'],'lines_count':lines,
            'ingest':{'created':created,'metrics_created':0,'log_chunk_id':payload['chunk_id'],'seq':payload['log_sequence']}}

    def _finalize(self,row_id,payload,lines,*,body:bytes|None=None):
        """提交写入意图：摄入日志、更新状态并登记 outbox 推送事件。

        已提交的意图直接返回既有结果；首次提交时经事务摄入日志并
        以 CAS 更新意图状态，同时创建待发布的推送事件。

        Args:
            row_id: 意图记录 ID。
            payload: 意图载荷。
            lines: 日志行数。
            body: 日志内容字节（用于热日志摄入）。

        Returns:
            ``(结果字典, 推送事件 ID 或 None)`` 二元组。

        Raises:
            Conflict: 意图已失效或已改变。
        """
        with self.data.transaction() as tx:
            job=self._job(tx,payload['job_id'],payload['handle'],payload['runner_kind'])
            repo=tx.repository('JobOutboxEvent'); row=repo.get(key=RecordKey(row_id),select=_FIELDS)
            if row is None:raise Conflict('平台日志写入意图已失效')
            f=self._validate_row(row,payload['job_id'],str(job.fields['project_id']))
            state_fields=('state','log_sequence','chunk_id')
            if {k:v for k,v in f.items() if k not in state_fields}!={k:v for k,v in payload.items() if k not in state_fields}:
                raise Conflict('平台日志写入意图已改变')
            if f['state']=='committed':return self._result(f,False,lines),None
            from .log_ingest_v3 import encode_hot_log_text
            hot_text = encode_hot_log_text(body) if body is not None and not f['key'].startswith('business-log:') else None
            result=self.logs.ingest_in_transaction(tx,job_id=f['job_id'],object_key=f['key'],byte_size=f['size'],
                lines_count=lines,level=f['stream'],metrics=(),content_text=hot_text)
            f={**f,'state':'committed','log_sequence':result.seq,'chunk_id':result.chunk_id}
            repo.update(row.key,UpdateRecord({'payload_json':f}),expected_version=row.version,select=('event_type',))
            event=repo.create(CreateRecord({'aggregate_id':f['job_id'],'project_id':f['project_id'],
                'event_type':PLATFORM_LOG_PUSH_EVENT,'payload_json':{'intent_id':row_id},'published':False}),
                idempotency_key=_key('guarded-platform-log-push',row_id),select=('event_type',))
            return self._result(f,result.created,lines),str(event.key.id)

    def _upgrade_missing(self,row_id,payload):
        """CAS an exact replay of a verified absent legacy intent onto business storage."""
        with self.data.transaction() as tx:
            job=self._job(tx,payload['job_id'],payload['handle'],payload['runner_kind'])
            repo=tx.repository('JobOutboxEvent');row=repo.get(key=RecordKey(row_id),select=_FIELDS)
            if row is None:raise Conflict('平台日志历史意图已失效')
            current=self._validate_row(row,payload['job_id'],str(job.fields['project_id']))
            if any(current[k]!=payload[k] for k in payload if k not in ('state','log_sequence','chunk_id','key')):
                raise Conflict('平台日志历史意图已改变')
            if current['state']=='committed' or current['key'].startswith('business-log:'):
                return current
            if current!=payload:raise Conflict('平台日志历史意图已改变')
            key=platform_business_reference(current['project_id'],current['job_id'],current['handle'],current['source'],
                current['stream'],current['digest'],current['offset'])
            upgraded={**current,'legacy_key':current['key'],'key':key}
            validate_platform_intent(upgraded,job=current['job_id'],project=current['project_id'])
            repo.update(row.key,UpdateRecord({'payload_json':upgraded}),expected_version=row.version,select=('event_type',))
            return upgraded

    def store(self,*,job_id,handle,runner_kind,source,stream,offset,body):
        """写入平台日志（登记意图、持久确认、提交）。

        Docker 准备日志只允许已认可的固定阶段内容；写入意图并发冲突
        时重试三次；保护存储不可用或校验失败均抛冲突。

        Args:
            job_id: 任务 ID。
            handle: 执行 handle。
            runner_kind: runner 类型。
            source: 日志来源。
            stream: 日志流标识。
            offset: 日志偏移。
            body: 日志内容字节。

        Returns:
            写入结果字典（含 ``created`` 标记）。

        Raises:
            Conflict: 内容不受认可、意图并发冲突或校验失败。
        """
        from .log_ingest_v3 import _line_count
        if source == 'prep' and runner_kind == 'docker':
            allowed = DOCKER_PREPARATION_STAGES.get((stream, offset), ())
            if body not in tuple(('[TENON_PREP_V1] {"stage":"' + stage + '"}\n').encode('ascii')
                                 for stage in allowed):
                raise Conflict('Docker 准备日志只能记录已认可的固定阶段')
        for _ in range(3):
            try: row=self._claim(job_id=job_id,handle=handle,runner_kind=runner_kind,source=source,stream=stream,offset=offset,body=body);break
            except PluginConflictError:continue
        else:raise Conflict('平台日志写入意图并发冲突')
        p=row.fields['payload_json'];lines=_line_count(body)
        if p['state']=='committed':return self._result(p,False,lines)
        if not p['key'].startswith('business-log:'):
            # Only an authoritative guarded-object 404 permits changing a pending
            # pre-cutover intent. Unavailability/conflict must not masquerade as absent.
            if self.deps.immutable_read is None:raise Conflict('历史平台日志保护存储不可用')
            try:
                confirmed=self.deps.immutable_read(p['key'],p['digest'],p['size'])
            except PluginUnavailableError as exc:
                if exc.code!='GUARDED_OBJECT_MISSING':raise
                for _ in range(3):
                    try:p=self._upgrade_missing(str(row.key.id),p);break
                    except PluginConflictError:continue
                else:raise Conflict('平台日志历史意图切换并发冲突')
                if p['state']=='committed':return self._result(p,False,lines)
            else:
                if type(confirmed) is not bytes or len(confirmed)!=p['size'] or _sha(confirmed)!=p['digest']:
                    raise Conflict('历史平台日志写入后校验失败')
        if p['key'].startswith('business-log:'):
            if self.deps.business_commit_platform is None:raise Conflict('平台业务日志存储不可用')
            result=self.deps.business_commit_platform(str(row.key.id),body)
            if (not isinstance(result,Mapping) or result.get('event_id')!=p['key'][len('business-log:platform:'):]
                    or result.get('status') not in ('accepted','duplicate','staged')):
                raise Conflict('平台业务日志尚未获得持久化凭证')
        for _ in range(3):
            try: result,event_id=self._finalize(str(row.key.id),p,lines,body=body);break
            except PluginConflictError:continue
        else:raise Conflict('平台日志持久化并发冲突')
        if event_id is not None and self.deps.publish_reliable_event is not None:
            try:self.deps.publish_reliable_event(event_id)
            except Exception:
                from src.plugin_sdk import Log
                Log.warning('[training-core] platform log outbox push deferred')
        return result

    def push(self,intent_id):
        """按意图 ID 读取业务日志或历史对象并发送到实时日志通道。

        校验意图归属、任务执行身份与正文摘要；任务
        已切换执行身份时静默跳过，推送成功后登记可观测性任务。

        Args:
            intent_id: 推送写入意图 ID。

        Raises:
            Conflict: 意图不存在、未提交或对象校验失败。
            IDORError: 任务归属不匹配。
        """
        row=self.data.repository('JobOutboxEvent').get(key=RecordKey(str(intent_id)),select=_FIELDS)
        if row is None:raise Conflict('平台日志推送写入意图不存在')
        job_id=str(row.fields['aggregate_id']);project=str(row.fields['project_id']);p=self._validate_row(row,job_id,project)
        if p['state']!='committed':raise Conflict('平台日志尚未持久化')
        job=self.data.repository('TrainingJob').get(key=RecordKey(job_id),select=('project_id','submitted_by_user_id',
            'runner_exec_handle','runner_kind'))
        if job is None or str(job.fields['project_id'])!=project:raise IDORError('平台日志推送任务归属不匹配')
        if job.fields['runner_exec_handle']!=p['handle'] or job.fields['runner_kind']!=p['runner_kind']:return
        if p['key'].startswith('business-log:'):
            if self.deps.business_read_frame is None:raise Conflict('平台业务日志存储不可用')
            info=self.deps.business_read_frame(job_id,p['key'])
            body=info.get('body')
            if info.get('platform_source')!=p['source'] or info.get('stream')!=p['stream'] or info.get('offset')!=p['offset']:
                raise Conflict('平台业务日志推送身份校验失败')
        else:
            if self.deps.immutable_read is None:raise Conflict('平台日志保护存储不可用')
            body=self.deps.immutable_read(p['key'],p['digest'],p['size'])
        if type(body) is not bytes or len(body)!=p['size'] or _sha(body)!=p['digest']:
            raise Conflict('平台日志推送对象校验失败')
        push=self.deps.push_preparation_log if p['source']=='prep' and self.deps.push_preparation_log else self.deps.push_log
        push(job_id,int(job.fields['submitted_by_user_id']),p['stream'],p['offset'],body,p['log_sequence'])
        self.deps.enqueue_observability(job_id,'runner.log_chunk')
