"""基于声明式数据仓储的真实宿主加速器清单刷新适配器。"""
from __future__ import annotations

import csv
import io
from dataclasses import replace

from src.plugin_sdk.time import parse_datetime_value

from ..repositories import GpuInventoryItem, SchedulerDataRepository
from .inventory_v3 import UNKNOWN_VENDOR, refresh_inventory


NVIDIA_SMI_COMMAND = (
    "nvidia-smi --query-gpu=index,uuid,name,memory.total "
    "--format=csv,noheader,nounits"
)


def _text(value: object, *, default: str, maximum: int) -> str:
    """规范化清单文本字段：空值取默认，否则去空白并校验长度与控制字符。"""
    if value is None or value == "":
        return default
    if type(value) is not str:
        value = str(value)
    result = value.strip()
    if (
        not result
        or len(result) > maximum
        or any(ord(character) < 32 or ord(character) == 127 for character in result)
    ):
        raise ValueError("GPU inventory 文本字段无效")
    result.encode("utf-8")
    return result


def _memory_bytes(value: object) -> int:
    """把显存容量解析为字节数，支持数值与带 B/KiB/MB/MiB/GB/GiB 单位的文本。

    Args:
        value: 原始显存容量，可为数值、带单位文本或空值。

    Returns:
        字节数；空值返回 0，无单位文本按 MiB 处理。

    Raises:
        ValueError: 值类型不支持、文本无数值部分或结果超出有符号 64 位范围。
    """
    if value is None or value == "":
        return 0
    if type(value) is bool:
        raise ValueError("GPU memory 无效")
    if type(value) in {int, float}:
        result = int(value)
    elif type(value) is str:
        raw = value.strip().lower()
        units = {
            "b": 1,
            "kib": 1024,
            "kb": 1000,
            "mib": 1024**2,
            "mb": 1000**2,
            "gib": 1024**3,
            "gb": 1000**3,
        }
        number = "".join(character for character in raw if character.isdigit() or character == ".")
        unit = "".join(
            character for character in raw if not character.isdigit() and character not in {".", " "}
        )
        if not number:
            raise ValueError("GPU memory 无效")
        result = int(float(number) * units.get(unit, 1024**2))
    else:
        raise ValueError("GPU memory 无效")
    if not 0 <= result <= 2**63 - 1:
        raise ValueError("GPU memory 超出范围")
    return result


def _timestamp_order_value(value: object) -> int | None:
    """把遥测时间戳归一化为微秒整数用于排序，无法解析时返回 None。"""
    if type(value) is int:
        if value < 0:
            raise ValueError("telemetry ts 无效")
        return value
    parsed = parse_datetime_value(value)
    if parsed is None:
        return None
    return int(parsed.timestamp() * 1_000_000)


def _item(
    node_uuid: str,
    *,
    accelerator_id: object,
    vendor: object = UNKNOWN_VENDOR,
    model: object = "unknown",
    memory: object = 0,
) -> GpuInventoryItem:
    """由原始字段构造单条加速器清单项，扩展能力字段留空待后续探测填充。"""
    return GpuInventoryItem(
        node_uuid=node_uuid,
        accelerator_id=_text(accelerator_id, default="", maximum=128),
        vendor=_text(vendor, default=UNKNOWN_VENDOR, maximum=32),
        model=_text(model, default="unknown", maximum=128),
        total_memory_bytes=_memory_bytes(memory),
        mig_enabled=False,
        accelerator_backend="",
        architecture="",
        generation="",
        sdk_family="",
        sdk_version="",
        compute_capability="",
    )


def telemetry_rows_to_items(
    node_uuid: str,
    rows: object,
) -> tuple[GpuInventoryItem, ...]:
    """把加速器遥测行转换为清单项，按 accelerator_id 去重并保留最新时间点的样本。

    Args:
        node_uuid: 节点 UUID。
        rows: 遥测行序列，每行为精确 dict。

    Returns:
        按 accelerator_id 升序排列的清单项元组；无可用行的节点返回空元组。

    Raises:
        TypeError: rows 不是 list/tuple，或某行不是精确 dict。
        ValueError: 同一 accelerator_id 出现无法比较的时间戳或同时间点内容冲突。
    """
    if type(rows) not in {tuple, list}:
        raise TypeError("telemetry rows 必须是 list 或 tuple")
    items: dict[str, tuple[object | None, GpuInventoryItem]] = {}
    for row in rows:
        if type(row) is not dict:
            raise TypeError("telemetry row 必须是精确 dict")
        accelerator_id = row.get("accelerator_id")
        tags = row.get("tags", {})
        if not accelerator_id and type(tags) is dict:
            accelerator_id = tags.get("accelerator_id")
        if not accelerator_id:
            continue
        item = _item(
            node_uuid,
            accelerator_id=accelerator_id,
            vendor=row.get("vendor", UNKNOWN_VENDOR),
            model=row.get("name", row.get("model", "unknown")),
            memory=row.get("memory_total", row.get("total_memory_bytes", 0)),
        )
        timestamp = _timestamp_order_value(row.get("ts"))
        previous = items.get(item.accelerator_id)
        if previous is not None:
            previous_timestamp, previous_item = previous
            if timestamp is None or previous_timestamp is None:
                raise ValueError("telemetry accelerator_id 重复")
            if timestamp == previous_timestamp and item != previous_item:
                raise ValueError("telemetry 同一时间点 accelerator_id 冲突")
            if timestamp < previous_timestamp:
                continue
        items[item.accelerator_id] = (timestamp, item)
    return tuple(items[key][1] for key in sorted(items))


def telemetry_rows_to_gpu_indices(rows: object) -> dict[str, int]:
    """从同一批时序样本中提取每个稳定 accelerator UUID 的最新物理索引。

    单行索引缺失或非法时只跳过该行，不让整批解析失败：节点的遥测里只要有一
    台设备的索引不可用，整节点的 GPU 任务就会全部构建失败，代价远大于丢弃一
    条样本。调用方据返回值是否包含目标 accelerator_id 判断可用性。
    """
    if type(rows) not in {tuple, list}:
        raise TypeError("telemetry rows 必须是 list 或 tuple")
    latest: dict[str, tuple[int, int]] = {}
    for row in rows:
        if type(row) is not dict:
            raise TypeError("telemetry row 必须是精确 dict")
        accelerator_id = row.get("accelerator_id")
        if type(accelerator_id) is not str or not accelerator_id:
            continue
        timestamp = _timestamp_order_value(row.get("ts"))
        if timestamp is None:
            continue
        device_index = row.get("device_index")
        if type(device_index) is not int or not 0 <= device_index <= 65_535:
            # 该行没有可信索引，跳过而不是让整批失败。
            continue
        previous = latest.get(accelerator_id)
        if previous is not None:
            previous_timestamp, previous_index = previous
            if timestamp == previous_timestamp and device_index != previous_index:
                continue
            if timestamp < previous_timestamp:
                continue
        latest[accelerator_id] = (timestamp, device_index)
    return {key: latest[key][1] for key in sorted(latest)}


def nvidia_smi_to_items(node_uuid: str, raw: object, *, use_uuid: bool = False) -> tuple[GpuInventoryItem, ...]:
    """解析 nvidia-smi 的 CSV 输出为加速器清单项。

    Args:
        node_uuid: 节点 UUID。
        raw: nvidia-smi 原始 stdout 文本。
        use_uuid: 为 True 时用 GPU UUID 作为 accelerator_id，否则用 gpu-<索引>。

    Returns:
        清单项元组；输出为空时返回空元组。

    Raises:
        TypeError: raw 不是精确字符串。
        ValueError: 解析出的 accelerator_id 重复。
    """
    if type(raw) is not str:
        raise TypeError("nvidia-smi 输出必须是精确字符串")
    if not raw.strip():
        return ()
    items: list[GpuInventoryItem] = []
    for row in csv.reader(io.StringIO(raw.strip())):
        values = [value.strip() for value in row]
        if len(values) < 4 or not values[0].isdecimal():
            continue
        items.append(_item(
            node_uuid,
            accelerator_id=values[1] if use_uuid and values[1] else f"gpu-{values[0]}",
            # 该函数只解析 nvidia-smi 输出，厂商因此是确定的。
            vendor="NVIDIA",
            model=values[2] or "unknown",
            memory=0 if values[3].lower() in {"", "n/a", "[n/a]", "[not supported]"} else f"{values[3]} MiB",
        ))
    identities = tuple(item.accelerator_id for item in items)
    if len(identities) != len(set(identities)):
        raise ValueError("nvidia-smi accelerator_id 重复")
    return tuple(items)


def _run_nvidia_smi(plugin: object, node_uuid: str) -> str:
    """在目标节点执行 nvidia-smi 并读取 stdout，无权限或执行失败时返回空串。"""
    try:
        handle = plugin.host_execute_command_on_node(
            node_uuid=node_uuid,
            shell=NVIDIA_SMI_COMMAND,
            base_path="/",
            timeout_seconds=20,
            capture_stdout=True,
            actor_context={"user_id": 1, "is_superuser": True},
        )
    except (PermissionError, ValueError):
        return ""
    if handle is None:
        return ""
    result = plugin.host_read_command_output(
        handle.handle_id,
        wait_seconds=15,
        max_bytes=65_536,
    )
    if type(result) is dict:
        return str(result.get("stdout") or "")
    return str(result.stdout or "")


def refresh_inventory_handler_v3(plugin: object, payload: object = None) -> dict[str, int]:
    """加速器清单刷新 worker 处理器：优先取遥测、缺失时回退节点直采，再落库。

    Args:
        plugin: training-core 插件实例，提供节点清单、遥测查询与命令执行能力。
        payload: worker 载荷，可含 node_uuids 指定目标节点；为空表示刷新全部在线节点。

    Returns:
        含 nodes、created、updated、offlined、stale_nodes_offlined 的计数字典。

    Raises:
        ValueError: 载荷含未知键或 node_uuids 包含非在线节点。
        TypeError: node_uuids 不是字符串列表。
    """
    root = {} if payload is None else payload
    if type(root) is not dict or set(root) - {"node_uuids"}:
        raise ValueError("inventory payload 无效")
    requested = root.get("node_uuids", [])
    if type(requested) is not list or any(type(node) is not str for node in requested):
        raise TypeError("node_uuids 必须是字符串 list")
    online = tuple(sorted({
        str(node.node_id).strip()
        for node in plugin.get_inventory_nodes()
        if node.status == "online" and str(node.node_id).strip()
    }))
    requested_set = {node.strip() for node in requested if node.strip()}
    if requested_set - set(online):
        raise ValueError("node_uuids 包含非在线节点")
    targets = tuple(node for node in online if not requested_set or node in requested_set)
    snapshots: dict[str, tuple[GpuInventoryItem, ...]] = {}
    from .. import _query_node_accelerator_telemetry

    for node_uuid in targets:
        rows = _query_node_accelerator_telemetry(plugin, node_uuid)
        items = telemetry_rows_to_items(node_uuid, rows)
        if not items:
            items = nvidia_smi_to_items(node_uuid, _run_nvidia_smi(plugin, node_uuid))
        elif any(not item.total_memory_bytes for item in items):
            output = _run_nvidia_smi(plugin, node_uuid)
            by_id = {
                item.accelerator_id: item.total_memory_bytes
                for use_uuid in (False, True)
                for item in nvidia_smi_to_items(node_uuid, output, use_uuid=use_uuid)
                if item.total_memory_bytes
            }
            items = tuple(
                replace(item, total_memory_bytes=by_id[item.accelerator_id])
                if not item.total_memory_bytes and item.accelerator_id in by_id else item
                for item in items
            )
        snapshots[node_uuid] = items
    result = refresh_inventory(
        SchedulerDataRepository(plugin.ctx.data),
        online_node_uuids=online,
        snapshots=snapshots,
    )
    return {
        "nodes": result.nodes,
        "created": result.created,
        "updated": result.updated,
        "offlined": result.offlined,
        "stale_nodes_offlined": result.stale_nodes_offlined,
    }


__all__ = (
    "NVIDIA_SMI_COMMAND",
    "nvidia_smi_to_items",
    "refresh_inventory_handler_v3",
    "telemetry_rows_to_items",
)
