"""受限工作区文件恢复服务；仅通过已有 Gateway 租约访问。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import shutil
import stat
import tarfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator, BinaryIO
from urllib.parse import parse_qs, quote, urlencode, urlsplit


class RecoveryError(ValueError):
    """文件条目无效、已变化或超出恢复会话边界。"""


@dataclass(frozen=True)
class Entry:
    """恢复页面上呈现的单个条目。"""

    # 指向该条目的不透明签名令牌。
    token: str
    name: str
    # directory、symlink 或 file 之一。
    kind: str
    size: int


class RecoveryFiles:
    """固定卷根，使用目录描述符和不透明条目 ID 进行访问。"""

    def __init__(self, root: Path):
        """打开固定卷根并生成本次会话的条目签名密钥与 CSRF 令牌。

        Args:
            root: 工作区卷根目录，必须是已存在的真实目录。

        Raises:
            OSError: 卷根无法以只读目录方式打开。
        """
        self.root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.device = os.fstat(self.root_fd).st_dev
        self.secret = secrets.token_bytes(32)
        self.csrf = secrets.token_urlsafe(32)
        self.lock = threading.RLock()
        self.deleted: dict[str, None] = {}

    def close(self) -> None:
        """释放固定根目录。"""
        os.close(self.root_fd)

    @staticmethod
    def _part(name: object) -> str:
        """校验单个路径段合法：非空、非 . 与 ..、不含分隔符与控制字符且长度有界。

        Args:
            name: 待校验的路径段。

        Returns:
            原样返回的路径段。

        Raises:
            RecoveryError: 路径段不合规。
        """
        if (type(name) is not str or name in {"", ".", ".."} or "/" in name or "\x00" in name
                or len(os.fsencode(name)) > 255 or any(ord(c) < 32 for c in name)):
            raise RecoveryError("invalid entry")
        return name

    def _check(self, value: os.stat_result) -> None:
        """确认条目仍在同一设备上，且类型属于目录、普通文件或符号链接。

        Args:
            value: 条目的 stat 结果。

        Raises:
            RecoveryError: 设备不匹配（跨挂载）或类型不受支持。
        """
        if value.st_dev != self.device:
            raise RecoveryError("mount boundary")
        if not (stat.S_ISDIR(value.st_mode) or stat.S_ISREG(value.st_mode) or stat.S_ISLNK(value.st_mode)):
            raise RecoveryError("unsupported entry")

    @contextmanager
    def _directory(self, parts: tuple[str, ...]) -> Iterator[int]:
        """逐段下钻到目标目录并交出其描述符，全程不跟随符号链接。

        Args:
            parts: 相对卷根的路径段序列。

        Yields:
            目标目录的描述符。

        Raises:
            RecoveryError: 层级超限、某段不合法、跨挂载或类型不受支持。
        """
        if len(parts) > 64:
            raise RecoveryError("entry depth limit")
        fd = os.dup(self.root_fd)
        try:
            for part in parts:
                child = os.open(self._part(part), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
                self._check(os.fstat(fd))
            yield fd
        finally:
            os.close(fd)

    @staticmethod
    def _identity(meta: os.stat_result) -> tuple[int, ...]:
        """采集用于检测条目变化的六元组身份指纹。

        Args:
            meta: 条目的 stat 结果。

        Returns:
            (设备号, inode, 模式, 大小, mtime 纳秒, ctime 纳秒)。
        """
        return (meta.st_dev, meta.st_ino, meta.st_mode, meta.st_size, meta.st_mtime_ns, meta.st_ctime_ns)

    def _token(self, parts: tuple[str, ...], meta: os.stat_result) -> str:
        """为路径与其身份指纹签发带 HMAC 的不透明条目 ID。

        Args:
            parts: 相对卷根的路径段序列。
            meta: 条目的 stat 结果。

        Returns:
            URL 安全的 base64 令牌。
        """
        payload = json.dumps((parts, self._identity(meta)), ensure_ascii=True, separators=(",", ":")).encode()
        sig = hmac.digest(self.secret, payload, "sha256")
        return base64.urlsafe_b64encode(sig + payload).decode().rstrip("=")

    def _decode(self, token: str) -> tuple[tuple[str, ...], tuple[int, ...]]:
        """验签并还原条目 ID 中的路径段与身份指纹。

        Args:
            token: 待解析的条目 ID。

        Returns:
            (路径段元组, 身份指纹元组)。

        Raises:
            RecoveryError: 令牌长度越界、验签失败或结构不合规。
        """
        if type(token) is not str or not 45 <= len(token) <= 12_000:
            raise RecoveryError("invalid entry id")
        try:
            encoded = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
            signature, payload = encoded[:32], encoded[32:]
            if not hmac.compare_digest(signature, hmac.digest(self.secret, payload, "sha256")):
                raise RecoveryError("invalid entry id")
            parts, identity = json.loads(payload)
            if type(parts) is not list or not parts or len(parts) > 64 or not isinstance(identity, list) or len(identity) != 6:
                raise RecoveryError("invalid entry id")
            return tuple(self._part(part) for part in parts), tuple(identity)
        except (ValueError, TypeError, UnicodeError) as error:
            raise RecoveryError("invalid entry id") from error

    @contextmanager
    def _entry(self, token: str) -> Iterator[tuple[int, str, os.stat_result, tuple[str, ...]]]:
        """定位条目并确认其身份未变，然后交出父目录描述符与条目信息。

        Args:
            token: 不透明条目 ID。

        Yields:
            (父目录描述符, 条目名, stat 结果, 路径段)。

        Raises:
            RecoveryError: 令牌无效、跨挂载、类型不受支持，或条目在签发后已变化。
        """
        parts, identity = self._decode(token)
        with self._directory(parts[:-1]) as fd:
            name = parts[-1]
            meta = os.stat(name, dir_fd=fd, follow_symlinks=False)
            self._check(meta)
            if self._identity(meta) != identity:
                raise RecoveryError("entry changed; refresh")
            yield fd, name, meta, parts

    @staticmethod
    def _kind(meta: os.stat_result) -> str:
        """把 stat 结果归类为 directory、symlink 或 file。

        Args:
            meta: 条目的 stat 结果。

        Returns:
            条目类型名称。
        """
        return "directory" if stat.S_ISDIR(meta.st_mode) else "symlink" if stat.S_ISLNK(meta.st_mode) else "file"

    def list(self, parent: str = "root", offset: int = 0) -> tuple[tuple[Entry, ...], bool]:
        """列出单个目录的一页；不可跟随链接或穿越挂载。

        Args:
            parent: 父目录的条目 ID，root 表示卷根。
            offset: 起始偏移，取值 0 到 200000。

        Returns:
            (本页条目元组, 是否还有下一页)。

        Raises:
            RecoveryError: 偏移越界、父目录不是目录，或目录条目数超过上限。
        """
        if type(offset) is not int or not 0 <= offset <= 200_000:
            raise RecoveryError("invalid page")
        with self.lock:
            parts: tuple[str, ...] = ()
            if parent != "root":
                with self._entry(parent) as (_fd, _name, meta, parts):
                    if not stat.S_ISDIR(meta.st_mode):
                        raise RecoveryError("not a directory")
            with self._directory(parts) as fd:
                names = sorted(os.listdir(fd))
                if len(names) > 200_000:
                    raise RecoveryError("directory too large")
                result = []
                for name in names[offset:offset + 100]:
                    try:
                        self._part(name)
                        meta = os.stat(name, dir_fd=fd, follow_symlinks=False)
                        self._check(meta)
                    except (RecoveryError, OSError):
                        continue
                    if not parts and name == "lost+found":
                        continue
                    result.append(Entry(self._token(parts + (name,), meta), name, self._kind(meta), meta.st_size))
                return tuple(result), offset + 100 < len(names)

    def describe(self, token: str) -> Entry:
        """确认令牌仍指向所见条目。

        Args:
            token: 不透明条目 ID。

        Returns:
            该条目当前的呈现信息。

        Raises:
            RecoveryError: 令牌无效或条目已变化。
        """
        with self.lock, self._entry(token) as (_fd, name, meta, _parts):
            return Entry(token, name, self._kind(meta), meta.st_size)

    def _delete_entry(self, fd: int, name: str, *, depth: int, count: list[int]) -> None:
        """递归删除条目；目录先清空子项再移除，全程受深度与数量上限约束。

        Args:
            fd: 父目录描述符。
            name: 待删除的条目名。
            depth: 当前递归深度。
            count: 已累计处理的条目计数，跨层共享。

        Raises:
            RecoveryError: 超出深度或数量上限、跨挂载或类型不受支持。
        """
        if depth > 64 or count[0] >= 200_000:
            raise RecoveryError("delete limit")
        count[0] += 1
        meta = os.stat(name, dir_fd=fd, follow_symlinks=False)
        self._check(meta)
        if stat.S_ISDIR(meta.st_mode):
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            try:
                self._check(os.fstat(child))
                for entry in os.listdir(child):
                    self._delete_entry(child, self._part(entry), depth=depth + 1, count=count)
                os.fsync(child)
            finally:
                os.close(child)
            os.rmdir(name, dir_fd=fd)
        else:
            os.unlink(name, dir_fd=fd)

    def delete(self, token: str, csrf: str) -> None:
        """仅删除已确认、未变化的条目，重复提交不再删除。

        Args:
            token: 不透明条目 ID。
            csrf: 会话级 CSRF 令牌，必须与本会话一致。

        Raises:
            RecoveryError: CSRF 不匹配、条目无效或已变化，或目标是受保护目录。
        """
        if type(csrf) is not str or not hmac.compare_digest(csrf.encode(), self.csrf.encode()):
            raise RecoveryError("confirmation required")
        with self.lock:
            if token in self.deleted:
                return
            with self._entry(token) as (fd, name, _meta, parts):
                if parts == ("lost+found",):
                    raise RecoveryError("protected directory")
                self._delete_entry(fd, name, depth=0, count=[0])
                os.fsync(fd)
            if len(self.deleted) >= 1024:
                self.deleted.pop(next(iter(self.deleted)))
            self.deleted[token] = None
            logging.getLogger("workspace.storage.recovery").info(
                "confirmed delete workspace=%s lease=%s epoch=%s selection=%s",
                os.environ.get("SM_WORKSPACE_ID", ""), os.environ.get("SM_WORKSPACE_LEASE_ID", ""),
                os.environ.get("SM_WORKSPACE_FENCING_EPOCH", ""), hashlib.sha256(token.encode()).hexdigest(),
            )

    @contextmanager
    def open_file(self, token: str) -> Iterator[BinaryIO]:
        """以只读描述符打开普通文件，禁止沿链接访问。

        Args:
            token: 不透明条目 ID。

        Yields:
            已打开的二进制文件对象。

        Raises:
            RecoveryError: 条目不是普通文件，或在打开过程中发生变化。
        """
        with self.lock, self._entry(token) as (fd, name, meta, _parts):
            if not stat.S_ISREG(meta.st_mode):
                raise RecoveryError("not a regular file")
            handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            with os.fdopen(handle, "rb") as file:
                if self._identity(os.fstat(file.fileno())) != self._identity(meta):
                    raise RecoveryError("entry changed; refresh")
                yield file

    def _archive(self, archive: tarfile.TarFile, fd: int, name: str, relative: str, *, depth: int, count: list[int]) -> None:
        """把条目递归写入 tar 流；符号链接只写元数据，普通文件流式拷贝。

        Args:
            archive: 目标 tar 归档。
            fd: 父目录描述符。
            name: 当前条目名。
            relative: 归档内的相对路径。
            depth: 当前递归深度。
            count: 已累计处理的条目计数，跨层共享。

        Raises:
            RecoveryError: 超出深度或数量上限、跨挂载、类型不受支持，或文件已变化。
        """
        if depth > 64 or count[0] >= 200_000:
            raise RecoveryError("export limit")
        count[0] += 1
        meta = os.stat(name, dir_fd=fd, follow_symlinks=False)
        self._check(meta)
        item = tarfile.TarInfo(relative)
        item.mode = stat.S_IMODE(meta.st_mode) & 0o777
        item.mtime = int(meta.st_mtime)
        if stat.S_ISDIR(meta.st_mode):
            item.type = tarfile.DIRTYPE
            archive.addfile(item)
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            try:
                self._check(os.fstat(child))
                for entry in sorted(os.listdir(child)):
                    self._archive(archive, child, self._part(entry), f"{relative}/{entry}", depth=depth + 1, count=count)
            finally:
                os.close(child)
        elif stat.S_ISLNK(meta.st_mode):
            # 链接只作为归档元数据，不打开其目标；不会在链接路径下生成其他条目。
            item.type = tarfile.SYMTYPE
            item.linkname = os.readlink(name, dir_fd=fd)
            archive.addfile(item)
        else:
            opened = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            with os.fdopen(opened, "rb") as file:
                if self._identity(os.fstat(file.fileno())) != self._identity(meta):
                    raise RecoveryError("entry changed; refresh")
                item.size = meta.st_size
                archive.addfile(item, file)

    def archive(self, token: str, output: BinaryIO) -> None:
        """直接流式导出文件夹或链接，不在用户卷内创建临时文件。

        Args:
            token: 不透明条目 ID。
            output: 接收 tar 字节流的二进制输出。

        Raises:
            RecoveryError: 条目无效、已变化或超出导出上限。
        """
        with self.lock, self._entry(token) as (fd, name, _meta, _parts):
            with tarfile.open(fileobj=output, mode="w|") as archive:
                self._archive(archive, fd, name, name, depth=0, count=[0])


class RecoveryServer(ThreadingHTTPServer):
    """每个受限运行时中的有界 HTTP 服务。"""

    daemon_threads = True
    request_queue_size = 8

    def __init__(self, port: int, files: RecoveryFiles, desired: int):
        """绑定端口并建立并发上限为 4 的接入闸门。

        Args:
            port: 监听端口。
            files: 恢复用的文件访问服务。
            desired: 页面展示的目标配额（字节）。

        Raises:
            OSError: 端口无法绑定。
        """
        super().__init__(("0.0.0.0", port), RecoveryHandler)
        self.files = files
        self.desired = desired
        self.slots = threading.BoundedSemaphore(4)

    def process_request(self, request, client_address) -> None:
        """接入新连接；闸门已满时直接关闭该连接而不排队。

        Args:
            request: 已接入的请求对象。
            client_address: 客户端地址。
        """
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        """在工作线程中处理请求，无论成败都归还闸门名额。

        Args:
            request: 已接入的请求对象。
            client_address: 客户端地址。
        """
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class RecoveryHandler(BaseHTTPRequestHandler):
    """仅允许列表、下载和一次确认后删除；不提供编辑、上传或命令接口。"""

    # 所属服务实例，由 ThreadingHTTPServer 注入。
    server: RecoveryServer
    # 单请求读写超时秒数。
    timeout = 30

    def log_message(self, format: str, *args: object) -> None:
        """丢弃标准访问日志，避免条目 ID 与访问材料落盘。"""
        # 禁止把包含条目 ID、路径或访问材料的 URL 写入日志。
        return

    def _headers(self, status: int, content_type: str, *, length: int | None = None) -> None:
        """写出状态行与安全响应头（禁缓存、nosniff、严格 CSP）。

        Args:
            status: HTTP 状态码。
            content_type: 响应内容类型。
            length: 响应体字节数；None 表示不写 Content-Length。
        """
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        if length is not None:
            self.send_header("Content-Length", str(length))

    def _text(self, status: int, value: str, *, content_type: str = "text/plain; charset=utf-8") -> None:
        """以纯文本形式写出一个完整响应。

        Args:
            status: HTTP 状态码。
            value: 响应正文。
            content_type: 响应内容类型。
        """
        payload = value.encode("utf-8")
        self._headers(status, content_type, length=len(payload))
        self.end_headers()
        self.wfile.write(payload)

    def _localized(self, zh: str, en: str) -> str:
        """按 Accept-Language 选择中文或英文文案。

        Args:
            zh: 中文文案。
            en: 英文文案。

        Returns:
            以 zh 开头则返回中文，否则返回英文。
        """
        return zh if self.headers.get("Accept-Language", "").lower().startswith("zh") else en

    def _page(self, body: str, *, status: int = 200) -> None:
        """渲染带内联样式的完整 HTML 页面。

        Args:
            body: 页面主体 HTML 片段。
            status: HTTP 状态码。
        """
        title = self._localized("工作区存储恢复", "Workspace storage recovery")
        self._text(status, f"<!doctype html><html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
                   f"<title>{title}</title><style>body{{font:16px system-ui;max-width:60rem;margin:2rem auto;padding:0 1rem}}"
                   "li{display:flex;gap:1rem;flex-wrap:wrap;margin:.8rem 0;overflow-wrap:anywhere} a,button{padding:.3rem}"
                   "button{cursor:pointer} .warning{color:#a13e12}</style>"
                   f"<h1>{title}</h1>{body}</html>", content_type="text/html; charset=utf-8")

    def _list(self, query: dict[str, list[str]]) -> None:
        """渲染目录浏览页：分页条目、目标配额与只读的导出/删除入口。

        Args:
            query: 已解析的查询参数，支持 parent 与 offset。

        Raises:
            RecoveryError: 分页或目录参数不合规。
        """
        parent = query.get("parent", ["root"])[0]
        offset = int(query.get("offset", ["0"])[0])
        entries, more = self.server.files.list(parent, offset)
        hint = self._localized("磁盘超额或需复测。当前只可查看、导出和确认删除文件；不能编辑。释放足够空间后，从面板重新打开编辑器。",
                               "Only browsing, export and confirmed deletion are available. Free sufficient storage, then reopen the editor from the panel.")
        rows = [f"<p class=warning>{hint}</p><p>{self._localized('目标配额','Target quota')}: {self.server.desired / 1024**3:.2f} GiB</p>"
                f"<p><a href='./'>{self._localized('返回根目录','Root')}</a></p><ul>"]
        for entry in entries:
            name = html.escape(entry.name)
            qs = urlencode({"id": entry.token})
            if entry.kind == "directory":
                name = f"<a href='?{urlencode({'parent':entry.token})}'>{name}/</a>"
            rows.append(f"<li>{name} <span>{entry.kind} · {entry.size} B</span> "
                        f"<a href='download?{qs}'>{self._localized('导出','Export')}</a> "
                        f"<a href='confirm?{qs}'>{self._localized('删除…','Delete…')}</a></li>")
        rows.append("</ul>")
        if more:
            rows.append(f"<a href='?{html.escape(urlencode({'parent':parent,'offset':offset+100}))}'>{self._localized('下一页','Next page')}</a>")
        self._page("".join(rows))

    def _confirm(self, token: str) -> None:
        """渲染删除二次确认页，并把 CSRF 令牌随隐藏字段一起下发。

        Args:
            token: 不透明条目 ID。

        Raises:
            RecoveryError: 令牌无效或条目已变化。
        """
        entry = self.server.files.describe(token)
        warning = self._localized("此操作将永久删除所选条目（文件夹包含全部子文件）。请先导出所需数据。",
                                  "This permanently deletes the selected entry, including all descendants of a folder. Export important data first.")
        self._page(f"<p class=warning>{warning}</p><p>{html.escape(entry.name)}</p>"
                   f"<form method=post action='delete'><input type=hidden name=id value='{html.escape(token, quote=True)}'>"
                   f"<input type=hidden name=csrf value='{self.server.files.csrf}'>"
                   f"<button>{self._localized('确认永久删除','Confirm permanent deletion')}</button>"
                   f"<a href='./'>{self._localized('取消','Cancel')}</a></form>")

    def do_GET(self) -> None:
        """处理只读请求：健康检查、目录浏览、删除确认页与条目导出。

        一旦响应头已发出再出错，就只断开连接而不再改写响应体。
        """
        if len(self.path) > 16_384:
            self._text(400, "Invalid request")
            return
        route = urlsplit(self.path)
        sent = False
        try:
            query = parse_qs(route.query, max_num_fields=3)
            if route.path == "/healthz":
                self._text(200, "ok")
            elif route.path == "/":
                self._list(query)
            elif route.path == "/confirm" and set(query) == {"id"}:
                self._confirm(query["id"][0])
            elif route.path == "/download" and set(query) == {"id"}:
                token = query["id"][0]
                with self.server.files.lock:
                    entry = self.server.files.describe(token)
                    name = quote(entry.name + (".tar" if entry.kind != "file" else ""), safe="")
                    if entry.kind == "file":
                        with self.server.files.open_file(token) as file:
                            self._headers(200, "application/octet-stream", length=entry.size)
                            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{name}")
                            self.end_headers()
                            sent = True
                            shutil.copyfileobj(file, self.wfile, length=128 * 1024)
                    else:
                        self._headers(200, "application/x-tar")
                        self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{name}")
                        self.end_headers()
                        sent = True
                        self.server.files.archive(token, self.wfile)
            else:
                self._text(404, "Not found")
        except (RecoveryError, ValueError, OSError):
            if sent:
                self.close_connection = True
            else:
                self._page(f"<p>{self._localized('条目无效或已变化，请刷新。','Entry unavailable or changed. Refresh and try again.')}</p><a href='./'>↩</a>", status=409)

    def do_POST(self) -> None:
        """只处理带 CSRF 的确认删除表单，其余方法与内容类型一律拒绝。

        Raises:
            RecoveryError: 请求体长度、字段集合或 CSRF 不合规。
        """
        try:
            if self.path != "/delete" or self.headers.get_content_type() != "application/x-www-form-urlencoded":
                self._text(405, "Only confirmed deletion is allowed")
                return
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= 16_384:
                raise RecoveryError("invalid request")
            fields = parse_qs(self.rfile.read(length).decode("utf-8"), strict_parsing=True, max_num_fields=2)
            if set(fields) != {"id", "csrf"} or any(len(value) != 1 for value in fields.values()):
                raise RecoveryError("invalid request")
            self.server.files.delete(fields["id"][0], fields["csrf"][0])
            self._headers(303, "text/plain", length=0)
            self.send_header("Location", "./")
            self.end_headers()
        except (RecoveryError, ValueError, OSError):
            self._text(409, self._localized("删除未完成或条目已变化，请刷新确认。", "Deletion incomplete or entry changed. Refresh to confirm."))


def main() -> None:
    """启动独立受限恢复页面，配置仅由受信 Agent 注入。

    Raises:
        SystemExit: 端口或恢复配额配置不合规。
        KeyError: 必需的环境变量缺失。
    """
    port = int(os.environ["SM_STORAGE_RECOVERY_PORT"])
    target = int(os.environ["SM_WORKSPACE_RECOVERY_LIMIT_BYTES"])
    if not 1 <= port <= 65535 or not 1 <= target <= 10 * 1024**4:
        raise SystemExit("invalid recovery configuration")
    files = RecoveryFiles(Path("/workspace"))
    logging.basicConfig(level=logging.INFO)
    try:
        with RecoveryServer(port, files, target) as server:
            server.serve_forever()
    finally:
        files.close()


if __name__ == "__main__":
    main()
