"""将执行期日志脱敏上下文交给宿主加密保存。

超长脱敏值无法整条存入宿主密钥空间，因此按固定分片切分后分批写入，
并另存一份含分片数与整体摘要的清单，读取时据此校验完整性后重组。
"""
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json

from src.plugin_sdk.secrets import SecretResolveResult


# 密钥命名空间、分片大小与容量上限、单批写入条数、默认存活期与续期周期。
NAMESPACE = "execution-log-redactions"
PART_SIZE = 60_000
MAX_PARTS = 200
BATCH_PARTS = 128
DEFAULT_TTL_DAYS = 8
RENEW_INTERVAL_SECONDS = 24 * 3600


def _manifest(plugin, handle_id: str) -> dict:
    """读取并校验脱敏上下文的分片清单。

    Args:
        plugin: 插件宿主句柄，用于解析密钥。
        handle_id: 脱敏上下文句柄标识。

    Returns:
        含句柄、分片数、整体摘要与偏移模式的清单字典。

    Raises:
        ValueError: 清单结构或取值不合契约时抛出。
    """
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
    """校验宿主返回的密钥身份确实属于本插件与本命名空间。"""
    if (type(result) is not SecretResolveResult or result.plugin_id != plugin.plugin_id
            or result.namespace != NAMESPACE or result.key != key):
        raise ValueError("日志脱敏上下文身份不符")


def _part_keys(handle_id: str, count: int) -> tuple[str, ...]:
    """按分片序号生成脱敏上下文的密钥键名序列。"""
    return tuple(handle_id + ".part." + str(index) for index in range(count))


def store(plugin, handle_id: str, values, *, ttl_days: int = DEFAULT_TTL_DAYS) -> tuple[str, ...]:
    """把脱敏值序列、分片并加密写入宿主密钥空间。

    Args:
        plugin: 插件宿主句柄。
        handle_id: 脱敏上下文句柄标识。
        values: 需要脱敏的原始值集合，非字符串与空值会被忽略并去重。
        ttl_days: 密钥存活天数。

    Returns:
        去重后实际落盘的脱敏值元组。

    Raises:
        ValueError: 存活期非法或分片数超出容量上限时抛出。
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
    """按清单重组并校验脱敏上下文，返回原始脱敏值序列。

    Args:
        plugin: 插件宿主句柄。
        handle_id: 脱敏上下文句柄标识。

    Returns:
        还原后的脱敏值元组，顺序与写入时一致。

    Raises:
        ValueError: 清单、分片响应、摘要或格式任一环节不合契约时抛出。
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
    """删除该句柄下全部分片与清单密钥，按上限一次性覆盖所有可能键名。"""
    plugin.host_delete_secrets(NAMESPACE, handle_id, _part_keys(handle_id, MAX_PARTS) + (handle_id,))
