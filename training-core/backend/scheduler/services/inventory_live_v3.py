"""基于声明式数据仓储的真实宿主加速器清单刷新适配器。"""
from __future__ import annotations

import csv
import io
import math
import re
import time
from dataclasses import replace

from src.plugin_sdk.time import parse_datetime_value
from src.plugin_sdk.system.nodes import NodeAcceleratorInventoryResponse, NodeAcceleratorInventorySnapshot, NodeAcceleratorObservation

from ..repositories import GpuInventoryItem, SchedulerDataRepository
from .inventory_v3 import UNKNOWN_VENDOR, refresh_inventory


NVIDIA_SMI_COMMAND = (
    "nvidia-smi --query-gpu=index,uuid,name,memory.total "
    "--format=csv,noheader,nounits"
)

# 每 60 秒一个轮次；控制宿主遥测调用和节点命令在途数量。
_TELEMETRY_BATCH_SIZE = 32
_MAX_TELEMETRY_NODES = 512
_TELEMETRY_BUDGET_SECONDS = 10
_ROUND_BUDGET_SECONDS = 25
_COMMAND_WINDOW = 8
_MAX_COMMANDS_PER_ROUND = 32
_REFRESH_INTERVAL_SECONDS = 60
_COMMAND_TIMEOUT_SECONDS = 20
_COMMAND_OUTPUT_BYTES = 65_536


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


_NVIDIA_GPU_UUID = re.compile(r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def is_nvidia_gpu_uuid(value: str) -> bool:
    """确认 UUID 为 NVIDIA 整卡标识。"""
    return type(value) is str and _NVIDIA_GPU_UUID.fullmatch(value) is not None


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


def _rotate_targets(targets: tuple[str, ...], *, epoch: int, step: int) -> tuple[str, ...]:
    """按固定刷新轮次轮转起点，避免长清单尾部一直不能刷新。"""
    if not targets:
        return ()
    # 与节点数互质，预算提前耗尽时也不会只遍历固定的余数类。
    stride = max(1, min(step, len(targets) - 1))
    while math.gcd(stride, len(targets)) != 1:
        stride -= 1
    offset = (epoch * stride) % len(targets)
    return targets[offset:] + targets[:offset]


def _query_nodes_accelerator_telemetry(plugin: object, nodes: tuple[str, ...]) -> dict[str, tuple[dict, ...]]:
    """按一批精确在线节点读取 30 分钟内的遥测，节点间样本严格隔离。"""
    from src.plugin_sdk.command import ActorContext
    from src.plugin_sdk.telemetry import TelemetryFilter, TelemetryTimeRange

    if not nodes:
        return {}
    now_ts = int(time.time())
    rows = plugin.host_query_telemetry(
        ActorContext(user_id=1, is_superuser=True, allowed_nodes=nodes),
        "st_node_accelerator",
        filters=(TelemetryFilter("node_uuid", "in", nodes),),
        time_range=TelemetryTimeRange(start_ts=max(0, now_ts - 1800), end_ts=now_ts),
        aggregation=None,
    )
    snapshots: dict[str, list[dict]] = {node: [] for node in nodes}
    for row in rows:
        tags = dict(row.tags)
        values = dict(row.values)
        node = tags.get("node_uuid")
        if node not in snapshots or ("node_uuid" in values and values["node_uuid"] != node):
            raise ValueError("GPU inventory 遥测节点不在查询范围")
        snapshot = {"ts": row.ts, **tags, **values}
        snapshots[node].append(snapshot)
    return {node: tuple(samples) for node, samples in snapshots.items()}


def _probe_nvidia_smi(plugin: object, nodes: tuple[str, ...], *, deadline: float) -> dict[str, str]:
    """先派发一批有界命令句柄，再共用轮次等待预算收割终态输出。

    超时、拒绝、截断或未确认的结果不构成可信盘点。若一批仍有在途命令，
    本轮不继续发下一批；宿主原有命令超时继续兜底，避免生成无界并发。
    """
    outputs: dict[str, str] = {}
    selected = nodes[:_MAX_COMMANDS_PER_ROUND]
    for start in range(0, len(selected), _COMMAND_WINDOW):
        handles: list[tuple[str, str]] = []
        uncertain = False
        for node in selected[start:start + _COMMAND_WINDOW]:
            if time.monotonic() >= deadline:
                break
            try:
                handle = plugin.host_execute_command_on_node(
                    node_uuid=node, shell=NVIDIA_SMI_COMMAND, base_path="/",
                    timeout_seconds=_COMMAND_TIMEOUT_SECONDS, capture_stdout=True,
                    actor_context={"user_id": 1, "is_superuser": True},
                )
            except (PermissionError, ValueError):
                continue
            except Exception:
                # 无确定回复时无法证明命令未执行，本轮不再扩大探测范围。
                uncertain = True
                break
            if handle is not None:
                handles.append((node, handle.handle_id))
        for node, handle_id in handles:
            remaining = min(15, max(0, int(deadline - time.monotonic())))
            try:
                result = plugin.host_read_command_output(
                    handle_id, wait_seconds=remaining, max_bytes=_COMMAND_OUTPUT_BYTES,
                )
                if type(result) is dict:
                    status, exit_code = result.get("status"), result.get("exit_code")
                    truncated, stdout = result.get("truncated"), result.get("stdout")
                else:
                    status, exit_code = result.status, result.exit_code
                    truncated, stdout = result.truncated, result.stdout
            except Exception:
                uncertain = True
                continue
            if status not in {"completed", "failed", "cancelled"}:
                uncertain = True
                continue
            if status == "completed" and exit_code == 0 and not truncated and type(stdout) is str:
                outputs[node] = stdout
        if uncertain or time.monotonic() >= deadline:
            break
    return outputs


def _requires_nvidia_probe(items: tuple[GpuInventoryItem, ...]) -> bool:
    """仅未知盘点或可能属于 NVIDIA 的缺失显存需回退节点命令。"""
    return not items or any(
        not item.total_memory_bytes and item.vendor.casefold() in {"nvidia", UNKNOWN_VENDOR.casefold()}
        for item in items
    )


def refresh_inventory_handler_v3(plugin: object, payload: object = None) -> dict[str, int | str]:
    """加速器清单刷新 worker 处理器：读取当前连接的部分观测，增量合并静态目录。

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
    if type(root) is not dict or set(root) - {"node_uuids", "refresh_physical_indices"}:
        raise ValueError("inventory payload 无效")
    requested = root.get("node_uuids", [])
    if type(requested) is not list or any(type(node) is not str for node in requested):
        raise TypeError("node_uuids 必须是字符串 list")
    physical_refresh = root.get("refresh_physical_indices", False)
    if type(physical_refresh) is not bool:
        raise TypeError("refresh_physical_indices 必须是布尔值")
    if physical_refresh:
        if len(requested) != 1 or not requested[0] or requested[0] != requested[0].strip():
            raise ValueError("物理索引刷新仅允许明确指定一个节点")
        from src.plugin_sdk.errors import PluginConflictError, PluginRateLimitError, PluginUnavailableError
        try:
            result = plugin.ctx.nodes.collect_inventory_gpu_indices(node_id=requested[0])
        except PluginConflictError:
            return {"status":"pending_or_ready"}
        except (PluginRateLimitError, PluginUnavailableError):
            return {"status":"unavailable"}
        if result.node_id != requested[0]:
            raise ValueError("GPU 索引采集节点不匹配")
        return {"status":"queued","node_id":result.node_id,"request_id":result.request_id}
    online = tuple(sorted({
        str(node.node_id).strip()
        for node in plugin.get_inventory_nodes()
        if node.status == "online" and str(node.node_id).strip()
    }))
    requested_set = {node.strip() for node in requested if node.strip()}
    if requested_set - set(online):
        raise ValueError("node_uuids 包含非在线节点")
    targets = tuple(node for node in online if not requested_set or node in requested_set)
    started = time.monotonic()
    epoch = int(time.time()) // _REFRESH_INTERVAL_SECONDS
    batch_size = 64
    telemetry_step = _MAX_TELEMETRY_NODES if len(targets) > _MAX_TELEMETRY_NODES else batch_size
    telemetry_targets = _rotate_targets(targets, epoch=epoch, step=telemetry_step)[:_MAX_TELEMETRY_NODES]
    snapshots: dict[str, tuple[NodeAcceleratorObservation, ...]] = {}
    for start in range(0,len(telemetry_targets),batch_size):
        if time.monotonic() >= started + _TELEMETRY_BUDGET_SECONDS:
            break
        batch=telemetry_targets[start:start+batch_size]
        try:
            response=plugin.ctx.nodes.read_inventory_accelerators(node_ids=batch)
            if type(response) is not NodeAcceleratorInventoryResponse or type(response.nodes) is not tuple:
                raise TypeError("实时GPU库存响应类型错误")
            if (len(response.nodes)!=len(batch) or tuple(item.node_id for item in response.nodes)!=batch):
                raise ValueError("实时GPU库存响应节点不匹配")
            batch_snapshots={}
            for item in response.nodes:
                if type(item) is not NodeAcceleratorInventorySnapshot or type(item.devices) is not tuple:
                    raise TypeError("实时GPU库存项类型错误")
                if item.status=="unknown" and not item.devices and not item.observed_at:
                    continue
                if item.status!="observed_partial" or not item.devices or not item.observed_at:
                    raise ValueError("实时GPU库存状态无效")
                if len(item.devices)>128 or any(type(device) is not NodeAcceleratorObservation for device in item.devices):
                    raise ValueError("实时GPU库存设备项无效")
                batch_snapshots[item.node_id]=item.devices
            snapshots.update(batch_snapshots)
        except (TypeError,ValueError,AttributeError,KeyError):
            continue
        except Exception:
            # 实时缓存、授权或宿主短暂不可用不构成空盘点，也不访问历史库作替代。
            continue

    repository=SchedulerDataRepository(plugin.ctx.data)
    stale_nodes_offlined=repository.mark_devices_outside_online_nodes(online)
    matched=updated=deferred_devices=0
    for node_id,items in snapshots.items():
        merged=repository.merge_observed_gpu_inventory(node_uuid=node_id,items=items)
        matched+=merged.matched
        updated+=merged.updated
        deferred_devices+=merged.deferred
    return {
        "nodes":len(online), "created":0, "updated":updated, "offlined":0,
        "stale_nodes_offlined":stale_nodes_offlined, "observed_nodes":len(snapshots),
        "deferred_or_unknown_nodes":len(targets)-len(snapshots),
        "matched_devices":matched, "deferred_devices":deferred_devices,
    }


__all__ = (
    "NVIDIA_SMI_COMMAND",
    "nvidia_smi_to_items",
    "refresh_inventory_handler_v3",
    "telemetry_rows_to_items",
)
