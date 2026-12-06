"""训练跟踪原始指标的插件 Worker。"""
from __future__ import annotations

from collections.abc import Mapping

from src.plugin_sdk.telemetry import TelemetryMetricSample

from .. import _get_plugin


TRACKING_METRIC_WRITE_TASK_TYPE = 'training_core.tracking_metrics.write'


def write_tracking_metrics(payload: Mapping[str, object]) -> dict[str, object]:
    """把训练 run 的原始样本映射到宿主通用指标流。"""
    run_id = str(payload.get('run_id') or '').strip()
    project_id = str(payload.get('project_id') or '').strip()
    samples = payload.get('samples')
    if not run_id or not project_id:
        raise ValueError('run_id 和 project_id 必填')
    if not isinstance(samples, list):
        raise ValueError('samples 必须是数组')
    metric_samples: list[TelemetryMetricSample] = []
    for index, item in enumerate(samples):
        if not isinstance(item, Mapping):
            raise ValueError(f'samples[{index}] 必须是对象')
        metric_samples.append(TelemetryMetricSample(
            entity_id=run_id,
            metric_name=str(item.get('name') or '').strip(),
            sequence=int(item.get('step') or 0),
            numeric_value=float(item.get('value') or 0),
            source=str(item.get('source') or '').strip(),
            partition=int(item.get('rank') or 0),
            timestamp_ms=(
                int(item['timestamp_ms'])
                if item.get('timestamp_ms') is not None
                else None
            ),
        ))
    plugin = _get_plugin()
    if plugin is None:
        raise RuntimeError('training-core 插件未加载，无法调用 telemetry 写入端口')
    written = plugin.host_write_telemetry_metrics(
        project_id,
        'metrics',
        tuple(metric_samples),
    )
    return {
        'written': int(written),
        'total': len(metric_samples),
        'run_id': run_id,
    }
