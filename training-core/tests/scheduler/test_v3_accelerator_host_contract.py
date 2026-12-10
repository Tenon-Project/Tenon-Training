"""加速器事件契约测试：宿主透传字段必须被调度器白名单接受。

这条链路由宿主（Panel）与调度插件各自维护字段白名单。宿主会把
``driver_version`` 等字段透传到事件里，插件若用 ``set(raw) - allowed`` 判定
未知字段，漏一个就会让整份清单被丢弃，而两侧单测都是绿的。本文件用宿主的
真实透传集合做断言，把契约漂移变成即时失败。
"""
from __future__ import annotations

import pytest


pytestmark = pytest.mark.unit


def _host_forwarded_fields() -> frozenset[str]:
    """读取宿主加速器事件通道声明的厂商字段集合。"""
    from src.apps.node_manager.node_client.mig_inventory import _GPU_OPTIONAL_TEXT_FIELDS

    return frozenset(_GPU_OPTIONAL_TEXT_FIELDS)


def _accelerator_event_payload() -> dict[str, object]:
    """宿主会转发给调度器的加速器事件净荷，含全部厂商字段。"""
    accelerator: dict[str, object] = {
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
        "sdk_version": "1.24.0",
        "compute_capability": "0x6320",
        "driver_version": "6.3.31-V1.5.0a",
    }
    return {"node_uuid": "node-dcu", "accelerators": [accelerator]}


def test_scheduler_accepts_every_host_forwarded_accelerator_field() -> None:
    """宿主转发集合中的每个字段都必须被调度器接受。

    回归保护：宿主会转发 ``driver_version``，调度器曾因白名单缺该键把整份
    清单判为非法并丢弃。
    """
    from backend.scheduler.services.inventory_v3 import _inventory_items

    event = _accelerator_event_payload()
    accelerator = event["accelerators"][0]
    assert _host_forwarded_fields() <= set(accelerator)

    node_uuid, items = _inventory_items(event)

    assert node_uuid == "node-dcu"
    assert len(items) == 1


def test_scheduler_persists_vendor_metadata_for_non_nvidia_devices() -> None:
    """厂商元数据必须进入设备清单模型，供资源池按厂商匹配。"""
    from backend.scheduler.services.inventory_v3 import _inventory_items

    _, items = _inventory_items(_accelerator_event_payload())
    item = items[0]
    assert item.vendor == "Hygon"
    assert item.accelerator_backend == "hip"
    assert item.architecture == "BW"
    assert item.sdk_family == "dtk"
    assert item.compute_capability == "0x6320"


def test_scheduler_does_not_persist_dropped_fields() -> None:
    """不进入模型的字段（驱动版本）只做校验，不应成为设备属性。"""
    from backend.scheduler.services.inventory_v3 import _inventory_items

    _, items = _inventory_items(_accelerator_event_payload())
    assert not hasattr(items[0], "driver_version")


def test_scheduler_rejects_unknown_accelerator_field() -> None:
    """白名单之外的字段仍必须拒绝整份清单。"""
    from backend.scheduler.services.inventory_v3 import _inventory_items

    event = _accelerator_event_payload()
    event["accelerators"][0]["unexpected"] = "forbidden"
    with pytest.raises(ValueError):
        _inventory_items(event)


def test_scheduler_rejects_overlong_driver_version() -> None:
    """被丢弃的字段同样要过长度校验，不能成为走私通道。"""
    from backend.scheduler.services.inventory_v3 import _inventory_items

    event = _accelerator_event_payload()
    event["accelerators"][0]["driver_version"] = "v" * 65
    with pytest.raises(ValueError):
        _inventory_items(event)


def test_scheduler_requires_mandatory_accelerator_fields() -> None:
    """必填字段缺失必须拒绝，不能靠默认值蒙混。"""
    from backend.scheduler.services.inventory_v3 import _inventory_items

    event = _accelerator_event_payload()
    del event["accelerators"][0]["memory_total_mib"]
    with pytest.raises(ValueError):
        _inventory_items(event)


def test_scheduler_defaults_missing_vendor_to_unknown() -> None:
    """未声明厂商时记为未知，不能默认当成 NVIDIA。"""
    from backend.scheduler.services.inventory_v3 import _inventory_items

    event = _accelerator_event_payload()
    del event["accelerators"][0]["vendor"]
    _, items = _inventory_items(event)
    assert items[0].vendor == "Unknown"