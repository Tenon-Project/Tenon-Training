"""有界精确的单条目派发恢复，绝不重放常规 Runner 执行器。"""
from __future__ import annotations
from datetime import timedelta
from uuid import uuid4
from src.plugin_sdk import Log
from src.plugin_sdk.data import DataQuery,DataFilter,DataSort,RecordKey,UpdateRecord
from src.plugin_sdk.time import system_now,parse_datetime_value
from src.plugin_sdk.errors import PluginConflictError
from ...repositories import dispatch_ledger as ledger
from ..repositories import SchedulerDataRepository
from .scheduler_tick_v3 import SingleEntryDispatchIntent,DispatchAllocation,acknowledge_single_entry_dispatch
from .scheduler_delivery_v3 import _envelope_payload,_receipt_from_runner_result,_core_request,_validate_core_result

API='training.runner.dispatch.reconcile.v3'
_BACKOFF=(15,30,60,120,300)

def _intent(p):
    """从台账载荷还原单条目派发意图及其分配记录。"""
    i=p['intent'];return SingleEntryDispatchIntent(**{**i,'transitioned_at':parse_datetime_value(i['transitioned_at']),
        'allocations':tuple(DispatchAllocation(**a) for a in i['allocations'])})

def _claim(data,row,now):
    """按 CAS 认领一条到期且处于未收敛相位的派发台账行。

    Args:
        data: 声明式数据网关。
        row: 待认领的台账 outbox 行。
        now: 当前时间基准，用于比较认领租约到期时间。

    Returns:
        (认领令牌, 台账载荷, 失败计数) 三元组；版本不符、相位不符或租约未到期时返回 None。
    """
    with data.transaction() as tx:
        rr=tx.repository('JobOutboxEvent').get(key=row.key,select=ledger._FIELDS)
        if rr is None or rr.version!=row.version:return None
        p=ledger._payload(rr);due=parse_datetime_value(rr.fields.get('publish_claimed_at'))
        if p['phase'] not in ('issued','committed','compensating') or due is None or due>now:return None
        token='dispatch-reconcile:'+uuid4().hex;count=min(int(rr.fields.get('failure_count') or 0)+1,2**31-1)
        tx.repository('JobOutboxEvent').update(rr.key,UpdateRecord({'publish_claim_token':token,
            'publish_claimed_at':now+timedelta(seconds=300),'failure_count':count}),expected_version=rr.version,select=('event_type',))
        return token,p,count

def _reschedule(data,row,token,count,now):
    """释放本轮认领并按退避档位设置下次重试时间；认领已被他人接管时跳过。"""
    with data.transaction() as tx:
        rr=tx.repository('JobOutboxEvent').get(key=row.key,select=ledger._FIELDS)
        if rr is None or rr.fields.get('publish_claim_token')!=token:return
        p=ledger._payload(rr)
        if p['phase'] not in ('issued','committed','compensating'):return
        tx.repository('JobOutboxEvent').update(rr.key,UpdateRecord({'publish_claim_token':'',
            'publish_claimed_at':now+timedelta(seconds=_BACKOFF[min(count-1,len(_BACKOFF)-1)])}),expected_version=rr.version,select=('event_type',))

def _ack_proven(data,p):
    """核实派发已被真实收敛：提交证据完整时确认队列分配，终态时校验全部结算证据。

    Args:
        data: 声明式数据网关。
        p: 派发台账载荷，含 intent 与 request。

    Returns:
        True 表示任务已达终态且证据齐全可退役台账；False 表示仍需常规确认。

    Raises:
        PluginConflictError: 任务绑定漂移、提交证据缺失或不匹配、终态未结算、
            队列未回收、预留未释放、清理证据缺失或终态采集 ACK 不完整。
    """
    # 提交与 attempt、派发 outbox 在同一事务内标记；
    # 只确认已存在的队列分配，绝不虚构状态或启动时间。
    r=p['request'];job=data.repository('TrainingJob').get(key=RecordKey(r['job_id']),select=ledger._JOB_FIELDS+('finished_at','actual_gpu_hours'))
    if job is None:raise PluginConflictError('reconcile job absent')
    f=job.fields
    terminal=f['state'] in ('completed','failed','cancelled','preempted')
    if (f['state'] not in ('dispatching','running','completed','failed','cancelled','preempted') or f['runner_exec_handle']!=r['exec_handle_id'] or f['runner_kind']!=r['runner_kind']
        or str(f['project_id'])!=r['project_id'] or tuple(f['assigned_node_uuids_json'])!=(r['node_uuid'],)
        or list(f['assigned_gpu_alloc_ids_json'])!=r['allocation_ids']):raise PluginConflictError('committed dispatch binding changed')
    from ...repositories.cancellation_fence import pending_fence
    if pending_fence(data,r['job_id']) is not None and not terminal:raise PluginConflictError('cancel pending')
    receipts=data.repository('JobOutboxEvent').list(DataQuery(filters=(DataFilter('idempotency_key','eq','scheduler-dispatch:'+r['dispatch_id']),),page_size=2,select=('event_type','payload_json')))
    if receipts.total!=1:raise PluginConflictError('commit outbox proof absent')
    fct=receipts.records[0].fields;value=fct['payload_json']
    if fct['event_type']!='training.job.dispatch_committed.v3' or any(value.get(k)!=r[k] for k in ('job_id','project_id','node_uuid','dispatch_id','exec_handle_id','runner_kind','runner_plugin_id')) or list(value.get('allocation_ids') or ())!=r['allocation_ids']:
        raise PluginConflictError('commit outbox proof mismatch')
    page=data.repository('TrainingJobAttempt').list(DataQuery(filters=(DataFilter('job_id','eq',r['job_id']),DataFilter('runner_exec_handle','eq',r['exec_handle_id'])),page_size=2,
        select=('job_id','project_id','runner_kind','runner_exec_handle','state','assigned_node_uuids_json','assigned_gpu_alloc_ids_json')))
    if page.total!=1:raise PluginConflictError('committed attempt missing')
    a=page.records[0].fields
    if (str(page.records[0].key.id)!=str(value.get('attempt_id')) or str(a['project_id'])!=r['project_id'] or a['runner_kind']!=r['runner_kind'] or a['runner_exec_handle']!=r['exec_handle_id']
        or tuple(a['assigned_node_uuids_json'])!=(r['node_uuid'],) or list(a['assigned_gpu_alloc_ids_json'])!=r['allocation_ids']
        or (f['state']=='running' and a['state']!='running')):raise PluginConflictError('committed attempt binding changed')
    if not terminal:return False
    # 已达终态的任务不做任何合成 ACK 或资源释放。
    # 只退役有精确持久结算与已证实清理/队列回收的记录。
    if f.get('finished_at') is None or f.get('actual_gpu_hours') is None or a['state'] not in ('completed','failed','cancelled','preempted','killed'):
        raise PluginConflictError('terminal dispatch not settled')
    entry=SchedulerDataRepository._terminal_queue_entry_by_job(data.repository('QueueEntry'),r['job_id'])
    if entry is None or entry.id!=p['intent']['entry_id'] or entry.state!='done' or entry.version<p['intent']['entry_version']+1:
        raise PluginConflictError('terminal queue not reclaimed')
    allocs=data.repository('GpuAllocation').list(DataQuery(filters=(DataFilter('job_id','eq',r['job_id']),DataFilter('state','in',('reserved','active'))),page_size=1,select=('job_id',)))
    from ..compute_resources import active_reservations
    if allocs.total or tuple(active_reservations(data,DataFilter('job_id','eq',r['job_id']))):raise PluginConflictError('terminal reservations not released')
    if r['runner_kind']=='venv' and pending_fence(data,r['job_id']) is not None:
        from ...repositories.cancellation_fence import require_cleanup
        require_cleanup(data,r['job_id'])
    observations=data.repository('JobOutboxEvent').list(DataQuery(filters=(DataFilter('aggregate_id','eq',r['job_id']),
        DataFilter('event_type','eq','training.observed.runner.cleanup.completed.verified')),page_size=500,select=('payload_json',)))
    if observations.total!=len(observations.records):raise PluginConflictError('cleanup evidence scan incomplete')
    valid=False
    for row in observations.records:
        x=row.fields['payload_json']
        if (x.get('verified_source_plugin')==r['runner_plugin_id']==x.get('source_plugin') and x.get('job_id')==r['job_id']
            and x.get('project_id')==r['project_id'] and x.get('runner_kind')==r['runner_kind'] and x.get('node_uuid')==r['node_uuid']
            and x.get('exec_handle_id')==r['exec_handle_id']==x.get('handle_id')
            and x.get('container_id' if r['runner_kind']=='docker' else 'process_id')):valid=True
    if not valid:raise PluginConflictError('verified runner cleanup proof absent')
    # 即使旧队列恰好上报 done，也必须具备精确的形式游标封版与终态节点 ACK。
    # 仅有计数不能当作清理证明。
    cursors=data.repository('TrainingReliableOutputCursor').list(DataQuery(filters=(DataFilter('job_id','eq',r['job_id']),DataFilter('exec_handle_id','eq',r['exec_handle_id']),DataFilter('node_uuid','eq',r['node_uuid'])),page_size=2,select=('terminal_final_sequence','terminal_ack_sequence','next_sequence')))
    if cursors.total!=1:raise PluginConflictError('terminal capture proof absent')
    c=cursors.records[0].fields
    if c['terminal_final_sequence'] is None or c['terminal_ack_sequence']!=c['terminal_final_sequence'] or c['next_sequence']!=c['terminal_final_sequence']+1:
        raise PluginConflictError('terminal capture ACK incomplete')
    return True


def _retire_issued_venv_cancel(data,row,p):
    """只有既有取消协议的精确证明齐全时，才退役未提交的 Venv 派发台账。

    Args:
        data: 声明式数据网关。
        row: 处于 issued 相位的台账 outbox 行。
        p: 派发台账载荷。

    Returns:
        True 表示已把台账置为 done 并退役；证据不足时返回 False 不做任何改动。
    """
    from ...repositories.cancellation_fence import pending_fence,cleanup_receipt
    from ..compute_resources import active_reservations
    r=p['request'];i=p['intent']
    with data.transaction() as tx:
        SchedulerDataRepository(data)._acquire_job_allocation_guard(tx,r['job_id'])
        current=tx.repository('JobOutboxEvent').get(key=row.key,select=ledger._FIELDS)
        if current is None:return False
        q=ledger._payload(current)
        if q['phase']!='issued' or q['request']!=r:return False
        fence=pending_fence(tx,r['job_id']);receipt=cleanup_receipt(tx,r['job_id'])
        if (fence is None or receipt is None or fence.get('exec_handle')!=r['exec_handle_id'] or fence.get('node_uuid')!=i['node_uuid']
            or fence.get('queue_entry_version')!=i['entry_version'] or any(receipt.get(k)!=v for k,v in fence.items())):return False
        job=tx.repository('TrainingJob').get(key=RecordKey(r['job_id']),select=ledger._JOB_FIELDS+('finished_at','actual_gpu_hours'))
        if (job is None or job.fields['state']!='cancelled' or job.fields['runner_exec_handle']!=r['exec_handle_id']
            or job.fields.get('finished_at') is None or job.fields.get('actual_gpu_hours') is None):return False
        entry=SchedulerDataRepository._terminal_queue_entry_by_job(tx.repository('QueueEntry'),r['job_id'])
        if entry is None or entry.id!=i['entry_id'] or entry.state!='done':return False
        if tx.repository('GpuAllocation').list(DataQuery(filters=(DataFilter('job_id','eq',r['job_id']),DataFilter('state','in',('reserved','active'))),page_size=1,select=('job_id',))).total or tuple(active_reservations(tx,DataFilter('job_id','eq',r['job_id']))):return False
        cursors=tx.repository('TrainingReliableOutputCursor').list(DataQuery(filters=(DataFilter('job_id','eq',r['job_id']),DataFilter('exec_handle_id','eq',r['exec_handle_id']),DataFilter('node_uuid','eq',r['node_uuid'])),page_size=2,select=('terminal_final_sequence','terminal_ack_sequence','next_sequence')))
        if cursors.total>1:return False
        if cursors.total==1:
            c=cursors.records[0].fields
            if c['terminal_final_sequence'] is None or c['terminal_ack_sequence']!=c['terminal_final_sequence'] or c['next_sequence']!=c['terminal_final_sequence']+1:return False
        ledger.set_phase(tx,current,q,'done')
        return True


def _verify_venv_attempt(data, request, receipt):
    page = data.repository("TrainingJobAttempt").list(DataQuery(
        filters=(DataFilter("job_id", "eq", request["job_id"]),
                 DataFilter("runner_exec_handle", "eq", request["exec_handle_id"])),
        page_size=2, select=("project_id", "runner_kind", "state",
                             "runner_resource_id", "assigned_node_uuids_json"),
    ))
    if page.total != 1 or len(page.records) != 1:
        raise PluginConflictError("Venv 执行记录缺失或不唯一")
    fields = page.records[0].fields
    if (str(fields["project_id"]) != request["project_id"] or fields["runner_kind"] != "venv"
            or fields["state"] != "running" or fields["runner_resource_id"] != receipt.resource_id
            or list(fields["assigned_node_uuids_json"]) != [receipt.node_uuid]):
        raise PluginConflictError("Venv 进程回执与执行记录不一致")


def run_due_dispatch_reconciles(plugin,adapter,repository,*,now=None,limit=5):
    """扫描到期的派发台账并逐条精确恢复，返回本轮成功恢复的条数。

    Args:
        plugin: training-core 插件实例，提供数据网关与调用委托签发能力。
        adapter: 派发适配器，负责构造信封与向 Core/Runner 投递。
        repository: 调度器声明式数据仓储。
        now: 时间基准，缺省取系统当前时间。
        limit: 本轮最多处理的台账条数，硬上限 10。

    Returns:
        本轮成功恢复（含补偿重试与台账退役）的条数。
    """
    now=now or system_now();data=plugin.ctx.data
    page=data.repository('JobOutboxEvent').list(DataQuery(filters=(DataFilter('event_type','eq',ledger.EVENT),DataFilter('published','eq',True),DataFilter('publish_claimed_at','lt',now)),
        page_size=min(limit,10),ordering=(DataSort('created_at'),DataSort('id')),select=ledger._FIELDS))
    recovered=0
    for row in page.records:
        try:claim=_claim(data,row,now)
        except PluginConflictError:continue
        if claim is None:continue
        token,p,count=claim
        try:
            intent=_intent(p);request=p['request']
            if p['phase']=='compensating':
                from .scheduler_delivery_v3 import _schedule_compensated_retry
                from src.plugin_sdk.runner_dispatch import RunnerDispatchCompensatedError
                if _schedule_compensated_retry(repository,intent.job_id,RunnerDispatchCompensatedError('durable exact compensation proof'),adapter.deliver_core,
                    ledger_handle=request['exec_handle_id'],error_type_override=p['compensation_type']):recovered+=1
                continue
            if p['phase']=='issued':
                if intent.runner_kind == "venv":
                    from ...repositories.cancellation_fence import pending_fence
                    if pending_fence(data, intent.job_id) is not None:
                        if _retire_issued_venv_cancel(data, row, p):
                            recovered += 1
                        continue
                elif intent.runner_kind != "docker":
                    continue
                ledger._assert_bound(data,p)
                envelope,payload=_envelope_payload(adapter.build_envelope(intent),intent=intent)
                if _core_request(intent=intent,envelope=envelope)!=request:raise PluginConflictError('original immutable envelope no longer matches')
                lease=plugin.host_issue_invocation_delegation(caller_plugin_id='training-core',target_plugin_id=intent.runner_plugin_id,
                    api_name=API,final_user_id=p['actor_user_id'],project_ids=(intent.project_id,),purpose=f"training-dispatch:{request['dispatch_id']}",
                    expires_at=int(system_now().timestamp())+300)
                result=adapter.deliver_runner(intent.runner_plugin_id,API,lease.reference,payload)
                receipt = _receipt_from_runner_result(result, envelope=envelope, intent=intent)
                if intent.runner_kind == "venv":
                    _verify_venv_attempt(data, request, receipt)
                adjusted=repository.rebase_dispatch_commit(request);callback={**adjusted,'allocation_ids':list(adjusted['allocation_ids'])}
                committed=adapter.deliver_core('training.job.dispatch.commit.v3',callback)
                _validate_core_result(committed,request=adjusted,callback_request=callback,operation='commit')
                fresh=ledger.active(data,request['exec_handle_id'])
                if fresh is None or fresh[1]['phase']!='committed':raise PluginConflictError('commit proof absent')
                p=fresh[1]
            terminal_reclaimed=_ack_proven(data,p)
            if not terminal_reclaimed:
                acknowledge_single_entry_dispatch(repository,intent=intent)
                from .scheduler_live_v3 import promote_dispatched_job_running
                promote_dispatched_job_running(
                    plugin,
                    adapter.deliver_core,
                    job_id=intent.job_id,
                    exec_handle_id=request['exec_handle_id'],
                    runner_kind=intent.runner_kind,
                )
            repository.finish_dispatch_ledger(request['exec_handle_id'],'done')
            recovered+=1
        except Exception as exc:
            Log.warning(f'[training-core] exact dispatch reconciliation retained: {type(exc).__name__}')
        finally:
            try:_reschedule(data,row,token,count,system_now())
            except PluginConflictError:pass
    return recovered
