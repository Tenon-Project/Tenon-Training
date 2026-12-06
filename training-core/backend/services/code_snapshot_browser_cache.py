"""代码浏览读模型的 Worker 生成与受限对象读取。"""
from __future__ import annotations

import hashlib
import base64
import binascii
import json
import uuid
from collections.abc import Mapping
from typing import Protocol, cast

from src.plugin_sdk.time import system_now
from src.plugin_sdk.cache_namespace import CacheKey

from ..exceptions import Conflict, NotFound, UpstreamUnavailable, ValidationError
from ..repositories.code_snapshot_reads import CodeSnapshotReadRecord, CodeSnapshotReadRepository
from . import code_delivery as delivery
from . import code_snapshot_browser as archive
from .code_snapshot_worker_v3 import CODE_SNAPSHOT_MATERIALIZE_TASK_TYPE


MAX_DOCUMENT_BYTES = 4 * 1024 * 1024
BROWSER_CACHE_VERSION = 2
FAILED_RETRY_SECONDS = 300
BUILD_LEASE_SECONDS = 300


class _CachePreparationNeeded(Exception):
    """标识需要由 Worker 重新准备的读模型。"""

    def __init__(self, path: str) -> None:
        self.path = path


class _InvalidBrowserCache(_CachePreparationNeeded):
    """标识不可用于响应的损坏缓存。"""


class BrowserStorage(Protocol):
    """浏览读模型使用的 SDK 对象存储能力。"""

    def head(self, key: str) -> object | None:
        """读取缓存对象元数据。"""
        ...

    def read(self, key: str, *, max_bytes: int) -> object:
        """读取不超过限制的缓存对象。"""
        ...

    def write(self, key: str, data: bytes, *, content_type: str) -> object:
        """发布插件命名空间内的缓存对象。"""
        ...


class BrowserObjectMetadata(Protocol):
    """SDK 缓存对象元数据的大小字段。"""

    size_bytes: int


def _storage() -> BrowserStorage:
    """取得当前插件已授权的对象存储端口。"""
    plugin = delivery._storage_plugin()
    context = plugin.ctx or plugin.context
    if context is None:
        raise UpstreamUnavailable("对象存储能力未注册")
    return cast(BrowserStorage, context.object_storage)


def _identity(snapshot: CodeSnapshotReadRecord) -> dict[str, object]:
    """收敛不可变快照的读模型身份。"""
    archive._validated_object_key(snapshot)
    if not archive._SHA256_RE.fullmatch(snapshot.content_hash):
        raise Conflict("代码镜像校验摘要不完整")
    if not 0 < snapshot.size_bytes <= archive.MAX_ARCHIVE_BYTES:
        raise Conflict("代码镜像归档超过浏览上限")
    if snapshot.archive_format not in archive._ARCHIVE_FORMATS:
        raise ValidationError("代码归档格式不支持浏览")
    return {
        "snapshot_id": snapshot.id, "project_id": snapshot.project_id,
        "content_hash": snapshot.content_hash, "object_key": snapshot.object_key,
        "size_bytes": snapshot.size_bytes, "archive_format": snapshot.archive_format,
    }


def _key(snapshot: CodeSnapshotReadRecord, path: str) -> str:
    """按快照及内容摘要隔离目录与单文件缓存。"""
    suffix = hashlib.sha256(path.encode("utf-8")).hexdigest() if path else "tree"
    return f"{archive._snapshot_prefix(snapshot)}browser/{snapshot.id}/{snapshot.content_hash}/{suffix}.json"


def _read_document(storage: BrowserStorage, key: str, identity: dict[str, object], path: str = "") -> dict[str, object] | None:
    """读取有界 JSON，并拒绝未知字段或跨资源读模型。"""
    try:
        metadata = storage.head(key)
    except Exception as exc:
        raise UpstreamUnavailable("代码浏览索引暂时无法读取") from exc
    if metadata is None:
        return None
    try:
        size = metadata.get("size_bytes") if isinstance(metadata, Mapping) else cast(BrowserObjectMetadata, metadata).size_bytes
        if type(size) is not int or not 0 <= size <= MAX_DOCUMENT_BYTES:
            raise ValueError("invalid object size")
    except (ValueError, AttributeError, TypeError) as exc:
        raise _InvalidBrowserCache(path) from exc
    try:
        raw = storage.read(key, max_bytes=max(1, size))
    except PermissionError as exc:
        try:
            updated = storage.head(key)
            updated_size = updated.get("size_bytes") if isinstance(updated, Mapping) else cast(BrowserObjectMetadata, updated).size_bytes
        except Exception:
            updated_size = None
        if type(updated_size) is int and updated_size != size:
            raise _InvalidBrowserCache(path) from exc
        raise UpstreamUnavailable("代码浏览索引暂时无法读取") from exc
    except Exception as exc:
        raise UpstreamUnavailable("代码浏览索引暂时无法读取") from exc
    try:
        if not isinstance(raw, bytes) or len(raw) > MAX_DOCUMENT_BYTES:
            raise ValueError("invalid document size")
        value = json.loads(raw)
        if not isinstance(value, dict) or set(value) != {"version", "identity", "created_at", "status", "entries", "path", "preview"}:
            raise ValueError("invalid document fields")
        if type(value["version"]) is not int or value["version"] != BROWSER_CACHE_VERSION or not isinstance(value["identity"], dict) or value["identity"] != identity:
            raise ValueError("invalid document scope")
        if any(type(value["identity"][field]) is not type(expected) for field, expected in identity.items()):
            raise ValueError("invalid document identity types")
        if type(value["created_at"]) is not int or not 0 <= value["created_at"] <= int(system_now().timestamp()) + BUILD_LEASE_SECONDS or not isinstance(value["status"], str) or value["status"] not in {"ready", "failed"}:
            raise ValueError("invalid document state")
        if not isinstance(value["entries"], list) or not isinstance(value["path"], str):
            raise ValueError("invalid document data")
        if value["status"] == "failed" and (value["entries"] != [] or value["preview"] is not None):
            raise ValueError("invalid failure document")
        return value
    except Exception as exc:
        raise _InvalidBrowserCache(path) from exc


def _write_document(storage: BrowserStorage, key: str, identity: dict[str, object], *, path: str, entries: list[dict[str, object]], preview: dict[str, object] | None, status: str = "ready") -> None:
    """在 Worker 中原子发布单份有界读模型。"""
    value = {"version": BROWSER_CACHE_VERSION, "identity": identity, "created_at": int(system_now().timestamp()), "status": status, "entries": entries, "path": path, "preview": preview}
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_DOCUMENT_BYTES:
        raise ValidationError("代码浏览索引超过大小上限")
    storage.write(key, raw, content_type="application/json")


def _prepare(snapshot: CodeSnapshotReadRecord, path: str) -> None:
    """通过声明式原子租约合并入队，不在请求内解析归档。"""
    suffix = hashlib.sha256(f"{snapshot.id}:{snapshot.content_hash}:{path}".encode("utf-8")).hexdigest()
    try:
        plugin = delivery._storage_plugin()
        context = plugin.ctx or plugin.context
        if context is None:
            raise UpstreamUnavailable("缓存协调能力未注册")
        acquired = context.cache.namespace("code_browser_build").add(
            key=CacheKey({"fingerprint": suffix}), value="1", ttl_seconds=BUILD_LEASE_SECONDS,
        )
        if acquired:
            plugin.host_enqueue_task(
                "default", CODE_SNAPSHOT_MATERIALIZE_TASK_TYPE,
                {"snapshot_id": snapshot.id, "preview_path": path},
                idempotency_key=f"code-browser:{suffix}:{uuid.uuid4().hex}",
            )
    except Exception as exc:
        raise UpstreamUnavailable("代码浏览索引准备失败") from exc
    raise Conflict("代码浏览索引正在准备", code="training.code_snapshot_browser_pending")


def _available(document: dict[str, object] | None, snapshot: CodeSnapshotReadRecord, path: str) -> dict[str, object]:
    """区分未准备、失败冷却期与可用状态。"""
    if document is None:
        raise _CachePreparationNeeded(path)
    assert document is not None
    if document["path"] != path:
        raise _InvalidBrowserCache(path)
    if document["status"] == "failed":
        if int(system_now().timestamp()) - int(document["created_at"]) >= FAILED_RETRY_SECONDS:
            raise _CachePreparationNeeded(path)
        raise UpstreamUnavailable("代码归档暂时无法浏览")
    return document


def read_snapshot_browser_cache(snapshot: CodeSnapshotReadRecord, path: str) -> dict[str, object]:
    """HTTP 路径只读目录和单文件 JSON，不读取或散列源码归档。"""
    try:
        return _read_cached_result(snapshot, path)
    except _CachePreparationNeeded as missing:
        _prepare(snapshot, missing.path)
    raise UpstreamUnavailable("代码浏览索引暂时不可用")


def _read_cached_result(snapshot: CodeSnapshotReadRecord, path: str) -> dict[str, object]:
    """验证缓存，不产生入队副作用。"""
    identity = _identity(snapshot)
    storage = _storage()
    tree = _available(_read_document(storage, _key(snapshot, ""), identity), snapshot, "")
    if tree["preview"] is not None:
        raise _InvalidBrowserCache("")
    entries = tree["entries"]
    if not isinstance(entries, list) or len(entries) > archive.MAX_ARCHIVE_ENTRIES:
        raise _InvalidBrowserCache("")
    paths: dict[str, dict[str, object]] = {}
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"path", "name", "kind", "size_bytes", "mime_type"}:
            raise _InvalidBrowserCache("")
        item_path = entry["path"]
        try:
            if not isinstance(item_path, str) or archive._safe_archive_path(item_path) != item_path or item_path in paths:
                raise ValueError("invalid cache path")
        except (ValueError, ValidationError) as exc:
            raise _InvalidBrowserCache("") from exc
        if not isinstance(entry["kind"], str) or entry["kind"] not in {"file", "directory"} or type(entry["size_bytes"]) is not int or not 0 <= entry["size_bytes"] <= archive.MAX_EXPANDED_BYTES:
            raise _InvalidBrowserCache("")
        if entry["name"] != item_path.rsplit("/", 1)[-1] or not isinstance(entry["mime_type"], str) or not 0 < len(entry["mime_type"]) <= 255:
            raise _InvalidBrowserCache("")
        paths[item_path] = entry
    preview = None
    if path:
        member = paths.get(path)
        if member is None or member["kind"] != "file":
            raise NotFound("代码文件不存在")
        document = _available(_read_document(storage, _key(snapshot, path), identity, path), snapshot, path)
        if document["entries"] != []:
            raise _InvalidBrowserCache(path)
        preview = document["preview"]
        if not isinstance(preview, dict) or set(preview) != {"path", "kind", "mime_type", "size_bytes", "content", "truncated"}:
            raise _InvalidBrowserCache(path)
        if preview["path"] != path or type(preview["size_bytes"]) is not int or preview["size_bytes"] != member["size_bytes"] or not isinstance(preview["kind"], str) or preview["kind"] not in {"text", "binary", "image"} or type(preview["truncated"]) is not bool or preview["mime_type"] != member["mime_type"]:
            raise _InvalidBrowserCache(path)
        if preview["kind"] == "text":
            try:
                if not isinstance(preview["content"], str) or len(preview["content"].encode("utf-8")) > archive.MAX_PREVIEW_BYTES:
                    raise ValueError("invalid text size")
            except (ValueError, UnicodeError) as exc:
                raise _InvalidBrowserCache(path) from exc
        if preview["kind"] == "binary" and preview["content"] is not None:
            raise _InvalidBrowserCache(path)
        if preview['kind'] == 'image':
            try:
                content = preview['content']
                if not isinstance(content, str) or len(content) > 4 * ((archive.MAX_PREVIEW_BYTES + 2) // 3):
                    raise ValueError('invalid image size')
                raw = base64.b64decode(content, validate=True)
                if (len(raw) != preview['size_bytes'] or len(raw) > archive.MAX_PREVIEW_BYTES
                        or preview['truncated'] or archive._raster_mime(raw) != preview['mime_type']):
                    raise ValueError('invalid image')
            except (ValueError, binascii.Error) as exc:
                raise _InvalidBrowserCache(path) from exc
    return {"snapshot_id": snapshot.id, "entries": entries, "selected_path": path or None, "preview": preview}


def build_snapshot_browser_cache(snapshot_id: str, path: str = "") -> dict[str, object]:
    """供快照 Worker 校验归档并发布目录及单文件预览。"""
    snapshot_id = archive._canonical_snapshot_id(snapshot_id)
    if not isinstance(path, str):
        raise ValidationError("preview_path 必须是字符串")
    path = archive._safe_archive_path(path) if path else ""
    snapshot = delivery._repository().snapshot(snapshot_id)
    if snapshot is None:
        raise NotFound("代码镜像不存在")
    ready = CodeSnapshotReadRepository(delivery._data()).get_ready_for_project(str(snapshot.project_id), snapshot_id, resolve_upload_identity=True)
    if ready is None:
        raise Conflict("代码镜像尚未准备完成")
    identity = _identity(ready)
    storage = _storage()
    try:
        _read_cached_result(ready, path)
        return {"snapshot_id": snapshot_id, "status": "ready"}
    except (_CachePreparationNeeded, NotFound, UpstreamUnavailable):
        pass
    try:
        payload = archive._read_snapshot_archive(ready)
        members, selected = archive._archive_members(payload, archive_format=ready.archive_format, selected_path=path)
        entries = [{"path": member.path, "name": member.path.rsplit("/", 1)[-1], "kind": member.kind, "size_bytes": member.size_bytes, "mime_type": member.mime_type} for member in sorted(members.values(), key=lambda item: (item.path.count("/"), item.path))]
        member = members.get(path) if path else None
        if path and (member is None or member.kind != "file"):
            raise NotFound("代码文件不存在")
        preview = archive._preview_payload(member, selected) if member is not None else None
        current = CodeSnapshotReadRepository(delivery._data()).get_ready_for_project(ready.project_id, snapshot_id, resolve_upload_identity=True)
        if current is None or _identity(current) != identity:
            return {"snapshot_id": snapshot_id, "status": "superseded"}
        if path:
            _write_document(storage, _key(ready, path), identity, path=path, entries=[], preview=preview)
        _write_document(storage, _key(ready, ""), identity, path="", entries=entries, preview=None)
        return {"snapshot_id": snapshot_id, "status": "ready"}
    except Exception:
        try:
            _read_cached_result(ready, path)
            return {"snapshot_id": snapshot_id, "status": "ready"}
        except (_CachePreparationNeeded, NotFound, UpstreamUnavailable):
            pass
        _write_document(storage, _key(ready, path), identity, path=path, entries=[], preview=None, status="failed")
        raise
