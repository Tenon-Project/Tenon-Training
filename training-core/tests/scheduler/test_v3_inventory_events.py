"""V3 加速器清单与节点离线事件的处理、校验与拒绝路径回归。"""
from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from src.plugin_sdk.events import PluginEvent

from test_v3_inventory_repository_hardening import device_snapshot, inventory_host


pytestmark = pytest.mark.unit


def accelerator(
    gpu_uuid: str = "gpu-0",
    *,
    memory_total_mib: object = 80,
    mig_mode: str = "enabled",
    slices: object = None,
    **metadata: object,
) -> dict[str, object]:
    """构造宿主归一化后的 exact accelerator 事件项。

    ``metadata`` 用于补充可选的厂商字段（``vendor`` / ``accelerator_backend`` 等）；
    不传时事件不携带厂商信息，调度器按未知厂商落库。
    """

    return {
        "gpu_uuid": gpu_uuid,
        "name": "H100",
        "memory_total_mib": memory_total_mib,
        "mig_mode": mig_mode,
        "slices": [] if slices is None else slices,
        **metadata,
    }


def mig_slice(
    slice_uuid: str = "mig-0",
    *,
    profile: str = "1g.10gb",
    memory_size_mib: object = 10,
) -> dict[str, object]:
    """构造宿主归一化后的 exact MIG slice 事件项。"""

    return {
        "slice_uuid": slice_uuid,
        "profile": profile,
        "memory_size_mib": memory_size_mib,
    }


def test_v3_accelerator_event_syncs_parent_and_slice_and_replays() -> None:
    """父卡与 MIG 切片一次同步落库，重复事件只回放不重复写入。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.inventory_v3 import (
        AcceleratorInventoryEventResult,
        handle_accelerator_inventory_updated,
    )

    host = inventory_host()
    repository = SchedulerDataRepository(host.context().data)
    payload = {
        "node_uuid": "node-a",
        "accelerators": [accelerator(slices=[mig_slice()])],
    }

    first = handle_accelerator_inventory_updated(
        repository,
        PluginEvent(name="node.accelerator_inventory.updated", data=payload),
    )
    replay = handle_accelerator_inventory_updated(repository, payload)

    assert first == AcceleratorInventoryEventResult(
        node_uuid="node-a",
        device_count=2,
        created=2,
        updated=0,
        offlined=0,
    )
    assert replay == AcceleratorInventoryEventResult("node-a", 2, 0, 0, 0)
    parent, child = repository.list_online_gpu_devices(node_uuid="node-a")
    assert (
        parent.vendor,
        parent.model,
        parent.total_memory_bytes,
        parent.mig_enabled,
        parent.accelerator_backend,
        parent.architecture,
        parent.generation,
        parent.sdk_family,
        parent.sdk_version,
        parent.compute_capability,
    ) == ("Unknown", "H100", 80 * 1024**2, True, "", "", "", "", "", "")
    assert (
        child.total_memory_bytes,
        child.mig_parent_id,
        child.mig_profile,
        child.mig_enabled,
    ) == (10 * 1024**2, parent.id, "1g.10gb", True)
    with pytest.raises(FrozenInstanceError):
        first.created = 0


def test_v3_accelerator_event_persists_vendor_metadata_for_non_nvidia_devices() -> None:
    """海光 DCU 事件必须原样落库厂商、后端、架构与工具链版本。"""

    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.inventory_v3 import handle_accelerator_inventory_updated

    host = inventory_host()
    repository = SchedulerDataRepository(host.context().data)
    payload = {
        "node_uuid": "node-dcu",
        "accelerators": [{
            "gpu_uuid": "TCA24619050501",
            "name": "Hygon DCU BW",
            "memory_total_mib": 65520,
            "mig_mode": "",
            "slices": [],
            "vendor": "Hygon",
            "accelerator_backend": "hip",
            "architecture": "BW",
            "generation": "BW",
            "sdk_family": "dtk",
            "sdk_version": "25.04",
            "compute_capability": "0x6320",
        }],
    }

    handle_accelerator_inventory_updated(repository, payload)

    (device,) = repository.list_online_gpu_devices(node_uuid="node-dcu")
    assert (
        device.vendor,
        device.model,
        device.accelerator_backend,
        device.architecture,
        device.generation,
        device.sdk_family,
        device.sdk_version,
        device.compute_capability,
        device.total_memory_bytes,
        device.mig_enabled,
    ) == (
        "Hygon", "Hygon DCU BW", "hip", "BW", "BW", "dtk", "25.04", "0x6320",
        65520 * 1024**2, False,
    )


def test_v3_accelerator_event_rejects_non_string_vendor_metadata() -> None:
    """厂商元数据必须是字符串，禁止隐式字符串化猜测。"""

    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.inventory_v3 import handle_accelerator_inventory_updated

    host = inventory_host()
    repository = SchedulerDataRepository(host.context().data)
    payload = {
        "node_uuid": "node-a",
        "accelerators": [accelerator(vendor=123)],
    }

    with pytest.raises(ValueError):
        handle_accelerator_inventory_updated(repository, payload)


def test_v3_accelerator_event_persists_zero_on_create_but_preserves_known_memory() -> None:
    """显存为 0 时新建照实落库，但不会覆盖已有设备的已知显存。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.inventory_v3 import handle_accelerator_inventory_updated

    repository = SchedulerDataRepository(inventory_host().context().data)
    created = handle_accelerator_inventory_updated(
        repository,
        {"node_uuid": "node-zero", "accelerators": [accelerator(memory_total_mib=0)]},
    )
    handle_accelerator_inventory_updated(
        repository,
        {"node_uuid": "node-a", "accelerators": [accelerator(memory_total_mib=80)]},
    )

    replay = handle_accelerator_inventory_updated(
        repository,
        {"node_uuid": "node-a", "accelerators": [accelerator(memory_total_mib=0)]},
    )

    assert created.created == 1
    assert repository.list_online_gpu_devices(node_uuid="node-zero")[0].total_memory_bytes == 0
    assert replay.updated == 0
    assert (
        repository.list_online_gpu_devices(node_uuid="node-a")[0].total_memory_bytes
        == 80 * 1024**2
    )


def test_v3_accelerator_empty_snapshot_retains_existing_devices() -> None:
    """空加速器快照不做下线处理，已有设备保持 online。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.inventory_v3 import handle_accelerator_inventory_updated

    repository = SchedulerDataRepository(inventory_host().context().data)
    existing = repository.save_gpu_device(device_snapshot("gpu-0"))

    result = handle_accelerator_inventory_updated(
        repository,
        {"node_uuid": "node-a", "accelerators": []},
    )

    assert (result.device_count, result.created, result.updated, result.offlined) == (0, 0, 0, 0)
    assert repository.get_gpu_device(existing.id).state == "online"


@pytest.mark.parametrize(
    "payload",
    (
        {"node_uuid": "node-a", "accelerators": [], "extra": True},
        {"node_uuid": "node-a"},
        {"node_uuid": "node a", "accelerators": []},
        {"node_uuid": "bad\ud800", "accelerators": []},
        {
            "node_uuid": "node-a",
            "accelerators": [{**accelerator(), "extra": True}],
        },
        {
            "node_uuid": "node-a",
            "accelerators": [accelerator(memory_total_mib=True)],
        },
        {
            "node_uuid": "node-a",
            "accelerators": [accelerator(memory_total_mib=1.5)],
        },
        {
            "node_uuid": "node-a",
            "accelerators": [accelerator(memory_total_mib="80")],
        },
        {
            "node_uuid": "node-a",
            "accelerators": [accelerator(mig_mode="unknown")],
        },
        {
            "node_uuid": "node-a",
            "accelerators": [accelerator("gpu 0")],
        },
        {
            "node_uuid": "node-a",
            "accelerators": [accelerator("gpu-\u200b0")],
        },
        {
            "node_uuid": "node-a",
            "accelerators": [accelerator(), accelerator()],
        },
        {
            "node_uuid": "node-a",
            "accelerators": [
                accelerator("gpu-0", slices=[mig_slice("shared")]),
                accelerator("gpu-1", slices=[mig_slice("shared")]),
            ],
        },
        {
            "node_uuid": "node-a",
            "accelerators": [
                accelerator("gpu-0", slices=[mig_slice("gpu-1")]),
                accelerator("gpu-1"),
            ],
        },
        {
            "node_uuid": "node-a",
            "accelerators": [
                accelerator(slices=[{**mig_slice(), "extra": True}]),
            ],
        },
        {
            "node_uuid": "node-a",
            "accelerators": [
                accelerator(slices=[mig_slice(memory_size_mib=True)]),
            ],
        },
    ),
)
def test_v3_accelerator_event_rejects_malformed_payload_before_data(
    payload: object,
) -> None:
    """畸形清单载荷在触达数据层之前就被拒绝。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.inventory_v3 import handle_accelerator_inventory_updated

    host = inventory_host()
    repository = SchedulerDataRepository(host.context().data)

    with pytest.raises((TypeError, ValueError)):
        handle_accelerator_inventory_updated(repository, payload)

    assert not [call for call in host.gateway.calls if call[0].startswith("data:")]


def test_v3_accelerator_event_rejects_count_budgets_before_data() -> None:
    """超出加速器数、切片数与总量预算的事件在数据访问前被拒。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.inventory_v3 import handle_accelerator_inventory_updated

    host = inventory_host()
    repository = SchedulerDataRepository(host.context().data)
    over_accelerators = [accelerator(f"gpu-{index}") for index in range(129)]
    over_slices = [mig_slice(f"mig-{index}") for index in range(129)]
    over_total = [
        accelerator(
            f"gpu-{gpu_index}",
            slices=[
                mig_slice(f"mig-{gpu_index}-{slice_index}")
                for slice_index in range(128)
            ],
        )
        for gpu_index in range(39)
    ]

    for accelerators, message in (
        (over_accelerators, "128"),
        ([accelerator(slices=over_slices)], "128"),
        (over_total, "5000"),
    ):
        with pytest.raises(ValueError, match=message):
            handle_accelerator_inventory_updated(
                repository,
                {"node_uuid": "node-a", "accelerators": accelerators},
            )

    assert not [call for call in host.gateway.calls if call[0].startswith("data:")]


def test_v3_accelerator_event_rejects_wrong_sdk_event_name_before_data() -> None:
    """SDK 事件名不匹配清单事件时被拒绝。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.inventory_v3 import handle_accelerator_inventory_updated

    host = inventory_host()
    repository = SchedulerDataRepository(host.context().data)

    with pytest.raises(ValueError, match="事件名称"):
        handle_accelerator_inventory_updated(
            repository,
            PluginEvent(name="node.offline", data={"node_uuid": "node-a", "accelerators": []}),
        )

    assert not [call for call in host.gateway.calls if call[0].startswith("data:")]


@pytest.mark.parametrize(
    "malformation",
    ("wrong_node", "wrong_accelerator", "wrong_order", "created_overflow", "offlined_overflow"),
)
def test_v3_accelerator_event_rejects_forged_repository_result(
    malformation: str,
    monkeypatch,
) -> None:
    """仓储返回与载荷不符的伪造结果时被拒绝，不静默接受。"""
    from backend.scheduler.repositories import (
        GpuDeviceRecord,
        GpuInventorySyncResult,
        SchedulerDataRepository,
    )
    from backend.scheduler.services.inventory_v3 import handle_accelerator_inventory_updated

    host = inventory_host()
    repository = SchedulerDataRepository(host.context().data)
    payload = {
        "node_uuid": "node-a",
        "accelerators": [accelerator("gpu-0"), accelerator("gpu-1")],
    }

    def record(node_uuid: str, accelerator_id: str) -> GpuDeviceRecord:
        """构造一条字段完整、便于篡改对照的设备记录。"""
        return GpuDeviceRecord(
            id="5a90474b-c942-5059-90b7-ec623006b649",
            node_uuid=node_uuid,
            accelerator_id=accelerator_id,
            vendor="NVIDIA",
            model="H100",
            accelerator_backend="",
            architecture="",
            generation="",
            sdk_family="",
            sdk_version="",
            compute_capability="",
            total_memory_bytes=80 * 1024**2,
            mig_enabled=False,
            mig_parent_id=None,
            mig_profile=None,
            state="online",
            version=1,
        )

    devices = (record("node-a", "gpu-0"), record("node-a", "gpu-1"))
    created = 2
    offlined = 0
    if malformation == "wrong_node":
        devices = (record("node-b", "gpu-0"), devices[1])
    elif malformation == "wrong_accelerator":
        devices = (record("node-a", "gpu-forged"), devices[1])
    elif malformation == "wrong_order":
        devices = tuple(reversed(devices))
    elif malformation == "created_overflow":
        created = 3
    else:
        offlined = 5_001
    forged = GpuInventorySyncResult(
        devices=devices,
        created=created,
        updated=0,
        offlined=offlined,
    )

    monkeypatch.setattr(
        SchedulerDataRepository,
        "sync_gpu_inventory",
        lambda self, *, node_uuid, items: forged,
    )

    with pytest.raises(ValueError, match="仓储结果"):
        handle_accelerator_inventory_updated(repository, payload)

    assert not [call for call in host.gateway.calls if call[0].startswith("data:")]


def test_v3_node_offline_event_marks_only_matching_online_devices() -> None:
    """节点离线只下线该节点的在线设备，其他节点与已离线设备不受影响。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.inventory_v3 import NodeOfflineEventResult, handle_node_offline

    repository = SchedulerDataRepository(inventory_host().context().data)
    first = repository.save_gpu_device(device_snapshot("gpu-0"))
    already_offline = repository.save_gpu_device(device_snapshot("gpu-1", state="offline"))
    other = repository.save_gpu_device(
        device_snapshot("gpu-2", node_uuid="node-b")
    )

    result = handle_node_offline(
        repository,
        PluginEvent(name="node.offline", data={"uuid": "node-a", "name": "Node A"}),
    )

    assert result == NodeOfflineEventResult(node_uuid="node-a", name="Node A", offlined=1)
    assert repository.get_gpu_device(first.id).state == "offline"
    assert repository.get_gpu_device(already_offline.id).state == "offline"
    assert repository.get_gpu_device(other.id).state == "online"
    with pytest.raises(FrozenInstanceError):
        result.offlined = 0


@pytest.mark.parametrize(
    "payload",
    (
        {},
        {"uuid": "node-a", "extra": True},
        {"node_uuid": "node-a"},
        {"uuid": "node a"},
        {"uuid": "bad\x00"},
        {"uuid": "node-a", "name": 7},
        {"uuid": "node-a", "name": " Node A"},
        {"uuid": "node-a", "name": "bad\nname"},
        {"uuid": "node-a", "name": "bad\u200bname"},
        {"uuid": "node-a", "name": "bad\ud800"},
    ),
)
def test_v3_node_offline_event_rejects_malformed_payload_before_data(
    payload: object,
) -> None:
    """畸形离线事件载荷在触达数据层之前就被拒绝。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.inventory_v3 import handle_node_offline

    host = inventory_host()
    repository = SchedulerDataRepository(host.context().data)

    with pytest.raises((TypeError, ValueError)):
        handle_node_offline(repository, payload)

    assert not [call for call in host.gateway.calls if call[0].startswith("data:")]
