"""GPU 清单对账回归：只把在线节点之外的设备标记为离线。"""
from __future__ import annotations

import pytest

from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit


def _host() -> FakeHost:
    """构造只声明 GpuDevice 模型的插件作用域测试宿主。"""
    fields = {
        "id": "uuid", "node_uuid": "str", "accelerator_id": "str", "vendor": "str",
        "model": "str", "accelerator_backend": "str", "architecture": "str",
        "generation": "str", "sdk_family": "str", "sdk_version": "str",
        "compute_capability": "str", "total_memory_bytes": "int", "mig_enabled": "bool",
        "mig_parent_id": "str", "mig_profile": "str", "state": "str", "version": "int",
        "idempotency_key": "str", "created_at": "datetime", "updated_at": "datetime",
    }
    return FakeHost(plugin_id="training-scheduler").declare_model(
        "GpuDevice",
        fields=fields,
        operations=("get", "list", "create", "update"),
        readable_fields=tuple(fields),
        writable_fields=tuple(field for field in fields if field not in {"id", "version", "idempotency_key"}),
        filters={"state": ("eq",), "node_uuid": ("eq",), "accelerator_id": ("eq",)},
        ordering=("node_uuid", "accelerator_id", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
    )


def _device(node_uuid: str, accelerator_id: str) -> dict[str, object]:
    """返回一台在线 H100 设备的完整快照字典。"""
    return {
        "node_uuid": node_uuid,
        "accelerator_id": accelerator_id,
        "vendor": "nvidia",
        "model": "H100",
        "accelerator_backend": "cuda",
        "architecture": "hopper",
        "generation": "h100",
        "sdk_family": "cuda",
        "sdk_version": "12.4",
        "compute_capability": "9.0",
        "total_memory_bytes": 80 * 1024**3,
        "mig_enabled": False,
        "mig_parent_id": None,
        "mig_profile": None,
        "state": "online",
    }


def test_v3_inventory_reconciliation_offlines_only_devices_outside_host_nodes() -> None:
    """只有不在宿主在线节点集合内的设备被置为 offline，且节点 UUID 大小写不敏感。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_host().context().data)
    current = repository.save_gpu_device(_device("70d11e6a-4586-4c08-8fe1-e0e6c1b97fea", "gpu-0"))
    stale = repository.save_gpu_device(_device("node-offline", "gpu-1"))

    changed = repository.mark_devices_outside_online_nodes(("70D11E6A45864C088FE1E0E6C1B97FEA",))

    assert changed == 1
    assert repository.get_gpu_device(current.id).state == "online"
    assert repository.get_gpu_device(stale.id).state == "offline"


def test_v3_inventory_use_case_syncs_snapshots_and_reconciles_stale_nodes() -> None:
    """清单刷新同步新快照并把失联节点的设备置为离线，统计口径正确。"""
    from backend.scheduler.repositories import GpuInventoryItem, SchedulerDataRepository
    from backend.scheduler.services.inventory_v3 import InventoryRefreshResult, refresh_inventory

    repository = SchedulerDataRepository(_host().context().data)
    stale = repository.save_gpu_device(_device("node-offline", "gpu-stale"))
    result = refresh_inventory(
        repository,
        online_node_uuids=("node-online",),
        snapshots={
            "node-online": (
                GpuInventoryItem(
                    node_uuid="node-online",
                    accelerator_id="gpu-current",
                    vendor="nvidia",
                    model="H100",
                    total_memory_bytes=80 * 1024**3,
                    mig_enabled=False,
                    accelerator_backend="cuda",
                    architecture="hopper",
                    generation="h100",
                    sdk_family="cuda",
                    sdk_version="12.4",
                    compute_capability="9.0",
                ),
            ),
        },
    )

    assert result == InventoryRefreshResult(1, 1, 0, 0, 1)
    assert repository.get_gpu_device(stale.id).state == "offline"
    assert len(repository.list_online_gpu_devices(node_uuid="node-online")) == 1


def test_v3_inventory_use_case_rejects_a_snapshot_for_a_non_online_node() -> None:
    """为不在在线节点集合内的节点提交快照时被拒绝。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.inventory_v3 import refresh_inventory

    repository = SchedulerDataRepository(_host().context().data)

    with pytest.raises(ValueError, match="非在线节点"):
        refresh_inventory(
            repository,
            online_node_uuids=("node-online",),
            snapshots={"node-forged": ()},
        )


def test_unobserved_online_node_preserves_last_inventory(monkeypatch) -> None:
    """未探测或未完成的在线节点不能被当作空 GPU 清单。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.inventory_v3 import refresh_inventory

    repository = SchedulerDataRepository(_host().context().data)
    unknown = repository.save_gpu_device(_device("node-unobserved", "gpu-last"))
    confirmed_empty = repository.save_gpu_device(_device("node-empty", "gpu-removed"))
    stale = repository.save_gpu_device(_device("node-offline", "gpu-stale"))
    synced = []
    normal_sync = SchedulerDataRepository.sync_gpu_inventory

    def sync(self, **kwargs):
        synced.append(kwargs["node_uuid"])
        return normal_sync(self, **kwargs)

    monkeypatch.setattr(SchedulerDataRepository, "sync_gpu_inventory", sync)
    refresh_inventory(repository, online_node_uuids=("node-unobserved", "node-empty"),
                      snapshots={"node-empty": ()})
    assert synced == ["node-empty"]
    assert repository.get_gpu_device(unknown.id).state == "online"
    assert repository.get_gpu_device(confirmed_empty.id).state == "online"
    assert repository.get_gpu_device(stale.id).state == "offline"
