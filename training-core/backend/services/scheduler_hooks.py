"""Scheduler 事件订阅与 Hook 观察，任务状态以 Core 持久记录为准。"""
from __future__ import annotations

import hashlib
import json
import math
import uuid as uuid_mod
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Mapping

from src.plugin_sdk import Log
from src.plugin_sdk.events import PluginEvent
from ..models import JobState
from .scheduler_observations_v3 import SchedulerObservationV3Service


def _extract_aggregate_id(payload: Mapping[str, object]) -> object:
    """从 hook 载荷提取 aggregate_id；缺失时退化为随机 UUID。"""
    # 优先从 hook payload 提取 job_id 作为 outbox aggregate_id 以保持事件可溯源；
    # 缺失时退化为 random UUID（这种 row 仅用于观察，不会驱动业务决策）。
    if isinstance(payload, Mapping):
        for key in ('job_id', 'aggregate_id', 'id'):
            value = payload.get(key)
            if value:
                return value
    return uuid_mod.uuid4()


def _record_observation(event_name: str, payload: Mapping[str, object]) -> None:
    """记录跨插件 hook 的观察事件到 outbox。

    只在 payload 携带可识别的 aggregate（job_id / aggregate_id / id）时入库；
    没有 aggregate 的事件丢到 outbox 后无法定位主体，只会污染事件流和审计快照，
    因此直接丢弃，依靠 publisher 日志做可观测性兜底。
    """
    if not isinstance(payload, Mapping):
        return
    from .. import _get_plugin
    from .timeline import enqueue_job_observability_materialization

    plugin = _get_plugin()
    if plugin is None:
        return
    SchedulerObservationV3Service(
        plugin.ctx.data,
        lambda job_id, reason: enqueue_job_observability_materialization(
            job_id, reason=reason,
        ),
    ).observe(event_name, payload)


def on_gpu_allocated(*args, **kwargs):
    """记录 GPU 分配 Hook 观察事件。"""
    _record_observation('training.scheduler.gpu.allocated', kwargs or (args[0] if args else {}))
    return {'observed': True}


def on_job_dispatched(*args, **kwargs):
    """记录任务派发 Hook 观察事件。"""
    payload = kwargs or (args[0] if args else {})
    _record_observation('training.scheduler.job.dispatched', payload)
    return {'observed': True}


def _advance_pipeline_if_linked(job_id: str, payload: Mapping[str, object]) -> None:
    """如果已完成的任务关联到 PipelineStepRun，则相应地推进或标记流水线。

    当完成步骤存在 PipelineConditional 条件边时，使用
    ``advance_with_conditionals`` 评估条件分支，跳过不满足条件的下游步骤；
    否则回退到标准 ``advance_pipeline_run``。
    """
    from .pipeline import advance_linked_pipeline_for_job

    advance_linked_pipeline_for_job(job_id, payload)


@dataclass(frozen=True, slots=True)
class SchedulerTerminalReceipt:
    """任务终态事件的类型化回执：任务、状态、释放的分配数与实际 GPU 小时数。"""

    job_id: str
    state: str
    released_allocations: int
    actual_gpu_hours: str


def _terminal_receipt(value: object) -> SchedulerTerminalReceipt:
    """严格校验任务终态事件信封并构造类型化回执。

    Args:
        value: 事件总线传入的 PluginEvent。

    Returns:
        终态回执对象。

    Raises:
        PermissionError: 事件发布方不是 training-core 时抛出。
        ValueError: 事件名、字段、任务 id、状态或用量数值非法时抛出。
    """
    if type(value) is not PluginEvent or value.source_plugin != 'training-core':
        raise PermissionError('任务终态事件发布方无效')
    expected_states = {'training.scheduler.job.completed': {JobState.COMPLETED},
        'training.scheduler.job.failed': {JobState.FAILED, JobState.CANCELLED, JobState.PREEMPTED}}
    if value.name not in expected_states or type(value.data) is not dict:
        raise ValueError('任务终态事件信封无效')
    payload = value.data
    if set(payload) != {'job_id', 'state', 'released_allocations', 'actual_gpu_hours'}:
        raise ValueError('任务终态事件字段无效')
    job_id, state = payload['job_id'], payload['state']
    if type(job_id) is not str or type(state) is not str or state not in expected_states[value.name]:
        raise ValueError('任务终态事件身份或状态无效')
    try:
        if str(uuid_mod.UUID(job_id)) != job_id:
            raise ValueError('任务 ID 不是规范 UUID')
    except (ValueError, AttributeError) as exc:
        raise ValueError('任务 ID 无效') from exc
    count, hours = payload['released_allocations'], payload['actual_gpu_hours']
    if type(count) is not int or not 0 <= count <= 2**31 - 1 or type(hours) is not str or len(hours) > 64:
        raise ValueError('任务终态用量无效')
    try:
        amount = Decimal(hours)
    except InvalidOperation as exc:
        raise ValueError('任务终态用量无效') from exc
    if not amount.is_finite() or not Decimal(0) <= amount <= Decimal('1000000000000'):
        raise ValueError('任务终态用量无效')
    return SchedulerTerminalReceipt(job_id, state, count, hours)


def on_job_terminal(value: PluginEvent) -> dict[str, object]:
    """消费任务终态事件：校验回执、推进关联流水线并记录观察。

    Args:
        value: 任务终态 PluginEvent（completed/failed）。

    Returns:
        含 observed 标志的字典；任务状态与回执不符时返回 job_state_mismatch。

    Raises:
        RuntimeError: 插件上下文不可用时抛出。
        ValueError: 任务与流水线项目不一致时抛出。
    """
    from .. import _get_plugin
    from ..repositories.job_queries import JobQueryRepository
    from ..repositories.pipelines import PipelineRepository

    receipt = _terminal_receipt(value)
    plugin = _get_plugin()
    if plugin is None:
        raise RuntimeError('training-core 插件上下文不可用')
    job = JobQueryRepository(plugin.ctx.data).get(receipt.job_id)
    if job is None or job.state != receipt.state:
        return {'observed': False, 'reason': 'job_state_mismatch'}
    repository = PipelineRepository(plugin.ctx.data)
    step = repository.step_run_for_job(receipt.job_id)
    if step is not None:
        run = repository.run(step.pipeline_run_id)
        if run is None or run.project_id != job.project_id:
            raise ValueError('任务与流水线项目不一致')
    payload = {'job_id': receipt.job_id, 'project_id': job.project_id, 'state': receipt.state,
        'released_allocations': receipt.released_allocations, 'actual_gpu_hours': receipt.actual_gpu_hours,
        'exit_code': job.exit_code}
    _advance_pipeline_if_linked(receipt.job_id, payload)
    _record_observation(value.name, payload)
    return {'observed': True}


def on_job_cancelled(*args, **kwargs):
    """处理取消请求事件，推进关联的流水线步骤并记录观察。

    此 handler 消费的是 ``training.scheduler.job.cancel_requested`` 事件
    （调度器实际发布的事件名），而非不存在的 ``scheduler.job.cancelled``。
    """
    payload = kwargs or (args[0] if args else {})
    job_id = payload.get('job_id') if isinstance(payload, Mapping) else None
    if job_id:
        _advance_pipeline_if_linked(str(job_id), {**(payload if isinstance(payload, Mapping) else {}), 'state': 'cancelled'})
    _record_observation('training.scheduler.job.cancel_requested', payload)
    return {'observed': True}


def on_runner_state_changed(*args, **kwargs):
    """记录 Runner 执行状态变化 Hook 观察事件。"""
    payload = kwargs or (args[0] if args else {})
    _record_observation('runner.exec.state_changed', payload)
    return {'observed': True}


def on_verified_runner_cleanup(event: object) -> dict[str, bool]:
    """仅宿主背书的 runner 清理事件才视为环境回收证据并记录观察。"""
    if type(event) is not PluginEvent or event.name not in {'runner.cleanup.completed', 'runner.cleanup.failed'} or type(event.data) is not dict:
        return {'observed': False}
    payload = event.data
    source = event.source_plugin
    if source not in {'training-runner-docker', 'training-runner-venv'} or payload.get('source_plugin') != source or payload.get('runner_kind') != source.removeprefix('training-runner-'):
        return {'observed': False}
    _record_observation(event.name + '.verified', {**payload, 'verified_source_plugin': source})
    return {'observed': True}


def on_runner_cleanup_completed(*args: object, **kwargs: object) -> dict[str, bool]:
    """记录 Runner 清理成功事件，供时间线和故障诊断物化使用。"""
    _record_observation('runner.cleanup.completed', kwargs or (args[0] if args else {}))
    return {'observed': True}


def on_runner_cleanup_failed(*args: object, **kwargs: object) -> dict[str, bool]:
    """记录 Runner 清理失败事件，保留后续重放和人工诊断入口。"""
    _record_observation('runner.cleanup.failed', kwargs or (args[0] if args else {}))
    return {'observed': True}


def on_runner_heartbeat(*args, **kwargs):
    """消费 Runner 心跳；携带资源样本时入队异步落库，并水平收敛运行态。

    心跳本身不写时序库：这类处理器位于事件投递路径，不能做外部 IO。这里只
    做字段白名单与数值校验，然后把样本交给 worker。对于可信 Runner 插件发
    出的活跃心跳，若目标任务仍卡在 ``dispatching``（例如历史边沿事件丢失或
    进程重启），则幂等推进到 ``running``。

    Args:
        *args: 事件总线传入的 ``PluginEvent``，或直接传入的载荷映射。
        **kwargs: 直接调用时的载荷字段。

    Returns:
        含 ``observed`` 与 ``resource_enqueued`` 的结果摘要。
    """
    raw_event = args[0] if args and not kwargs else None
    payload = _heartbeat_payload(args, kwargs)
    _reconcile_running_from_heartbeat(raw_event, payload)
    if isinstance(raw_event, PluginEvent):
        resource = payload.get('resource') if isinstance(payload, Mapping) else None
        source = resource.get('source') if isinstance(resource, Mapping) else None
        if source == 'venv_cgroup':
            source = 'venv'
        if _TRUSTED_HEARTBEAT_RUNNERS.get(raw_event.source_plugin) != source or source is None:
            return {'observed': True, 'resource_enqueued': False}
    enqueued = _enqueue_resource_sample(payload)
    return {'observed': True, 'resource_enqueued': enqueued}


_TRUSTED_HEARTBEAT_RUNNERS = {
    'training-runner-docker': 'docker',
    'training-runner-venv': 'venv',
}
_HEARTBEAT_ALLOWED_FIELDS = frozenset({
    'handle_id',
    'job_id',
    'runner_kind',
    'started_at',
    'ts',
    'resource',
})
_MIN_VALID_UNIX_TS = 946_684_800
_RECONCILED_RUNNING_TTL_SECONDS = 300.0
_RECONCILED_RUNNING_MAX_ENTRIES = 2048
_RECONCILED_RUNNING_HANDLES: dict[tuple[str, str], float] = {}


def _is_reconciled_running_cached(job_id: str, handle_id: str, now: float) -> bool:
    """查询 (job, handle) 是否已在 TTL 内做过 running 收敛（惰性清理过期项）。"""
    expires_at = _RECONCILED_RUNNING_HANDLES.get((job_id, handle_id))
    if expires_at is None:
        return False
    if expires_at <= now:
        _RECONCILED_RUNNING_HANDLES.pop((job_id, handle_id), None)
        return False
    return True


def _mark_reconciled_running(job_id: str, handle_id: str, now: float) -> None:
    """标记 (job, handle) 已完成 running 收敛；缓存超限时先清过期项再整体清空。"""
    if len(_RECONCILED_RUNNING_HANDLES) >= _RECONCILED_RUNNING_MAX_ENTRIES:
        expired = [key for key, exp in _RECONCILED_RUNNING_HANDLES.items() if exp <= now]
        for key in expired:
            _RECONCILED_RUNNING_HANDLES.pop(key, None)
        if len(_RECONCILED_RUNNING_HANDLES) >= _RECONCILED_RUNNING_MAX_ENTRIES:
            _RECONCILED_RUNNING_HANDLES.clear()
    _RECONCILED_RUNNING_HANDLES[(job_id, handle_id)] = now + _RECONCILED_RUNNING_TTL_SECONDS


def _normalized_heartbeat_started_at(value: object, *, data, job_id: str, handle_id: str) -> int | None:
    """校验心跳携带的 started_at；越界或缺失时优先回查 TrainingJobAttempt.started_at。"""
    import time
    from src.plugin_sdk.data import DataFilter, DataQuery, DataSort
    from src.plugin_sdk.time import parse_datetime_value

    max_ts = int(time.time()) + 86_400
    if type(value) is int and _MIN_VALID_UNIX_TS <= value <= max_ts:
        return value
    try:
        page = data.repository('TrainingJobAttempt').list(DataQuery(
            filters=(
                DataFilter('job_id', 'eq', str(job_id)),
                DataFilter('runner_exec_handle', 'eq', str(handle_id)),
            ),
            ordering=(DataSort('attempt_no', 'desc'),),
            page_size=1,
            select=('job_id', 'runner_exec_handle', 'started_at'),
        ))
        if page.records:
            fields = page.records[0].fields
            if str(fields.get('job_id')) == str(job_id) and fields.get('runner_exec_handle') == str(handle_id):
                parsed = parse_datetime_value(fields.get('started_at'))
                if parsed is not None:
                    ts = int(parsed.timestamp())
                    if _MIN_VALID_UNIX_TS <= ts <= max_ts:
                        return ts
    except Exception:
        pass
    return None


def _reconcile_running_from_heartbeat(raw_event: object, payload: object) -> bool:
    """水平触发收敛：可信 Runner 活跃心跳可把滞留在 dispatching 的任务推到 running。"""
    if (
        type(raw_event) is not PluginEvent
        or raw_event.name != 'runner.exec.heartbeat'
        or type(raw_event.data) is not dict
    ):
        return False
    expected_kind = _TRUSTED_HEARTBEAT_RUNNERS.get(raw_event.source_plugin)
    if expected_kind is None or not isinstance(payload, Mapping):
        return False
    if set(payload) - _HEARTBEAT_ALLOWED_FIELDS:
        return False
    job_id = str(payload.get('job_id') or '').strip()
    handle_id = str(payload.get('handle_id') or '').strip()
    if not job_id or not handle_id:
        return False
    raw_kind = payload.get('runner_kind')
    if raw_kind is not None and raw_kind != expected_kind:
        return False
    import time
    now = time.monotonic()
    if _is_reconciled_running_cached(job_id, handle_id, now):
        return False

    from .. import _get_plugin
    plugin = _get_plugin()
    if plugin is None:
        return False
    data = plugin.ctx.data

    try:
        from ..repositories.cancellation_fence import pending_fence
        from ..repositories.job_queries import JobQueryRepository
        from .job_query import update_state

        job = JobQueryRepository(data).get(job_id)
        if job is not None and job.state == JobState.RUNNING and job.runner_kind == expected_kind:
            _mark_reconciled_running(job_id, handle_id, now)
            return False
        if (
            job is None
            or job.state != JobState.DISPATCHING
            or job.runner_kind != expected_kind
            or pending_fence(data, job_id) is not None
        ):
            return False

        target_handle = job.runner_exec_handle or ''
        if target_handle != handle_id:
            # Gang 任务的 job.runner_exec_handle 为 gang-{gang_id}，member 心跳携带
            # dispatch-{plan.dispatch_id}；仅在 Gang 已全部 ready 且句柄属于该 Gang 计划时收敛。
            if not target_handle.startswith('gang-'):
                return False
            from ..scheduler.repositories import SchedulerDataRepository
            gang_id = target_handle[len('gang-'):]
            scheduler_repo = SchedulerDataRepository(data)
            gang = scheduler_repo.get_gang_set(gang_id)
            if gang is None or gang.root_job_id != job_id or gang.state != 'ready':
                return False
            plans = scheduler_repo.list_gang_member_dispatch_plans(gang_id)
            if not any(
                handle_id == 'dispatch-' + plan.dispatch_id and plan.runner_kind == expected_kind
                for plan in plans
            ):
                return False

        started_at = _normalized_heartbeat_started_at(
            payload.get('started_at'),
            data=data,
            job_id=job_id,
            handle_id=target_handle,
        )
        update_state(
            caller_plugin_id=raw_event.source_plugin,
            job_id=job_id,
            new_state=JobState.RUNNING,
            runner_exec_handle=target_handle,
            runner_kind=expected_kind,
            started_at_ts=started_at,
        )
        _mark_reconciled_running(job_id, handle_id, now)
        return True
    except Exception as exc:
        Log.warning(
            f'[training-core] 心跳收敛 running 状态失败 job={job_id} '
            f'handle={handle_id} error={type(exc).__name__}: {exc}'
        )
        return False


def _heartbeat_payload(args: tuple, kwargs: Mapping[str, object]) -> object:
    """归一事件与直接调用两种入参形态，取出实际心跳载荷。"""
    if kwargs:
        return kwargs
    if not args:
        return {}
    candidate = args[0]
    # 事件总线传 PluginEvent；heartbeat 的字段在 data 中。
    if isinstance(candidate, PluginEvent):
        return candidate.data
    return candidate


def on_approval_decision(*args, **kwargs):
    """记录审批决策 Hook 观察事件。"""
    _record_observation('approval.decision', kwargs or (args[0] if args else {}))
    return {'observed': True}


# 资源样本允许的字段与来源，与 runner 心跳载荷约定一致。
_RESOURCE_FIELDS = ('cpu_usage_pct', 'memory_used_bytes', 'memory_limit_bytes',
    'disk_read_bytes', 'disk_write_bytes', 'network_rx_bytes', 'network_tx_bytes')
_RESOURCE_SOURCES = frozenset({'docker', 'venv', 'venv_cgroup'})
# 幂等分桶：同一 handle 在 1s 窗口内重复投递只落一条。
_RESOURCE_BUCKET_MS = 1_000


def _enqueue_resource_sample(payload: object) -> bool:
    """校验心跳中的资源样本并入队异步写入任务。

    Returns:
        是否成功投递（无资源样本时返回 ``False``，表示无需写库）。
    """
    if not isinstance(payload, Mapping):
        return False
    resource = payload.get('resource')
    if not isinstance(resource, Mapping):
        return False
    unknown = set(resource) - set(_RESOURCE_FIELDS) - {'source'}
    if unknown:
        Log.warning(f'心跳资源样本包含未知字段，丢弃: {sorted(unknown)}')
        return False
    job_id = str(payload.get('job_id') or '').strip()
    handle_id = str(payload.get('handle_id') or '').strip()
    if not job_id or not handle_id:
        return False
    source = str(resource.get('source') or '').strip()
    if source not in _RESOURCE_SOURCES:
        Log.warning(f'心跳资源样本来源非法，丢弃: {source!r}')
        return False
    ts_ms = _coerce_positive_int(payload.get('ts'))
    if ts_ms is None:
        return False
    samples = {}
    for field in _RESOURCE_FIELDS:
        value = _coerce_finite_float(resource.get(field))
        if value is not None:
            samples[field] = value
    if not samples:
        return False

    from .. import _get_plugin

    plugin = _get_plugin()
    if plugin is None:
        return False
    from .resource_samples_worker import RESOURCE_SAMPLE_TASK_TYPE

    bucket = ts_ms // _RESOURCE_BUCKET_MS
    identity = json.dumps((job_id, handle_id, source), separators=(',', ':')).encode()
    coalesce_key = 'job-resource:' + hashlib.sha256(identity).hexdigest()
    try:
        plugin.host_enqueue_task(
            'telemetry',
            RESOURCE_SAMPLE_TASK_TYPE,
            {
                'job_id': job_id,
                'exec_handle_id': handle_id,
                'source': source,
                'ts_ms': ts_ms,
                'samples': samples,
            },
            idempotency_key=f'job-resource:{job_id}:{handle_id}:{bucket}',
            coalesce_key=coalesce_key,
        )
    except Exception as exc:
        Log.warning(f'资源样本入队失败 job={job_id}: {exc}')
        return False
    return True


def _coerce_positive_int(value: object) -> int | None:
    """把输入归一为正整数毫秒时间戳，否则返回 ``None``。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _coerce_finite_float(value: object) -> float | None:
    """把输入归一为有限浮点数，否则返回 ``None``。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


__all__ = (
    'on_gpu_allocated',
    'on_job_dispatched',
    'on_job_terminal',
    'on_job_cancelled',
    'on_runner_state_changed',
    'on_runner_cleanup_completed',
    'on_runner_cleanup_failed',
    'on_runner_heartbeat',
    'on_approval_decision',
)
