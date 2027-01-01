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


def _observe(node, *devices):
    from src.plugin_sdk.system.nodes import NodeAcceleratorInventorySnapshot
    return NodeAcceleratorInventorySnapshot(node, "observed_partial" if devices else "unknown",
        "2026-12-31T00:00:00+00:00" if devices else "", tuple(devices))


def _device(identity="GPU-example", memory=1024, vendor="NVIDIA"):
    from src.plugin_sdk.system.nodes import NodeAcceleratorObservation
    return NodeAcceleratorObservation(identity, "reported_id", "GPU", vendor, "Model", 0, memory)


def _refresh_plugin(monkeypatch, inventory, nodes, read, merge=None):
    repository = SimpleNamespace(
        mark_devices_outside_online_nodes=lambda online: 0,
        merge_observed_gpu_inventory=merge or (lambda **kwargs:
            SimpleNamespace(matched=len(kwargs["items"]),updated=0,deferred=0)))
    monkeypatch.setattr(inventory,"SchedulerDataRepository",lambda _:repository)
    return SimpleNamespace(ctx=SimpleNamespace(data=None,nodes=SimpleNamespace(read_inventory_accelerators=read)),
        get_inventory_nodes=lambda:nodes,
        host_query_telemetry=lambda *a,**k:pytest.fail("history must not be queried"),
        host_execute_command_on_node=lambda *a,**k:pytest.fail("generic command must not be issued"))


def test_inventory_partial_unknown_memory(monkeypatch):
    from backend.scheduler.services import inventory_live_v3 as inventory
    from src.plugin_sdk.system.nodes import NodeAcceleratorInventoryResponse
    devices=(_device(),_device("npu-1",None,"Huawei"))
    def merge(**kwargs):
        assert kwargs["items"]==devices
        return SimpleNamespace(matched=1,updated=0,deferred=1)
    plugin=_refresh_plugin(monkeypatch,inventory,_fake_online_nodes(1),
        lambda **kwargs:NodeAcceleratorInventoryResponse((_observe(kwargs["node_ids"][0],*devices),)),merge)
    result=inventory.refresh_inventory_handler_v3(plugin)
    assert result["observed_nodes"]==1 and result["matched_devices"]==1 and result["deferred_devices"]==1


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


def _fake_online_nodes(count):
    return [SimpleNamespace(node_id=f"node-{i:04}", status="online") for i in range(count)]


def test_inventory_queries_300_nodes_in_bounded_batches(monkeypatch):
    from backend.scheduler.services import inventory_live_v3 as inventory
    from src.plugin_sdk.system.nodes import NodeAcceleratorInventoryResponse
    nodes=_fake_online_nodes(300);calls=[]
    def read(*,node_ids):
        calls.append(node_ids)
        return NodeAcceleratorInventoryResponse(tuple(_observe(node,_device()) for node in node_ids))
    plugin=_refresh_plugin(monkeypatch,inventory,nodes,read)
    result=inventory.refresh_inventory_handler_v3(plugin)
    assert result["observed_nodes"]==300 and result["deferred_or_unknown_nodes"]==0
    assert len(calls)==5 and max(map(len,calls))==64
    assert {node for batch in calls for node in batch}=={n.node_id for n in nodes}


def test_inventory_rejects_cross_scope_batch_and_preserves_unknown(monkeypatch):
    from backend.scheduler.services import inventory_live_v3 as inventory
    from src.plugin_sdk.system.nodes import NodeAcceleratorInventoryResponse
    plugin=_refresh_plugin(monkeypatch,inventory,_fake_online_nodes(2),
        lambda **_:NodeAcceleratorInventoryResponse((_observe("forged",_device()),)),
        lambda **_:pytest.fail("cross-scope data must not merge"))
    result=inventory.refresh_inventory_handler_v3(plugin,{"node_uuids":["node-0000"]})
    assert result["observed_nodes"]==0 and result["deferred_or_unknown_nodes"]==1


def test_probe_bounded_window_shared_deadline_and_partial_output(monkeypatch):
    """首个慢节点不能让其余已经完成的节点各等待 15 秒。"""
    from backend.scheduler.services import inventory_live_v3 as inventory

    clock = [0.0]
    issued = []
    waits = []
    monkeypatch.setattr(inventory.time, "monotonic", lambda: clock[0])

    def issue(**kwargs):
        issued.append(kwargs["node_uuid"])
        assert kwargs["shell"] == inventory.NVIDIA_SMI_COMMAND
        assert kwargs["timeout_seconds"] == 20
        return SimpleNamespace(handle_id=kwargs["node_uuid"])

    def read(handle, *, wait_seconds, max_bytes):
        assert len(issued) == 8
        waits.append(wait_seconds)
        if handle == issued[0]:
            clock[0] += wait_seconds
            return {"status": "running", "exit_code": None, "truncated": False,
                    "stdout": "0, GPU-partial, H100, 100"}
        return {"status": "completed", "exit_code": 0, "truncated": False, "stdout": "valid"}

    plugin = SimpleNamespace(host_execute_command_on_node=issue, host_read_command_output=read)
    outputs = inventory._probe_nvidia_smi(plugin, tuple(f"node-{idx}" for idx in range(20)), deadline=15)
    assert len(issued) == 8 and len(outputs) == 7 and issued[0] not in outputs
    assert waits == [15] + [0] * 7


def test_probe_rejects_bad_exit_and_truncated_and_caps_fast_commands(monkeypatch):
    """快速节点也必须遵守每轮命令总数；截断与失败不能当作完整盘点。"""
    from backend.scheduler.services import inventory_live_v3 as inventory

    monkeypatch.setattr(inventory.time, "monotonic", lambda: 0.0)
    issued = []

    def issue(**kwargs):
        issued.append(kwargs["node_uuid"])
        return SimpleNamespace(handle_id=kwargs["node_uuid"])

    def read(handle, **kwargs):
        return {"status": "completed", "exit_code": 1 if handle == "node-1" else 0,
                "truncated": handle == "node-2", "stdout": "checked"}

    plugin = SimpleNamespace(host_execute_command_on_node=issue, host_read_command_output=read)
    outputs = inventory._probe_nvidia_smi(plugin, tuple(f"node-{idx}" for idx in range(300)), deadline=25)
    assert len(issued) == 32 and len(outputs) == 30
    assert "node-1" not in outputs and "node-2" not in outputs


def test_inventory_round_rotation_eventually_visits_tail(monkeypatch):
    """大在线清单按轮次轮转，不能永远只检查首批。"""
    from backend.scheduler.services import inventory_live_v3 as inventory

    targets = tuple(f"node-{idx:04}" for idx in range(600))
    first = inventory._rotate_targets(targets, epoch=0, step=512)[:512]
    second = inventory._rotate_targets(targets, epoch=1, step=512)[:512]
    assert len(first) == len(second) == 512
    assert set(first) | set(second) == set(targets)


def test_non_nvidia_missing_memory_does_not_invoke_nvidia_command():
    """已明确的非 NVIDIA 设备不查询 NVIDIA 工具。"""
    from backend.scheduler.services.inventory_live_v3 import _requires_nvidia_probe, telemetry_rows_to_items

    assert not _requires_nvidia_probe(telemetry_rows_to_items("node", [
        {"accelerator_id": "npu-0", "vendor": "Huawei", "memory_total": None}
    ]))


def test_inventory_budget_shortened_rounds_do_not_starve_fixed_remainder():
    """预算只允许首批时，互质轮转仍覆盖固定长度清单的所有节点。"""
    from backend.scheduler.services import inventory_live_v3 as inventory

    targets = tuple(f"node-{idx:04}" for idx in range(512))
    seen = {node for epoch in range(100) for node in
            inventory._rotate_targets(targets, epoch=epoch, step=8)[:8]}
    assert seen == set(targets)


@pytest.mark.parametrize("failure",["denied","unavailable","malformed","empty","cross_scope","stale"])
def test_realtime_failure_preserves_unknown_and_does_not_query_history(monkeypatch,failure):
    from backend.scheduler.services import inventory_live_v3 as inventory
    from src.plugin_sdk.system.nodes import NodeAcceleratorInventoryResponse,NodeAcceleratorInventorySnapshot
    from src.plugin_sdk.errors import PluginPermissionError
    def read(*,node_ids):
        if failure=="denied": raise PluginPermissionError("denied")
        if failure=="unavailable": raise ConnectionError("redis unavailable")
        if failure=="malformed": return {}
        if failure=="cross_scope": return NodeAcceleratorInventoryResponse((_observe("wrong",_device()),))
        if failure=="stale": return NodeAcceleratorInventoryResponse((NodeAcceleratorInventorySnapshot(node_ids[0],"stale","",()),))
        return NodeAcceleratorInventoryResponse((_observe(node_ids[0]),))
    plugin=_refresh_plugin(monkeypatch,inventory,_fake_online_nodes(1),read,
        lambda **_:pytest.fail("unknown node must not merge"))
    result=inventory.refresh_inventory_handler_v3(plugin)
    assert result["observed_nodes"]==0 and result["deferred_or_unknown_nodes"]==1


def test_manual_physical_index_refresh_requires_one_node_and_only_uses_typed_collection():
    from backend.scheduler.services.inventory_live_v3 import refresh_inventory_handler_v3
    calls=[]
    plugin=SimpleNamespace(ctx=SimpleNamespace(nodes=SimpleNamespace(
        collect_inventory_gpu_indices=lambda **kwargs: calls.append(kwargs)
            or SimpleNamespace(node_id=kwargs["node_id"],request_id="task-id"),
    )),get_inventory_nodes=lambda:pytest.fail("manual refresh must use narrow host scope"))
    assert refresh_inventory_handler_v3(plugin,{"node_uuids":["node-a"],"refresh_physical_indices":True}) == {
        "status":"queued","node_id":"node-a","request_id":"task-id"}
    assert calls==[{"node_id":"node-a"}]
    for payload in ({"refresh_physical_indices":True},{"node_uuids":["node-a","node-b"],"refresh_physical_indices":True},
                    {"node_uuids":["node-a"],"refresh_physical_indices":"true"}):
        with pytest.raises((ValueError,TypeError)):
            refresh_inventory_handler_v3(plugin,payload)
    assert calls==[{"node_id":"node-a"}]
