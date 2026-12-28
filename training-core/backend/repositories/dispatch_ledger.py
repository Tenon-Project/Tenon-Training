"""Private durable singleton dispatch intent and exact contiguous job CAS proof.

No raw job specs, URLs, environment values, credentials or delegated tokens are
persisted. The original dispatch hash binds the immutable projected envelope.
"""
from __future__ import annotations
from src.plugin_sdk.optional_member import read_optional_member
from collections.abc import Mapping
from datetime import timedelta
import re
from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, DataSort, RecordKey, UpdateRecord
from src.plugin_sdk.errors import PluginConflictError
from src.plugin_sdk.time import parse_datetime_value, system_now

EVENT='training.job.dispatch_ledger.v1'
_HANDLE=re.compile(r'dispatch-[a-f0-9]{64}\Z')
_SOURCES=frozenset(('tracking-run','tracking-attempt','tracking-attempt-lifecycle','reliable-open','reliable-metrics','platform-log'))
_FIELDS=('id','aggregate_id','project_id','event_type','idempotency_key','payload_json','published','publish_claimed_at','publish_claim_token','failure_count')
_JOB_FIELDS=('project_id','experiment_id','submitted_by_user_id','state','runner_kind','runner_exec_handle','assigned_node_uuids_json','assigned_gpu_alloc_ids_json')


def _plain(v):
    if isinstance(v,Mapping):return {k:_plain(x) for k,x in v.items()}
    if isinstance(v,(tuple,list)):return [_plain(x) for x in v]
    return v


def _lookup(data,handle):
    if not isinstance(handle,str) or not _HANDLE.fullmatch(handle):return None
    page=data.repository('JobOutboxEvent').list(DataQuery(filters=(DataFilter('idempotency_key','eq','dispatch-ledger:'+handle[9:]),),page_size=2,select=_FIELDS))
    if page.total>1:raise PluginConflictError('dispatch ledger ambiguous')
    if not page.records:return None
    row=page.records[0]
    if row.fields['event_type']!=EVENT or not row.fields['published']:raise PluginConflictError('invalid dispatch ledger')
    return row


def _payload(row):
    p=_plain(row.fields['payload_json'])
    if (set(p)!={'intent','request','actor_user_id','experiment_id','compute','last_job_version','advances','phase','compensation_type'}
        or p['phase'] not in ('issued','committed','done','compensating','compensated') or not isinstance(p['advances'],list)):
        raise PluginConflictError('invalid dispatch ledger payload')
    i,r=p['intent'],p['request']; last=r['expected_job_version']+1
    if (row.fields['idempotency_key']!='dispatch-ledger:'+r['dispatch_id'] or str(row.fields['aggregate_id'])!=r['job_id']
        or str(row.fields['project_id'])!=r['project_id'] or r['exec_handle_id']!='dispatch-'+r['dispatch_id']
        or i['job_id']!=r['job_id'] or i['entry_version']<1 or i['job_version']!=r['expected_job_version']
        or i['project_id']!=r['project_id'] or i['node_uuid']!=r['node_uuid'] or i['runner_kind']!=r['runner_kind']
        or i['runner_plugin_id']!=r['runner_plugin_id'] or [a['allocation_id'] for a in i['allocations']]!=r['allocation_ids']):
        raise PluginConflictError('dispatch ledger identity mismatch')
    for version,source in p['advances']:
        if type(version) is not int or version!=last+1 or source not in _SOURCES:raise PluginConflictError('dispatch version proof gap')
        last=version
    if p['last_job_version']!=last:raise PluginConflictError('dispatch version proof mismatch')
    return p


def active(data,handle):
    row=_lookup(data,handle)
    if row is None:return None
    p=_payload(row)
    return (row,p) if p['phase'] in ('issued','committed') else None


def assigned_cpu_capacity(data, job) -> int | None:
    """Return the immutable CPU reservation for the current singleton dispatch only."""
    handle = read_optional_member(job, lambda member: member.runner_exec_handle, None)
    nodes = tuple(read_optional_member(job, lambda member: member.assigned_node_uuids, ()) or ())
    if not handle or len(nodes) != 1:
        return None
    row = _lookup(data, handle)
    if row is None:
        return None
    p = _payload(row)
    request = p['request']
    if (p['phase'] not in ('committed', 'done')
            or (request['job_id'], request['project_id'], p['experiment_id']) != (
                str(job.id), str(job.project_id), str(job.experiment_id))
            or request['exec_handle_id'] != handle
            or request['runner_kind'] != job.runner_kind
            or p['actor_user_id'] != job.submitted_by_user_id
            or request['node_uuid'] != str(nodes[0])
            or request['allocation_ids'] != list(job.assigned_gpu_alloc_ids)):
        return None
    compute = p['compute']
    if not isinstance(compute, list) or len(compute) != 1:
        return None
    allocation = compute[0]
    if (not isinstance(allocation, Mapping) or allocation.get('node_uuid') != str(nodes[0])
            or type(allocation.get('cpu_count')) is not int or allocation['cpu_count'] <= 0):
        return None
    return allocation['cpu_count']


def block_ordinary_replay(data,handle):
    row=_lookup(data,handle)
    return row is not None and _payload(row)['phase']!='done'


def _current_ledger(data,job_id):
    candidates=data.repository('JobOutboxEvent').list(DataQuery(filters=(DataFilter('aggregate_id','eq',job_id),DataFilter('event_type','eq',EVENT)),page_size=500,select=_FIELDS))
    if candidates.total==0:return None,None
    if candidates.total!=len(candidates.records):raise PluginConflictError('dispatch ledger scan incomplete')
    job=data.repository('TrainingJob').get(key=RecordKey(job_id),select=('runner_exec_handle','runner_kind'))
    if job is None:return None,None
    handle=str(job.fields.get('runner_exec_handle') or '')
    current=None
    for row in candidates.records:
        p=_payload(row)
        if p['request']['exec_handle_id']==handle:
            if current is not None:raise PluginConflictError('dispatch ledger current identity ambiguous')
            current=p
        elif p['phase'] in ('issued','compensating'):raise PluginConflictError('存在尚未确认回收的旧派发，禁止重新分配')
    return handle,current


def require_issue_resolved(data,job_id,*,allow_venv_cleanup=False):
    _handle,p=_current_ledger(data,job_id)
    if p is None or p['phase'] not in ('issued','compensating'):return
    if p['phase']=='compensating':
        job=data.repository('TrainingJob').get(key=RecordKey(job_id),select=('state','actual_gpu_hours','finished_at'))
        if job is not None and job.fields['state']=='failed' and job.fields.get('actual_gpu_hours') is not None and job.fields.get('finished_at') is not None:return
        raise PluginConflictError('已证明派发补偿，等待精确资源结算；禁止其他回收路径')
    if allow_venv_cleanup and p['request']['runner_kind']=='venv':
        from .cancellation_fence import pending_fence,cleanup_receipt
        fence=pending_fence(data,job_id);receipt=cleanup_receipt(data,job_id)
        if (fence is not None and receipt is not None and fence.get('exec_handle')==p['request']['exec_handle_id']
            and fence.get('queue_entry_version')==p['intent']['entry_version'] and all(receipt.get(k)==v for k,v in fence.items())):return
    raise PluginConflictError('原派发（'+p['request']['runner_kind']+'）尚未得到节点确认，禁止释放资源或重新派发')


def require_requeue_safe(data,job_id):
    from ..services.reliable_exit import current_exit_for_id
    if current_exit_for_id(data,job_id) is not None:
        raise PluginConflictError("训练进程已退出，正在保护日志和产物；禁止重新派发")
    _handle,p=_current_ledger(data,job_id)
    if p is not None and p['phase'] in ('issued','committed','compensating'):
        raise PluginConflictError('当前派发尚待原执行确认或补偿结算，禁止重新派发')


def require_docker_issue_resolved(data,job_id):
    _handle,p=_current_ledger(data,job_id)
    if p is not None and p['phase']=='issued' and p['request']['runner_kind']=='docker':
        raise PluginConflictError('Docker 初始化结果尚未得到节点确认，暂不允许停止、重置或释放资源；系统正在核对原执行')


def require_reset_safe(data,job_id,dispatch_id):
    handle,p=_current_ledger(data,job_id)
    if p is not None and (p['phase'] in ('issued','committed','compensating') or handle!='dispatch-'+dispatch_id):
        raise PluginConflictError('当前派发仍受原执行绑定保护，禁止清除缓存或重新派发')
    row=_lookup(data,'dispatch-'+dispatch_id)
    if row is not None:
        old=_payload(row)
        if old['request']['job_id']!=job_id or old['phase'] in ('issued','committed','compensating'):
            raise PluginConflictError('派发结果仍由原执行接管，禁止清除缓存或重新派发')

def _compute_snapshot(data,job_id):
    from ..scheduler.compute_resources import active_reservations
    rows=list(active_reservations(data,DataFilter('job_id','eq',job_id)))
    if len(rows)>1:raise PluginConflictError('singleton compute reservations ambiguous')
    return [{'id':str(row.key.id),'node_uuid':str(row.fields['node_uuid']),
             'cpu_count':int(row.fields['cpu_count']),'memory_bytes':int(row.fields['memory_bytes']),
             'version':row.version} for row in rows]


def _assert_allocations(data,p):
    i,r=p['intent'],p['request']
    rows=data.repository('GpuAllocation').list(DataQuery(filters=(DataFilter('job_id','eq',r['job_id']),
        DataFilter('state','in',('reserved','active'))),page_size=500,
        select=('job_id','gpu_device','mig_slice_id','state','released_at')))
    actual={str(row.key.id):row.fields for row in rows.records}
    if rows.total!=len(i['allocations']) or len(actual)!=rows.total:raise PluginConflictError('dispatch allocation count changed')
    for expected in i['allocations']:
        f=actual.get(expected['allocation_id'])
        if f is None or str(f['gpu_device'])!=expected['gpu_device_id'] or str(f.get('mig_slice_id') or '')!=expected['mig_slice_id'] or f['state']!=expected['state'] or f.get('released_at') is not None:
            raise PluginConflictError('dispatch allocation identity changed')
    if _compute_snapshot(data,r['job_id'])!=p['compute'] or any(x['node_uuid']!=r['node_uuid'] for x in p['compute']):
        raise PluginConflictError('dispatch compute reservation changed')


def _assert_bound(data,p):
    i,r=p['intent'],p['request'];job=data.repository('TrainingJob').get(key=RecordKey(r['job_id']),select=_JOB_FIELDS)
    if job is None:raise PluginConflictError('dispatch job absent')
    f=job.fields
    if (str(f['project_id'])!=r['project_id'] or str(f['experiment_id'])!=p['experiment_id'] or f['submitted_by_user_id']!=p['actor_user_id']
        or f['runner_kind']!=r['runner_kind'] or f['runner_exec_handle']!=r['exec_handle_id']
        or list(f['assigned_node_uuids_json'])!=[r['node_uuid']] or list(f['assigned_gpu_alloc_ids_json'])!=r['allocation_ids']):
        raise PluginConflictError('dispatch job binding changed')
    from ..scheduler.repositories import SchedulerDataRepository
    entry=SchedulerDataRepository._terminal_queue_entry_by_job(data.repository('QueueEntry'),r['job_id'])
    if entry is None or entry.id!=i['entry_id'] or entry.gang_id is not None or entry.last_error or entry.state!='allocating' or entry.version!=i['entry_version']:
        raise PluginConflictError('dispatch queue generation changed')
    from .cancellation_fence import pending_fence
    if pending_fence(data,r['job_id']) is not None:raise PluginConflictError('dispatch cancellation pending')
    _assert_allocations(data,p)
    if f['state']=='allocating' and p['phase']=='issued' and job.version==p['last_job_version']:return job,entry
    raise PluginConflictError('dispatch state/version proof failed')


def begin(data,intent,request):
    """Called after exact Core ensure and before any external request."""
    from dataclasses import asdict
    from ..scheduler.repositories import SchedulerDataRepository
    i=asdict(intent);i['transitioned_at']=intent.transitioned_at.isoformat();i['allocations']=list(i['allocations'])
    r=_plain(request)
    with data.transaction() as tx:
        SchedulerDataRepository(data)._acquire_job_allocation_guard(tx,intent.job_id)
        old=_lookup(tx,r['exec_handle_id'])
        if old is not None:
            p=_payload(old)
            if p['intent']!=i or p['request']!=r:raise PluginConflictError('dispatch intent changed')
            return False
        job=tx.repository('TrainingJob').get(key=RecordKey(intent.job_id),select=_JOB_FIELDS)
        if job is None:raise PluginConflictError('dispatch job missing')
        p={'intent':i,'request':r,'actor_user_id':job.fields['submitted_by_user_id'],'experiment_id':str(job.fields['experiment_id']),
           'compute':_compute_snapshot(tx,intent.job_id),'last_job_version':r['expected_job_version']+1,'advances':[],'phase':'issued','compensation_type':''}
        _assert_bound(tx,p)
        tx.repository('JobOutboxEvent').create(CreateRecord({'aggregate_id':intent.job_id,'project_id':intent.project_id,
            'event_type':EVENT,'payload_json':p,'published':True,'publish_claimed_at':system_now()+timedelta(seconds=300)}),
            idempotency_key='dispatch-ledger:'+r['dispatch_id'],select=('event_type',))
        return True


def record_advance(tx,*,job_id,handle,previous,updated,source):
    """Only called by enumerated trusted no-op CAS paths, in SAME transaction."""
    if source not in _SOURCES:raise ValueError('unknown dispatch CAS source')
    row=_lookup(tx,handle)
    if row is None:return # historical or non-scheduler job, unchanged old behavior
    p=_payload(row)
    if p['phase']!='issued':return
    if p['request']['job_id']!=str(job_id) or type(previous) is not int or updated!=previous+1 or p['last_job_version']!=previous:
        raise PluginConflictError('unrecognized dispatch version advance')
    if len(p['advances'])>=10000:raise PluginConflictError('dispatch version proof capacity exceeded')
    p['last_job_version']=updated;p['advances'].append([updated,source])
    tx.repository('JobOutboxEvent').update(row.key,UpdateRecord({'payload_json':p}),expected_version=row.version,select=('event_type',))


def commit_request(data,request):
    row=_lookup(data,request['exec_handle_id'])
    if row is None:return request
    p=_payload(row)
    if p['request']!=request:raise PluginConflictError('dispatch original request differs')
    _assert_bound(data,p)
    return {**request,'expected_job_version':p['last_job_version']-1}


def before_commit(tx,binding):
    row=_lookup(tx,binding.exec_handle_id)
    if row is None:return None
    p=_payload(row);r=p['request']
    fields=('job_id','project_id','node_uuid','runner_kind','runner_plugin_id','dispatch_id','exec_handle_id')
    identities=(binding.job_id,binding.project_id,binding.node_uuid,binding.runner_kind,binding.runner_plugin_id,binding.dispatch_id,binding.exec_handle_id)
    if identities!=tuple(r[k] for k in fields) or tuple(r['allocation_ids'])!=binding.allocation_ids or r['transitioned_at']!=binding.transitioned_at.isoformat():
        raise PluginConflictError('dispatch commit binding mismatch')
    if binding.expected_job_version!=p['last_job_version']-1:raise PluginConflictError('dispatch commit version proof mismatch')
    _assert_bound(tx,p)
    return row,p


def set_phase(tx,row,p,phase):
    p={**p,'phase':phase}
    values={'payload_json':p}
    if phase in ('done','compensated'):values.update({'publish_claimed_at':None,'publish_claim_token':''})
    tx.repository('JobOutboxEvent').update(row.key,UpdateRecord(values),expected_version=row.version,select=('event_type',))


_COMPENSATED_TYPES=frozenset(('RunnerDispatchCompensatedError','RunnerQuotaConflictError','RunnerQuotaUnavailableError',
    'RunnerIsolationAccountUnavailableError','RunnerEntrypointMissingError','RunnerDependencyMissingError','RunnerLaunchArgumentError','RunnerDispatchValidationError'))


def begin_compensation(data,handle,error_type):
    if error_type not in _COMPENSATED_TYPES:raise ValueError('unproven dispatch compensation')
    with data.transaction() as tx:
        row=_lookup(tx,handle)
        if row is None:raise PluginConflictError('compensation ledger absent')
        p=_payload(row)
        if p['phase']=='compensating' and p['compensation_type']==error_type:return
        if p['phase']!='issued':raise PluginConflictError('invalid compensation phase')
        from ..scheduler.repositories import SchedulerDataRepository
        SchedulerDataRepository(data)._acquire_job_allocation_guard(tx,p['request']['job_id'])
        row=_lookup(tx,handle);p=_payload(row);_assert_bound(tx,p)
        p.update(phase='compensating',compensation_type=error_type)
        tx.repository('JobOutboxEvent').update(row.key,UpdateRecord({'payload_json':p,'publish_claimed_at':system_now()+timedelta(seconds=30)}),expected_version=row.version,select=('event_type',))


def require_compensating(tx,handle,job_id,entry):
    row=_lookup(tx,handle)
    if row is None:raise PluginConflictError('compensation proof missing')
    p=_payload(row);r=p['request'];i=p['intent']
    if p['phase']!='compensating' or p['compensation_type'] not in _COMPENSATED_TYPES or r['job_id']!=job_id or entry.id!=i['entry_id']:
        raise PluginConflictError('compensation proof stale')
    job=tx.repository('TrainingJob').get(key=RecordKey(job_id),select=_JOB_FIELDS)
    if job is None or job.fields['runner_exec_handle']!=handle or job.fields['runner_kind']!=r['runner_kind'] or str(job.fields['project_id'])!=r['project_id']:
        raise PluginConflictError('compensation current execution changed')
    if entry.state=='allocating' and entry.version==i['entry_version'] and job.fields['state']=='allocating':
        _assert_bound(tx,{**p,'phase':'issued'})
    elif job.fields['state']!='failed' or entry.state not in ('allocating','done'):
        raise PluginConflictError('compensation queue or terminal changed')
    return row,p


def compensate_in_transaction(tx,handle):
    row=_lookup(tx,handle);p=_payload(row)
    if p['phase']!='compensating':raise PluginConflictError('compensation ledger phase changed')
    set_phase(tx,row,p,'compensated')

def finish_terminal_compensation(data,handle):
    from ..scheduler.repositories import SchedulerDataRepository
    from ..scheduler.compute_resources import active_reservations
    with data.transaction() as tx:
        row=_lookup(tx,handle)
        if row is None:raise PluginConflictError('terminal compensation ledger absent')
        p=_payload(row);r=p['request'];i=p['intent']
        if p['phase']=='compensated':return
        SchedulerDataRepository(data)._acquire_job_allocation_guard(tx,r['job_id'])
        entry=SchedulerDataRepository._terminal_queue_entry_by_job(tx.repository('QueueEntry'),r['job_id'])
        if entry is None or entry.id!=i['entry_id'] or entry.state!='done':raise PluginConflictError('terminal compensation queue incomplete')
        row,p=require_compensating(tx,handle,r['job_id'],entry)
        job=tx.repository('TrainingJob').get(key=RecordKey(r['job_id']),select=('state','actual_gpu_hours','finished_at'))
        if job is None or job.fields['state']!='failed' or job.fields.get('actual_gpu_hours') is None or job.fields.get('finished_at') is None:
            raise PluginConflictError('terminal compensation settlement incomplete')
        if tx.repository('GpuAllocation').list(DataQuery(filters=(DataFilter('job_id','eq',r['job_id']),DataFilter('state','in',('reserved','active'))),page_size=1,select=('job_id',))).total or tuple(active_reservations(tx,DataFilter('job_id','eq',r['job_id']))):
            raise PluginConflictError('terminal compensation retains resources')
        set_phase(tx,row,p,'compensated')


def finish(data,handle,phase):
    with data.transaction() as tx:
        row=_lookup(tx,handle)
        if row is None:return
        p=_payload(row)
        if phase=='done' and p['phase']=='committed' or phase=='compensated' and p['phase']=='compensating':set_phase(tx,row,p,phase)
