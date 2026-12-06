"""训练指标插件 Worker 对通用 telemetry 写入端口的测试。"""
from __future__ import annotations

import pytest


class _TelemetryPlugin:
    """记录通用 telemetry 端口调用的插件替身。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, tuple[object, ...]]] = []

    def host_write_telemetry_metrics(
        self,
        project_id: str,
        stream: str,
        samples: tuple[object, ...],
    ) -> int:
        """记录调用并模拟全部样本成功写入。"""
        self.calls.append((project_id, stream, samples))
        return len(samples)


def _payload() -> dict[str, object]:
    """构造完整且合法的训练指标 Worker 载荷。"""
    return {
        'run_id': '11111111-1111-1111-1111-111111111111',
        'project_id': '22222222-2222-2222-2222-222222222222',
        'samples': [{
            'name': 'loss',
            'step': 1,
            'value': '0.25',
            'source': 'sdk',
            'rank': 0,
            'timestamp_ms': 1700000000000,
        }],
    }


def test_tracking_metric_worker_maps_run_to_plugin_metric_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    """训练 run 标识只能作为本插件 metrics 流的实体标识写入。"""
    from backend.services import tracking_metric_worker

    plugin = _TelemetryPlugin()
    monkeypatch.setattr(tracking_metric_worker, '_get_plugin', lambda: plugin)
    result = tracking_metric_worker.write_tracking_metrics(_payload())

    assert result == {
        'written': 1,
        'total': 1,
        'run_id': '11111111-1111-1111-1111-111111111111',
    }
    project_id, stream, samples = plugin.calls[0]
    assert project_id == '22222222-2222-2222-2222-222222222222'
    assert stream == 'metrics'
    assert samples[0].entity_id == '11111111-1111-1111-1111-111111111111'
    assert samples[0].metric_name == 'loss'
    assert samples[0].numeric_value == 0.25


def test_tracking_metric_worker_rejects_non_list_samples() -> None:
    """Worker 必须拒绝类型错误的外部任务载荷。"""
    from backend.services.tracking_metric_worker import write_tracking_metrics

    with pytest.raises(ValueError, match='samples 必须是数组'):
        write_tracking_metrics({'run_id': 'run-1', 'project_id': 'project-1', 'samples': {'name': 'loss'}})
