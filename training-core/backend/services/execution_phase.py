"""只读公开的执行阶段投影：把调度器协议状态与用户可见进度分离。"""
from __future__ import annotations

from src.plugin_sdk.optional_member import read_optional_member
from datetime import datetime, timezone

from src.plugin_sdk.data import DataFilter, DataQuery, DataSort

TERMINAL = frozenset({'completed', 'failed', 'cancelled', 'preempted', 'deleted'})
INITIAL_STATES = frozenset({'queued', 'allocating', 'dispatching'})


def _as_datetime(value):
    """把时间值解析为 datetime；无法解析时返回 None。"""
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            return None
    return None


def confirmed_run_start(job, data=None):
    """使用当前尝试的证据确认实际启动时间；旧终态回退时间戳不算证据。

    Args:
        job: 训练作业记录。
        data: 可选数据源，用于查询尝试级记录。

    Returns:
        实际启动时间；无可靠证据时返回 None。
    """
    state = str(read_optional_member(job, lambda member: member.state, '') or '')
    started = _as_datetime(read_optional_member(job, lambda member: member.started_at, None))
    finished = _as_datetime(read_optional_member(job, lambda member: member.finished_at, None))
    if state == 'running':
        return started
    if state not in TERMINAL:
        return None
    handle = str(read_optional_member(job, lambda member: member.runner_exec_handle, '') or '')
    if handle and data is not None:
        try:
            page = data.repository('TrainingJobAttempt').list(DataQuery(
                filters=(DataFilter('job_id', 'eq', str(job.id)),
                         DataFilter('project_id', 'eq', str(job.project_id)),
                         DataFilter('runner_exec_handle', 'eq', handle)),
                ordering=(DataSort('attempt_no', 'desc'),), page_size=1,
                select=('job_id', 'project_id', 'runner_exec_handle', 'started_at', 'attempt_no'),
            ))
            if page.records:
                fields = page.records[0].fields
                if (str(fields.get('job_id')) == str(job.id)
                        and str(fields.get('project_id')) == str(job.project_id)
                        and fields.get('runner_exec_handle') == handle):
                    attempt_start = _as_datetime(fields.get('started_at'))
                    if attempt_start is not None and (finished is None or attempt_start <= finished):
                        return attempt_start
        except Exception:
            # 旧部署可能没有保留尝试记录；下方按 fail-closed 处理。
            pass
    # 对早于尝试级启动时间的旧记录：成功完成或带真实退出码且
    # 起止时间严格可分的终态可作为启动证据。
    # 旧失败派发曾合成 start == finish，那不是运行过。
    if state == 'completed':
        return started if started and (finished is None or started < finished) else None
    if handle and read_optional_member(job, lambda member: member.exit_code, None) is not None and started and finished and started < finished:
        return started
    return None


def _has_live_allocation(job, repository):
    """判断作业是否存在仍存活的资源分配（GPU 预留或 CPU 计算节点）。"""
    request = read_optional_member(job, lambda member: member.gpu_request_json, {}) or {}
    handle = bool(read_optional_member(job, lambda member: member.runner_exec_handle, None))
    bound_nodes = tuple(read_optional_member(job, lambda member: member.assigned_node_uuids, ()) or ())
    if request.get('kind') == 'cpu' or request.get('vendor') == 'cpu':
        # 纯 CPU 任务即使没有显式算力配额，只要 Core ensure 事务
        # 绑定了 handle 与节点，也算已确认选点。
        return bool((handle and bound_nodes) or repository.reserved_compute_nodes(str(job.id)))
    ids = set(read_optional_member(job, lambda member: member.assigned_gpu_alloc_ids, ()) or ())
    for allocation in repository.list_job_gpu_allocations(str(job.id)):
        if str(allocation.job_id) != str(job.id) or allocation.state not in {'reserved', 'active'}:
            continue
        if not ids or allocation.id in ids:
            return True
    return False


def execution_phase_projection(job, *, data=None, lookup=True):
    """权威的追加式投影；绝不改动调度器的原始状态。

    execution_phase 是当前用户可见状态；execution_stage 是最近到达的
    生命周期位置（失败/取消终态标记需要）。

    Args:
        job: 训练作业记录。
        data: 可选数据源，用于队列条目与退出证明查询。
        lookup: 是否执行需要数据源的扩展查询。

    Returns:
        含 ``execution_phase``、``execution_stage`` 与实际起止时间的字典。
    """
    state = str(job.state)
    actual_start = confirmed_run_start(job, data if lookup else None)
    if state in TERMINAL:
        if state == 'completed':
            stage = 'completed'
        elif actual_start is not None:
            stage = 'running'
        elif (read_optional_member(job, lambda member: member.runner_exec_handle, None) and read_optional_member(job, lambda member: member.assigned_node_uuids, ())) or read_optional_member(job, lambda member: member.failure_type, '') == 'dispatch_retry_exhausted':
            stage = 'initializing'
        elif read_optional_member(job, lambda member: member.failure_type, '') == 'dispatch_prepare_failed':
            stage = 'scheduling'
        else:
            stage = 'queued'
        return {'execution_phase': state, 'execution_stage': stage,
                'actual_started_at': actual_start.isoformat() if actual_start else None}
    if state in {'running', 'dispatching'} and lookup and data is not None:
        from .reliable_exit import current_exit
        proof = current_exit(data, job)
        if proof is not None:
            return {'execution_phase': 'finalizing', 'execution_stage': 'running',
                    'actual_started_at': datetime.fromtimestamp(proof['started_at'], tz=timezone.utc).isoformat(),
                    'actual_finished_at': datetime.fromtimestamp(proof['process']['finished_at'], tz=timezone.utc).isoformat(),
                    'compute_released': proof['released'] is True}
    phase = state
    if state == 'running':
        phase = 'running' if actual_start else 'initializing'
    elif state == 'dispatching':
        # Core 已提交的派发证明资源已选定；实际运行是
        # Runner 侧独立的可信状态迁移。
        phase = 'initializing'
    elif state in {'queued', 'allocating'}:
        phase = 'queued' if state == 'queued' else 'scheduling'
        if lookup and data is not None:
            try:
                from ..scheduler.repositories import SchedulerDataRepository
                repository = SchedulerDataRepository(data)
                entry = repository.get_queue_entry_by_job(str(job.id))
                if (entry is not None and entry.state == 'waiting') or (state == 'queued' and (entry is None or entry.state not in {'allocating', 'ready', 'dispatched'})):
                    # 重排队列条目在等待新的派发纪元；旧的绑定 handle
                    # 或泄漏的预留不代表就绪。
                    return {'execution_phase': 'queued', 'execution_stage': 'queued', 'actual_started_at': None}
                phase = 'scheduling'
                if _has_live_allocation(job, repository):
                    phase = 'initializing'
            except Exception:
                # 读取失败绝不把调度升级为运行，也不暴露其他任务的
                # 分配；已提交的派发在上方已处理。
                pass
        elif state == 'allocating' and read_optional_member(job, lambda member: member.runner_exec_handle, None) and read_optional_member(job, lambda member: member.assigned_node_uuids, ()):
            # 廉价的纯列表投影：Core 绑定的分配已经证明就绪。
            phase = 'initializing'
    stage = phase if phase in {'queued', 'scheduling', 'initializing', 'running'} else 'queued'
    return {'execution_phase': phase, 'execution_stage': stage,
            'actual_started_at': actual_start.isoformat() if actual_start else None}
