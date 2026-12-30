"""Docker Runner 的声明式、逻辑缓存状态。

物理 Redis key 只能由宿主根据 ``plugin.yaml`` 的 ``cache_namespaces``
生成。Runner 仅提交固定字段的 :class:`CacheKey`，因此不会越过 SDK
构造、扫描或访问任何物理缓存键。
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional, Protocol

from src.plugin_sdk.cache_namespace import CacheKey, CacheNamespace


class _CacheNamespaceFactory(Protocol):
    """命名空间工厂协议：按声明名返回当前运行时绑定的缓存命名空间。"""

    def __call__(self, name: str) -> CacheNamespace:
        """返回当前插件运行时绑定的已声明缓存命名空间。"""


def _default_namespace(name: str) -> CacheNamespace:
    """默认工厂：从插件运行时上下文取已声明缓存命名空间。"""
    from src.plugin_sdk.runtime import get_context

    return get_context().cache.namespace(name)


_namespace_factory: _CacheNamespaceFactory = _default_namespace


def configure_cache_namespace(factory: _CacheNamespaceFactory | None) -> None:
    """测试 seam：注入只实现声明式 ``get/set/delete`` 的命名空间工厂。"""
    global _namespace_factory
    _namespace_factory = _default_namespace if factory is None else factory


def reset_cache_namespace() -> None:
    """恢复默认命名空间工厂（测试收尾用）。"""
    configure_cache_namespace(None)


PREP_TTL_SECONDS = 60 * 60
EXEC_TTL_SECONDS = 7 * 24 * 60 * 60
LOG_OFFSET_TTL_SECONDS = 7 * 24 * 60 * 60
ACTIVE_EXECS_TTL_SECONDS = 7 * 24 * 60 * 60
DISPATCH_CLAIM_TTL_SECONDS = 3900
DISPATCH_STATE_TTL_SECONDS = 7 * 24 * 60 * 60
DISPATCH_STATE_MAX_BYTES = 16_384

_HANDLE_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_DISPATCH_ID_RE = re.compile(r"^[0-9a-f]{64}$")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_ACTIVE_SCOPE = "active"
_DISPATCH_BASE_FIELDS = {
    "status",
    "request_digest",
    "job_id",
    "runner_kind",
    "runner_plugin_id",
}
_RECEIPT_FIELDS = {
    "dispatch_id",
    "job_id",
    "runner_kind",
    "runner_plugin_id",
    "exec_handle_id",
    "node_uuid",
    "resource_id",
}


def _namespace(name: str) -> CacheNamespace:
    """经当前工厂解析缓存命名空间。"""
    return _namespace_factory(name)


def _validate_handle_id(handle_id: str) -> str:
    """校验句柄 ID 非空且仅含字母数字、下划线与连字符。"""
    if not isinstance(handle_id, str) or not handle_id.strip():
        raise ValueError("handle_id 必填")
    if not _HANDLE_RE.fullmatch(handle_id):
        raise ValueError(f"handle_id 含非法字符: {handle_id!r}")
    return handle_id


def _stream_key(handle_id: str, stream: str) -> CacheKey:
    """构造 handle + 日志流的缓存键；stream 限 stdout/stderr。"""
    if stream not in ("stdout", "stderr"):
        raise ValueError(f"stream 非法: {stream!r}")
    return CacheKey({"handle_id": _validate_handle_id(handle_id), "stream": stream})


def _handle_key(handle_id: str) -> CacheKey:
    """构造单 handle 维度的缓存键。"""
    return CacheKey({"handle_id": _validate_handle_id(handle_id)})


def _active_key() -> CacheKey:
    """构造活跃执行集合的固定缓存键。"""
    return CacheKey({"scope": _ACTIVE_SCOPE})


def _dispatch_key(dispatch_id: str) -> CacheKey:
    """构造派发状态缓存键；dispatch_id 必须是 64 位小写 SHA-256。"""
    if type(dispatch_id) is not str or _DISPATCH_ID_RE.fullmatch(dispatch_id) is None:
        raise ValueError("dispatch_id 必须是 64 位小写 SHA-256")
    return CacheKey({"dispatch_id": dispatch_id})


def claim_dispatch_state(dispatch_id: str, state: dict) -> bool:
    """原子认领派发状态（claimed 短 TTL）；已被认领时返回 False。

    Args:
        dispatch_id: 64 位小写 SHA-256 派发 ID。
        state: 派发状态字典（字段集合受 _dumps_dispatch_state 校验）。

    Returns:
        成功认领返回 True，键已存在返回 False。

    Raises:
        ValueError: state 非法 dict 或字段不合法时。
    """
    if type(state) is not dict:
        raise ValueError("dispatch state 必须是精确 dict")
    return _namespace("dispatch_state").add(
        key=_dispatch_key(dispatch_id),
        value=_dumps_dispatch_state(state),
        ttl_seconds=DISPATCH_CLAIM_TTL_SECONDS,
    )


def save_dispatch_state(dispatch_id: str, state: dict) -> None:
    """写入派发状态（长 TTL，覆盖认领占位）。

    Raises:
        ValueError: state 非法 dict 或字段不合法时。
    """
    if type(state) is not dict:
        raise ValueError("dispatch state 必须是精确 dict")
    _namespace("dispatch_state").set(
        key=_dispatch_key(dispatch_id),
        value=_dumps_dispatch_state(state),
        ttl_seconds=DISPATCH_STATE_TTL_SECONDS,
    )


def load_dispatch_state(dispatch_id: str) -> Optional[dict]:
    """读取派发状态；不存在或损坏时返回 None。"""
    return _loads(
        _namespace("dispatch_state").get(
            key=_dispatch_key(dispatch_id),
            default=None,
        )
    )


def delete_dispatch_state(dispatch_id: str) -> None:
    """删除派发状态键。"""
    _namespace("dispatch_state").delete(key=_dispatch_key(dispatch_id))


def save_prep_state(handle_id: str, state: dict) -> None:
    """保存 prepare 阶段状态（1 小时 TTL）。

    Raises:
        ValueError: state 非 dict 时。
    """
    if not isinstance(state, dict):
        raise ValueError("prep state 必须是 dict")
    _namespace("prep_state").set(
        key=_handle_key(handle_id), value=_dumps(state), ttl_seconds=PREP_TTL_SECONDS,
    )


def load_prep_state(handle_id: str) -> Optional[dict]:
    """读取 prepare 阶段状态；不存在或损坏时返回 None。"""
    raw = _namespace("prep_state").get(key=_handle_key(handle_id), default=None)
    return _loads(raw)


def delete_prep_state(handle_id: str) -> None:
    """删除 prepare 阶段状态键。"""
    _namespace("prep_state").delete(key=_handle_key(handle_id))


def save_exec_state(handle_id: str, state: dict) -> None:
    """保存执行状态（7 天 TTL）。

    Raises:
        ValueError: state 非 dict 时。
    """
    if not isinstance(state, dict):
        raise ValueError("exec state 必须是 dict")
    _namespace("exec_state").set(
        key=_handle_key(handle_id), value=_dumps(state), ttl_seconds=EXEC_TTL_SECONDS,
    )


def load_exec_state(handle_id: str) -> Optional[dict]:
    """读取执行状态；不存在或损坏时返回 None。"""
    raw = _namespace("exec_state").get(key=_handle_key(handle_id), default=None)
    return _loads(raw)


def delete_exec_state(handle_id: str) -> None:
    """删除执行状态键。"""
    _namespace("exec_state").delete(key=_handle_key(handle_id))


def update_exec_state(handle_id: str, **patch: Any) -> Optional[dict]:
    """读、合并、写回一个执行态；不存在时保持无副作用。"""
    current = load_exec_state(handle_id)
    if current is None:
        return None
    current.update(patch)
    save_exec_state(handle_id, current)
    return current


def save_log_offset(handle_id: str, stream: str, offset: int) -> None:
    """保存单流日志字节偏移（7 天 TTL）。

    Raises:
        ValueError: offset 非 int 或为负时。
    """
    if not isinstance(offset, int) or offset < 0:
        raise ValueError("offset 必须 >= 0")
    _namespace("log_offset").set(
        key=_stream_key(handle_id, stream), value=str(offset), ttl_seconds=LOG_OFFSET_TTL_SECONDS,
    )


def load_log_offset(handle_id: str, stream: str) -> int:
    """读取单流日志字节偏移；缺失或损坏时按 0 处理。"""
    raw = _namespace("log_offset").get(key=_stream_key(handle_id, stream), default=None)
    if raw is None:
        return 0
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def delete_log_offsets(handle_id: str) -> None:
    """删除该句柄 stdout/stderr 两条日志偏移键。"""
    namespace = _namespace("log_offset")
    namespace.delete(key=_stream_key(handle_id, "stdout"))
    namespace.delete(key=_stream_key(handle_id, "stderr"))


def add_active_exec(handle_id: str) -> None:
    """把执行句柄加入活跃集合（已存在时幂等跳过）。"""
    _validate_handle_id(handle_id)
    namespace = _namespace("active_execs")
    current = _decode_active(namespace.get(key=_active_key(), default=None))
    if handle_id not in current:
        current.append(handle_id)
        namespace.set(key=_active_key(), value=_encode_active(current), ttl_seconds=ACTIVE_EXECS_TTL_SECONDS)
    from src.plugin_sdk.schedule_demand import wake_schedule_demand
    wake_schedule_demand()


def remove_active_exec(handle_id: str) -> None:
    """把执行句柄移出活跃集合（不存在时幂等跳过）。"""
    _validate_handle_id(handle_id)
    namespace = _namespace("active_execs")
    current = _decode_active(namespace.get(key=_active_key(), default=None))
    if handle_id in current:
        current.remove(handle_id)
        namespace.set(key=_active_key(), value=_encode_active(current), ttl_seconds=ACTIVE_EXECS_TTL_SECONDS)


def list_active_execs() -> list[str]:
    """返回当前活跃执行句柄列表（损坏数据按空集合处理）。"""
    return _decode_active(_namespace("active_execs").get(key=_active_key(), default=None))


def replace_active_execs(handle_ids: list[str]) -> None:
    """整体替换活跃集合（逐项校验句柄 ID）。

    Raises:
        ValueError: 任一 handle_id 非法时。
    """
    normalized = [_validate_handle_id(item) for item in handle_ids]
    _namespace("active_execs").set(
        key=_active_key(), value=_encode_active(normalized),
        ttl_seconds=ACTIVE_EXECS_TTL_SECONDS,
    )


def clear_active_execs() -> None:
    """清空活跃执行集合键。"""
    _namespace("active_execs").delete(key=_active_key())


def _encode_active(items: list[str]) -> str:
    """把活跃集合编码为去重排序后的 JSON 字符串。"""
    return json.dumps(sorted(set(items)))


def _decode_active(raw: object) -> list[str]:
    """解码活跃集合 JSON；非法或非字符串项静默过滤。"""
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    if not isinstance(raw, str):
        return []
    try:
        items = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return [item for item in items if isinstance(item, str) and _HANDLE_RE.fullmatch(item)] if isinstance(items, list) else []


def _dumps(value: dict) -> str:
    """把状态字典序列化为稳定排序的 JSON 字符串。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _dumps_dispatch_state(value: dict) -> str:
    """严格校验并序列化派发状态，拒绝越界字段与超大载荷。

    按 status（claimed/completed/uncertain）核对字段集合：completed
    必须携带结构合法的 receipt；uncertain 允许携带长度受限的 error
    字符串。摘要与身份字段做正则校验，最终 JSON 不超过大小上限。

    Args:
        value: 派发状态字典。

    Returns:
        规范化 JSON 字符串。

    Raises:
        ValueError: 字段集合、状态、身份或大小校验失败时。
    """
    status = value.get("status")
    expected_fields = set(_DISPATCH_BASE_FIELDS)
    if status == "completed":
        expected_fields.add("receipt")
    optional_fields = {"error"} if status == "uncertain" else set()
    keys = set(value)
    if (
        status not in {"claimed", "completed", "uncertain"}
        or not expected_fields.issubset(keys)
        or not keys.issubset(expected_fields | optional_fields)
    ):
        raise ValueError("dispatch state 字段集合或状态无效")
    if status == "uncertain" and "error" in value:
        if type(value["error"]) is not str or len(value["error"]) > 240:
            raise ValueError("dispatch state error 字段无效")
    if (
        type(value["request_digest"]) is not str
        or _DIGEST_RE.fullmatch(value["request_digest"]) is None
        or any(
            type(value[field]) is not str or not value[field]
            for field in ("job_id", "runner_kind", "runner_plugin_id")
        )
    ):
        raise ValueError("dispatch state 身份字段无效")
    if status == "completed":
        receipt = value["receipt"]
        if (
            type(receipt) is not dict
            or set(receipt) != _RECEIPT_FIELDS
            or any(type(item) is not str or not item for item in receipt.values())
        ):
            raise ValueError("dispatch state receipt 无效")
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    if len(encoded.encode("utf-8")) > DISPATCH_STATE_MAX_BYTES:
        raise ValueError("dispatch state JSON 过大")
    return encoded


def _loads(raw: object) -> Optional[dict]:
    """反序列化缓存原始值为字典；损坏或非字典时返回 None。"""
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    if not isinstance(raw, str):
        return None
    try:
        loaded = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


__all__ = [
    "PREP_TTL_SECONDS", "EXEC_TTL_SECONDS", "LOG_OFFSET_TTL_SECONDS",
    "ACTIVE_EXECS_TTL_SECONDS", "DISPATCH_STATE_TTL_SECONDS",
    "DISPATCH_STATE_MAX_BYTES",
    "claim_dispatch_state", "save_dispatch_state", "load_dispatch_state",
    "delete_dispatch_state",
    "save_prep_state", "load_prep_state", "delete_prep_state",
    "save_exec_state", "load_exec_state", "delete_exec_state", "update_exec_state",
    "save_log_offset", "load_log_offset", "delete_log_offsets",
    "add_active_exec", "remove_active_exec", "list_active_execs", "replace_active_execs",
    "clear_active_execs",
    "configure_cache_namespace", "reset_cache_namespace",
]
