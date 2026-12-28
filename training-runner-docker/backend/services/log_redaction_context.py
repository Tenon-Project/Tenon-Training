"""将执行期日志脱敏上下文交给宿主加密保存。"""
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json

from src.plugin_sdk.secrets import SecretResolveResult


NAMESPACE = "execution-log-redactions"
PART_SIZE = 60_000
MAX_PARTS = 200
BATCH_PARTS = 128
DEFAULT_TTL_DAYS = 8
RENEW_INTERVAL_SECONDS = 24 * 3600


def _manifest(plugin, handle_id: str) -> dict:
    """读取并校验脱敏上下文清单分片（handle_id/count/sha256/offset_mode）。"""
    result = plugin.host_resolve_secret(NAMESPACE, handle_id)
    _check_identity(plugin, result, handle_id)
    manifest = json.loads(result.value)
    if (type(manifest) is not dict or set(manifest) != {"handle_id", "count", "sha256", "offset_mode"}
            or manifest["offset_mode"] != "source_bytes_v1"
            or manifest["handle_id"] != handle_id or type(manifest["count"]) is not int
            or not 1 <= manifest["count"] <= MAX_PARTS or type(manifest["sha256"]) is not str
            or len(manifest["sha256"]) != 64):
        raise ValueError("日志脱敏上下文清单非法")
    return manifest


def _check_identity(plugin, result, key: str) -> None:
    """校验 Secret 解析结果的插件、命名空间与键身份。"""
    if (type(result) is not SecretResolveResult or result.plugin_id != plugin.plugin_id
            or result.namespace != NAMESPACE or result.key != key):
        raise ValueError("日志脱敏上下文身份不符")


def _part_keys(handle_id: str, count: int) -> tuple[str, ...]:
    """按序号生成清单分片的 Secret 键名。"""
    return tuple(handle_id + ".part." + str(index) for index in range(count))


def store(plugin, handle_id: str, values, *, ttl_days: int = DEFAULT_TTL_DAYS) -> tuple[str, ...]:
    """把待脱敏值分片加密保存到宿主 Secret 存储并返回归一化值。

    值去重后 base64 编码为 JSON，按 PART_SIZE 切分为多个 Secret 分片，
    另存一份含分片数与整体 SHA-256 的清单；末批与清单一并提交。

    Args:
        plugin: 插件服务对象。
        handle_id: 执行句柄 ID（Secret 命名空间内的键前缀）。
        values: 待脱敏的字符串值集合。
        ttl_days: 过期天数。

    Returns:
        去重后的归一化值元组。

    Raises:
        ValueError: TTL 非法或分片数超出容量限制时。
    """
    if type(ttl_days) is not int or ttl_days < 1:
        raise ValueError("日志脱敏上下文 TTL 非法")
    normalized = tuple(dict.fromkeys(value for value in values if type(value) is str and value))
    payload = json.dumps({"handle_id": handle_id, "values_b64": [
        base64.b64encode(value.encode("utf-8")).decode("ascii") for value in normalized
    ]}, separators=(",", ":"))
    parts = tuple(payload[offset:offset + PART_SIZE] for offset in range(0, len(payload), PART_SIZE))
    if not 1 <= len(parts) <= MAX_PARTS:
        raise ValueError("日志脱敏上下文超出容量限制")
    manifest = json.dumps({"handle_id": handle_id, "count": len(parts), "offset_mode": "source_bytes_v1",
        "sha256": hashlib.sha256(payload.encode("ascii")).hexdigest()}, separators=(",", ":"))
    items = tuple(zip(_part_keys(handle_id, len(parts)), parts))
    expires_at = datetime.now(timezone.utc) + timedelta(days=ttl_days)
    for offset in range(0, len(items), BATCH_PARTS):
        batch = items[offset:offset + BATCH_PARTS]
        if offset + BATCH_PARTS >= len(items):
            batch += ((handle_id, manifest),)
        plugin.host_store_secrets(NAMESPACE, handle_id, batch, expires_at=expires_at)
    return normalized


def renew(plugin, handle_id: str, values, *, ttl_days: int = DEFAULT_TTL_DAYS) -> tuple[str, ...]:
    """为仍在运行的任务续期日志脱敏上下文，防止超长任务在 8 天后硬过期。"""
    return store(plugin, handle_id, values, ttl_days=ttl_days)


def restore(plugin, handle_id: str) -> tuple[str, ...]:
    """按清单校验并还原全部脱敏值分片。

    校验清单身份、逐批解析分片、核对整体 SHA-256 与 JSON 结构后解码
    还原原始值。

    Args:
        plugin: 插件服务对象。
        handle_id: 执行句柄 ID。

    Returns:
        还原后的脱敏值元组。

    Raises:
        ValueError: 清单、分片或摘要不合法时。
    """
    manifest = _manifest(plugin, handle_id)
    keys = _part_keys(handle_id, manifest["count"])
    results = ()
    for offset in range(0, len(keys), BATCH_PARTS):
        batch = plugin.host_resolve_secrets(NAMESPACE, handle_id, keys[offset:offset + BATCH_PARTS])
        if type(batch) is not tuple:
            raise ValueError("日志脱敏上下文分片响应非法")
        results += batch
    if type(results) is not tuple or len(results) != len(keys):
        raise ValueError("日志脱敏上下文分片缺失")
    parts = []
    for key, result in zip(keys, results):
        _check_identity(plugin, result, key)
        if len(result.value) > PART_SIZE:
            raise ValueError("日志脱敏上下文分片过大")
        parts.append(result.value)
    payload = "".join(parts)
    if hashlib.sha256(payload.encode("ascii")).hexdigest() != manifest["sha256"]:
        raise ValueError("日志脱敏上下文摘要不符")
    data = json.loads(payload)
    if (type(data) is not dict or set(data) != {"handle_id", "values_b64"}
            or data["handle_id"] != handle_id or type(data["values_b64"]) is not list
            or any(type(value) is not str or not value for value in data["values_b64"])):
        raise ValueError("日志脱敏上下文格式非法")
    return tuple(base64.b64decode(value, validate=True).decode("utf-8") for value in data["values_b64"])


def delete(plugin, handle_id: str) -> None:
    """删除该句柄的全部分片与清单（含容量上限内的全部候选键）。"""
    plugin.host_delete_secrets(NAMESPACE, handle_id, _part_keys(handle_id, MAX_PARTS) + (handle_id,))
