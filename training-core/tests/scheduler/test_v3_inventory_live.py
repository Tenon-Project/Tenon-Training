from __future__ import annotations

from types import SimpleNamespace

import pytest


pytestmark = pytest.mark.unit


def test_v3_inventory_live_parsers_preserve_telemetry_and_command_contracts() -> None:
    from backend.scheduler.services.inventory_live_v3 import (
        nvidia_smi_to_items,
        telemetry_rows_to_gpu_indices,
        telemetry_rows_to_items,
    )

    telemetry = telemetry_rows_to_items("node-a", ({
        "accelerator_id": "gpu-telemetry",
        "vendor": "NVIDIA",
        "name": "H100",
        "memory_total": "80 GiB",
        "device_index": 7,
        "ts": 1784429595000,
    },))
    command = nvidia_smi_to_items("node-a", "0, GPU-uuid, H200, 143771\n")

    assert telemetry[0].total_memory_bytes == 80 * 1024**3
    assert telemetry_rows_to_gpu_indices(({
        "accelerator_id": "gpu-telemetry", "device_index": 7, "ts": 1784429595000,
    },)) == {"gpu-telemetry": 7}
    assert command[0].accelerator_id == "gpu-0"
    assert command[0].model == "H200"
    assert command[0].total_memory_bytes == 143771 * 1024**2


def test_v3_inventory_live_rejects_duplicate_or_malformed_host_data() -> None:
    from backend.scheduler.services.inventory_live_v3 import telemetry_rows_to_items

    with pytest.raises(ValueError, match="重复"):
        telemetry_rows_to_items("node-a", [
            {"accelerator_id": "gpu-0"},
            {"accelerator_id": "gpu-0"},
        ])
    with pytest.raises(TypeError):
        telemetry_rows_to_items("node-a", [SimpleNamespace(accelerator_id="gpu-0")])


def test_v3_inventory_live_selects_latest_time_series_sample_per_accelerator() -> None:
    from backend.scheduler.services.inventory_live_v3 import telemetry_rows_to_items

    items = telemetry_rows_to_items("node-a", [
        {
            "ts": 1784429548000,
            "accelerator_id": "gpu-0", "name": "V100-old", "memory_total": 1,
        },
        {
            "ts": 1784429595000,
            "accelerator_id": "gpu-0", "name": "V100", "memory_total": 2,
        },
    ])

    assert len(items) == 1
    assert items[0].model == "V100"
    assert items[0].total_memory_bytes == 2


def test_v3_inventory_live_rejects_conflicting_samples_at_same_timestamp() -> None:
    from backend.scheduler.services.inventory_live_v3 import telemetry_rows_to_items

    with pytest.raises(ValueError, match="同一时间点"):
        telemetry_rows_to_items("node-a", [
            {"ts": "2026-07-19T02:53:15+00:00", "accelerator_id": "gpu-0", "name": "V100"},
            {"ts": "2026-07-19T02:53:15+00:00", "accelerator_id": "gpu-0", "name": "H100"},
        ])


def test_v3_inventory_live_skips_rows_without_usable_index() -> None:
    """单行索引不可用时只丢该行，不让整批解析失败。

    回归保护：原先任一行索引非法即抛错，会让该节点所有 GPU 任务构建失败，
    代价远大于丢弃一条样本。
    """
    from backend.scheduler.services.inventory_live_v3 import telemetry_rows_to_gpu_indices

    indices = telemetry_rows_to_gpu_indices((
        {"accelerator_id": "gpu-0", "device_index": 0, "ts": 1784429595000},
        {"accelerator_id": "gpu-1", "device_index": None, "ts": 1784429595000},
        {"accelerator_id": "gpu-2", "device_index": "1", "ts": 1784429595000},
        {"accelerator_id": "gpu-3", "device_index": 999_999, "ts": 1784429595000},
    ))

    assert indices == {"gpu-0": 0}


def test_v3_inventory_live_ignores_samples_without_timestamp() -> None:
    """缺少时间戳的样本无法定序，跳过而不是让整批失败。"""
    from backend.scheduler.services.inventory_live_v3 import telemetry_rows_to_gpu_indices

    assert telemetry_rows_to_gpu_indices((
        {"accelerator_id": "gpu-0"},
    )) == {}


def test_v3_inventory_live_keeps_latest_index_when_older_sample_conflicts() -> None:
    """同一设备多个时间点时取最新索引，不被较旧的冲突样本影响。"""
    from backend.scheduler.services.inventory_live_v3 import telemetry_rows_to_gpu_indices

    indices = telemetry_rows_to_gpu_indices((
        {"accelerator_id": "gpu-0", "device_index": 5, "ts": 1784429595000},
        {"accelerator_id": "gpu-0", "device_index": 2, "ts": 1784429548000},
    ))

    assert indices == {"gpu-0": 5}
