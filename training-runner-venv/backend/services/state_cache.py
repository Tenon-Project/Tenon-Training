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
    def __call__(self, name: str) -> CacheNamespace:
        """返回当前插件运行时绑定的已声明缓存命名空间。"""


def _default_namespace(name: str) -> CacheNamespace:
    from src.plugin_sdk.runtime import get_context

    return get_context().cache.namespace(name)


_namespace_factory: _CacheNamespaceFactory = _default_namespace


def configure_cache_namespace(factory: _CacheNamespaceFactory | None) -> None:
    """测试 seam：注入仅暴露声明式缓存操作的命名空间工厂。"""
    global _namespace_factory
    _namespace_factory = _default_namespace if factory is None else factory


def reset_cache_namespace() -> None:
    configure_cache_namespace(None)


PREP_TTL_SECONDS = 60 * 60
EXEC_TTL_SECONDS = 7 * 24 * 60 * 60
LOG_OFFSET_TTL_SECONDS = 7 * 24 * 60 * 60
ACTIVE_EXECS_TTL_SECONDS = 7 * 24 * 60 * 60
OUTPUT_TTL_SECONDS = 60 * 60
OUTPUT_MAX_BYTES = 256 * 1024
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
    return _namespace_factory(name)


def _validate_handle_id(handle_id: str) -> str:
    if not isinstance(handle_id, str) or not handle_id.strip():
        raise ValueError("handle_id 必填")
    if not _HANDLE_RE.fullmatch(handle_id):
        raise ValueError(f"handle_id 含非法字符: {handle_id!r}")
    return handle_id


def _handle_key(handle_id: str) -> CacheKey:
    return CacheKey({"handle_id": _validate_handle_id(handle_id)})


def _stream_key(handle_id: str, stream: str) -> CacheKey:
    if stream not in ("stdout", "stderr"):
        raise ValueError(f"stream 非法: {stream!r}")
    return CacheKey({"handle_id": _validate_handle_id(handle_id), "stream": stream})


def _output_key(request_id: str, stream: str) -> CacheKey:
    if stream not in ("stdout", "stderr"):
        raise ValueError(f"stream 非法: {stream!r}")
    return CacheKey({"request_id": _validate_handle_id(request_id), "stream": stream})


def _active_key() -> CacheKey:
    return CacheKey({"scope": _ACTIVE_SCOPE})


def _dispatch_key(dispatch_id: str) -> CacheKey:
    if type(dispatch_id) is not str or _DISPATCH_ID_RE.fullmatch(dispatch_id) is None:
        raise ValueError("dispatch_id 必须是 64 位小写 SHA-256")
    return CacheKey({"dispatch_id": dispatch_id})


def claim_dispatch_state(dispatch_id: str, state: dict) -> bool:
    if type(state) is not dict:
        raise ValueError("dispatch state 必须是精确 dict")
    return _namespace("dispatch_state").add(
        key=_dispatch_key(dispatch_id),
        value=_dumps_dispatch_state(state),
        ttl_seconds=DISPATCH_CLAIM_TTL_SECONDS,
    )


def save_dispatch_state(dispatch_id: str, state: dict) -> None:
    if type(state) is not dict:
        raise ValueError("dispatch state 必须是精确 dict")
    _namespace("dispatch_state").set(
        key=_dispatch_key(dispatch_id),
        value=_dumps_dispatch_state(state),
        ttl_seconds=DISPATCH_STATE_TTL_SECONDS,
    )


def load_dispatch_state(dispatch_id: str) -> Optional[dict]:
    return _loads(
        _namespace("dispatch_state").get(
            key=_dispatch_key(dispatch_id),
            default=None,
        )
    )


def delete_dispatch_state(dispatch_id: str) -> None:
    _namespace("dispatch_state").delete(key=_dispatch_key(dispatch_id))


def save_prep_state(handle_id: str, state: dict) -> None:
    if not isinstance(state, dict):
        raise ValueError("prep state 必须是 dict")
    _namespace("prep_state").set(
        key=_handle_key(handle_id), value=_dumps(state), ttl_seconds=PREP_TTL_SECONDS,
    )


def load_prep_state(handle_id: str) -> Optional[dict]:
    return _loads(_namespace("prep_state").get(key=_handle_key(handle_id), default=None))


def delete_prep_state(handle_id: str) -> None:
    _namespace("prep_state").delete(key=_handle_key(handle_id))


def save_exec_state(handle_id: str, state: dict) -> None:
    if not isinstance(state, dict):
        raise ValueError("exec state 必须是 dict")
    _namespace("exec_state").set(
        key=_handle_key(handle_id), value=_dumps(state), ttl_seconds=EXEC_TTL_SECONDS,
    )


def load_exec_state(handle_id: str) -> Optional[dict]:
    return _loads(_namespace("exec_state").get(key=_handle_key(handle_id), default=None))


def delete_exec_state(handle_id: str) -> None:
    _namespace("exec_state").delete(key=_handle_key(handle_id))


def update_exec_state(handle_id: str, **patch: Any) -> Optional[dict]:
    current = load_exec_state(handle_id)
    if current is None:
        return None
    current.update(patch)
    save_exec_state(handle_id, current)
    return current


def save_log_offset(handle_id: str, stream: str, offset: int) -> None:
    if not isinstance(offset, int) or offset < 0:
        raise ValueError("offset 必须 >= 0")
    _namespace("log_offset").set(
        key=_stream_key(handle_id, stream), value=str(offset), ttl_seconds=LOG_OFFSET_TTL_SECONDS,
    )


def load_log_offset(handle_id: str, stream: str) -> int:
    raw = _namespace("log_offset").get(key=_stream_key(handle_id, stream), default=None)
    if raw is None:
        return 0
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def delete_log_offsets(handle_id: str) -> None:
    namespace = _namespace("log_offset")
    namespace.delete(key=_stream_key(handle_id, "stdout"))
    namespace.delete(key=_stream_key(handle_id, "stderr"))


def append_node_output(request_id: str, stream: str, payload: bytes) -> int:
    """追加节点输出；宿主负责敏感缓存的加密与过期。"""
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
    raw = _namespace("node_output").get(key=_output_key(request_id, stream), default=None)
    if not isinstance(raw, str) or not raw:
        return 0, b""
    prefix, _, encoded = raw.rpartition(":")
    try:
        return int(prefix or 0), base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError):
        return 0, b""


def read_node_output(request_id: str, stream: str, offset: int = 0) -> bytes:
    if not isinstance(offset, int) or offset < 0:
        raise ValueError("offset 必须 >= 0")
    base, payload = output_window(request_id, stream)
    return payload[max(0, offset - base):]


def add_active_exec(handle_id: str) -> None:
    _validate_handle_id(handle_id)
    namespace = _namespace("active_execs")
    current = _decode_active(namespace.get(key=_active_key(), default=None))
    if handle_id not in current:
        current.append(handle_id)
        namespace.set(key=_active_key(), value=_encode_active(current), ttl_seconds=ACTIVE_EXECS_TTL_SECONDS)


def remove_active_exec(handle_id: str) -> None:
    _validate_handle_id(handle_id)
    namespace = _namespace("active_execs")
    current = _decode_active(namespace.get(key=_active_key(), default=None))
    if handle_id in current:
        current.remove(handle_id)
        namespace.set(key=_active_key(), value=_encode_active(current), ttl_seconds=ACTIVE_EXECS_TTL_SECONDS)


def list_active_execs() -> list[str]:
    return _decode_active(_namespace("active_execs").get(key=_active_key(), default=None))


def replace_active_execs(handle_ids: list[str]) -> None:
    normalized = [_validate_handle_id(item) for item in handle_ids]
    _namespace("active_execs").set(
        key=_active_key(), value=_encode_active(normalized),
        ttl_seconds=ACTIVE_EXECS_TTL_SECONDS,
    )


def clear_active_execs() -> None:
    _namespace("active_execs").delete(key=_active_key())


def _encode_active(items: list[str]) -> str:
    return json.dumps(sorted(set(items)))


def _decode_active(raw: object) -> list[str]:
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
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _dumps_dispatch_state(value: dict) -> str:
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
