"""训练任务运行期资源曲线查询服务。

数据来源全部经宿主受控 ``TelemetryPort``，插件不直接访问 TDengine：

- ``st_node_usage``：任务分配节点的整机 CPU / 内存 / swap / loadavg 采样，
  写入粒度由宿主 ``node_usage.data_save_interval`` 决定（默认 5 分钟）。
- ``st_node_accelerator``：任务分配节点的加速器利用率 / 显存 / 温度 / 功耗。
- ``st_node_accelerator_process``：按 ``job_id_hint``（容器与 venv 进程注入的
  ``SM_WORKLOAD_ID``）归因到本任务的加速器占用，保留期 7 天。
- ``st_plugin_metric``（``stream='resource'``）：runner 心跳上报的容器 / 进程级
  CPU 与内存样本，``entity_id`` 为任务 ID。

``precision`` 明确每段曲线的归因粒度，前端据此提示用户当前是整机值还是任务值，
避免把共享节点的整机曲线误读成任务自身消耗。
"""
from __future__ import annotations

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

# 资源写入流名，与 manifest ``telemetry_write`` 声明一致。
RESOURCE_STREAM = 'resource'

# 任务级样本指标名（与 runner 心跳上报约定一致）。
TASK_CPU_METRIC = 'cpu_usage_pct'
TASK_MEMORY_USED_METRIC = 'memory_used_bytes'
TASK_MEMORY_TOTAL_METRIC = 'memory_total_bytes'

# 归因粒度取值。
PRECISION_PROCESS = 'process'
PRECISION_CONTAINER = 'container'
PRECISION_NODE = 'node'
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
    interval: str = '1m',
    data=None,
) -> dict:
    """查询训练任务运行期的 CPU / 内存 / 加速器曲线。

    Args:
        actor: 调用方身份，项目成员校验与既有任务查询一致。
        job_id: 训练任务 ID。
        start_ts: 起始时间，接受毫秒/秒级时间戳或 ISO 8601；默认任务开始时间。
        end_ts: 结束时间，同 ``start_ts``；默认当前时间或任务结束时间。
        interval: 分桶聚合间隔，形如 ``1m`` / ``5m`` / ``1h`` / ``1d``。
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

    window_start, window_end = _resolve_time_window(job, start_ts, end_ts)
    safe_interval = _validate_interval(interval)
    interval_ms = _interval_to_ms(safe_interval)

    assigned_nodes = _normalized_node_uuids(job.assigned_node_uuids)
    job_id_text = str(job.id)

    degraded: list[str] = []
    node_series: list[dict] = []
    accelerator_series: list[dict] = []
    accelerator_precision = PRECISION_NONE
    task_series: list[dict] = []
    task_precision = PRECISION_NONE

    if assigned_nodes:
        node_series = _guarded_segment(
            degraded, SEGMENT_NODE,
            lambda: _node_series(
                degraded,
                actor, assigned_nodes, window_start, window_end,
                interval_ms, client=client,
            ),
        )
        process_rows = _guarded_optional(
            lambda: _query_accelerator_process(
                degraded,
                actor, assigned_nodes, window_start, window_end, job_id_text,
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
                    degraded,
                    actor, assigned_nodes, window_start, window_end, interval_ms,
                ),
            )
            if accelerator_series:
                accelerator_precision = PRECISION_NODE

        task_series, task_precision = _guarded_task_segment(
            degraded, actor, job_id_text, window_start, window_end, interval_ms,
        )

    return {
        'job_id': job_id_text,
        'start_ts': window_start,
        'end_ts': window_end,
        'interval': safe_interval,
        'node_series': node_series,
        'accelerator_series': accelerator_series,
        'task_series': task_series,
        'precision': {
            'node': PRECISION_NODE if node_series else PRECISION_NONE,
            'accelerator': accelerator_precision,
            'task': task_precision,
        },
        'degraded': degraded,
    }


def _resolve_time_window(
    job: object,
    start_ts: Optional[object],
    end_ts: Optional[object],
) -> tuple[int, int]:
    """把任务与入参归一为毫秒时间窗，并校验区间合法。"""
    if start_ts is None:
        baseline = job.started_at or job.submitted_at
        window_start = int(baseline.timestamp() * 1000)
    else:
        window_start = _coerce_to_ms(start_ts)

    if end_ts is None:
        finished = job.finished_at
        window_end = (
            int(finished.timestamp() * 1000)
            if finished is not None
            else int(_utcnow().timestamp() * 1000)
        )
    else:
        window_end = _coerce_to_ms(end_ts)

    if window_end <= window_start:
        raise ValidationError('end_ts 必须大于 start_ts')
    return window_start, window_end


def _validate_interval(interval: object) -> str:
    """校验聚合间隔，拒绝任何未匹配白名单或落零的输入。"""
    text = str(interval or '').strip()
    if not _INTERVAL_PATTERN.match(text):
        raise ValidationError(f'interval 格式非法: {text}，示例: 1m, 5m, 1h')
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


def _node_series(
    degraded: list[str],
    actor: ActorContext,
    node_uuids: list[str],
    start_ts: int,
    end_ts: int,
    interval_ms: int,
    *,
    client,
) -> list[dict]:
    """查询分配节点的整机 CPU / 内存 / loadavg 曲线。

    ``memory_total`` 取自宿主节点端口；缺失时返回 ``None``，前端退化为只画
    绝对值曲线而不是伪造百分比。
    """
    rows = _telemetry_rows(
        degraded, SEGMENT_NODE,
        actor,
        'st_node_usage',
        (TelemetryFilter('node_uuid', 'in', tuple(node_uuids)),),
        start_ts,
        end_ts,
    )
    buckets = _bucket_rows(rows, start_ts, end_ts, interval_ms)
    points: list[dict] = []
    for bucket_ts in sorted(buckets):
        items = buckets[bucket_ts]
        memory_used = _average_field(items, 'memory_used')
        points.append({
            'timestamp': _ms_to_datetime(bucket_ts),
            'ts': bucket_ts,
            'cpu_usage': _average_field(items, 'cpu_usage'),
            'memory_used': memory_used,
            # 节点端口契约不提供内存总量，因此不换算百分比，由前端按字节展示。
            'memory_total': None,
            'memory_usage': None,
            'swap_used': _average_field(items, 'swap_used'),
            'loadavg_1m': _average_field(items, 'loadavg_1m'),
            'loadavg_5m': _average_field(items, 'loadavg_5m'),
            'loadavg_15m': _average_field(items, 'loadavg_15m'),
        })
    return points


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
    node_uuids: list[str],
    start_ts: int,
    end_ts: int,
    interval_ms: int,
) -> list[dict]:
    """查询分配节点的整机加速器曲线，按设备分别成组。"""
    rows = _telemetry_rows(
        degraded, SEGMENT_ACCELERATOR,
        actor,
        'st_node_accelerator',
        (TelemetryFilter('node_uuid', 'in', tuple(node_uuids)),),
        start_ts,
        end_ts,
    )
    grouped: dict[str, dict[int, list[dict]]] = {}
    labels: dict[str, str] = {}
    for row in rows:
        accelerator_id = str(row.get('accelerator_id') or '').strip()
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
    node_uuids: list[str],
    start_ts: int,
    end_ts: int,
    job_id: str,
    interval_ms: int,
) -> list[dict]:
    """按 ``job_id_hint`` 读取归因到本任务的加速器进程采样。

    该表保留期由宿主设为 7 天，超出窗口或节点未启用采样时返回空列表，
    调用方回落到整机曲线。
    """
    filters = (
        TelemetryFilter('node_uuid', 'in', tuple(node_uuids)),
        TelemetryFilter('job_id_hint', 'eq', job_id),
    )
    rows = _telemetry_rows(
        degraded, SEGMENT_ACCELERATOR,
        actor, 'st_node_accelerator_process', filters, start_ts, end_ts,
    )
    grouped: dict[str, dict[int, list[dict]]] = {}
    for row in rows:
        accelerator_id = str(row.get('accelerator_id') or '').strip()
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
                'label': accelerator_id,
                'timestamp': _ms_to_datetime(bucket_ts),
                'ts': bucket_ts,
                'gpu_util': _average_field(items, 'sm_util_pct'),
                'memory_used': _average_field(items, 'gpu_mem_used_bytes'),
                'memory_total': None,
                'memory_usage': None,
                'temperature': None,
                'power_usage': None,
            })
    return points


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
        Log.debug(f'可选资源曲线段不可用，回落整机数据: {exc}')
        return []


def _guarded_task_segment(
    degraded: list[str],
    actor: ActorContext,
    job_id: str,
    start_ts: int,
    end_ts: int,
    interval_ms: int,
) -> tuple[list[dict], str]:
    """查询任务级容器 / 进程资源样本，返回曲线与归因粒度。"""
    try:
        points, sources = _task_series(
            degraded,
            actor, job_id, start_ts, end_ts, interval_ms,
        )
    except Exception as exc:
        Log.warning(f'资源曲线段 {SEGMENT_TASK} 查询失败，返回空序列: {exc}')
        if SEGMENT_TASK not in degraded:
            degraded.append(SEGMENT_TASK)
        return [], PRECISION_NONE
    if not points:
        return [], PRECISION_NONE
    precision = PRECISION_CONTAINER if 'docker' in sources else PRECISION_PROCESS
    return points, precision


def _task_series(
    degraded: list[str],
    actor: ActorContext,
    job_id: str,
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
        if source:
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
