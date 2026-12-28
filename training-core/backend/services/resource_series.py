"""训练任务运行期资源曲线查询服务。

数据来源全部经宿主受控 ``TelemetryPort``，插件不直接访问 TDengine：

- ``st_node_accelerator``：仅实际分配设备的总利用率 / 显存 / 温度 / 功耗（可能含其它进程）。
- 不读取整机 CPU / 内存；仅使用任务自身采样。
- ``st_node_accelerator_process``：按 ``job_id_hint``（容器与 venv 进程注入的
  ``SM_WORKLOAD_ID``）归因到本任务的加速器占用，保留期 7 天。
- ``st_plugin_metric``（``stream='resource'``）：runner 心跳上报的容器 / 进程级
  CPU 与内存样本，``entity_id`` 为任务 ID。

``precision`` 明确每段曲线的归因粒度，前端据此提示用户当前是整机值还是任务值，
避免把共享节点的整机曲线误读成任务自身消耗。
"""
from __future__ import annotations

from src.plugin_sdk.optional_member import read_optional_member
import math
import re
import uuid as uuid_mod
from typing import Iterable, Optional

from src.plugin_sdk import Log
from src.plugin_sdk.telemetry import TelemetryFilter, TelemetryRow, TelemetryTimeRange

from ..dtos import ActorContext
from ..exceptions import IDORError, NotFound, ValidationError
from ..repositories.job_queries import JobQueryRepository
from ..repositories.project_access import ProjectAccessRepository
from .job_query import (
    _assert_actor_authorized,
    _average_field,
    _coerce_row_ts_to_ms,
    _coerce_to_ms,
    _data,
    _interval_to_ms,
    _ms_to_datetime,
    _telemetry_row_to_dict,
    _utcnow,
)


# 允许的聚合间隔：数字 + 时间单位，与既有 GPU 序列查询保持一致。
_INTERVAL_PATTERN = re.compile(r'^\d+[smhd]$')
# 单次响应最大分桶数（3600 = 1 小时 @ 1s 粒度）；超长区间自动粗化防止内存与载荷爆炸。
_MAX_SERIES_BUCKETS = 3600
_AUTO_COARSEN_INTERVALS = (
    ('5s', 5_000),
    ('15s', 15_000),
    ('30s', 30_000),
    ('1m', 60_000),
    ('5m', 300_000),
    ('15m', 900_000),
    ('1h', 3_600_000),
)

# 资源写入流名，与 manifest ``telemetry_write`` 声明一致。
RESOURCE_STREAM = 'resource'

# 任务级样本指标名（与 runner 心跳上报约定一致）。
TASK_CPU_METRIC = 'cpu_usage_pct'
TASK_MEMORY_USED_METRIC = 'memory_used_bytes'
TASK_MEMORY_TOTAL_METRIC = 'memory_total_bytes'

# 归因粒度取值。
PRECISION_PROCESS = 'process'
PRECISION_CONTAINER = 'container'
PRECISION_CGROUP = 'cgroup'
PRECISION_ALLOCATED_DEVICE = 'allocated_device'
PRECISION_NONE = 'none'

# 失败降级段名。
SEGMENT_NODE = 'node_series'
SEGMENT_ACCELERATOR = 'accelerator_series'
SEGMENT_TASK = 'task_series'


def resource_series(
    actor: ActorContext,
    job_id: str,
    start_ts: Optional[object] = None,
    end_ts: Optional[object] = None,
    interval: str = '1s',
    data=None,
) -> dict:
    """查询训练任务运行期的 CPU / 内存 / 加速器曲线。

    Args:
        actor: 调用方身份，项目成员校验与既有任务查询一致。
        job_id: 训练任务 ID。
        start_ts: 起始时间，接受毫秒/秒级时间戳或 ISO 8601；默认任务开始时间。
        end_ts: 结束时间，同 ``start_ts``；默认当前时间或任务结束时间。
        interval: 分桶聚合间隔，形如 ``1s`` / ``5s`` / ``15s`` / ``1m`` / ``5m`` / ``1h`` / ``1d``。
        data: 可注入的数据客户端，仅供测试使用。

    Returns:
        含 ``node_series`` / ``accelerator_series`` / ``task_series`` 三段曲线的
        响应字典，并附 ``precision``（各段归因粒度）与 ``degraded``（降级段名）。

    Raises:
        NotFound: 任务不存在。
        IDORError: 调用方不是任务所属项目成员。
        ValidationError: 时间窗或聚合间隔非法。
    """
    is_service = _assert_actor_authorized(actor)
    client = _data(data)
    job = JobQueryRepository(client).get(job_id)
    if job is None:
        raise NotFound('训练任务不存在')
    if not is_service and not actor.is_superuser:
        try:
            ProjectAccessRepository(client).require_member(
                job.project_id, user_id=actor.user_id,
            )
        except PermissionError as exc:
            raise IDORError('不是项目成员') from exc

    window_start, window_end = _resolve_time_window(job, start_ts, end_ts, data=client)
    safe_interval = _validate_interval(interval)
    interval_ms = _interval_to_ms(safe_interval)
    if window_start < window_end:
        safe_interval, interval_ms = _clamp_interval_for_window(
            safe_interval, interval_ms, window_end - window_start,
        )

    assigned_nodes = _normalized_node_uuids(job.assigned_node_uuids)
    job_id_text = str(job.id)

    degraded: list[str] = []
    node_series: list[dict] = []
    accelerator_series: list[dict] = []
    accelerator_precision = PRECISION_NONE
    task_series: list[dict] = []
    task_precision = PRECISION_NONE

    if assigned_nodes and window_start < window_end:
        task_series, task_precision = _guarded_task_segment(
            degraded, actor, job_id_text, str(job.project_id), window_start, window_end, interval_ms,
        )
        devices = _guarded_segment(degraded, SEGMENT_ACCELERATOR, lambda: _assigned_devices(job, assigned_nodes, client)) or {}
        if devices:
            process_rows = _guarded_optional(
                lambda: _query_accelerator_process(
                    degraded, actor, devices, window_start, window_end, job_id_text,
                    interval_ms,
                ),
            )
            if process_rows:
                accelerator_series = process_rows
                accelerator_precision = PRECISION_PROCESS
            else:
                accelerator_series = _guarded_segment(
                    degraded, SEGMENT_ACCELERATOR,
                    lambda: _accelerator_series(
                        degraded, actor, devices, window_start, window_end, interval_ms,
                    ),
                )
                if accelerator_series:
                    accelerator_precision = PRECISION_ALLOCATED_DEVICE

    cpu_capacity = _task_cpu_capacity(job, client, task_precision)
    for point in task_series:
        _project_task_cpu(point, cpu_capacity)

    return {
        'job_id': job_id_text,
        'start_ts': window_start,
        'end_ts': window_end,
        'interval': safe_interval,
        'node_series': node_series,
        'accelerator_series': accelerator_series,
        'task_series': task_series,
        'task_cpu_capacity_cores': cpu_capacity,
        'task_cpu_capacity_source': 'dispatch_allocation' if cpu_capacity is not None else None,
        'precision': {
            'node': PRECISION_NONE,
            'accelerator': accelerator_precision,
            'task': task_precision,
        },
        'degraded': degraded,
    }


def _task_cpu_capacity(job, data, precision: str) -> int | None:
    if ((precision, read_optional_member(job, lambda member: member.runner_kind, None))
            not in ((PRECISION_CONTAINER, 'docker'), (PRECISION_CGROUP, 'venv'))):
        return None
    from ..repositories.dispatch_ledger import assigned_cpu_capacity
    try:
        return assigned_cpu_capacity(data, job)
    except Exception:
        # A missing or inconsistent historical allocation cannot justify a percentage.
        return None


def _project_task_cpu(point: dict, capacity: int | None) -> None:
    raw = point.get('cpu_usage')
    used = raw / 100.0 if isinstance(raw, (float, int)) and not isinstance(raw, bool) and math.isfinite(raw) and raw >= 0 else None
    ratio = used * 100.0 / capacity if used is not None and capacity is not None and capacity > 0 else None
    # Preserve the established per-core raw percentage and equivalent cores.
    # A bounded capacity chart must not hide actual measurements above the quota.
    point['cpu_used_cores'] = used
    point['cpu_usage_percent'] = min(ratio, 100.0) if ratio is not None else None
    point['cpu_over_capacity'] = ratio > 100.0 if ratio is not None else None


def _resolve_time_window(
    job: object,
    start_ts: Optional[object],
    end_ts: Optional[object],
    *, data=None,
) -> tuple[int, int]:
    """把任务与入参归一为毫秒时间窗，并校验区间合法。"""
    requested_start = _coerce_to_ms(start_ts) if start_ts is not None else None
    requested_end = _coerce_to_ms(end_ts) if end_ts is not None else None
    if requested_start is not None and requested_end is not None and requested_end <= requested_start:
        raise ValidationError('end_ts 必须大于 start_ts')
    from .execution_phase import confirmed_run_start
    started_at = confirmed_run_start(job, data)
    if started_at is None:
        return 0, 0
    actual_start = int(started_at.timestamp() * 1000)
    actual_end = int((job.finished_at or _utcnow()).timestamp() * 1000)
    window_start = max(actual_start, requested_start) if requested_start is not None else actual_start
    window_end = min(actual_end, requested_end) if requested_end is not None else actual_end
    # Non-overlapping historic ranges and not-yet-started tasks are empty, not errors.
    return min(window_start, window_end), window_end


def _clamp_interval_for_window(
    interval_label: str,
    interval_ms: int,
    span_ms: int,
) -> tuple[str, int]:
    """当时间窗跨度除以间隔超过 ``_MAX_SERIES_BUCKETS`` 时自动粗化采样粒度。"""
    if span_ms <= 0 or (span_ms // interval_ms) <= _MAX_SERIES_BUCKETS:
        return interval_label, interval_ms
    for candidate_label, candidate_ms in _AUTO_COARSEN_INTERVALS:
        if candidate_ms > interval_ms and (span_ms // candidate_ms) <= _MAX_SERIES_BUCKETS:
            return candidate_label, candidate_ms
    min_seconds = max(1, math.ceil(span_ms / (_MAX_SERIES_BUCKETS * 1000)))
    return f'{min_seconds}s', min_seconds * 1000


def _validate_interval(interval: object) -> str:
    """校验聚合间隔，拒绝任何未匹配白名单或落零的输入。"""
    text = str(interval or '').strip()
    if not _INTERVAL_PATTERN.match(text):
        raise ValidationError(f'interval 格式非法: {text}，示例: 1s, 5s, 1m, 5m')
    try:
        amount = int(text[:-1])
    except ValueError as exc:
        raise ValidationError(f'interval 格式非法: {text}') from exc
    if amount <= 0:
        raise ValidationError(f'interval 必须为正数: {text}')
    return text


def _normalized_node_uuids(values: Iterable[object]) -> list[str]:
    """归一任务分配节点 UUID，丢弃非法值，绝不接受调用方额外指定节点。"""
    normalized: list[str] = []
    seen: set[str] = set()
    for value in values or ():
        try:
            text = str(uuid_mod.UUID(str(value)))
        except (TypeError, ValueError, AttributeError):
            continue
        if text in seen:
            continue
        seen.add(text)
        normalized.append(text)
    return normalized


def _telemetry_rows(
    degraded: list[str],
    segment: str,
    actor: ActorContext,
    super_table: str,
    filters: tuple[TelemetryFilter, ...],
    start_ts: int,
    end_ts: int,
) -> list[dict]:
    """经受控 telemetry 端口读取只读时序行。

    时间范围按端口要求使用秒，向上取整保证不丢失边界点。
    """
    from .. import _require_plugin

    plugin = _require_plugin()
    rows = plugin.host_query_telemetry(
        {
            'user_id': int(actor.user_id or 0),
            'is_superuser': bool(actor.is_superuser),
            'service_caller_plugin_id': 'training-core',
        },
        super_table,
        filters=filters,
        time_range=TelemetryTimeRange(
            start_ts=start_ts // 1000,
            end_ts=max(start_ts // 1000, (end_ts + 999) // 1000),
        ),
    )
    if segment not in degraded and any(isinstance(row, TelemetryRow) and row.from_fallback for row in rows or ()):
        degraded.append(segment)
    return [_telemetry_row_to_dict(row) for row in rows or ()]


def _bucket_rows(
    rows: Iterable[dict],
    start_ts: int,
    end_ts: int,
    interval_ms: int,
) -> dict[int, list[dict]]:
    """按固定间隔把采样点分桶，越界点丢弃。"""
    buckets: dict[int, list[dict]] = {}
    for row in rows:
        ts = _coerce_row_ts_to_ms(row.get('ts'))
        if ts < start_ts or ts > end_ts:
            continue
        bucket = start_ts + ((ts - start_ts) // interval_ms) * interval_ms
        buckets.setdefault(bucket, []).append(row)
    return buckets


def _assigned_devices(job, assigned_nodes: list[str], client) -> dict[tuple[str, str], str]:
    """Resolve only current task allocation identities; never infer all devices on a node."""
    from ..scheduler.repositories import SchedulerDataRepository

    request = read_optional_member(job, lambda member: member.gpu_request_json, {}) or {}
    if request.get('kind') == 'cpu' or request.get('vendor') == 'cpu':
        return {}
    ids = set(read_optional_member(job, lambda member: member.assigned_gpu_alloc_ids, ()) or ())
    if not ids:
        return {}
    repository = SchedulerDataRepository(client)
    result = {}
    for allocation in repository.list_job_gpu_allocations(str(job.id)):
        if allocation.id not in ids or str(allocation.job_id) != str(job.id):
            continue
        device = repository.get_gpu_device(allocation.gpu_device_id)
        if device is None or device.node_uuid not in assigned_nodes:
            continue
        accelerator_id = str(device.accelerator_id or '').strip()
        if accelerator_id:
            result[(device.node_uuid, accelerator_id)] = str(device.model or '')
    return result


def _device_rows(degraded, actor, table, devices, start_ts, end_ts, *, job_id=None):
    """Filter each exact node/device set at the host port and again after decoding."""
    from collections import defaultdict
    by_node = defaultdict(list)
    for node, accelerator_id in devices:
        by_node[node].append(accelerator_id)
    result = []
    for node, accelerator_ids in by_node.items():
        filters = [TelemetryFilter('node_uuid', 'eq', node),
                   TelemetryFilter('accelerator_id', 'in', tuple(accelerator_ids))]
        if job_id is not None:
            filters.append(TelemetryFilter('job_id_hint', 'eq', job_id))
        permitted = set(accelerator_ids)
        for row in _telemetry_rows(degraded, SEGMENT_ACCELERATOR, actor, table, tuple(filters), start_ts, end_ts):
            if row.get('node_uuid') != node or row.get('accelerator_id') not in permitted:
                continue
            if job_id is not None and row.get('job_id_hint') != job_id:
                continue
            result.append(row)
    return result


def _device_series_key(row, devices):
    node = str(row['node_uuid'])
    accelerator_id = str(row['accelerator_id'])
    # Legacy device ids such as gpu-0 are only unique within one node.
    return f'{node}/{accelerator_id}' if sum(key[1] == accelerator_id for key in devices) > 1 else accelerator_id


def _ratio_percent(used, total):
    """把绝对字节换算成百分比，任一侧缺失时返回 ``None``。"""
    try:
        if used is None or not total:
            return None
        return float(used) / float(total) * 100.0
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _accelerator_series(
    degraded: list[str],
    actor: ActorContext,
    devices: dict[tuple[str, str], str],
    start_ts: int,
    end_ts: int,
    interval_ms: int,
) -> list[dict]:
    """查询分配节点的整机加速器曲线，按设备分别成组。"""
    rows = _device_rows(degraded, actor, 'st_node_accelerator', devices, start_ts, end_ts)
    grouped: dict[str, dict[int, list[dict]]] = {}
    labels: dict[str, str] = {}
    for row in rows:
        accelerator_id = _device_series_key(row, devices)
        if not accelerator_id:
            continue
        labels.setdefault(accelerator_id, _accelerator_label(row, accelerator_id))
        ts = _coerce_row_ts_to_ms(row.get('ts'))
        if ts < start_ts or ts > end_ts:
            continue
        bucket = start_ts + ((ts - start_ts) // interval_ms) * interval_ms
        grouped.setdefault(accelerator_id, {}).setdefault(bucket, []).append(row)

    points: list[dict] = []
    for accelerator_id in sorted(grouped):
        for bucket_ts in sorted(grouped[accelerator_id]):
            items = grouped[accelerator_id][bucket_ts]
            points.append({
                'accelerator_id': accelerator_id,
                'label': labels[accelerator_id],
                'timestamp': _ms_to_datetime(bucket_ts),
                'ts': bucket_ts,
                'gpu_util': _average_field(items, 'usage'),
                'memory_used': _average_field(items, 'memory_used'),
                'memory_total': _average_field(items, 'memory_total'),
                'memory_usage': _average_field(items, 'memory_usage'),
                'temperature': _average_field(items, 'temperature'),
                'power_usage': _average_field(items, 'power'),
            })
    return points


def _accelerator_label(row: dict, accelerator_id: str) -> str:
    """构造加速器展示标签，优先使用设备名，缺失时退回 ID。"""
    name = str(row.get('name') or '').strip()
    index = row.get('device_index')
    if name:
        return f'{name}' if index is None else f'{name} #{index}'
    return accelerator_id


def _query_accelerator_process(
    degraded: list[str],
    actor: ActorContext,
    devices: dict[tuple[str, str], str],
    start_ts: int,
    end_ts: int,
    job_id: str,
    interval_ms: int,
) -> list[dict]:
    """按 ``job_id_hint`` 读取归因到本任务的加速器进程采样。

    该表保留期由宿主设为 7 天，超出窗口或节点未启用采样时返回空列表，
    调用方仅回落到实际已分配设备的曲线。
    """
    rows = _device_rows(degraded, actor, 'st_node_accelerator_process', devices, start_ts, end_ts, job_id=job_id)
    labels: dict[str, str] = {}
    grouped: dict[str, dict[int, list[dict]]] = {}
    for row in rows:
        accelerator_id = _device_series_key(row, devices)
        labels[accelerator_id] = devices[(row['node_uuid'], row['accelerator_id'])] or accelerator_id
        if not accelerator_id:
            continue
        ts = _coerce_row_ts_to_ms(row.get('ts'))
        if ts < start_ts or ts > end_ts:
            continue
        bucket = start_ts + ((ts - start_ts) // interval_ms) * interval_ms
        grouped.setdefault(accelerator_id, {}).setdefault(bucket, []).append(row)

    points: list[dict] = []
    for accelerator_id in sorted(grouped):
        for bucket_ts in sorted(grouped[accelerator_id]):
            items = grouped[accelerator_id][bucket_ts]
            points.append({
                'accelerator_id': accelerator_id,
                'label': labels[accelerator_id],
                'timestamp': _ms_to_datetime(bucket_ts),
                'ts': bucket_ts,
                'gpu_util': _process_sample_average(items, 'sm_util_pct', cap=100),
                'memory_used': _process_sample_average(items, 'gpu_mem_used_bytes'),
                'memory_total': None,
                'memory_usage': None,
                'temperature': None,
                'power_usage': None,
            })
    return points


def _process_sample_average(items, field: str, *, cap=None):
    samples = {}
    for row in items:
        value = _average_field([row], field)
        if value is None:
            continue
        timestamp = _coerce_row_ts_to_ms(row.get('ts'))
        samples[timestamp] = samples.get(timestamp, 0.0) + value
    return _mean_values([min(value, cap) if cap is not None else value for value in samples.values()])


def _guarded_segment(degraded: list[str], name: str, loader) -> list[dict]:
    """执行单段查询；失败时记录降级段名并返回空序列。"""
    try:
        return loader()
    except Exception as exc:
        Log.warning(f'资源曲线段 {name} 查询失败，返回空序列: {exc}')
        if name not in degraded:
            degraded.append(name)
        return []


def _guarded_optional(loader):
    """执行可选段查询；失败时静默返回空列表，由调用方回落。"""
    try:
        return loader()
    except Exception as exc:
        Log.debug(f'可选资源曲线段不可用，可能回落到已分配设备总量: {exc}')
        return []


def _guarded_task_segment(
    degraded: list[str],
    actor: ActorContext,
    job_id: str,
    project_id: str,
    start_ts: int,
    end_ts: int,
    interval_ms: int,
) -> tuple[list[dict], str]:
    """查询任务级容器 / 进程资源样本，返回曲线与归因粒度。"""
    try:
        points, sources = _task_series(
            degraded,
            actor, job_id, project_id, start_ts, end_ts, interval_ms,
        )
    except Exception as exc:
        Log.warning(f'资源曲线段 {SEGMENT_TASK} 查询失败，返回空序列: {exc}')
        if SEGMENT_TASK not in degraded:
            degraded.append(SEGMENT_TASK)
        return [], PRECISION_NONE
    if not points:
        return [], PRECISION_NONE
    precision = PRECISION_CONTAINER if sources == {'docker'} else PRECISION_CGROUP if sources == {'venv_cgroup'} else PRECISION_PROCESS
    return points, precision


def _task_series(
    degraded: list[str],
    actor: ActorContext,
    job_id: str,
    project_id: str,
    start_ts: int,
    end_ts: int,
    interval_ms: int,
) -> tuple[list[dict], set[str]]:
    """读取 ``st_plugin_metric`` 中本任务的资源样本流。

    指标按 ``metric_name`` 分列，同一桶内取平均；``source`` 记录上报方，
    用于区分容器级与进程级归因。
    """
    rows = _telemetry_rows(
        degraded, SEGMENT_TASK,
        actor,
        'st_plugin_metric',
        (
            TelemetryFilter('stream', 'eq', RESOURCE_STREAM),
            TelemetryFilter('entity_id', 'eq', job_id),
            TelemetryFilter('project_id', 'eq', project_id),
        ),
        start_ts,
        end_ts,
    )
    buckets: dict[int, dict[str, list[float]]] = {}
    sources: set[str] = set()
    for row in rows:
        metric_name = str(row.get('metric_name') or '').strip()
        if metric_name not in {
            TASK_CPU_METRIC, TASK_MEMORY_USED_METRIC, TASK_MEMORY_TOTAL_METRIC,
            'disk_read_bytes', 'disk_write_bytes', 'network_rx_bytes', 'network_tx_bytes',
        }:
            continue
        try:
            numeric_value = float(row.get('numeric_value'))
        except (TypeError, ValueError):
            continue
        ts = _coerce_row_ts_to_ms(row.get('ts'))
        if ts < start_ts or ts > end_ts:
            continue
        source = str(row.get('source') or '').strip()
        if source not in {'docker', 'venv', 'venv_cgroup'} or row.get('entity_id') != job_id or row.get('stream') != RESOURCE_STREAM or row.get('project_id') != project_id:
            continue
        sources.add(source)
        bucket = start_ts + ((ts - start_ts) // interval_ms) * interval_ms
        buckets.setdefault(bucket, {}).setdefault(metric_name, []).append(numeric_value)

    points: list[dict] = []
    for bucket_ts in sorted(buckets):
        metrics = buckets[bucket_ts]
        memory_used = _mean_values(metrics.get(TASK_MEMORY_USED_METRIC))
        memory_total = _mean_values(metrics.get(TASK_MEMORY_TOTAL_METRIC))
        points.append({
            'timestamp': _ms_to_datetime(bucket_ts),
            'ts': bucket_ts,
            'cpu_usage': _mean_values(metrics.get(TASK_CPU_METRIC)),
            'memory_used': memory_used,
            'memory_total': memory_total,
            'memory_usage': _ratio_percent(memory_used, memory_total),
            'disk_read_bytes': max(metrics['disk_read_bytes']) if metrics.get('disk_read_bytes') else None,
            'disk_write_bytes': max(metrics['disk_write_bytes']) if metrics.get('disk_write_bytes') else None,
            'network_rx_bytes': max(metrics['network_rx_bytes']) if metrics.get('network_rx_bytes') else None,
            'network_tx_bytes': max(metrics['network_tx_bytes']) if metrics.get('network_tx_bytes') else None,
        })
    return points, sources


def _mean_values(values: list[float] | None) -> float | None:
    """返回样本均值，空输入为 ``None``。"""
    if not values:
        return None
    return sum(values) / len(values)


__all__ = (
    'RESOURCE_STREAM',
    'TASK_CPU_METRIC',
    'TASK_MEMORY_TOTAL_METRIC',
    'TASK_MEMORY_USED_METRIC',
    'resource_series',
    '_normalized_node_uuids',
    '_resolve_time_window',
    '_validate_interval',
)
