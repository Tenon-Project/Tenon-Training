"""Scheduler 事件订阅与 Hook 观察，任务状态以 Core 持久记录为准。"""
from __future__ import annotations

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
    _record_observation('training.scheduler.gpu.allocated', kwargs or (args[0] if args else {}))
    return {'observed': True}


def on_job_dispatched(*args, **kwargs):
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
    job_id: str
    state: str
    released_allocations: int
    actual_gpu_hours: str


def _terminal_receipt(value: object) -> SchedulerTerminalReceipt:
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
    payload = kwargs or (args[0] if args else {})
    _record_observation('runner.exec.state_changed', payload)
    return {'observed': True}


def on_verified_runner_cleanup(event: object) -> dict[str, bool]:
    """Only a host-attested runner event proves environment reclamation."""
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
    """消费 Runner 心跳；携带资源样本时入队异步落库。

    心跳本身不写时序库：这类处理器位于事件投递路径，不能做外部 IO。这里只
    做字段白名单与数值校验，然后把样本交给 worker。缺少 ``resource`` 的心跳
    不产生任何副作用。

    Args:
        *args: 事件总线传入的 ``PluginEvent``，或直接传入的载荷映射。
        **kwargs: 直接调用时的载荷字段。

    Returns:
        含 ``observed`` 与 ``resource_enqueued`` 的结果摘要。
    """
    payload = _heartbeat_payload(args, kwargs)
    enqueued = _enqueue_resource_sample(payload)
    return {'observed': True, 'resource_enqueued': enqueued}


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
    _record_observation('approval.decision', kwargs or (args[0] if args else {}))
    return {'observed': True}


# 资源样本允许的字段与来源，与 runner 心跳载荷约定一致。
_RESOURCE_FIELDS = ('cpu_usage_pct', 'memory_used_bytes', 'memory_limit_bytes')
_RESOURCE_SOURCES = frozenset({'docker', 'venv'})
# 幂等分桶：同一 handle 在 30s 窗口内重复投递只落一条。
_RESOURCE_BUCKET_MS = 30_000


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
    try:
        plugin.host_enqueue_task(
            'default',
            RESOURCE_SAMPLE_TASK_TYPE,
            {
                'job_id': job_id,
                'exec_handle_id': handle_id,
                'source': source,
                'ts_ms': ts_ms,
                'samples': samples,
            },
            idempotency_key=f'job-resource:{job_id}:{handle_id}:{bucket}',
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
