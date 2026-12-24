"""Transactional owned V8 log/archive metadata retirement and exact tombstones.

All external guarded writes are immutable conditional PUTs. A persistent same-
key host tombstone prevents a delayed writer (including a reclaimed worker)
from resurrecting bytes after deletion. No ordinary S3 delete/put is allowed.
"""
from __future__ import annotations
import hashlib
from collections.abc import Mapping
from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, DataSort, RecordKey, UpdateRecord
from ..exceptions import Conflict, IDORError
from ..reliable_log_keys import (
    ARCHIVE_PART_LIMIT, ARCHIVE_TOTAL_LIMIT, LOG_LIMIT, bounded_int, digest_text,
    is_guarded_key, parse_archive_key, parse_reliable_log_key, reliable_log_key, uuid_text,
    PLATFORM_LOG_INTENT_EVENT, PLATFORM_LOG_PUSH_EVENT, PLATFORM_LOG_LIMIT, parse_platform_log_key, validate_platform_intent,
)

LOG_FRAME_EVENT = 'training.job.reliable_log.committed'
GUARDED_PURGE_EVENT = 'training.job.guarded_object.tombstone'
ARCHIVE_INTENT_EVENT = 'training.job.guarded_archive.write_intent'
_MAX_ROWS = 100_000
_TERMINAL = frozenset(('completed','failed','cancelled','preempted'))
_CURSOR_FIELDS = ('job_id','project_id','exec_handle_id','node_uuid','runner_kind','next_sequence',
                  'terminal_final_sequence','terminal_ack_sequence','capture_incomplete')
_RECEIPT_FIELDS = ('cursor_id','job_id','project_id','sequence','stream','stream_offset','byte_size',
                   'redacted_digest','object_key','state','log_sequence','history_only')
_OUTBOX_FIELDS = ('aggregate_id','project_id','event_type','payload_json','published',
                  'publish_claim_token','publish_claimed_at','dead_lettered_at')


def _key(prefix,*parts):
    return prefix+':'+hashlib.sha256('\0'.join(map(str,parts)).encode()).hexdigest()


def _rows(repo,filters,fields,*,ordering=('id',),limit=_MAX_ROWS,page_size=500):
    result=[]; expected=None; page=1
    while True:
        value=repo.list(DataQuery(filters=tuple(filters),select=fields,page=page,page_size=page_size,
                                  ordering=tuple(DataSort(name) for name in ordering)))
        if expected is None:
            expected=value.total
            if type(expected) is not int or expected>limit:
                raise Conflict('可靠训练日志或归档数量超过单次安全回收上限')
        if value.total!=expected:
            raise Conflict('可靠训练日志回收范围已并发变化')
        result.extend(value.records)
        if len(result)>=expected:
            if len(result)!=expected:
                raise Conflict('可靠训练日志回收范围不一致')
            return tuple(result)
        if not value.records:
            raise Conflict('可靠训练日志回收范围不完整')
        page+=1


def assert_no_reliable_output(transaction, *, project_id: str | None = None,job_id: str | None = None) -> None:
    """Fail closed for orphaned or unhandled dimensions after scoped purge."""
    if (project_id is None)==(job_id is None):
        raise ValueError('必须指定唯一的可靠日志删除作用域')
    key,value=('project_id',project_id) if project_id is not None else ('job_id',job_id)
    for model in ('TrainingReliableOutputCursor','TrainingReliableOutputReceipt'):
        page=transaction.repository(model).list(DataQuery(filters=(DataFilter(key,'eq',str(value)),),
                                                           page_size=1,select=('job_id',)))
        if page.total or page.records:
            raise Conflict('存在未完成或无归属的可靠训练日志及持久化回执，无法安全删除')
    if project_id is not None:
        # Known job children have been retired in this transaction; any prior
        # orphaned protected write/push intent is an explicit scope blocker.
        rows=_rows(transaction.repository('JobOutboxEvent'),(DataFilter('project_id','eq',str(project_id)),
            DataFilter('event_type','in',(LOG_FRAME_EVENT,ARCHIVE_INTENT_EVENT,PLATFORM_LOG_INTENT_EVENT,PLATFORM_LOG_PUSH_EVENT))),
            ('payload_json',),ordering=('id',))
        if any(not isinstance(row.fields['payload_json'],dict) or row.fields['payload_json'].get('retired') is not True for row in rows):
            raise Conflict('存在未归属项目任务的保护日志或归档写入意图，无法安全删除')


def _validate_receipt(cursor,receipt,job,project):
    r=receipt.fields; c=cursor.fields
    if (str(r['cursor_id'])!=str(cursor.key.id) or str(r['job_id'])!=job or str(r['project_id'])!=project
            or r['state']!='committed' or type(r['log_sequence']) is not int or type(r['history_only']) is not bool
            or (r['log_sequence']!=-1 if r['history_only'] else r['log_sequence']<0)):
        raise Conflict('可靠日志回执尚未完整持久化或归属不符')
    size=bounded_int(r['byte_size'],lower=1,upper=LOG_LIMIT)
    digest=digest_text(r['redacted_digest'])
    key=reliable_log_key(job,c['exec_handle_id'],r['stream'],digest,r['stream_offset'])
    if r['object_key']!=key:
        raise IDORError('可靠日志回收对象键不匹配')
    return {'key':key,'digest':digest,'size':size,'kind':'log','source_id':str(receipt.key.id)}


def validate_archive_intent(payload, *, job, project, experiment=None):
    if (type(payload) is not dict or set(payload)!={'job_id','project_id','experiment_id','claim_id','claim_version',
            'bundle_sha256','bundle_size','objects'} or payload['job_id']!=job or payload['project_id']!=project
            or experiment is not None and payload['experiment_id']!=experiment):
        raise IDORError('归档写入意图归属不匹配')
    uuid_text(payload['experiment_id']); uuid_text(payload['claim_id']); version=bounded_int(payload['claim_version'])
    bundle=digest_text(payload['bundle_sha256']); total=bounded_int(payload['bundle_size'],lower=1,upper=ARCHIVE_TOTAL_LIMIT)
    values=payload['objects']
    if type(values) is not list or not 2<=len(values)<=ARCHIVE_TOTAL_LIMIT//ARCHIVE_PART_LIMIT+2:
        raise Conflict('归档写入意图对象范围非法')
    seen=set(); parts={}; manifest=None
    for item in values:
        if type(item) is not dict or set(item)!={'key','digest','size'}:
            raise Conflict('归档写入意图对象字段非法')
        key=item['key']; digest=digest_text(item['digest']); size=bounded_int(item['size'],lower=1,upper=ARCHIVE_PART_LIMIT)
        j,e,b,c,kind,index,d,keysize=parse_archive_key(key)
        if (j,e,b,c,d)!=(job,payload['experiment_id'],bundle,version,digest) or key in seen:
            raise IDORError('归档写入意图对象键不匹配')
        seen.add(key)
        if kind=='manifest':
            if manifest is not None or keysize!=size: raise Conflict('归档清单重复或大小不匹配')
            manifest=item
        else:
            if index in parts: raise Conflict('归档分块序号重复')
            parts[index]=item
    if manifest is None or sorted(parts)!=list(range(len(parts))) or sum(x['size'] for x in parts.values())!=total:
        raise Conflict('归档写入意图分块不完整')
    return manifest,tuple(parts[index] for index in range(len(parts)))


def _enqueue_tombstone(transaction, *, project,job,item):
    payload={'job_id':job,'project_id':project,**item}
    repository=transaction.repository('JobOutboxEvent')
    identity=_key('guarded-purge',job,item['key'],item['digest'],item['size'])
    existing=repository.list(DataQuery(filters=(DataFilter('idempotency_key','eq',identity),),page_size=1,
        select=('aggregate_id','project_id','event_type','payload_json')))
    if existing.total:
        if (existing.total!=1 or len(existing.records)!=1 or str(existing.records[0].fields['aggregate_id'])!=job
                or str(existing.records[0].fields['project_id'])!=project
                or existing.records[0].fields['event_type']!=GUARDED_PURGE_EVENT
                or existing.records[0].fields['payload_json']!=payload):
            raise Conflict('保护对象已有不同销毁意图')
        return  # a prior abandonment may already have installed the tombstone
    repository.create(CreateRecord({
        'aggregate_id':job,'project_id':project,'event_type':GUARDED_PURGE_EVENT,'payload_json':payload,'published':False,
    }),idempotency_key=identity,select=('event_type',))


def purge_reliable_output_for_job(transaction, *, project_id,job_id,state,version):
    """Return the current exact job version for the caller's same-tx DELETE.

    This is an internal shared helper for approved owned-job/project/experiment
    deletion, never a public standalone delete route.
    """
    project,job=uuid_text(str(project_id)),uuid_text(str(job_id))
    if state not in _TERMINAL:
        raise Conflict('任务未结束，无法安全回收可靠日志')
    cursors=transaction.repository('TrainingReliableOutputCursor'); receipts=transaction.repository('TrainingReliableOutputReceipt')
    outbox=transaction.repository('JobOutboxEvent'); job_filter=(DataFilter('job_id','eq',job),)
    scope=(DataFilter('aggregate_id','eq',job),DataFilter('event_type','in',(LOG_FRAME_EVENT,ARCHIVE_INTENT_EVENT,PLATFORM_LOG_INTENT_EVENT,PLATFORM_LOG_PUSH_EVENT)))
    c0=cursors.list(DataQuery(filters=job_filter,page_size=1,select=('job_id',)))
    r0=receipts.list(DataQuery(filters=job_filter,page_size=1,select=('job_id',)))
    i0=outbox.list(DataQuery(filters=scope,page_size=1,select=('event_type',)))
    if not (c0.total or r0.total or i0.total):
        return version  # first cursor/intent's shared job CAS fences this legacy path
    # Lock/version-bump the real job before checking exact durable children.
    locked=transaction.repository('TrainingJob').update(RecordKey(job),UpdateRecord({'state':state}),
        expected_version=version,select=('project_id','state','experiment_id'))
    if str(locked.fields['project_id'])!=project or locked.fields['state']!=state:
        raise IDORError('可靠日志回收任务归属不匹配')
    experiment=str(locked.fields['experiment_id'])
    cursor_rows=_rows(cursors,job_filter,_CURSOR_FIELDS,page_size=100)
    receipt_rows=_rows(receipts,job_filter,_RECEIPT_FIELDS,ordering=('sequence','id'))
    events=_rows(outbox,scope,_OUTBOX_FIELDS,ordering=('created_at','id'))
    if not cursor_rows and (receipt_rows or not any(event.fields['event_type']==PLATFORM_LOG_INTENT_EVENT for event in events)):
        raise Conflict('存在无可靠日志游标或平台日志写入凭证的记录，无法安全删除')
    grouped={str(c.key.id):[] for c in cursor_rows}
    for receipt in receipt_rows:
        group=grouped.get(str(receipt.fields['cursor_id']))
        if group is None: raise Conflict('可靠日志回执缺少所属游标')
        group.append(receipt)
    purge=[]; expected_push={}
    for cursor in cursor_rows:
        c=cursor.fields; final=c['terminal_final_sequence']; ack=c['terminal_ack_sequence']; count=c['next_sequence']
        if (str(c['job_id'])!=job or str(c['project_id'])!=project or type(final) is not int or final < -1
                or type(ack) is not int or ack!=final or type(count) is not int or count!=final+1):
            raise Conflict('可靠日志采集尚未获得实际终态及节点最终确认，无法安全删除')
        # Capture may have been explicitly incomplete. A proven closed final
        # captured sequence fully ACKed still makes every captured byte purgeable.
        group=sorted(grouped[str(cursor.key.id)],key=lambda r:r.fields['sequence'])
        if len(group)!=count or any(r.fields['sequence']!=index for index,r in enumerate(group)):
            raise Conflict('可靠日志回执序号不完整，无法安全删除')
        offsets={'stdout':0,'stderr':0}
        for receipt in group:
            item=_validate_receipt(cursor,receipt,job,project); stream=receipt.fields['stream']
            if receipt.fields['stream_offset']!=offsets[stream]: raise Conflict('可靠日志流偏移不连续')
            offsets[stream]+=item['size']; purge.append(item)
            if not receipt.fields['history_only']:
                expected_push[str(receipt.key.id)]=receipt
    seen_push=set(); expected_platform={}; seen_platform=set(); platform_push=[]; manifests={}; retire=[]
    for event in events:
        v=event.fields
        if (str(v['aggregate_id'])!=job or str(v['project_id'])!=project or v['published'] is not True
                or v['publish_claim_token'] or v['publish_claimed_at'] is not None or v['dead_lettered_at'] is not None):
            raise Conflict('可靠日志仍有未完成发布或归档意图，无法安全删除')
        payload=v['payload_json']
        if v['event_type']==LOG_FRAME_EVENT:
            if (type(payload) is not dict or set(payload)!={'receipt_id'} or payload['receipt_id'] not in expected_push
                    or payload['receipt_id'] in seen_push):
                raise Conflict('可靠日志发布回执范围不完整')
            seen_push.add(payload['receipt_id']); retire.append((event,{'receipt_id':payload['receipt_id'],'retired':True}))
        elif v['event_type']==PLATFORM_LOG_INTENT_EVENT:
            try: p=validate_platform_intent(payload,job=job,project=project)
            except ValueError as exc:raise IDORError('平台日志销毁意图非法') from exc
            if p['state']=='committed':expected_platform[str(event.key.id)]=event
            purge.append({'kind':'platform_log','source_id':str(event.key.id),'key':p['key'],'digest':p['digest'],'size':p['size']})
            retire.append((event,{'retired':True,'state':p['state']}))
        elif v['event_type']==PLATFORM_LOG_PUSH_EVENT:
            if type(payload) is not dict or set(payload)!={'intent_id'} or payload['intent_id'] in seen_platform:
                raise Conflict('平台日志发布范围不完整')
            seen_platform.add(payload['intent_id']);platform_push.append(event)
        else:
            manifest,parts=validate_archive_intent(payload,job=job,project=project,experiment=experiment)
            manifests[manifest['key']] = (payload['bundle_sha256'],payload['bundle_size'])
            for item in (*parts,manifest):
                purge.append({**item,'kind':'archive','source_id':str(event.key.id)})
            retire.append((event,{'retired':True,'object_count':len(parts)+1}))
    if seen_push!=set(expected_push):
        raise Conflict('可靠日志发布尚未全部完成，无法安全删除')
    if seen_platform!=set(expected_platform):
        raise Conflict('平台日志发布尚未全部完成，无法安全删除')
    for event in platform_push:
        retire.append((event,{'intent_id':event.fields['payload_json']['intent_id'],'retired':True}))
    # Existing archive metadata must point to a captured guarded write intent.
    archive=transaction.repository('ExperimentArchive').list(DataQuery(filters=job_filter,page_size=2,
        select=('job_id','project_id','experiment_id','bundle_object_key','bundle_sha256','bundle_size_bytes')))
    if archive.total>1: raise Conflict('归档身份不唯一')
    for row in archive.records:
        a=row.fields
        if (str(a['job_id'])!=job or str(a['project_id'])!=project or str(a['experiment_id'])!=experiment
                or manifests.get(a['bundle_object_key'])!=(a['bundle_sha256'],a['bundle_size_bytes'])):
            raise Conflict('历史归档缺少受保护写入凭证，无法安全删除')
    # First archive intent and its completion participate in the same job CAS.
    # A delayed authorized writer is harmless after a same-key host tombstone.
    unique={}
    for item in purge:
        old=unique.setdefault(item['key'],item)
        if (old['digest'],old['size'])!=(item['digest'],item['size']):
            raise Conflict('多个写入意图声明不同对象内容')
    for item in unique.values(): _enqueue_tombstone(transaction,project=project,job=job,item=item)
    for event,payload in retire:
        outbox.update(event.key,UpdateRecord({'payload_json':payload}),expected_version=event.version,select=('published',))
    for receipt in receipt_rows: receipts.delete(receipt.key,expected_version=receipt.version)
    for cursor in cursor_rows: cursors.delete(cursor.key,expected_version=cursor.version)
    # Retire old archive claim metadata (no raw data), without a new broad model
    # delete grant. Guarded completion rechecks a live job and exact claim version.
    claims=transaction.repository('ExperimentArchiveClaim')
    rows=claims.list(DataQuery(filters=job_filter,page_size=1,select=('job_id','project_id','state')))
    if rows.total>1: raise Conflict('归档写入声明不唯一')
    for claim in rows.records:
        if str(claim.fields['project_id'])!=project: raise IDORError('归档写入声明归属不匹配')
        claims.update(claim.key,UpdateRecord({'state':'failed','bundle_object_key':'','bundle_sha256':'',
            'bundle_size_bytes':0,'error_message':'owned job deleted; guarded tombstones queued'}),
            expected_version=claim.version,select=('state',))
    return locked.version


def purge_guarded_owned_job_objects(transaction, *, project_id,job_id,state,version,
                                    deleting_job_ids: frozenset[str] = frozenset()):
    """Shared project/experiment/single-job owned deletion ordering."""
    version=purge_reliable_output_for_job(transaction,project_id=project_id,job_id=job_id,state=state,version=version)
    from ..services.guarded_artifacts import purge_guarded_artifacts_for_job
    return purge_guarded_artifacts_for_job(transaction,project_id=project_id,job_id=job_id,state=state,version=version,
                                           deleting_job_ids=deleting_job_ids)


def consume_guarded_tombstone(record, tombstone):
    """Only exact scoped durable intents can call the host guarded tombstone."""
    payload=record.payload
    if (record.event_type!=GUARDED_PURGE_EVENT or not isinstance(payload,Mapping) or set(payload)!=
            {'job_id','project_id','key','digest','size','kind','source_id'}
            or payload['job_id']!=str(record.aggregate_id) or payload['project_id']!=str(record.project_id)):
        raise IDORError('保护对象销毁意图归属不匹配')
    job=uuid_text(payload['job_id']); uuid_text(payload['project_id']); uuid_text(payload['source_id'])
    key=payload['key']; digest=digest_text(payload['digest'])
    if payload['kind']=='log':
        j,_h,_s,d,_o=parse_reliable_log_key(key); size=bounded_int(payload['size'],lower=1,upper=LOG_LIMIT)
        if j!=job or d!=digest: raise IDORError('可靠日志对象销毁键不匹配')
    elif payload['kind']=='platform_log':
        j,_h,_source,_stream,d,_o=parse_platform_log_key(key); size=bounded_int(payload['size'],lower=1,upper=PLATFORM_LOG_LIMIT)
        if j!=job or d!=digest:raise IDORError('保护平台日志销毁键不匹配')
    elif payload['kind']=='archive':
        j,_e,_b,_v,_k,_i,d,expected_size=parse_archive_key(key); size=bounded_int(payload['size'],lower=1,upper=ARCHIVE_PART_LIMIT)
        if j!=job or d!=digest or expected_size is not None and expected_size!=size:
            raise IDORError('可靠归档对象销毁键不匹配')
    elif payload['kind']=='artifact':
        from ..services.guarded_artifacts import parse_artifact_key, CHUNK_LIMIT
        j,_handle,_transfer,_index,_kind,_offset,d,expected_size=parse_artifact_key(key)
        size=bounded_int(payload['size'],lower=1,upper=CHUNK_LIMIT)
        if j!=job or d!=digest or expected_size is not None and expected_size!=size:
            raise IDORError('保护训练产物销毁键不匹配')
    else:
        raise IDORError('未知保护对象销毁类型')
    result=tombstone(key,digest,size)
    if not isinstance(result,Mapping) or result.get('status')!='tombstoned':
        raise Conflict('保护对象尚未获得不可变销毁凭证')
