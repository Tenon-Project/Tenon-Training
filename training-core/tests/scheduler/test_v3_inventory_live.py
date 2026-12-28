"""V3 实时清单解析回归：遥测与 nvidia-smi 双通道契约及畸形数据容错。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest


pytestmark = pytest.mark.unit


def test_v3_inventory_live_parsers_preserve_telemetry_and_command_contracts() -> None:
    """遥测行与 nvidia-smi 输出都解析出正确的显存与设备索引。"""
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


def test_unknown_memory_on_one_gpu_does_not_discard_sibling_gpus():
    """单卡显存未知只记 0，同节点其他 GPU 仍正常解析。"""
    from backend.scheduler.services.inventory_live_v3 import nvidia_smi_to_items

    output = "0, GPU-p4, Tesla P4, [N/A]\n" + "".join(
        f"{idx}, GPU-v100-{idx}, Tesla V100-SXM2-16GB, 16160\n" for idx in range(1, 5)
    )
    devices = nvidia_smi_to_items("node-a", output, use_uuid=True)
    assert [item.total_memory_bytes for item in devices] == [0] + [16160 * 1024**2] * 4


def test_inventory_refresh_fills_missing_memory_by_gpu_uuid(monkeypatch) -> None:
    """遥测缺失显存时按 GPU UUID 回查 nvidia-smi 补齐，非 GPU 设备保持 0。"""
    from backend.scheduler.services import inventory_live_v3 as inventory

    rows = [
        {"accelerator_id": "GPU-p4", "name": "Tesla P4", "memory_total": None},
        {"accelerator_id": "other-npu", "memory_total": None},
    ]
    monkeypatch.setattr("backend.scheduler._query_node_accelerator_telemetry", lambda *_: rows)
    monkeypatch.setattr(inventory, "_run_nvidia_smi", lambda *_: "0, GPU-p4, Tesla P4, 7680\n")
    monkeypatch.setattr(inventory, "SchedulerDataRepository", lambda _: None)
    def refresh(_repo, *, online_node_uuids, snapshots: dict):
        """替身刷新函数：校验在线节点与解析出的显存后返回固定统计。"""
        assert online_node_uuids == ("node-a",)
        devices = {item.accelerator_id: item.total_memory_bytes for item in snapshots["node-a"]}
        assert devices == {"GPU-p4": 7680 * 1024 ** 2, "other-npu": 0}
        return SimpleNamespace(nodes=1, created=2, updated=0, offlined=0, stale_nodes_offlined=0)

    monkeypatch.setattr(inventory, "refresh_inventory", refresh)
    plugin = SimpleNamespace(
        ctx=SimpleNamespace(data=None),
        get_inventory_nodes=lambda: [SimpleNamespace(node_id="node-a", status="online")],
    )
    assert inventory.refresh_inventory_handler_v3(plugin)["nodes"] == 1


def test_v3_inventory_live_rejects_duplicate_or_malformed_host_data() -> None:
    """重复 accelerator_id 与非字典行都被拒绝。"""
    from backend.scheduler.services.inventory_live_v3 import telemetry_rows_to_items

    with pytest.raises(ValueError, match="重复"):
        telemetry_rows_to_items("node-a", [
            {"accelerator_id": "gpu-0"},
            {"accelerator_id": "gpu-0"},
        ])
    with pytest.raises(TypeError):
        telemetry_rows_to_items("node-a", [SimpleNamespace(accelerator_id="gpu-0")])


def test_v3_inventory_live_selects_latest_time_series_sample_per_accelerator() -> None:
    """同一加速器有多个样本时只取时间戳最新的一条。"""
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
    """同一时间点出现互相冲突的样本时报错，不猜测取哪条。"""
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
