"""受保护训练日志/归档元数据的事务化退役与精确墓碑销毁。

所有外部受保护写入均为不可变条件 PUT；持久同键宿主墓碑可阻止延迟写入方
（包括已被回收的 worker）在删除后复活字节。禁止任何普通 S3 删除/写入。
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
BUSINESS_OUTPUT_DELETE_EVENT = 'training.job.business_output.delete'
ARCHIVE_INTENT_EVENT = 'training.job.guarded_archive.write_intent'
_MAX_ROWS = 100_000
_TERMINAL = frozenset(('completed','failed','cancelled','preempted'))
_CURSOR_FIELDS = ('job_id','project_id','exec_handle_id','node_uuid','runner_kind','next_sequence',
                  'terminal_final_sequence','terminal_ack_sequence','capture_incomplete','old_last_seq')
_RECEIPT_FIELDS = ('cursor_id','job_id','project_id','sequence','stream','stream_offset','byte_size',
                   'redacted_digest','object_key','state','log_sequence','history_only')
_OUTBOX_FIELDS = ('aggregate_id','project_id','event_type','payload_json','published',
                  'publish_claim_token','publish_claimed_at','dead_lettered_at')


def _key(prefix,*parts):
    """以 SHA-256 摘要派生稳定的幂等键。"""
    return prefix+':'+hashlib.sha256('\0'.join(map(str,parts)).encode()).hexdigest()


def _rows(repo,filters,fields,*,ordering=('id',),limit=_MAX_ROWS,page_size=500):
    """分页读取回收范围内的全部记录；总数超限或范围并发变化时抛错拒绝截断。"""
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
    """按项目或任务作用域做安全删除前置校验；存在未归属可靠日志时失败关闭。"""
    if (project_id is None)==(job_id is None):
        raise ValueError('必须指定唯一的可靠日志删除作用域')
    key,value=('project_id',project_id) if project_id is not None else ('job_id',job_id)
    for model in ('TrainingReliableOutputCursor','TrainingReliableOutputReceipt'):
        page=transaction.repository(model).list(DataQuery(filters=(DataFilter(key,'eq',str(value)),),
                                                           page_size=1,select=('job_id',)))
        if page.total or page.records:
            raise Conflict('存在未完成或无归属的可靠训练日志及持久化回执，无法安全删除')
    if project_id is not None:
        # 本事务已退役已知的任务子记录；任何此前遗留的孤儿受保护写入/推送意图
        # 都构成显式的作用域阻断项。
        rows=_rows(transaction.repository('JobOutboxEvent'),(DataFilter('project_id','eq',str(project_id)),
            DataFilter('event_type','in',(LOG_FRAME_EVENT,ARCHIVE_INTENT_EVENT,PLATFORM_LOG_INTENT_EVENT,PLATFORM_LOG_PUSH_EVENT))),
            ('payload_json',),ordering=('id',))
        if any(not isinstance(row.fields['payload_json'],dict) or row.fields['payload_json'].get('retired') is not True for row in rows):
            raise Conflict('存在未归属项目任务的保护日志或归档写入意图，无法安全删除')


def _validate_receipt(cursor,receipt,job,project):
    """校验回执与游标归属一致、已提交且对象键匹配；返回待销毁对象描述。"""
    r=receipt.fields; c=cursor.fields
    if (str(r['cursor_id'])!=str(cursor.key.id) or str(r['job_id'])!=job or str(r['project_id'])!=project
            or r['state']!='committed' or type(r['log_sequence']) is not int or type(r['history_only']) is not bool
            or (r['log_sequence']!=-1 if r['history_only'] else r['log_sequence']<0)):
        raise Conflict('可靠日志回执尚未完整持久化或归属不符')
    size=bounded_int(r['byte_size'],lower=1,upper=LOG_LIMIT)
    digest=digest_text(r['redacted_digest'])
    key=reliable_log_key(job,c['exec_handle_id'],r['stream'],digest,r['stream_offset'])
    from ..services.reliable_logs import business_reference
    reference=business_reference(project,job,c['exec_handle_id'],r['sequence'])
    if r['object_key']==reference:
        return {'key':reference,'digest':digest,'size':size,'kind':'business_log','source_id':str(receipt.key.id)}
    if r['object_key']!=key:
        raise IDORError('可靠日志回收对象键不匹配')
    return {'key':key,'digest':digest,'size':size,'kind':'log','source_id':str(receipt.key.id)}


def validate_archive_intent(payload, *, job, project, experiment=None):
    """校验归档写入意图的对象清单：任务/项目/实验归属、摘要、分块完整性与清单唯一性。"""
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
    """以幂等键登记保护对象销毁意图；已存在相同意图则跳过，不同意图抛错。"""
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
        return  # 此前一次放弃可能已安装墓碑，无需重复登记
    repository.create(CreateRecord({
        'aggregate_id':job,'project_id':project,'event_type':GUARDED_PURGE_EVENT,'payload_json':payload,'published':False,
    }),idempotency_key=identity,select=('event_type',))


def purge_reliable_output_for_job(transaction, *, project_id,job_id,state,version,deletion_scope=None):
    """校验任务终态并登记全部受保护对象的销毁墓碑，返回当前任务 CAS 版本。

    仅供已通过审批的自有任务/项目/实验删除在同一事务内调用的共享助手，
    绝不作为独立的公开删除路由暴露。

    Args:
        transaction: 调用方当前事务的数据客户端。
        project_id: 任务所属项目 UUID。
        job_id: 目标任务 UUID。
        state: 任务终态，必须属于 _TERMINAL 集合。
        version: 调用方已确认的任务并发版本。

    Returns:
        任务当前的并发版本号，供调用方在同一事务内继续 DELETE。

    Raises:
        Conflict: 任务未结束、游标/回执范围不完整或存在未发布事件。
        IDORError: 任务或回执归属与声明作用域不匹配。
    """
    project,job=uuid_text(str(project_id)),uuid_text(str(job_id))
    if state not in _TERMINAL:
        raise Conflict('任务未结束，无法安全回收可靠日志')
    cursors=transaction.repository('TrainingReliableOutputCursor'); receipts=transaction.repository('TrainingReliableOutputReceipt')
    outbox=transaction.repository('JobOutboxEvent'); job_filter=(DataFilter('job_id','eq',job),)
    from ..services.reliable_batches import BATCH_EVENT,CLEANUP_EVENT,GAP_EVENT,BATCH_MODEL,FIELDS as BATCH_FIELDS,_batch_record
    from ..services.reliable_logs import business_reference
    scope=(DataFilter('aggregate_id','eq',job),DataFilter('event_type','in',(LOG_FRAME_EVENT,BATCH_EVENT,CLEANUP_EVENT,GAP_EVENT,ARCHIVE_INTENT_EVENT,PLATFORM_LOG_INTENT_EVENT,PLATFORM_LOG_PUSH_EVENT)))
    c0=cursors.list(DataQuery(filters=job_filter,page_size=1,select=('job_id',)))
    r0=receipts.list(DataQuery(filters=job_filter,page_size=1,select=('job_id',)))
    i0=outbox.list(DataQuery(filters=scope,page_size=1,select=('event_type',)))
    if not (c0.total or r0.total or i0.total):
        return version  # 首个游标/意图的共享任务 CAS 围栏守住这条遗留路径
    # 先锁定并提升真实任务版本，再检查精确的持久子记录。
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
    purge=[]; expected_push={}; business_refs={}; batch_cursors={}; compacted_batches=[]
    for cursor in cursor_rows:
        c=cursor.fields; final=c['terminal_final_sequence']; ack=c['terminal_ack_sequence']; count=c['next_sequence']
        if (str(c['job_id'])!=job or str(c['project_id'])!=project or type(final) is not int or final < -1
                or type(ack) is not int or ack!=final or type(count) is not int or count!=final+1):
            raise Conflict('可靠日志采集尚未获得实际终态及节点最终确认，无法安全删除')
        # 采集可能已被显式标记为不完整。只要最终捕获序号已被证明闭合并被
        # 节点完全确认，每个已捕获字节仍可安全销毁。
        group=sorted(grouped[str(cursor.key.id)],key=lambda r:r.fields['sequence'])
        boundary=c.get('old_last_seq')
        old_count=count if boundary is None else boundary+1
        if (type(old_count) is not int or not 0<=old_count<=count or len(group)!=old_count
                or any(r.fields['sequence']!=index for index,r in enumerate(group))):
            raise Conflict('可靠日志回执序号不完整，无法安全删除')
        if boundary is not None:
            batch_cursors[str(cursor.key.id)]=c
            pending_rows=_rows(transaction.repository(BATCH_MODEL),
                (DataFilter("cursor_id","eq",str(cursor.key.id)),),BATCH_FIELDS,ordering=("first_seq","id"),page_size=200)
            last=boundary
            for batch in pending_rows:
                meta=_batch_record(batch)
                if meta[0]["state"]!="committed" or batch.fields["first_seq"]<=last or batch.fields["last_seq"]>=count:
                    raise Conflict("终态批次回收范围无效")
                last=batch.fields["last_seq"];compacted_batches.append(batch)
        offsets={'stdout':0,'stderr':0}
        for receipt in group:
            item=_validate_receipt(cursor,receipt,job,project); stream=receipt.fields['stream']
            if receipt.fields['stream_offset']!=offsets[stream]: raise Conflict('可靠日志流偏移不连续')
            offsets[stream]+=item['size']
            if item['kind']=='business_log':
                if not receipt.fields['history_only']:
                    business_refs[item['key']]=(receipt.fields['log_sequence'],stream,item['size'])
            else:
                purge.append(item)
            if not receipt.fields['history_only']:
                expected_push[str(receipt.key.id)]=receipt
    chunks=_rows(transaction.repository('TrainingJobLogChunk'),job_filter,
        ('job_id','project_id','object_key','seq','level','byte_size'),ordering=('seq','id'))
    indexed={}
    for chunk in chunks:
        r=chunk.fields
        if str(r['object_key']).startswith('business-log:'):
            if (str(r['job_id'])!=job or str(r['project_id'])!=project or r['object_key'] in indexed):
                raise IDORError('业务日志索引归属或唯一性无效')
            indexed[r['object_key']]=(r['seq'],r['level'],r['byte_size'])
    seen_push=set(); expected_platform={}; seen_platform=set(); platform_push=[]; manifests={}; retire=[]; batch_seen=set()
    all_cursors={str(c.key.id):c.fields for c in cursor_rows}
    gap_seen=set()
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
        elif v['event_type']==BATCH_EVENT:
            if type(payload) is not dict or set(payload)!={"cursor_id","frames"} or payload["cursor_id"] not in batch_cursors:
                raise Conflict("可靠批次发布回执范围无效")
            c=batch_cursors[payload["cursor_id"]];frames=payload["frames"]
            if type(frames) is not list or not 1<=len(frames)<=8:
                raise Conflict("可靠批次发布回执格式无效")
            for idx,m in enumerate(frames):
                if (type(m) is not dict or m.get("state")!="committed" or m.get("history_only") is not False
                        or type(m.get("sequence")) is not int or not c["old_last_seq"]<m["sequence"]<c["next_sequence"]
                        or idx and m["sequence"]!=frames[idx-1]["sequence"]+1
                        or (payload["cursor_id"],m["sequence"]) in batch_seen
                        or m.get("reference")!=business_reference(project,job,c["exec_handle_id"],m["sequence"])
                        or m.get("stream") not in ("stdout","stderr") or type(m.get("log_sequence")) is not int
                        or m["log_sequence"]<0):
                    raise Conflict("可靠批次发布回执内容无效")
                batch_seen.add((payload["cursor_id"],m["sequence"]))
                if m.get("record_type")=="gap":
                    if (len(frames)!=1 or type(m.get("gap_size")) is not int or not 0<m["gap_size"]<=2**53-1
                            or type(m.get("stream_offset")) is not int or m["stream_offset"]<0
                            or m["stream_offset"]+m["gap_size"]>2**53-1
                            or type(m.get("observed_from_ms")) is not int or type(m.get("observed_to_ms")) is not int
                            or not 0<m["observed_from_ms"]<=m["observed_to_ms"]<=253402300799999):
                        raise Conflict("可靠批次缺口回执内容无效")
                    size=0
                else:
                    size=bounded_int(m.get("byte_size"),lower=1,upper=LOG_LIMIT)
                business_refs[m["reference"]]=(m["log_sequence"],m["stream"],size)
            retire.append((event,{"retired":True,"frame_count":len(frames)}))
        elif v['event_type']==GAP_EVENT:
            cid=payload.get("cursor_id") if type(payload) is dict and set(payload)=={"cursor_id"} else None
            if cid not in all_cursors or cid in gap_seen or all_cursors[cid]["capture_incomplete"] is not True:
                raise Conflict("可靠日志缺口意图范围无效")
            gap_seen.add(cid)
            retire.append((event,{"retired":True}))
        elif v['event_type']==CLEANUP_EVENT:
            if type(payload) is not dict or set(payload)!={"cursor_id"} or payload["cursor_id"] not in batch_cursors:
                raise Conflict("可靠批次清理意图范围无效")
            retire.append((event,{"retired":True}))
        elif v['event_type']==PLATFORM_LOG_INTENT_EVENT:
            try: p=validate_platform_intent(payload,job=job,project=project)
            except ValueError as exc:raise IDORError('平台日志销毁意图非法') from exc
            if p['state']=='committed':expected_platform[str(event.key.id)]=event
            if p['key'].startswith('business-log:'):
                if p['state']=='committed':
                    business_refs[p['key']]=(p['log_sequence'],p['stream'],p['size'])
                if 'legacy_key' in p:
                    purge.append({'kind':'platform_log','source_id':str(event.key.id),'key':p['legacy_key'],'digest':p['digest'],'size':p['size']})
            else:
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
    if indexed!=business_refs:
        raise Conflict('业务日志索引与可靠回执不一致')
    if gap_seen or receipt_rows or any(e.fields['event_type']==PLATFORM_LOG_INTENT_EVENT and e.fields['payload_json'].get('key','').startswith('business-log:') for e in events) or any(c["old_last_seq"]<c["next_sequence"]-1 for c in batch_cursors.values()):
        payload={'job_id':job,'project_id':project}
        identity=_key('business-output-delete',project,job)
        if deletion_scope is not None:
            if (type(deletion_scope) is not dict or set(deletion_scope)!={'type','id','approval_id'}
                    or deletion_scope['type'] not in ('experiment','project')
                    or deletion_scope['type']=='project' and deletion_scope['id']!=project):
                raise IDORError('业务日志级联销毁审批范围非法')
            uuid_text(deletion_scope['id']);uuid_text(deletion_scope['approval_id'])
            payload['deletion_scope']=deletion_scope
            identity=_key('business-output-delete',project,job,deletion_scope['type'],deletion_scope['id'],deletion_scope['approval_id'])
        outbox.create(CreateRecord({'aggregate_id':job,'project_id':project,
            'event_type':BUSINESS_OUTPUT_DELETE_EVENT,'payload_json':payload,'published':False}),
            idempotency_key=identity,select=('event_type',))
    if seen_push!=set(expected_push):
        raise Conflict('可靠日志发布尚未全部完成，无法安全删除')
    if seen_platform!=set(expected_platform):
        raise Conflict('平台日志发布尚未全部完成，无法安全删除')
    for event in platform_push:
        retire.append((event,{'intent_id':event.fields['payload_json']['intent_id'],'retired':True}))
    # 既有归档元数据必须指向一次已捕获的受保护写入意图。
    archive=transaction.repository('ExperimentArchive').list(DataQuery(filters=job_filter,page_size=2,
        select=('job_id','project_id','experiment_id','bundle_object_key','bundle_sha256','bundle_size_bytes')))
    if archive.total>1: raise Conflict('归档身份不唯一')
    for row in archive.records:
        a=row.fields
        if (str(a['job_id'])!=job or str(a['project_id'])!=project or str(a['experiment_id'])!=experiment
                or manifests.get(a['bundle_object_key'])!=(a['bundle_sha256'],a['bundle_size_bytes'])):
            raise Conflict('历史归档缺少受保护写入凭证，无法安全删除')
    # 首个归档意图及其完成记录参与同一个任务 CAS；同键宿主墓碑安装后，
    # 延迟到达的授权写入方已无危害。
    unique={}
    for item in purge:
        old=unique.setdefault(item['key'],item)
        if (old['digest'],old['size'])!=(item['digest'],item['size']):
            raise Conflict('多个写入意图声明不同对象内容')
    for item in unique.values(): _enqueue_tombstone(transaction,project=project,job=job,item=item)
    for event,payload in retire:
        outbox.update(event.key,UpdateRecord({'payload_json':payload}),expected_version=event.version,select=('published',))
    for receipt in receipt_rows: receipts.delete(receipt.key,expected_version=receipt.version)
    for batch in compacted_batches: transaction.repository(BATCH_MODEL).delete(batch.key)
    for cursor in cursor_rows: cursors.delete(cursor.key,expected_version=cursor.version)
    # 退役旧归档声明元数据（不含原始数据），且不新增宽泛的模型删除授权；
    # 受保护的完成路径会复查存活的活任务与精确声明版本。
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
                                    deleting_job_ids: frozenset[str] = frozenset(),deletion_scope=None):
    """项目/实验/单任务自有删除的统一顺序：先回收可靠日志，再回收受保护产物。"""
    version=purge_reliable_output_for_job(transaction,project_id=project_id,job_id=job_id,state=state,version=version,deletion_scope=deletion_scope)
    from ..services.guarded_artifacts import purge_guarded_artifacts_for_job
    return purge_guarded_artifacts_for_job(transaction,project_id=project_id,job_id=job_id,state=state,version=version,
                                           deleting_job_ids=deleting_job_ids)


def consume_guarded_tombstone(record, tombstone):
    """仅允许精确作用域的持久意图调用宿主墓碑；按对象类型校验键与摘要后执行销毁。"""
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
