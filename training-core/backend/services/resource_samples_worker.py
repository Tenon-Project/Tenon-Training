"""任务运行期资源样本的插件 Worker。

Runner 心跳携带的容器 / 进程 CPU 与内存用量先由 hook 入队，再由本 Worker
落到 ``st_plugin_metric`` 的 ``resource`` 流：

- ``entity_id`` 为任务 ID，便于按任务聚合曲线。
- ``metric_name`` 取 ``cpu_usage_pct`` / ``memory_used_bytes`` /
  ``memory_total_bytes``。
- ``sequence`` 为毫秒时间戳，``source`` 区分 ``docker`` / ``venv``。

时序写入只在 Worker 中执行：hook 位于事件投递路径，不能做外部 IO。
"""
from __future__ import annotations

from src.plugin_sdk.optional_member import read_optional_member
import math
from collections.abc import Mapping

from src.plugin_sdk import Log
from src.plugin_sdk.telemetry import TelemetryMetricSample

from .resource_series import (
    RESOURCE_STREAM,
    TASK_CPU_METRIC,
    TASK_MEMORY_TOTAL_METRIC,
    TASK_MEMORY_USED_METRIC,
)


RESOURCE_SAMPLE_TASK_TYPE = 'training_core.resource_samples.write'

_ALLOWED_PAYLOAD_FIELDS = frozenset({
    'job_id', 'exec_handle_id', 'source', 'ts_ms', 'samples',
})
_ALLOWED_SAMPLE_FIELDS = frozenset({
    'cpu_usage_pct', 'memory_used_bytes', 'memory_limit_bytes',
    'disk_read_bytes', 'disk_write_bytes', 'network_rx_bytes', 'network_tx_bytes',
})
# 固定写入顺序：偏移量随位置递增，保证同一心跳的多指标时间戳互不相同。
_SAMPLE_FIELD_ORDER = (
    'cpu_usage_pct',
    'memory_used_bytes',
    'memory_limit_bytes',
    'disk_read_bytes',
    'disk_write_bytes',
    'network_rx_bytes',
    'network_tx_bytes',
)
_ALLOWED_SOURCES = frozenset({'docker', 'venv', 'venv_cgroup'})

_METRIC_BY_FIELD = {
    'cpu_usage_pct': TASK_CPU_METRIC,
    'memory_used_bytes': TASK_MEMORY_USED_METRIC,
    'memory_limit_bytes': TASK_MEMORY_TOTAL_METRIC,
    'disk_read_bytes': 'disk_read_bytes',
    'disk_write_bytes': 'disk_write_bytes',
    'network_rx_bytes': 'network_rx_bytes',
    'network_tx_bytes': 'network_tx_bytes',
}


class ResourceSamplePayloadError(ValueError):
    """资源样本载荷结构非法。"""


def write_resource_samples(payload: Mapping[str, object]) -> dict[str, object]:
    """把一条心跳资源样本写入本插件声明的时序流。

    Args:
        payload: Worker 任务载荷，字段固定为 ``job_id`` / ``exec_handle_id`` /
            ``source`` / ``ts_ms`` / ``samples``。

    Returns:
        含 ``written`` 与 ``skipped_reason`` 的结果摘要。

    Raises:
        ResourceSamplePayloadError: 载荷结构或取值非法。
    """
    if not isinstance(payload, Mapping):
        raise ResourceSamplePayloadError('资源样本载荷必须是对象')
    unknown = set(payload) - _ALLOWED_PAYLOAD_FIELDS
    if unknown:
        raise ResourceSamplePayloadError(
            f'资源样本载荷包含未知字段: {", ".join(sorted(unknown))}'
        )

    job_id = _required_text(payload.get('job_id'), 'job_id')
    exec_handle_id = _required_text(payload.get('exec_handle_id'), 'exec_handle_id')
    source = _required_text(payload.get('source'), 'source')
    if source not in _ALLOWED_SOURCES:
        raise ResourceSamplePayloadError(f'资源样本来源非法: {source}')
    ts_ms = _required_positive_int(payload.get('ts_ms'), 'ts_ms')
    samples = payload.get('samples')
    if not isinstance(samples, Mapping):
        raise ResourceSamplePayloadError('资源样本 samples 必须是对象')
    unknown_samples = set(samples) - _ALLOWED_SAMPLE_FIELDS
    if unknown_samples:
        raise ResourceSamplePayloadError(
            f'资源样本包含未知指标: {", ".join(sorted(unknown_samples))}'
        )

    from .. import _get_plugin
    from ..repositories.job_queries import JobQueryRepository

    plugin = _get_plugin()
    if plugin is None:
        raise RuntimeError('training-core 插件未加载，无法写入资源样本')

    job = JobQueryRepository(plugin.ctx.data).get(job_id)
    if job is None:
        # 防伪造：心跳里的 job_id 必须对应真实任务，否则丢弃而不是写入旁路数据。
        Log.warning(
            f'资源样本指向不存在的任务，丢弃 job={job_id} handle={exec_handle_id}'
        )
        return {'written': 0, 'skipped_reason': 'job_not_found'}

    if not job.started_at or read_optional_member(job, lambda member: member.state, '') in {'queued', 'allocating', 'dispatching', 'pending_approval'} or ts_ms < int(job.started_at.timestamp() * 1000):
        return {'written': 0, 'skipped_reason': 'not_started'}
    if job.finished_at and ts_ms > int(job.finished_at.timestamp() * 1000):
        return {'written': 0, 'skipped_reason': 'after_finish'}
    if ('venv' if source == 'venv_cgroup' else source) != job.runner_kind:
        return {'written': 0, 'skipped_reason': 'wrong_runner'}
    if exec_handle_id != job.runner_exec_handle:
        # Distributed Docker jobs bind several verified members beneath the root
        # handle; ordinary retries/late heartbeats from old handles must never write.
        if source != 'docker' or len(job.node_constraint_json.get('node_uuids', ())) < 2:
            return {'written': 0, 'skipped_reason': 'stale_handle'}
        from .gang_executions import _job_members
        if not any(row.fields['handle'] == exec_handle_id for row in _job_members(plugin.ctx.data, job)):
            return {'written': 0, 'skipped_reason': 'stale_handle'}

    metric_samples: list[TelemetryMetricSample] = []
    for offset, field in enumerate(_SAMPLE_FIELD_ORDER):
        if field not in samples:
            continue
        # Multi-node Docker accounting needs a member-specific series; do not mix cumulative counters.
        if field in {'disk_read_bytes', 'disk_write_bytes', 'network_rx_bytes', 'network_tx_bytes'} and (source == 'venv' or (source == 'docker' and len(job.node_constraint_json.get('node_uuids', ())) > 1)):
            continue
        value = _finite_non_negative(samples.get(field))
        if value is None:
            continue
        metric_samples.append(TelemetryMetricSample(
            entity_id=str(job.id),
            metric_name=_METRIC_BY_FIELD[field],
            # 同一心跳的三个指标落在同一个子表；TDengine 以时间戳为主键，
            # 用毫秒级偏移区分各指标，避免互相覆盖。
            sequence=ts_ms + offset,
            numeric_value=value,
            source=source,
            partition=0,
            timestamp_ms=ts_ms + offset,
        ))
    if not metric_samples:
        return {'written': 0, 'skipped_reason': 'no_valid_samples'}

    written = plugin.ctx.telemetry.write_history_metrics(
        RESOURCE_STREAM,
        tuple(metric_samples),
        project_id=str(job.project_id),
    )
    if int(written) > 0:
        try:
            from .job_telemetry_stream import publish_job_telemetry_update
            publish_job_telemetry_update(
                str(job.id),
                owner_user_id=int(job.submitted_by_user_id or 0),
                kind='resource',
                ts_ms=ts_ms,
            )
        except Exception as exc:
            Log.debug(f'[training-core/resource-samples] 遥测 SSE 推送跳过: {type(exc).__name__}')
    return {
        'written': int(written),
        'total': len(metric_samples),
        'job_id': str(job.id),
    }


def _required_text(value: object, field: str) -> str:
    """校验必填文本字段。"""
    if not isinstance(value, str) or not value.strip():
        raise ResourceSamplePayloadError(f'资源样本 {field} 必须是非空字符串')
    return value.strip()


def _required_positive_int(value: object, field: str) -> int:
    """校验必填正整数。"""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ResourceSamplePayloadError(f'资源样本 {field} 必须是正整数')
    return value


def _finite_non_negative(value: object) -> float | None:
    """把指标值归一为非负有限浮点数，非法值视为缺失。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


__all__ = (
    'RESOURCE_SAMPLE_TASK_TYPE',
    'ResourceSamplePayloadError',
    'write_resource_samples',
)