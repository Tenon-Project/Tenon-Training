"""Ready 代码镜像的受限归档目录与文件预览服务。

该服务只读取已经物化并校验完成的 CodeSnapshot，不提供在线编辑、文件删除或
对象下载。归档先通过项目成员授权、对象命名空间、大小和 SHA-256 校验，再在
内存中解析；任何归档成员都不会被解压到宿主文件系统。
"""

from __future__ import annotations

import hashlib
import base64
import mimetypes
import re
import stat
import tarfile
import uuid as uuid_mod
import zipfile
from dataclasses import dataclass
from io import BytesIO
from typing import Literal

from ..dtos import ActorContext
from ..exceptions import Conflict, NotFound, UpstreamUnavailable, ValidationError
from ..repositories.code_snapshot_reads import CodeSnapshotReadRecord
from . import code_delivery as _delivery


MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 2_000
MAX_EXPANDED_BYTES = 256 * 1024 * 1024
MAX_PREVIEW_BYTES = 256 * 1024
MAX_PATH_LENGTH = 512
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:")
_TEXT_SUFFIXES = frozenset({
    "bash", "c", "cc", "cfg", "conf", "cpp", "css", "csv", "dockerfile",
    "fish", "go", "h", "hpp", "html", "ini", "java", "jl", "js", "json",
    "jsx", "kt", "log", "lua", "makefile", "md", "php", "pl", "properties",
    "py", "rb", "r", "rs", "rst", "scala", "scss", "sh", "sql", "swift",
    "toml", "ts", "tsx", "tsv", "txt", "xml", "yaml", "yml", "zsh",
})
_ARCHIVE_FORMATS = frozenset({"tar.gz", "zip"})

ArchiveEntryKind = Literal["file", "directory"]
PreviewKind = Literal["text", "binary", "image"]


@dataclass(frozen=True, slots=True)
class _ArchiveMember:
    path: str
    kind: ArchiveEntryKind
    size_bytes: int
    mime_type: str


def _canonical_snapshot_id(value: object) -> str:
    """把快照标识符收敛为规范 UUID；同时接受带连字符与 32 位无连字符两种合法表示。"""
    text = str(value or "")
    try:
        normalized = str(uuid_mod.UUID(text))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValidationError("snapshot_id 必须是 UUID") from exc
    return normalized


def _safe_archive_path(value: object) -> str:
    """将归档名称收敛为安全的 POSIX 相对路径。"""
    raw = str(value or "")
    if not raw or len(raw) > MAX_PATH_LENGTH:
        raise ValidationError("代码归档包含非法路径")
    try:
        raw.encode("utf-8")
    except UnicodeError as exc:
        raise ValidationError("代码归档包含非法路径") from exc
    if "\x00" in raw or "\\" in raw or raw.startswith("/") or _DRIVE_PATH_RE.match(raw):
        raise ValidationError("代码归档包含非法路径")
    if any(ord(char) < 32 for char in raw):
        raise ValidationError("代码归档包含非法路径")
    parts: list[str] = []
    for part in raw.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ValidationError("代码归档包含越界路径")
        parts.append(part)
    normalized = "/".join(parts)
    if not normalized or len(normalized) > MAX_PATH_LENGTH:
        raise ValidationError("代码归档包含非法路径")
    return normalized


def _mime_type(path: str) -> str:
    if path.rsplit('/', 1)[-1].lower() in {'readme', 'license', 'licence', 'copying', 'authors', 'notice', 'dockerfile', 'makefile'}:
        return 'text/plain'
    guessed, _encoding = mimetypes.guess_type(path)
    return guessed or "application/octet-stream"


def _register_member(
    members: dict[str, _ArchiveMember],
    *,
    path: str,
    kind: ArchiveEntryKind,
    size_bytes: int,
) -> None:
    if size_bytes < 0 or size_bytes > MAX_EXPANDED_BYTES:
        raise ValidationError("代码归档展开大小超过预览上限")
    if path in members:
        raise ValidationError("代码归档包含重复路径")
    members[path] = _ArchiveMember(
        path=path,
        kind=kind,
        size_bytes=size_bytes,
        mime_type="inode/directory" if kind == "directory" else _mime_type(path),
    )


def _add_implicit_directories(members: dict[str, _ArchiveMember]) -> dict[str, _ArchiveMember]:
    """为没有显式目录项的 tar/zip 补充目录节点，并阻断 file/dir 冲突。"""
    result = dict(members)
    for path in tuple(members):
        parts = path.split("/")[:-1]
        for index in range(1, len(parts) + 1):
            parent = "/".join(parts[:index])
            current = result.get(parent)
            if current is not None:
                if current.kind != "directory":
                    raise ValidationError("代码归档的文件与目录路径冲突")
                continue
            _register_member(result, path=parent, kind="directory", size_bytes=0)
            if len(result) > MAX_ARCHIVE_ENTRIES:
                raise ValidationError("代码归档文件数量超过预览上限")
    return result


def _validate_total_size(total: int, size_bytes: int) -> int:
    if size_bytes < 0:
        raise ValidationError("代码归档包含非法文件大小")
    updated = total + size_bytes
    if updated > MAX_EXPANDED_BYTES:
        raise ValidationError("代码归档展开大小超过预览上限")
    return updated


def _read_stream_preview(stream: object) -> bytes:
    try:
        data = stream.read(MAX_PREVIEW_BYTES + 1)
    except Exception as exc:
        raise ValidationError("代码文件预览读取失败") from exc
    if not isinstance(data, bytes):
        raise ValidationError("代码文件预览格式非法")
    return data


def _parse_tar(payload: bytes, selected_path: str) -> tuple[dict[str, _ArchiveMember], bytes | None]:
    members: dict[str, _ArchiveMember] = {}
    selected_bytes: bytes | None = None
    total_size = 0
    try:
        with tarfile.open(fileobj=BytesIO(payload), mode="r|*") as archive:
            count = 0
            for member in archive:
                count += 1
                if count > MAX_ARCHIVE_ENTRIES:
                    raise ValidationError("代码归档文件数量超过预览上限")
                path = _safe_archive_path(member.name)
                if member.isdir():
                    _register_member(members, path=path, kind="directory", size_bytes=0)
                    continue
                if not member.isfile():
                    raise ValidationError("代码归档包含不支持的链接或特殊文件")
                size_bytes = int(member.size)
                total_size = _validate_total_size(total_size, size_bytes)
                _register_member(members, path=path, kind="file", size_bytes=size_bytes)
                if path == selected_path:
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise ValidationError("代码文件预览读取失败")
                    selected_bytes = _read_stream_preview(stream)
    except ValidationError:
        raise
    except (OSError, EOFError, tarfile.TarError) as exc:
        raise ValidationError("代码归档格式非法或已损坏") from exc
    return _add_implicit_directories(members), selected_bytes


def _zip_mode(info: zipfile.ZipInfo) -> int:
    return stat.S_IFMT((int(info.external_attr) >> 16) & 0xFFFF)


def _parse_zip(payload: bytes, selected_path: str) -> tuple[dict[str, _ArchiveMember], bytes | None]:
    members: dict[str, _ArchiveMember] = {}
    selected_bytes: bytes | None = None
    total_size = 0
    try:
        with zipfile.ZipFile(BytesIO(payload)) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ARCHIVE_ENTRIES:
                raise ValidationError("代码归档文件数量超过预览上限")
            for info in infos:
                mode = _zip_mode(info)
                if mode in {
                    stat.S_IFLNK,
                    stat.S_IFCHR,
                    stat.S_IFBLK,
                    stat.S_IFIFO,
                    stat.S_IFSOCK,
                }:
                    raise ValidationError("代码归档包含不支持的链接或特殊文件")
                path = _safe_archive_path(info.filename)
                if info.is_dir() or info.filename.endswith("/"):
                    _register_member(members, path=path, kind="directory", size_bytes=0)
                    continue
                size_bytes = int(info.file_size)
                total_size = _validate_total_size(total_size, size_bytes)
                _register_member(members, path=path, kind="file", size_bytes=size_bytes)
                if path == selected_path:
                    with archive.open(info, "r") as stream:
                        selected_bytes = _read_stream_preview(stream)
    except ValidationError:
        raise
    except (OSError, RuntimeError, zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
        raise ValidationError("代码归档格式非法或已损坏") from exc
    return _add_implicit_directories(members), selected_bytes


def _archive_members(
    payload: bytes,
    *,
    archive_format: str,
    selected_path: str,
) -> tuple[dict[str, _ArchiveMember], bytes | None]:
    if archive_format not in _ARCHIVE_FORMATS:
        raise ValidationError("代码镜像归档格式不受支持")
    if archive_format == "zip":
        return _parse_zip(payload, selected_path)
    return _parse_tar(payload, selected_path)


def _snapshot_prefix(snapshot: CodeSnapshotReadRecord) -> str:
    project_id = str(snapshot.project_id)
    if snapshot.source_kind == "git":
        return f"code-snapshots/{project_id}/{snapshot.id}/"
    if snapshot.source_kind == "upload" and snapshot.upload_public_id:
        return f"code-uploads/{project_id}/{snapshot.upload_public_id}/"
    raise ValidationError("代码镜像归档来源不完整")


def _validated_object_key(snapshot: CodeSnapshotReadRecord) -> str:
    key = snapshot.object_key.strip()
    prefix = _snapshot_prefix(snapshot)
    if (
        not key
        or len(key) > 500
        or not key.startswith(prefix)
        or not key[len(prefix):]
        or "\\" in key
        or "\x00" in key
        or any(part in ("", ".", "..") for part in key.split("/"))
    ):
        raise ValidationError("代码镜像归档引用非法")
    return key


def _read_snapshot_archive(snapshot: CodeSnapshotReadRecord) -> bytes:
    key = _validated_object_key(snapshot)
    if not _SHA256_RE.fullmatch(snapshot.content_hash):
        raise Conflict("代码镜像校验摘要不完整")
    if snapshot.size_bytes <= 0 or snapshot.size_bytes > MAX_ARCHIVE_BYTES:
        raise Conflict("代码镜像归档超过浏览上限")
    try:
        plugin = _delivery._storage_plugin()
        context = plugin.ctx or plugin.context
        storage = context.object_storage if context is not None else None
        if storage is None:
            raise UpstreamUnavailable("对象存储能力未注册")
        value = storage.read(key, max_bytes=MAX_ARCHIVE_BYTES + 1)
    except Exception as exc:
        raise UpstreamUnavailable("代码镜像归档暂时无法读取") from exc
    if not isinstance(value, (bytes, bytearray)):
        raise UpstreamUnavailable("对象存储返回的代码归档格式非法")
    payload = bytes(value)
    if not payload or len(payload) > MAX_ARCHIVE_BYTES:
        raise Conflict("代码镜像归档超过浏览上限")
    if len(payload) != snapshot.size_bytes:
        raise Conflict("代码镜像归档大小校验失败")
    if hashlib.sha256(payload).hexdigest() != snapshot.content_hash:
        raise Conflict("代码镜像归档摘要校验失败")
    return payload


def _preview_payload(
    member: _ArchiveMember,
    selected_bytes: bytes | None,
) -> dict[str, object]:
    if member.kind != "file" or selected_bytes is None:
        raise NotFound("代码文件不存在")
    truncated = len(selected_bytes) > MAX_PREVIEW_BYTES
    raw = selected_bytes[:MAX_PREVIEW_BYTES]
    if not truncated and _raster_mime(raw) == member.mime_type:
        return {"path": member.path, "kind": "image", "mime_type": member.mime_type,
                "size_bytes": member.size_bytes, "content": base64.b64encode(raw).decode('ascii'),
                "truncated": False}
    suffix = member.path.rsplit("/", 1)[-1].rsplit(".", 1)[-1].lower()
    is_text = member.mime_type.startswith("text/") or suffix in _TEXT_SUFFIXES
    if not is_text or b"\x00" in raw:
        return {
            "path": member.path,
            "kind": "binary",
            "mime_type": member.mime_type,
            "size_bytes": member.size_bytes,
            "content": None,
            "truncated": truncated,
        }
    try:
        content = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {
            "path": member.path,
            "kind": "binary",
            "mime_type": member.mime_type,
            "size_bytes": member.size_bytes,
            "content": None,
            "truncated": truncated,
        }
    return {
        "path": member.path,
        "kind": "text",
        "mime_type": member.mime_type,
        "size_bytes": member.size_bytes,
        "content": content,
        "truncated": truncated,
    }


def _raster_mime(payload: bytes) -> str:
    if payload.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if payload.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if payload.startswith((b'GIF87a', b'GIF89a')):
        return 'image/gif'
    if payload.startswith(b'RIFF') and payload[8:12] == b'WEBP':
        return 'image/webp'
    return ''


def browse_code_snapshot_files(
    actor: ActorContext,
    *,
    snapshot_id: str,
    path: str = "",
) -> dict[str, object]:
    """读取当前项目 Ready 快照的目录，或读取单个文件的受限文本预览。"""
    normalized_snapshot_id = _canonical_snapshot_id(snapshot_id)
    requested_path = "" if path == "" else _safe_archive_path(path)
    repository = _delivery._repository()
    snapshot = repository.snapshot(normalized_snapshot_id)
    if snapshot is None:
        raise NotFound("代码镜像不存在")
    project_id = str(snapshot.project_id)
    _delivery._project_or_404(project_id)
    _delivery._require_member(actor, project_id)
    if snapshot.status != "ready":
        raise Conflict("代码镜像尚未准备完成")

    # 只使用项目和 ready 条件重新读取，避免把服务层未来扩展的非 Ready 行误当可浏览对象。
    from ..repositories.code_snapshot_reads import CodeSnapshotReadRepository

    ready_snapshot = CodeSnapshotReadRepository(_delivery._data()).get_ready_for_project(
        project_id,
        normalized_snapshot_id,
        resolve_upload_identity=True,
    )
    if ready_snapshot is None:
        raise NotFound("代码镜像不存在")
    from .code_snapshot_browser_cache import read_snapshot_browser_cache

    return read_snapshot_browser_cache(ready_snapshot, requested_path)


__all__ = (
    "MAX_ARCHIVE_BYTES",
    "MAX_ARCHIVE_ENTRIES",
    "MAX_EXPANDED_BYTES",
    "MAX_PREVIEW_BYTES",
    "browse_code_snapshot_files",
)
