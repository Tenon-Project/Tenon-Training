"""Protected preparation and trusted collection logs, with durable write intents.

Nonformal platform logs must never be sent through the old unconditional object
bucket. They have their own exact sources, not formal process frame cursors.
"""
from __future__ import annotations
from collections.abc import Mapping
import hashlib
from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, RecordKey, UpdateRecord
from src.plugin_sdk.errors import PluginConflictError
from ..exceptions import Conflict, IDORError, NotFound
from ..reliable_log_keys import (PLATFORM_LOG_INTENT_EVENT, PLATFORM_LOG_PUSH_EVENT,
    DOCKER_PREPARATION_STAGES, platform_log_key, validate_platform_intent)

_FIELDS=('aggregate_id','project_id','event_type','payload_json','published')
def _sha(data):return hashlib.sha256(data).hexdigest()
def _key(prefix,*parts):return prefix+':'+_sha('\0'.join(map(str,parts)).encode())


def _one(repo,identity):
    page=repo.list(DataQuery(filters=(DataFilter('idempotency_key','eq',identity),),page_size=1,select=_FIELDS))
    if page.total>1:raise Conflict('平台日志写入意图不唯一')
    return page.records[0] if page.records else None


class GuardedPlatformLogStore:
    def __init__(self,data,logs,deps):self.data=data;self.logs=logs;self.deps=deps
    @staticmethod
    def _job(tx,job_id,handle,runner_kind):
        row=tx.repository('TrainingJob').get(key=RecordKey(job_id),select=(
            'project_id','submitted_by_user_id','runner_exec_handle','runner_kind'))
        if row is None:raise NotFound('训练任务不存在')
        if row.fields['runner_exec_handle']!=handle or row.fields['runner_kind']!=runner_kind:
            raise IDORError('平台日志与当前执行身份不匹配')
        return row

    def _claim(self,*,job_id,handle,runner_kind,source,stream,offset,body):
        digest=_sha(body); key=platform_log_key(job_id,handle,source,stream,digest,offset)
        identity=_key('guarded-platform-log',job_id,handle,source,stream,offset)
        with self.data.transaction() as tx:
            job=self._job(tx,job_id,handle,runner_kind);project=str(job.fields['project_id'])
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
                if any(actual[k]!=value for k,value in expected.items() if k not in ('state','log_sequence','chunk_id')):
                    raise Conflict('同一平台日志偏移的写入内容不一致')
            return row

    @staticmethod
    def _validate_row(row,job,project):
        f=row.fields
        if (str(f['aggregate_id'])!=job or str(f['project_id'])!=project or f['event_type']!=PLATFORM_LOG_INTENT_EVENT
                or f['published'] is not True):raise IDORError('平台日志写入意图归属不匹配')
        try:return validate_platform_intent(f['payload_json'],job=job,project=project)
        except ValueError as exc:raise IDORError('平台日志写入意图非法') from exc

    @staticmethod
    def _result(payload,created,lines):
        return {'object_key':payload['key'],'byte_size':payload['size'],'lines_count':lines,
            'ingest':{'created':created,'metrics_created':0,'log_chunk_id':payload['chunk_id'],'seq':payload['log_sequence']}}

    def _finalize(self,row_id,payload,lines,*,body:bytes|None=None):
        with self.data.transaction() as tx:
            job=self._job(tx,payload['job_id'],payload['handle'],payload['runner_kind'])
            repo=tx.repository('JobOutboxEvent'); row=repo.get(key=RecordKey(row_id),select=_FIELDS)
            if row is None:raise Conflict('平台日志写入意图已失效')
            f=self._validate_row(row,payload['job_id'],str(job.fields['project_id']))
            if any(f[k]!=payload[k] for k in f if k not in ('state','log_sequence','chunk_id')):
                raise Conflict('平台日志写入意图已改变')
            if f['state']=='committed':return self._result(f,False,lines),None
            from .log_ingest_v3 import encode_hot_log_text
            hot_text = encode_hot_log_text(body) if body is not None else None
            result=self.logs.ingest_in_transaction(tx,job_id=f['job_id'],object_key=f['key'],byte_size=f['size'],
                lines_count=lines,level=f['stream'],metrics=(),content_text=hot_text)
            f={**f,'state':'committed','log_sequence':result.seq,'chunk_id':result.chunk_id}
            repo.update(row.key,UpdateRecord({'payload_json':f}),expected_version=row.version,select=('event_type',))
            event=repo.create(CreateRecord({'aggregate_id':f['job_id'],'project_id':f['project_id'],
                'event_type':PLATFORM_LOG_PUSH_EVENT,'payload_json':{'intent_id':row_id},'published':False}),
                idempotency_key=_key('guarded-platform-log-push',row_id),select=('event_type',))
            return self._result(f,result.created,lines),str(event.key.id)

    def store(self,*,job_id,handle,runner_kind,source,stream,offset,body):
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
        if self.deps.immutable_write is None or self.deps.immutable_read is None:
            raise Conflict('平台日志保护存储不可用')
        result=self.deps.immutable_write(p['key'],body,p['digest'])
        if (not isinstance(result,Mapping) or result.get('status') not in ('committed','exists_same')
                or result.get('sha256')!=p['digest'] or result.get('size_bytes')!=len(body)):
            raise Conflict('平台日志未获得不可变写入凭证')
        confirmed=self.deps.immutable_read(p['key'],p['digest'],p['size'])
        if type(confirmed) is not bytes or len(confirmed)!=p['size'] or _sha(confirmed)!=p['digest']:
            raise Conflict('平台日志写入后校验失败')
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
        row=self.data.repository('JobOutboxEvent').get(key=RecordKey(str(intent_id)),select=_FIELDS)
        if row is None:raise Conflict('平台日志推送写入意图不存在')
        job_id=str(row.fields['aggregate_id']);project=str(row.fields['project_id']);p=self._validate_row(row,job_id,project)
        if p['state']!='committed':raise Conflict('平台日志尚未持久化')
        job=self.data.repository('TrainingJob').get(key=RecordKey(job_id),select=('project_id','submitted_by_user_id',
            'runner_exec_handle','runner_kind'))
        if job is None or str(job.fields['project_id'])!=project:raise IDORError('平台日志推送任务归属不匹配')
        if job.fields['runner_exec_handle']!=p['handle'] or job.fields['runner_kind']!=p['runner_kind']:return
        if self.deps.immutable_read is None:raise Conflict('平台日志保护存储不可用')
        body=self.deps.immutable_read(p['key'],p['digest'],p['size'])
        if type(body) is not bytes or len(body)!=p['size'] or _sha(body)!=p['digest']:
            raise Conflict('平台日志推送对象校验失败')
        push=self.deps.push_preparation_log if p['source']=='prep' and self.deps.push_preparation_log else self.deps.push_log
        push(job_id,int(job.fields['submitted_by_user_id']),p['stream'],p['offset'],body,p['log_sequence'])
        self.deps.enqueue_observability(job_id,'runner.log_chunk')
