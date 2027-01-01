"""声明式 GPU inventory 同步用例，不接触 ORM、缓存或节点网络。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re
from unicodedata import category as unicode_category

from src.plugin_sdk.events import PluginEvent

from ..repositories import (
    GpuInventoryItem,
    GpuInventorySyncResult,
    GpuDeviceRecord,
    SchedulerDataRepository,
)


_ACCELERATOR_EVENT_NAME = "node.accelerator_inventory.updated"
_OFFLINE_EVENT_NAME = "node.offline"
_MAX_ACCELERATORS = 128
_MAX_SLICES_PER_ACCELERATOR = 128
_MAX_INVENTORY_ITEMS = 5_000
_MAX_MEMORY_MIB = (2**63 - 1) // (1024**2)
_ACCELERATOR_FIELDS = frozenset({
    "gpu_uuid",
    "name",
    "memory_total_mib",
    "mig_mode",
    "slices",
})
_SLICE_FIELDS = frozenset({"slice_uuid", "profile", "memory_size_mib"})
# 厂商元数据字段及长度上限；事件里缺省时按未知厂商处理，不猜测具体厂商。
_ACCELERATOR_OPTIONAL_FIELDS: dict[str, int] = {
    "vendor": 64,
    "accelerator_backend": 64,
    "architecture": 64,
    "generation": 64,
    "sdk_family": 64,
    "sdk_version": 64,
    "compute_capability": 64,
}
# 节点采集器对每台设备都会上报驱动版本，但设备清单不持久化该字段。
# 白名单必须接受并校验，然后丢弃；否则整份清单会被判为字段非法。
_ACCELERATOR_DROPPED_FIELDS: dict[str, int] = {
    "driver_version": 64,
}
_ACCELERATOR_ALLOWED_FIELDS = (
    _ACCELERATOR_FIELDS
    | frozenset(_ACCELERATOR_OPTIONAL_FIELDS)
    | frozenset(_ACCELERATOR_DROPPED_FIELDS)
)
# 上游未声明厂商时的占位值；加速器事件是通用契约，不能默认当成 NVIDIA。
UNKNOWN_VENDOR = "Unknown"


def _strict_event_text(
    value: object,
    *,
    field_name: str,
    max_characters: int,
    max_utf8_bytes: int,
    allow_empty: bool,
    identity: bool = False,
) -> str:
    """验证事件文本，不做字符串化、trim 或大小写修正。"""

    if type(value) is not str or value != value.strip():
        raise ValueError(f"{field_name} 无效")
    if not allow_empty and not value:
        raise ValueError(f"{field_name} 无效")
    if len(value) > max_characters:
        raise ValueError(f"{field_name} 长度无效")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} 必须是有效 UTF-8") from exc
    if len(encoded) > max_utf8_bytes:
        raise ValueError(f"{field_name} UTF-8 长度无效")
    for character in value:
        codepoint = ord(character)
        if (
            codepoint < 32
            or 127 <= codepoint <= 159
            or unicode_category(character) in {"Cc", "Cf", "Cs"}
        ):
            raise ValueError(f"{field_name} 包含控制字符")
        if identity and character.isspace():
            raise ValueError(f"{field_name} 包含空白字符")
    return value


def _strict_event_identity(
    value: object,
    *,
    field_name: str,
    max_characters: int,
) -> str:
    """以身份文本规则校验事件字段：禁止空值与任何空白字符。"""
    return _strict_event_text(
        value,
        field_name=field_name,
        max_characters=max_characters,
        max_utf8_bytes=max_characters * 4,
        allow_empty=False,
        identity=True,
    )


def _strict_memory_mib(value: object, *, field_name: str) -> int:
    """校验显存容量为 bigint 范围内的非负 MiB 整数。"""
    if type(value) is not int or not 0 <= value <= _MAX_MEMORY_MIB:
        raise ValueError(f"{field_name} 必须是 bigint 范围内的非负整数")
    return value


def _accelerator_metadata(raw_accelerator: Mapping[str, object], *, accelerator_index: int) -> dict[str, str]:
    """读取加速器厂商元数据，缺省值统一为空串，厂商缺省标记为未知。

    返回值只包含 ``GpuInventoryItem`` 的厂商相关字段，供父设备与 MIG 子切片
    复用，保证同一切片的厂商语义与父设备一致。``_ACCELERATOR_DROPPED_FIELDS``
    中的字段先按同一套规整规则校验，校验通过后丢弃。
    """
    metadata: dict[str, str] = {}
    for field, maximum in _ACCELERATOR_OPTIONAL_FIELDS.items():
        raw_value = raw_accelerator.get(field, "")
        metadata[field] = _strict_event_text(
            raw_value,
            field_name=f"accelerators[{accelerator_index}].{field}",
            max_characters=maximum,
            max_utf8_bytes=maximum * 4,
            allow_empty=True,
        )
    for field, maximum in _ACCELERATOR_DROPPED_FIELDS.items():
        _strict_event_text(
            raw_accelerator.get(field, ""),
            field_name=f"accelerators[{accelerator_index}].{field}",
            max_characters=maximum,
            max_utf8_bytes=maximum * 4,
            allow_empty=True,
        )
    if not metadata["vendor"]:
        metadata["vendor"] = UNKNOWN_VENDOR
    return metadata


def _event_payload(
    event_or_data: PluginEvent | Mapping[str, object],
    *,
    event_name: str,
) -> Mapping[str, object]:
    """取出事件数据映射，并校验事件信封名称与 data 类型。

    Raises:
        ValueError: PluginEvent 的事件名与期望不符。
        TypeError: 事件 data 不是映射对象。
    """
    if isinstance(event_or_data, PluginEvent):
        if event_or_data.name != event_name:
            raise ValueError("事件名称无效")
        data = event_or_data.data
    else:
        data = event_or_data
    if not isinstance(data, Mapping):
        raise TypeError("事件 data 必须是 mapping")
    return data


def _inventory_items(data: Mapping[str, object]) -> tuple[str, tuple[GpuInventoryItem, ...]]:
    """严格解析加速器事件的字段集合，展开父设备与 MIG 子切片为清单项。

    Args:
        data: 事件数据映射，须恰好含 node_uuid 与 accelerators。

    Returns:
        (节点 UUID, 清单项元组) 二元组，父设备与子切片按上报顺序排列。

    Raises:
        ValueError: 顶层字段、字段集合、必填字段、标识唯一性或数量上限校验失败。
        TypeError: accelerators 或 slices 不是列表。
    """
    if set(data) != {"node_uuid", "accelerators"}:
        raise ValueError("加速器事件顶层字段无效")
    node_uuid = _strict_event_identity(
        data["node_uuid"],
        field_name="node_uuid",
        max_characters=64,
    )
    accelerators = data["accelerators"]
    if type(accelerators) is not list:
        raise TypeError("accelerators 必须是 list")
    if len(accelerators) > _MAX_ACCELERATORS:
        raise ValueError("accelerators 数量不能超过 128")
    items: list[GpuInventoryItem] = []
    identities: set[str] = set()
    for accelerator_index, raw_accelerator in enumerate(accelerators):
        if type(raw_accelerator) is not dict or set(raw_accelerator) - _ACCELERATOR_ALLOWED_FIELDS:
            raise ValueError(f"accelerators[{accelerator_index}] 字段无效")
        if not _ACCELERATOR_FIELDS <= set(raw_accelerator):
            raise ValueError(f"accelerators[{accelerator_index}] 缺少必填字段")
        accelerator_id = _strict_event_identity(
            raw_accelerator["gpu_uuid"],
            field_name=f"accelerators[{accelerator_index}].gpu_uuid",
            max_characters=128,
        )
        if accelerator_id in identities:
            raise ValueError("加速器或 slice 标识重复")
        identities.add(accelerator_id)
        model = _strict_event_text(
            raw_accelerator["name"],
            field_name=f"accelerators[{accelerator_index}].name",
            max_characters=120,
            max_utf8_bytes=480,
            allow_empty=False,
        )
        memory_mib = _strict_memory_mib(
            raw_accelerator["memory_total_mib"],
            field_name=f"accelerators[{accelerator_index}].memory_total_mib",
        )
        mig_mode = raw_accelerator["mig_mode"]
        if type(mig_mode) is not str or mig_mode not in {"", "enabled", "disabled"}:
            raise ValueError(f"accelerators[{accelerator_index}].mig_mode 无效")
        metadata = _accelerator_metadata(raw_accelerator, accelerator_index=accelerator_index)
        slices = raw_accelerator["slices"]
        if type(slices) is not list:
            raise TypeError(f"accelerators[{accelerator_index}].slices 必须是 list")
        if len(slices) > _MAX_SLICES_PER_ACCELERATOR:
            raise ValueError("每个 accelerator 的 slices 数量不能超过 128")
        parent = GpuInventoryItem(
            node_uuid=node_uuid,
            accelerator_id=accelerator_id,
            total_memory_bytes=memory_mib * 1024**2,
            mig_enabled=bool(slices) or mig_mode == "enabled",
            model=model,
            **metadata,
        )
        items.append(parent)
        for slice_index, raw_slice in enumerate(slices):
            if type(raw_slice) is not dict or set(raw_slice) != _SLICE_FIELDS:
                raise ValueError(
                    f"accelerators[{accelerator_index}].slices[{slice_index}] 字段无效"
                )
            slice_id = _strict_event_identity(
                raw_slice["slice_uuid"],
                field_name=(
                    f"accelerators[{accelerator_index}].slices[{slice_index}].slice_uuid"
                ),
                max_characters=128,
            )
            if slice_id in identities:
                raise ValueError("加速器或 slice 标识重复")
            identities.add(slice_id)
            profile = _strict_event_text(
                raw_slice["profile"],
                field_name=f"accelerators[{accelerator_index}].slices[{slice_index}].profile",
                max_characters=32,
                max_utf8_bytes=128,
                allow_empty=False,
            )
            slice_memory_mib = _strict_memory_mib(
                raw_slice["memory_size_mib"],
                field_name=(
                    f"accelerators[{accelerator_index}].slices[{slice_index}].memory_size_mib"
                ),
            )
            items.append(GpuInventoryItem(
                node_uuid=node_uuid,
                accelerator_id=slice_id,
                model=model,
                total_memory_bytes=slice_memory_mib * 1024**2,
                mig_enabled=True,
                mig_parent_accelerator_id=accelerator_id,
                mig_profile=profile,
                **metadata,
            ))
            if len(items) > _MAX_INVENTORY_ITEMS:
                raise ValueError("单次 inventory 设备总数不能超过 5000")
    return node_uuid, tuple(items)


@dataclass(frozen=True)
class AcceleratorInventoryEventResult:
    """单个 accelerator inventory 事件的已提交结果。"""

    node_uuid: str
    device_count: int
    created: int
    updated: int
    offlined: int

    def __post_init__(self) -> None:
        """校验节点 UUID 身份与非负计数，并核对写入计数不超过设备总数。"""
        _strict_event_identity(
            self.node_uuid,
            field_name="node_uuid",
            max_characters=64,
        )
        counts = (self.device_count, self.created, self.updated, self.offlined)
        if any(type(value) is not int or value < 0 for value in counts):
            raise ValueError("inventory 事件结果计数无效")
        if self.device_count > _MAX_INVENTORY_ITEMS:
            raise ValueError("inventory 事件设备总数无效")
        if (
            self.created + self.updated > self.device_count
            or self.offlined > _MAX_INVENTORY_ITEMS
        ):
            raise ValueError("inventory 事件写入计数无效")


@dataclass(frozen=True)
class NodeOfflineEventResult:
    """单个 node.offline 事件的已提交结果。"""

    node_uuid: str
    name: str | None
    offlined: int

    def __post_init__(self) -> None:
        """校验节点 UUID 身份、可选节点名文本与下线计数范围。"""
        _strict_event_identity(
            self.node_uuid,
            field_name="uuid",
            max_characters=64,
        )
        if self.name is not None:
            _strict_event_text(
                self.name,
                field_name="name",
                max_characters=100,
                max_utf8_bytes=400,
                allow_empty=False,
            )
        if type(self.offlined) is not int or not 0 <= self.offlined <= 500:
            raise ValueError("node.offline 结果计数无效")


def handle_accelerator_inventory_updated(
    repository: SchedulerDataRepository,
    event_or_data: PluginEvent | Mapping[str, object],
) -> AcceleratorInventoryEventResult:
    """严格解析通用 accelerator 事件并提交一个节点的完整快照。

    Args:
        repository: 调度器声明式数据仓储。
        event_or_data: 事件信封或事件数据映射。

    Returns:
        本次事件的已提交结果计数。

    Raises:
        ValueError: 事件字段非法，或仓储结果与提交清单不一致。
        TypeError: 事件 data 或 accelerators/slices 类型不符。
    """
    data = _event_payload(event_or_data, event_name=_ACCELERATOR_EVENT_NAME)
    mode=data.get("static_mode")
    if mode is not None:
        if (mode not in {"legacy_partial","current_partial"} or not isinstance(event_or_data,PluginEvent)
                or event_or_data.source_plugin!="system" or set(data)!={"node_uuid","accelerators","static_mode"}):
            raise ValueError("静态GPU清单来源无效")
        raw=data["accelerators"]
        if type(raw) is not list or len(raw)>_MAX_ACCELERATORS:
            raise ValueError("静态GPU清单格式无效")
        # 仅宿主已认证的静态字段建立条目，拒绝 NVIDIA 索引别名、
        # Hygon/AMD 索引占位和未知 MIG 模式。RKNPU 为节点唯一逻辑设备。
        checked=[]
        for card in raw:
            if type(card) is not dict:
                raise ValueError("静态GPU清单格式无效")
            identifier=card.get("gpu_uuid","")
            vendor=card.get("vendor","")
            mig_mode=card.get("mig_mode")
            slices=card.get("slices")
            if type(identifier) is not str or type(vendor) is not str:
                raise ValueError("静态GPU标识非法")
            if re.fullmatch(r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}",identifier) and vendor.casefold() in {"","nvidia"}:
                if mig_mode not in {"enabled","disabled"} or type(slices) is not list:
                    continue
                if mig_mode=="disabled" and slices:
                    continue
                if mig_mode=="enabled" and (not slices or any(
                    type(part) is not dict or type(part.get("slice_uuid")) is not str
                    or not (re.fullmatch(r"MIG-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}",part["slice_uuid"])
                            or re.fullmatch(r"MIG-"+re.escape(identifier)+r"/[0-9]+/[0-9]+",part["slice_uuid"]))
                    for part in slices)):
                    continue
                checked.append(card)
            elif vendor.casefold() in {"hygon","amd"} and identifier and not re.fullmatch(
                    r"(?i)(?:hygon-dcu|amd-gpu|rocm|gpu|index)[_-]?\d+",identifier):
                if mig_mode=="" and slices==[]:
                    checked.append(card)
            elif vendor.casefold()=="rockchip" and re.fullmatch(r"rockchip-npu-(?:rk[0-9]{4}[a-z]?|soc)-0",identifier):
                if mig_mode=="" and slices==[]:
                    checked.append(card)
        node_uuid,items=_inventory_items({"node_uuid":data["node_uuid"],"accelerators":checked})
        result=repository.sync_gpu_inventory(node_uuid=node_uuid,items=items,static_mode=mode)
    else:
        # 旧 SDK 内部调用保留原始完整清单契约；不得将宿主旧信封当作完整证据。
        if isinstance(event_or_data,PluginEvent) and event_or_data.source_plugin:
            raise ValueError("宿主静态GPU清单缺少可信模式")
        node_uuid, items = _inventory_items(data)
        result = repository.sync_gpu_inventory(node_uuid=node_uuid, items=items)
    expected_identities = tuple(
        (item.node_uuid, item.accelerator_id)
        for item in items
    )
    if (
        type(result) is not GpuInventorySyncResult
        or type(result.devices) is not tuple
        or len(result.devices) != len(items)
        or any(type(device) is not GpuDeviceRecord for device in result.devices)
        or tuple(
            (device.node_uuid, device.accelerator_id)
            for device in result.devices
        ) != expected_identities
        or any(
            type(value) is not int or value < 0
            for value in (result.created, result.updated, result.offlined)
        )
        or result.created + result.updated > len(items)
        or result.offlined > _MAX_INVENTORY_ITEMS
    ):
        raise ValueError("GPU inventory 仓储结果无效")
    return AcceleratorInventoryEventResult(
        node_uuid=node_uuid,
        device_count=len(items),
        created=result.created,
        updated=result.updated,
        offlined=result.offlined,
    )


def handle_node_offline(
    repository: SchedulerDataRepository,
    event_or_data: PluginEvent | Mapping[str, object],
) -> NodeOfflineEventResult:
    """严格解析 node.offline 事件并仅下线匹配节点的在线设备。

    Args:
        repository: 调度器声明式数据仓储。
        event_or_data: 事件信封或事件数据映射，允许 uuid 与可选 name。

    Returns:
        下线结果，含节点 UUID、可选节点名与下线设备数。

    Raises:
        ValueError: 事件字段非法或仓储下线计数越界。
        TypeError: 事件 data 不是映射对象。
    """
    data = _event_payload(event_or_data, event_name=_OFFLINE_EVENT_NAME)
    if set(data) not in ({"uuid"}, {"uuid", "name"}):
        raise ValueError("node.offline 字段无效")
    node_uuid = _strict_event_identity(
        data["uuid"],
        field_name="uuid",
        max_characters=64,
    )
    name: str | None = None
    if "name" in data:
        name = _strict_event_text(
            data["name"],
            field_name="name",
            max_characters=100,
            max_utf8_bytes=400,
            allow_empty=False,
        )
    offlined = repository.mark_node_offline(node_uuid)
    if type(offlined) is not int or not 0 <= offlined <= 500:
        raise ValueError("node.offline 仓储结果无效")
    return NodeOfflineEventResult(node_uuid=node_uuid, name=name, offlined=offlined)


@dataclass(frozen=True)
class InventoryRefreshResult:
    """整轮清单刷新的汇总计数：节点数、写入数与下线数。"""

    nodes: int
    created: int
    updated: int
    offlined: int
    stale_nodes_offlined: int


def refresh_inventory(
    repository: SchedulerDataRepository,
    *,
    online_node_uuids: tuple[str, ...],
    snapshots: Mapping[str, tuple[GpuInventoryItem, ...]],
) -> InventoryRefreshResult:
    """同步宿主已验证的节点快照，并下线不再在线节点上的设备。

    Args:
        repository: 调度器声明式数据仓储。
        online_node_uuids: 宿主确认在线的节点 UUID，内部去重并保序。
        snapshots: 节点 UUID 到清单项的映射，键必须全部属于在线节点。

    Returns:
        整轮刷新汇总结果。

    Raises:
        ValueError: 快照包含非在线节点。
    """
    online_nodes = tuple(dict.fromkeys(
        str(node_uuid).strip()
        for node_uuid in online_node_uuids
        if str(node_uuid).strip()
    ))
    online_set = set(online_nodes)
    if any(str(node_uuid).strip() not in online_set for node_uuid in snapshots):
        raise ValueError("盘点快照包含非在线节点")

    stale_nodes_offlined = repository.mark_devices_outside_online_nodes(online_nodes)
    created = updated = offlined = 0
    for node_uuid in online_nodes:
        if node_uuid not in snapshots:
            continue
        result = repository.sync_gpu_inventory(
            node_uuid=node_uuid,
            items=tuple(snapshots[node_uuid]),
        )
        created += result.created
        updated += result.updated
        offlined += result.offlined
    return InventoryRefreshResult(
        nodes=len(online_nodes),
        created=created,
        updated=updated,
        offlined=offlined,
        stale_nodes_offlined=stale_nodes_offlined,
    )
