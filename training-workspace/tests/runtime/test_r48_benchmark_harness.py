"""R48：启动阶段 P50/P95 基准 harness。

验证 ``_Histogram.quantile`` 按 Prometheus ``histogram_quantile`` 算法正确
计算分位数，并通过 ``GatewayMetrics.observe_startup_phase`` 驱动后能从
``startup_phase_quantile`` 读取一致结果。同时验证 R48 目标 bucket 边界
（热恢复 P95 < 10s、冷启动 P95 < 15s）在模拟数据下正确分类 pass/fail。

不依赖真实 Docker/Gitea：用模拟 phase duration 直接驱动 metrics。
"""

from __future__ import annotations

import pytest


def test_histogram_quantile_returns_none_without_samples() -> None:
    """无样本时返回 None。"""
    from workspace_runtime_gateway.metrics import _Histogram

    histogram = _Histogram((0.01, 0.1, 1.0, 10.0, 15.0, 60.0))
    assert histogram.quantile(("host",), 0.95) is None


def test_histogram_quantile_interpolates_within_bucket() -> None:
    """5 个 2.0 秒样本的 P95 在 (1.0, 10.0] bucket 间插值。

    Prometheus histogram 丢失 bucket 内分布，P95 线性插值到 bucket 上界附近。
    """
    from workspace_runtime_gateway.metrics import _Histogram

    histogram = _Histogram((0.01, 0.1, 1.0, 10.0, 15.0, 60.0))
    for _ in range(5):
        histogram.observe(("host",), 2.0)
    p50 = histogram.quantile(("host",), 0.5)
    p95 = histogram.quantile(("host",), 0.95)
    # P50 和 P95 都落在 (1.0, 10.0] bucket，插值结果在该区间内
    assert p50 is not None
    assert 1.0 <= p50 <= 10.0
    assert p95 is not None
    assert 1.0 <= p95 <= 10.0


def test_histogram_quantile_rejects_invalid_percentile() -> None:
    """非法分位数抛 ValueError。"""
    from workspace_runtime_gateway.metrics import _Histogram

    histogram = _Histogram((1.0,))
    histogram.observe(("host",), 0.5)
    for invalid in (-0.1, 1.1, True):
        with pytest.raises(ValueError, match="quantile"):
            histogram.quantile(("host",), invalid)


def test_histogram_quantile_distributes_across_buckets() -> None:
    """混合样本跨 bucket 时 P50/P95 落在正确区间。"""
    from workspace_runtime_gateway.metrics import _Histogram

    histogram = _Histogram((0.01, 0.1, 1.0, 10.0, 15.0, 60.0))
    # 50 个 0.5s + 50 个 12.0s = 100 个样本
    for _ in range(50):
        histogram.observe(("host",), 0.5)
    for _ in range(50):
        histogram.observe(("host",), 12.0)
    p50 = histogram.quantile(("host",), 0.5)
    p95 = histogram.quantile(("host",), 0.95)
    # P50 应在前 50 个 0.5s 样本中（bucket <= 1.0）
    assert p50 is not None
    assert p50 <= 1.0
    # P95 应在 10.0-15.0 bucket 间
    assert p95 is not None
    assert 10.0 <= p95 <= 15.0


def test_startup_phase_quantile_round_trips_through_gateway_metrics() -> None:
    """observe_startup_phase 驱动后，startup_phase_quantile 返回一致分位数。"""
    from workspace_runtime_gateway.metrics import GatewayMetrics

    metrics = GatewayMetrics()
    host_id = "123e4567-e89b-12d3-a456-426614174004"
    # 模拟 20 次热恢复 ready 阶段各 1.5 秒
    for _ in range(20):
        metrics.observe_startup_phase(
            host_id=host_id,
            phase="ready",
            mode="hot_restore",
            result="success",
            error_type="none",
            seconds=1.5,
        )
    p95 = metrics.startup_phase_quantile(
        host_id=host_id, phase="ready", mode="hot_restore", p=0.95,
    )
    assert p95 is not None
    # 20 个 1.5s 样本全落在 (1.0, 10.0] bucket，P95 在该区间内插值
    assert 1.0 <= p95 <= 10.0
    # P95 < 10 秒目标
    assert p95 < 10.0


def test_r48_hot_restore_p95_meets_target() -> None:
    """R48 热恢复目标：P95 < 10 秒。模拟 phase duration 验证 bucket 边界。"""
    from workspace_runtime_gateway.metrics import GatewayMetrics

    metrics = GatewayMetrics()
    host_id = "123e4567-e89b-12d3-a456-426614174004"
    # 热恢复：每 phase ~0.3s，ready 总 ~1.5s
    durations = [1.2, 1.3, 1.4, 1.5, 1.5, 1.6, 1.7, 1.8, 1.9, 2.0]
    for seconds in durations:
        metrics.observe_startup_phase(
            host_id=host_id,
            phase="ready",
            mode="hot_restore",
            result="success",
            error_type="none",
            seconds=seconds,
        )
    p95 = metrics.startup_phase_quantile(
        host_id=host_id, phase="ready", mode="hot_restore", p=0.95,
    )
    assert p95 is not None
    assert p95 < 10.0, f"hot restore P95 {p95}s exceeds 10s target"


def test_r48_cold_start_p95_meets_target() -> None:
    """R48 冷启动目标：P95 < 15 秒。模拟 phase duration 验证 bucket 边界。"""
    from workspace_runtime_gateway.metrics import GatewayMetrics

    metrics = GatewayMetrics()
    host_id = "123e4567-e89b-12d3-a456-426614174004"
    # 冷启动（image cached）：每 phase ~2s，ready 总 ~10s
    durations = [8.0, 9.0, 9.5, 10.0, 10.5, 11.0, 11.5, 12.0, 12.5, 13.0]
    for seconds in durations:
        metrics.observe_startup_phase(
            host_id=host_id,
            phase="ready",
            mode="new_cached",
            result="success",
            error_type="none",
            seconds=seconds,
        )
    p95 = metrics.startup_phase_quantile(
        host_id=host_id, phase="ready", mode="new_cached", p=0.95,
    )
    assert p95 is not None
    assert p95 < 15.0, f"cold start P95 {p95}s exceeds 15s target"


def test_r48_p95_exceeds_target_when_simulated_slow() -> None:
    """模拟超时数据验证 P95 超出目标时正确反映。"""
    from workspace_runtime_gateway.metrics import GatewayMetrics

    metrics = GatewayMetrics()
    host_id = "123e4567-e89b-12d3-a456-426614174004"
    for seconds in [5.0, 8.0, 11.0, 12.0, 20.0]:
        metrics.observe_startup_phase(
            host_id=host_id,
            phase="ready",
            mode="hot_restore",
            result="success",
            error_type="none",
            seconds=seconds,
        )
    p95 = metrics.startup_phase_quantile(
        host_id=host_id, phase="ready", mode="hot_restore", p=0.95,
    )
    assert p95 is not None
    # 包含 20.0s 异常值，P95 应超出 10s 目标
    assert p95 > 10.0
