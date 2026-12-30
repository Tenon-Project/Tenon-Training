"""Venv Runner 的声明式、逻辑缓存状态。

所有键均由宿主从 ``plugin.yaml`` 的 ``cache_namespaces`` 生成。节点输出
使用敏感命名空间，以避免把未经脱敏的短时输出以明文物理键保存。
"""
from __future__ import annotations

import base64
import json
import re
from typing import Any, Optional, Protocol

from src.plugin_sdk.cache_namespace import CacheKey, CacheNamespace


class _CacheNamespaceFactory(Protocol):
    """缓存命名空间工厂的可调用协议，供测试注入替身实现。"""

    def __call__(self, name: str) -> CacheNamespace:
        """返回当前插件运行时绑定的已声明缓存命名空间。"""


def _default_namespace(name: str) -> CacheNamespace:
    """默认工厂：从插件运行时上下文取出已声明的缓存命名空间。"""
    from src.plugin_sdk.runtime import get_context

    return get_context().cache.namespace(name)


# 当前生效的命名空间工厂，默认走运行时上下文，测试可替换。
_namespace_factory: _CacheNamespaceFactory = _default_namespace


def configure_cache_namespace(factory: _CacheNamespaceFactory | None) -> None:
    """测试 seam：注入仅暴露声明式缓存操作的命名空间工厂。"""
    global _namespace_factory
    _namespace_factory = _default_namespace if factory is None else factory


def reset_cache_namespace() -> None:
    """把命名空间工厂恢复为默认的运行时实现。"""
    configure_cache_namespace(None)


# 各类缓存的存活秒数与容量上限：准备态 1 小时，执行态、日志游标与派发态 7 天，
# 输出窗口 1 小时且上限 256 KiB，派发声明锁 3900 秒且状态上限 16 KiB。
PREP_TTL_SECONDS = 60 * 60
EXEC_TTL_SECONDS = 7 * 24 * 60 * 60
LOG_OFFSET_TTL_SECONDS = 7 * 24 * 60 * 60
ACTIVE_EXECS_TTL_SECONDS = 7 * 24 * 60 * 60
OUTPUT_TTL_SECONDS = 60 * 60
OUTPUT_MAX_BYTES = 256 * 1024
DISPATCH_CLAIM_TTL_SECONDS = 3900
DISPATCH_STATE_TTL_SECONDS = 7 * 24 * 60 * 60
DISPATCH_STATE_MAX_BYTES = 16_384

# 标识符与摘要的取值约束，以及派发状态的基础字段与回执字段白名单。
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
    """按名称取出当前生效的缓存命名空间。"""
    return _namespace_factory(name)


def _validate_handle_id(handle_id: str) -> str:
    """校验执行句柄标识非空且仅含安全字符，原样返回。"""
    if not isinstance(handle_id, str) or not handle_id.strip():
        raise ValueError("handle_id 必填")
    if not _HANDLE_RE.fullmatch(handle_id):
        raise ValueError(f"handle_id 含非法字符: {handle_id!r}")
    return handle_id


def _handle_key(handle_id: str) -> CacheKey:
    """构造以执行句柄为唯一维度的缓存键。"""
    return CacheKey({"handle_id": _validate_handle_id(handle_id)})


def _stream_key(handle_id: str, stream: str) -> CacheKey:
    """构造以执行句柄与输出流别为维度的缓存键。"""
    if stream not in ("stdout", "stderr"):
        raise ValueError(f"stream 非法: {stream!r}")
    return CacheKey({"handle_id": _validate_handle_id(handle_id), "stream": stream})


def _output_key(request_id: str, stream: str) -> CacheKey:
    """构造以请求标识与输出流别为维度的节点输出缓存键。"""
    if stream not in ("stdout", "stderr"):
        raise ValueError(f"stream 非法: {stream!r}")
    return CacheKey({"request_id": _validate_handle_id(request_id), "stream": stream})


def _active_key() -> CacheKey:
    """构造活跃执行句柄清单的全局唯一缓存键。"""
    return CacheKey({"scope": _ACTIVE_SCOPE})


def _dispatch_key(dispatch_id: str) -> CacheKey:
    """构造派发状态缓存键，派发标识必须是 64 位小写十六进制。"""
    if type(dispatch_id) is not str or _DISPATCH_ID_RE.fullmatch(dispatch_id) is None:
        raise ValueError("dispatch_id 必须是 64 位小写 SHA-256")
    return CacheKey({"dispatch_id": dispatch_id})


def claim_dispatch_state(dispatch_id: str, state: dict) -> bool:
    """以声明锁语义抢占派发状态，用于幂等去重。

    Args:
        dispatch_id: 派发标识，须为 64 位小写十六进制摘要。
        state: 待写入的派发状态字典。

    Returns:
        抢占成功返回 True；键已存在（已被其他请求声明）返回 False。

    Raises:
        ValueError: 状态不是精确 dict 或字段集合不合契约时抛出。
    """
    if type(state) is not dict:
        raise ValueError("dispatch state 必须是精确 dict")
    return _namespace("dispatch_state").add(
        key=_dispatch_key(dispatch_id),
        value=_dumps_dispatch_state(state),
        ttl_seconds=DISPATCH_CLAIM_TTL_SECONDS,
    )


def save_dispatch_state(dispatch_id: str, state: dict) -> None:
    """写入或更新派发状态，沿用较长存活期。

    Args:
        dispatch_id: 派发标识。
        state: 派发状态字典。

    Raises:
        ValueError: 状态不是精确 dict 或字段集合不合契约时抛出。
    """
    if type(state) is not dict:
        raise ValueError("dispatch state 必须是精确 dict")
    _namespace("dispatch_state").set(
        key=_dispatch_key(dispatch_id),
        value=_dumps_dispatch_state(state),
        ttl_seconds=DISPATCH_STATE_TTL_SECONDS,
    )


def load_dispatch_state(dispatch_id: str) -> Optional[dict]:
    """读取派发状态，缺失或不可解析时返回 None。"""
    return _loads(
        _namespace("dispatch_state").get(
            key=_dispatch_key(dispatch_id),
            default=None,
        )
    )


def delete_dispatch_state(dispatch_id: str) -> None:
    """删除指定派发标识的状态缓存。"""
    _namespace("dispatch_state").delete(key=_dispatch_key(dispatch_id))


def save_prep_state(handle_id: str, state: dict) -> None:
    """写入环境准备阶段状态，存活期较短。"""
    if not isinstance(state, dict):
        raise ValueError("prep state 必须是 dict")
    _namespace("prep_state").set(
        key=_handle_key(handle_id), value=_dumps(state), ttl_seconds=PREP_TTL_SECONDS,
    )


def load_prep_state(handle_id: str) -> Optional[dict]:
    """读取环境准备阶段状态，缺失或不可解析时返回 None。"""
    return _loads(_namespace("prep_state").get(key=_handle_key(handle_id), default=None))


def delete_prep_state(handle_id: str) -> None:
    """删除指定句柄的准备阶段状态。"""
    _namespace("prep_state").delete(key=_handle_key(handle_id))


def save_exec_state(handle_id: str, state: dict) -> None:
    """写入执行阶段状态，存活期 7 天以覆盖超长任务。"""
    if not isinstance(state, dict):
        raise ValueError("exec state 必须是 dict")
    _namespace("exec_state").set(
        key=_handle_key(handle_id), value=_dumps(state), ttl_seconds=EXEC_TTL_SECONDS,
    )


def load_exec_state(handle_id: str) -> Optional[dict]:
    """读取执行阶段状态，缺失或不可解析时返回 None。"""
    return _loads(_namespace("exec_state").get(key=_handle_key(handle_id), default=None))


def delete_exec_state(handle_id: str) -> None:
    """删除指定句柄的执行阶段状态。"""
    _namespace("exec_state").delete(key=_handle_key(handle_id))


def update_exec_state(handle_id: str, **patch: Any) -> Optional[dict]:
    """读改写执行阶段状态，状态不存在时不做任何写入。

    Args:
        handle_id: 执行句柄标识。
        **patch: 需要合并进现有状态的字段。

    Returns:
        合并后的完整状态字典；状态缺失时返回 None。
    """
    current = load_exec_state(handle_id)
    if current is None:
        return None
    current.update(patch)
    save_exec_state(handle_id, current)
    return current


def save_log_offset(handle_id: str, stream: str, offset: int) -> None:
    """记录某条输出流已消费到的字节游标。"""
    if not isinstance(offset, int) or offset < 0:
        raise ValueError("offset 必须 >= 0")
    _namespace("log_offset").set(
        key=_stream_key(handle_id, stream), value=str(offset), ttl_seconds=LOG_OFFSET_TTL_SECONDS,
    )


def load_log_offset(handle_id: str, stream: str) -> int:
    """读取输出流的字节游标，缺失或损坏时按 0 处理。"""
    raw = _namespace("log_offset").get(key=_stream_key(handle_id, stream), default=None)
    if raw is None:
        return 0
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def delete_log_offsets(handle_id: str) -> None:
    """同时清理 stdout 与 stderr 两条流的游标。"""
    namespace = _namespace("log_offset")
    namespace.delete(key=_stream_key(handle_id, "stdout"))
    namespace.delete(key=_stream_key(handle_id, "stderr"))


def append_node_output(request_id: str, stream: str, payload: bytes) -> int:
    """追加节点输出；宿主负责敏感缓存的加密与过期。

    Args:
        request_id: 产生输出的请求标识。
        stream: 输出流别，仅接受 stdout 与 stderr。
        payload: 待追加的原始字节。

    Returns:
        追加后窗口内实际保留的字节数（受 OUTPUT_MAX_BYTES 截断）。

    Raises:
        ValueError: payload 不是 bytes 时抛出。
    """
    if not isinstance(payload, bytes):
        raise ValueError("payload 必须是 bytes")
    namespace = _namespace("node_output")
    key = _output_key(request_id, stream)
    base, existing = output_window(request_id, stream)
    end = base + len(existing) + len(payload)
    combined = (existing + payload)[-OUTPUT_MAX_BYTES:]
    namespace.set(
        key=key,
        value=f"{end - len(combined)}:" + base64.b64encode(combined).decode("ascii"),
        ttl_seconds=OUTPUT_TTL_SECONDS,
    )
    return len(combined)


def output_window(request_id: str, stream: str) -> tuple[int, bytes]:
    """读取输出窗口，返回窗口起始游标与窗口内字节。

    Args:
        request_id: 产生输出的请求标识。
        stream: 输出流别，仅接受 stdout 与 stderr。

    Returns:
        二元组：窗口起始游标与窗口内容；缓存缺失或损坏时返回 (0, b"")。
    """
    raw = _namespace("node_output").get(key=_output_key(request_id, stream), default=None)
    if not isinstance(raw, str) or not raw:
        return 0, b""
    prefix, _, encoded = raw.rpartition(":")
    try:
        return int(prefix or 0), base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError):
        return 0, b""


def read_node_output(request_id: str, stream: str, offset: int = 0) -> bytes:
    """从绝对游标 offset 起读取节点输出，超出窗口起点时自动对齐。

    Args:
        request_id: 产生输出的请求标识。
        stream: 输出流别，仅接受 stdout 与 stderr。
        offset: 期望读取的绝对游标，须为非负整数。

    Returns:
        该游标之后的全部可用输出字节。

    Raises:
        ValueError: offset 非负整数之外时抛出。
    """
    if not isinstance(offset, int) or offset < 0:
        raise ValueError("offset 必须 >= 0")
    base, payload = output_window(request_id, stream)
    return payload[max(0, offset - base):]


def add_active_exec(handle_id: str) -> None:
    """把执行句柄登记进活跃清单，已存在时不重复写入。"""
    _validate_handle_id(handle_id)
    namespace = _namespace("active_execs")
    current = _decode_active(namespace.get(key=_active_key(), default=None))
    if handle_id not in current:
        current.append(handle_id)
        namespace.set(key=_active_key(), value=_encode_active(current), ttl_seconds=ACTIVE_EXECS_TTL_SECONDS)
    from src.plugin_sdk.schedule_demand import wake_schedule_demand
    wake_schedule_demand()


def remove_active_exec(handle_id: str) -> None:
    """把执行句柄从活跃清单移除，不存在时不写入。"""
    _validate_handle_id(handle_id)
    namespace = _namespace("active_execs")
    current = _decode_active(namespace.get(key=_active_key(), default=None))
    if handle_id in current:
        current.remove(handle_id)
        namespace.set(key=_active_key(), value=_encode_active(current), ttl_seconds=ACTIVE_EXECS_TTL_SECONDS)


def list_active_execs() -> list[str]:
    """列出当前活跃的执行句柄，缓存不可用时返回空列表。"""
    return _decode_active(_namespace("active_execs").get(key=_active_key(), default=None))


def replace_active_execs(handle_ids: list[str]) -> None:
    """整体替换活跃执行句柄清单，用于启动时恢复与对账。"""
    normalized = [_validate_handle_id(item) for item in handle_ids]
    _namespace("active_execs").set(
        key=_active_key(), value=_encode_active(normalized),
        ttl_seconds=ACTIVE_EXECS_TTL_SECONDS,
    )


def clear_active_execs() -> None:
    """清空活跃执行句柄清单缓存。"""
    _namespace("active_execs").delete(key=_active_key())


def _encode_active(items: list[str]) -> str:
    """把句柄清单去重排序后编码为 JSON 字符串。"""
    return json.dumps(sorted(set(items)))


def _decode_active(raw: object) -> list[str]:
    """解码活跃清单缓存，过滤非法项；任何异常形态都退化为空列表。"""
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
    """把状态字典序列化为键有序、不可序列化对象降级为字符串的 JSON。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _dumps_dispatch_state(value: dict) -> str:
    """校验并按状态收紧字段集合，最后序列化为紧凑 JSON。

    Args:
        value: 派发状态字典，status 取值限 claimed、completed、uncertain。

    Returns:
        紧凑分隔符的 JSON 字符串，UTF-8 编码后不超过状态大小上限。

    Raises:
        ValueError: 状态非法、字段集合越界、摘要或身份字段无效、回执缺失
            或序列化后体积超限时抛出。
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
    """把缓存原始值解析为字典副本；已是 dict 时直接复制，异常形态返回 None。"""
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
    "DISPATCH_STATE_MAX_BYTES", "OUTPUT_TTL_SECONDS", "OUTPUT_MAX_BYTES",
    "claim_dispatch_state", "save_dispatch_state", "load_dispatch_state",
    "delete_dispatch_state",
    "save_prep_state", "load_prep_state", "delete_prep_state",
    "save_exec_state", "load_exec_state", "delete_exec_state", "update_exec_state",
    "save_log_offset", "load_log_offset", "delete_log_offsets",
    "append_node_output", "read_node_output", "output_window",
    "add_active_exec", "remove_active_exec", "list_active_execs", "replace_active_execs",
    "clear_active_execs",
    "configure_cache_namespace", "reset_cache_namespace",
]
