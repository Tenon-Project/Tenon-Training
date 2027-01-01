"""单实例派发意图的私有持久账本与精确连续任务 CAS 世代证明。

不持久化任何原始任务规格、URL、环境取值、凭据或委派令牌。
原始派发哈希绑定不可变的投影信封。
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
_SOURCES=frozenset(('tracking-run','tracking-attempt','tracking-attempt-lifecycle','reliable-open','reliable-metrics','reliable-batch-index','platform-log'))
_FIELDS=('id','aggregate_id','project_id','event_type','idempotency_key','payload_json','published','publish_claimed_at','publish_claim_token','failure_count')
_JOB_FIELDS=('project_id','experiment_id','submitted_by_user_id','state','runner_kind','runner_exec_handle','assigned_node_uuids_json','assigned_gpu_alloc_ids_json')


def _plain(v):
    """把映射与序列递归转换为可比较的普通字典与列表。"""
    if isinstance(v,Mapping):return {k:_plain(x) for k,x in v.items()}
    if isinstance(v,(tuple,list)):return [_plain(x) for x in v]
    return v


def _lookup(data,handle):
    """按执行句柄读取派发账本记录。

    Raises:
        PluginConflictError: 命中多条记录，或记录的事件类型与发布状态不符。
    """
    if not isinstance(handle,str) or not _HANDLE.fullmatch(handle):return None
    page=data.repository('JobOutboxEvent').list(DataQuery(filters=(DataFilter('idempotency_key','eq','dispatch-ledger:'+handle[9:]),),page_size=2,select=_FIELDS))
    if page.total>1:raise PluginConflictError('dispatch ledger ambiguous')
    if not page.records:return None
    row=page.records[0]
    if row.fields['event_type']!=EVENT or not row.fields['published']:raise PluginConflictError('invalid dispatch ledger')
    return row


def _payload(row):
    """校验并归一账本载荷，复验派发身份与连续版本证明链。

    Raises:
        PluginConflictError: 字段集、阶段、身份、版本证明链或末端版本不符。
    """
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
    """读取仍处于活跃阶段的派发账本。

    Returns:
        ``(记录, 载荷)``；句柄未知或阶段已收敛时返回 ``None``。
    """
    row=_lookup(data,handle)
    if row is None:return None
    p=_payload(row)
    return (row,p) if p['phase'] in ('issued','committed') else None


def assigned_cpu_capacity(data, job) -> int | None:
    """仅在当前单实例派发可被证明时返回其不可变的 CPU 预留。

    Args:
        data: 插件声明式数据客户端。
        job: 任务对象，需带执行句柄、节点、提交人与 GPU 分配信息。

    Returns:
        预留的 CPU 核数；派发不可证明、身份不匹配或非单实例算力时返回 ``None``。
    """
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
    """判断是否应阻断普通重放：账本存在且阶段尚未 done 时为真。"""
    row=_lookup(data,handle)
    return row is not None and _payload(row)['phase']!='done'


def _current_ledger(data,job_id):
    """扫描任务账本，返回当前执行句柄与其载荷。

    发现仍处 issued 或 compensating 的旧派发时直接冲突拒绝。

    Raises:
        PluginConflictError: 扫描不完整、当前身份歧义或存在未确认回收的旧派发。
    """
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
    """要求当前派发已得到节点确认，否则禁止释放资源或重新派发。

    Args:
        data: 插件声明式数据客户端。
        job_id: 任务 ID。
        allow_venv_cleanup: 为真时允许 Venv 派发在清理回执与围栏完全一致后放行。

    Raises:
        PluginConflictError: 派发仍处 issued 或 compensating 且未满足放行条件。
    """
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
    """判断任务是否可以安全重新入队。

    Raises:
        PluginConflictError: 训练进程已退出正在保护日志产物，或当前派发尚待确认。
    """
    from ..services.reliable_exit import current_exit_for_id
    if current_exit_for_id(data,job_id) is not None:
        raise PluginConflictError("训练进程已退出，正在保护日志和产物；禁止重新派发")
    _handle,p=_current_ledger(data,job_id)
    if p is not None and p['phase'] in ('issued','committed','compensating'):
        raise PluginConflictError('当前派发尚待原执行确认或补偿结算，禁止重新派发')


def require_docker_issue_resolved(data,job_id):
    """阻断 Docker 派发在初始化结果未确认时的停止、重置与资源释放。

    Raises:
        PluginConflictError: Docker 派发仍处 issued 阶段。
    """
    _handle,p=_current_ledger(data,job_id)
    if p is not None and p['phase']=='issued' and p['request']['runner_kind']=='docker':
        raise PluginConflictError('Docker 初始化结果尚未得到节点确认，暂不允许停止、重置或释放资源；系统正在核对原执行')


def require_reset_safe(data,job_id,dispatch_id):
    """判断指定派发是否允许清除缓存或重新派发。

    Raises:
        PluginConflictError: 当前派发仍受原执行绑定保护，或该派发结果仍由原执行接管。
    """
    handle,p=_current_ledger(data,job_id)
    if p is not None and (p['phase'] in ('issued','committed','compensating') or handle!='dispatch-'+dispatch_id):
        raise PluginConflictError('当前派发仍受原执行绑定保护，禁止清除缓存或重新派发')
    row=_lookup(data,'dispatch-'+dispatch_id)
    if row is not None:
        old=_payload(row)
        if old['request']['job_id']!=job_id or old['phase'] in ('issued','committed','compensating'):
            raise PluginConflictError('派发结果仍由原执行接管，禁止清除缓存或重新派发')

def _compute_snapshot(data,job_id):
    """读取任务的活跃算力预留快照。

    Raises:
        PluginConflictError: 单实例任务出现多条算力预留。
    """
    from ..scheduler.compute_resources import active_reservations
    rows=list(active_reservations(data,DataFilter('job_id','eq',job_id)))
    if len(rows)>1:raise PluginConflictError('singleton compute reservations ambiguous')
    return [{'id':str(row.key.id),'node_uuid':str(row.fields['node_uuid']),
             'cpu_count':int(row.fields['cpu_count']),'memory_bytes':int(row.fields['memory_bytes']),
             'version':row.version} for row in rows]


def _assert_allocations(data,p):
    """复验 GPU 分配与算力预留和账本记录完全一致。

    Raises:
        PluginConflictError: 分配数量、身份、状态或算力预留发生变化。
    """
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
    """复验任务、队列世代与取消围栏仍与派发账本绑定一致。

    Raises:
        PluginConflictError: 任务缺失、绑定变化、队列世代变化、存在待清理取消，
            或状态与版本证明不成立。
    """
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
    """在 Core 精确 ensure 之后、任何外部请求之前落账派发意图。

    Args:
        data: 插件声明式数据客户端。
        intent: 调度意图。
        request: 派发请求。

    Returns:
        本次是否新建账本；意图与请求完全一致时返回 ``False`` 表示幂等复用。

    Raises:
        PluginConflictError: 意图或请求被改动、任务缺失或绑定证明失败。
    """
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
    """仅由枚举出的可信无副作用 CAS 路径在同一事务内登记版本推进。

    Args:
        tx: 当前数据事务。
        job_id: 任务 ID。
        handle: 执行句柄。
        previous: 推进前的任务版本号。
        updated: 推进后的任务版本号。
        source: 受信任的推进来源。

    Raises:
        ValueError: 来源不在受信任集合内。
        PluginConflictError: 版本推进不被识别或证明容量超限。
    """
    if source not in _SOURCES:raise ValueError('unknown dispatch CAS source')
    row=_lookup(tx,handle)
    if row is None:return  # 历史任务或非调度任务，保持旧行为不变
    p=_payload(row)
    if p['phase']!='issued':return
    if p['request']['job_id']!=str(job_id) or type(previous) is not int or updated!=previous+1 or p['last_job_version']!=previous:
        raise PluginConflictError('unrecognized dispatch version advance')
    if len(p['advances'])>=10000:raise PluginConflictError('dispatch version proof capacity exceeded')
    p['last_job_version']=updated;p['advances'].append([updated,source])
    tx.repository('JobOutboxEvent').update(row.key,UpdateRecord({'payload_json':p}),expected_version=row.version,select=('event_type',))


def commit_request(data,request):
    """把派发请求的期望版本对齐到账本证明的末端版本。

    Args:
        data: 插件声明式数据客户端。
        request: 原始派发请求。

    Returns:
        版本已对齐的请求；无账本时原样返回。

    Raises:
        PluginConflictError: 原始请求与账本不一致或绑定证明失败。
    """
    row=_lookup(data,request['exec_handle_id'])
    if row is None:return request
    p=_payload(row)
    if p['request']!=request:raise PluginConflictError('dispatch original request differs')
    _assert_bound(data,p)
    return {**request,'expected_job_version':p['last_job_version']-1}


def expedite_reconcile(data, handle):
    """Shorten the initial lease only for an unclaimed, still-current dispatch ledger."""
    for attempt in range(3):
        try:
            with data.transaction() as tx:
                row = _lookup(tx, handle)
                if row is None:
                    return
                p = _payload(row)
                if p["phase"] not in ("issued", "committed") or row.fields.get("publish_claim_token"):
                    return
                request = p["request"]
                job = tx.repository("TrainingJob").get(
                    key=RecordKey(request["job_id"]), select=("project_id", "runner_exec_handle", "runner_kind"),
                )
                if (job is None or str(job.fields["project_id"]) != request["project_id"]
                        or job.fields["runner_exec_handle"] != handle or job.fields["runner_kind"] != request["runner_kind"]):
                    return
                due = parse_datetime_value(row.fields.get("publish_claimed_at"))
                now = system_now()
                if due is None or due <= now:
                    return
                tx.repository("JobOutboxEvent").update(
                    row.key, UpdateRecord({"publish_claimed_at": now}),
                    expected_version=row.version, select=("event_type",),
                )
                return
        except PluginConflictError:
            if attempt == 2:
                raise


def before_commit(tx,binding):
    """在提交事务前复验提交绑定与版本证明。

    Raises:
        PluginConflictError: 绑定身份、分配、迁移时间或版本证明不匹配。
    """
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
    """推进账本阶段；进入终态时同时释放发布占用声明。"""
    p={**p,'phase':phase}
    values={'payload_json':p}
    if phase in ('done','compensated'):values.update({'publish_claimed_at':None,'publish_claim_token':''})
    tx.repository('JobOutboxEvent').update(row.key,UpdateRecord(values),expected_version=row.version,select=('event_type',))


_COMPENSATED_TYPES=frozenset(('RunnerDispatchCompensatedError','RunnerQuotaConflictError','RunnerQuotaUnavailableError',
    'RunnerIsolationAccountUnavailableError','RunnerEntrypointMissingError','RunnerDependencyMissingError','RunnerLaunchArgumentError','RunnerDispatchValidationError'))


def begin_compensation(data,handle,error_type):
    """把账本推进到 compensating，仅接受已证明的补偿错误类型。

    Raises:
        ValueError: 错误类型未被证明可补偿。
        PluginConflictError: 账本缺失或阶段不允许补偿。
    """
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
    """复验补偿凭证仍与当前执行、队列条目一致。

    Raises:
        PluginConflictError: 凭证缺失、过期，或当前执行、队列与终态已变化。
    """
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


def is_compensated_preparation_origin(data, *, job_id, handle, runner_kind, node_uuid, project_ids):
    """Prove a stale preparation event without granting write access to its execution."""
    try:
        row = _lookup(data, handle)
        if row is None:
            return False
        p = _payload(row)
    except PluginConflictError:
        return False
    r = p['request']
    if (
        p['phase'] != 'compensated' or p['compensation_type'] not in _COMPENSATED_TYPES
        or r['job_id'] != job_id or r['exec_handle_id'] != handle
        or r['runner_kind'] != runner_kind or r['runner_plugin_id'] != f'training-runner-{runner_kind}'
        or r['node_uuid'] != node_uuid
        or (project_ids and r['project_id'] not in project_ids)
    ):
        return False
    job = data.repository('TrainingJob').get(key=RecordKey(job_id), select=_JOB_FIELDS)
    return (
        job is not None and job.fields['runner_exec_handle'] != handle
        and str(job.fields['project_id']) == r['project_id']
        and str(job.fields['experiment_id']) == p['experiment_id']
        and job.fields['submitted_by_user_id'] == p['actor_user_id']
    )


def _close_compensated_attempt(tx, p):
    """Terminate only the exact attempt bound to the compensated ledger."""
    r = p['request']
    attempts = tx.repository('TrainingJobAttempt')
    result = attempts.list(DataQuery(
        filters=(DataFilter('job_id', 'eq', r['job_id']),
                 DataFilter('runner_exec_handle', 'eq', r['exec_handle_id'])),
        page_size=2,
        select=('job_id', 'project_id', 'experiment_id', 'runner_exec_handle', 'runner_kind',
                'assigned_node_uuids_json', 'assigned_gpu_alloc_ids_json', 'state',
                'failure_type', 'failure_reason', 'finished_at'),
    ))
    if result.total > 1:
        raise PluginConflictError('compensated attempt identity ambiguous')
    if not result.records:
        return
    row = result.records[0]
    f = row.fields
    if (
        str(f['job_id']) != r['job_id'] or str(f['project_id']) != r['project_id']
        or str(f['experiment_id']) != p['experiment_id'] or f['runner_exec_handle'] != r['exec_handle_id']
        or f['runner_kind'] != r['runner_kind']
        or tuple(f['assigned_node_uuids_json'] or ()) != (r['node_uuid'],)
        or tuple(f['assigned_gpu_alloc_ids_json'] or ()) != tuple(r['allocation_ids'])
    ):
        raise PluginConflictError('compensated attempt binding mismatch')
    if f['state'] in ('completed', 'failed', 'cancelled', 'killed'):
        return
    from ..scheduler.services.scheduler_delivery_v3 import _PERMANENT_LAUNCH_FAILURES
    failure_type, failure_reason = _PERMANENT_LAUNCH_FAILURES.get(
        p['compensation_type'], ('dispatch_compensated', 'Runner 派发失败，执行资源已回收。')
    )
    attempts.update(row.key, UpdateRecord({
        'state': 'failed', 'finished_at': f['finished_at'] or system_now(),
        'failure_type': f['failure_type'] or failure_type,
        'failure_reason': f['failure_reason'] or failure_reason,
    }), expected_version=row.version, select=('state',))


def compensate_in_transaction(tx,handle):
    """在调用方事务内把账本阶段收敛为 compensated。

    Raises:
        PluginConflictError: 账本阶段已不是 compensating。
    """
    row=_lookup(tx,handle);p=_payload(row)
    if p['phase']!='compensating' or p['compensation_type'] not in _COMPENSATED_TYPES:
        raise PluginConflictError('compensation ledger phase changed')
    _close_compensated_attempt(tx,p)
    set_phase(tx,row,p,'compensated')

def finish_terminal_compensation(data,handle):
    """在队列完成、任务结算且资源已释放后收敛终态补偿。

    Raises:
        PluginConflictError: 账本缺失、队列未完成、结算未完成或仍占用资源。
    """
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
        _close_compensated_attempt(tx,p)
        set_phase(tx,row,p,'compensated')


def finish(data,handle,phase):
    """按合法前驱阶段收敛账本：committed→done 或 compensating→compensated。"""
    with data.transaction() as tx:
        row=_lookup(tx,handle)
        if row is None:return
        p=_payload(row)
        if phase=='done' and p['phase']=='committed' or phase=='compensated' and p['phase']=='compensating':set_phase(tx,row,p,phase)
