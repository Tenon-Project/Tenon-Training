"""Workspace Git HTTPS 凭据的最小共享协议；不依赖宿主或插件框架。"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlsplit

USERNAME = "tenon-ws"
TTL_SECONDS = 120
_TOKEN_RE = re.compile(r"tenon-git-v1\.([0-9a-f]{64})\.([0-9]{1,12})\.([0-9a-f]{64})\Z")
_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._~-]{0,250}\Z")
_HOST = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?\Z")
_OID = re.compile(r"[0-9a-f]{64}\Z")
_LOCK_ID = re.compile(r"[1-9][0-9]{0,18}\Z")
_LOCK_UNLOCK = re.compile(r"locks/([1-9][0-9]{0,18})/unlock\Z")


def _lock_id(value: str) -> bool:
    """校验 LFS 锁 ID 是正整数字符串且落在有符号 64 位范围内。"""
    return bool(_LOCK_ID.fullmatch(value)) and int(value) < 2**63


def _lock_query(query: str) -> bool:
    """校验 Gitea 仓库级锁列表的过滤参数，但不改动其原生取值。"""
    if not query:
        return True
    if re.search(r"%(?![0-9a-fA-F]{2})", query) or ";" in query:
        return False
    try:
        fields = parse_qsl(query, keep_blank_values=True, strict_parsing=True,
                           encoding="utf-8", errors="strict", max_num_fields=5)
    except (ValueError, UnicodeError):
        return False
    keys = set()
    for key, value in fields:
        if key in keys or key not in {"id", "path", "cursor", "limit", "refspec"}:
            return False
        keys.add(key)
        if any(ord(c) < 32 or ord(c) == 127 for c in value):
            return False
        if key == "id" and value and not _lock_id(value):
            return False
        if key in {"cursor", "limit"} and value and not (
            re.fullmatch(r"(?:0|[1-9][0-9]{0,9})", value)
            and int(value) <= (1000 if key == "limit" else 2**31 - 1)
        ):
            return False
    return True


class GitCredentialExpired(ValueError):
    """客户端可以通过重新查询 helper 续期的短证过期。"""


@dataclass(frozen=True, slots=True)
class GitTarget:
    """经过校验的 HTTPS Git 仓库身份。"""

    # 仓库主机的权威部分，含显式端口。
    authority: str
    # 仓库路径，以 / 结尾于 .git。
    path: str


@dataclass(frozen=True, slots=True)
class GitOperation:
    """请求指向的仓库与最低权限。"""

    # 请求指向的仓库身份。
    target: GitTarget
    # 本次请求所需的最低权限范围，如 git:read 或 git:write。
    scope: str


def _authority(value: str) -> str:
    """保留精确端口，禁止 URL 用户信息及歧义主机。"""
    if not value or value != value.lower() or any(c.isspace() for c in value):
        raise ValueError("Git authority is invalid")
    parsed = urlsplit(f"https://{value}")
    host = parsed.hostname
    if (
        host is None or ".." in host or parsed.username is not None
        or parsed.password is not None or parsed.path or parsed.query or parsed.fragment
    ):
        raise ValueError("Git authority is invalid")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if not _HOST.fullmatch(host):
            raise ValueError("Git authority is invalid") from None
        canonical_host = host
    else:
        canonical_host = f"[{address}]" if address.version == 6 else str(address)
    port = parsed.port
    canonical = canonical_host if port is None else f"{canonical_host}:{port}"
    if value != canonical or port == 0:
        raise ValueError("Git authority is invalid")
    return canonical


def _path(value: str) -> str:
    """拒绝编码、斜杠折叠、相对路径及未规范化的仓库名称。"""
    if not value.startswith("/") or len(value) > 1000:
        raise ValueError("Git repository path is invalid")
    segments = value[1:].split("/")
    if len(segments) < 2 or not segments[-1].endswith(".git"):
        raise ValueError("Git repository path is invalid")
    if any(not _SEGMENT.fullmatch(segment) or segment in {".", ".."} for segment in segments):
        raise ValueError("Git repository path is invalid")
    return value


def clone_target(url: str) -> GitTarget:
    """将 SCM HTTPS clone URL 转换为不可歧义的仓库标识。"""
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.query or parsed.fragment:
        raise ValueError("Git HTTPS URL is invalid")
    return GitTarget(_authority(parsed.netloc), _path(parsed.path))


def git_operation(authority: str, uri: str, method: str, *, lfs_metadata_operation: str | None = None) -> GitOperation:
    """仅接受准确 Git/LFS 路径；批处理操作必须由已验证 JSON 明确提供。"""
    if len(uri) > 2048 or any(c.isspace() for c in uri) or "#" in uri:
        raise ValueError("Git request URI is invalid")
    path, _, query = uri.partition("?")
    base, marker, remainder = path.rpartition(".git/")
    if not marker:
        raise ValueError("Git request is invalid")
    target = GitTarget(_authority(authority), _path(base + ".git"))
    if method in {"GET", "HEAD"} and remainder == "info/refs":
        if query == "service=git-upload-pack":
            return GitOperation(target, "git:read")
        if query == "service=git-receive-pack":
            return GitOperation(target, "git:write")
    if not query and method == "POST":
        if remainder == "git-upload-pack":
            return GitOperation(target, "git:read")
        if remainder == "git-receive-pack":
            return GitOperation(target, "git:write")
    if remainder == "info/lfs/locks" and method == "GET" and _lock_query(query):
        return GitOperation(target, "git:read")
    if not query and remainder.startswith("info/lfs/"):
        suffix = remainder.removeprefix("info/lfs/")
        unlock = _LOCK_UNLOCK.fullmatch(suffix)
        if method == "POST" and (suffix in {"locks", "locks/verify"} or (unlock and _lock_id(unlock[1]))):
            return GitOperation(target, "git:write")
        if method == "POST" and suffix == "objects/batch" and lfs_metadata_operation in {"download", "upload"}:
            return GitOperation(target, "git:read" if lfs_metadata_operation == "download" else "git:write")
        if method == "POST" and suffix == "verify" and lfs_metadata_operation == "verify":
            return GitOperation(target, "git:write")
        parts = suffix.split("/")
        if len(parts) == 2 and parts[0] == "objects" and _OID.fullmatch(parts[1]) and method in {"GET", "HEAD"}:
            return GitOperation(target, "git:read")
        if (len(parts) == 3 and parts[0] == "objects" and _OID.fullmatch(parts[1])
                and re.fullmatch(r"(?:0|[1-9][0-9]{0,18})", parts[2]) and int(parts[2]) < 2**63 and method == "PUT"):
            return GitOperation(target, "git:write")
    raise ValueError("Git operation is invalid")


def _proof_input(target: GitTarget, digest: str, expiry: int) -> bytes:
    """构造凭据签名的待签输入，用 NUL 分隔防止字段拼接歧义。"""
    return f"tenon-git-v1\0{digest}\0{expiry}\0{target.authority}\0{target.path}".encode("ascii")


def issue_token(capability: str, target: GitTarget, now: int) -> str:
    """按操作派生短期仓库凭据，不将运行时 capability 发送给 Git 服务。"""
    if not 43 <= len(capability) <= 256 or any(c.isspace() for c in capability):
        raise ValueError("Workspace capability is invalid")
    digest = hashlib.sha256(capability.encode("utf-8")).hexdigest()
    expiry = now + TTL_SECONDS
    signature = hmac.new(capability.encode("utf-8"), _proof_input(target, digest, expiry), hashlib.sha256).hexdigest()
    return f"tenon-git-v1.{digest}.{expiry}.{signature}"


def token_digest(token: str, now: int) -> str:
    """认证前检查固定格式与期限，返回不可作为 bearer 使用的 capability hash。"""
    match = _TOKEN_RE.fullmatch(token)
    if match is None:
        raise ValueError("Workspace Git credential is invalid")
    digest, raw_expiry, _ = match.groups()
    expiry = int(raw_expiry)
    if raw_expiry != str(expiry) or expiry > now + TTL_SECONDS:
        raise ValueError("Workspace Git credential expiry is invalid")
    if expiry <= now:
        raise GitCredentialExpired("Workspace Git credential expired")
    return digest


def verify_token(token: str, capability: str, target: GitTarget, now: int) -> None:
    """将签名绑定至真实仓库、capability 和有效期。"""
    digest = token_digest(token, now)
    if not hmac.compare_digest(hashlib.sha256(capability.encode("utf-8")).hexdigest(), digest):
        raise ValueError("Workspace Git credential is invalid")
    match = _TOKEN_RE.fullmatch(token)
    if match is None:
        raise ValueError("Workspace Git credential is invalid")
    _, raw_expiry, signature = match.groups()
    expected = hmac.new(capability.encode("utf-8"), _proof_input(target, digest, int(raw_expiry)), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        raise ValueError("Workspace Git credential is invalid")


def credential_fields(lines: list[str], remote: str) -> GitTarget | None:
    """仅对启动时注入的同一 SCM origin 和项目路径派生凭据。

    Args:
        lines: Git credential 协议的输入行，遇空行或协议结束即停止。
        remote: 仓库的 HTTPS remote 地址，用于比对权威部分与项目路径。

    Returns:
        匹配同一 origin 与项目路径时返回凭据指向的仓库身份；
        协议、主机、路径或用户名不匹配时返回 None。

    Raises:
        ValueError: 主机或仓库路径形态非法时抛出。
    """
    fields: dict[str, str] = {}
    for line in lines:
        if not line:
            break
        key, sep, value = line.partition("=")
        if not sep:
            return None
        # Git credential 协议带有多种取值的 challenge/capability 元数据
        # （wwwauth[]、capability[]、state[]）。它们不影响四个安全相关字段，
        # 也不能因此拒绝普通的 Git clone。
        if key not in {"protocol", "host", "path", "username"}:
            continue
        if key in fields:
            return None
        fields[key] = value
    if fields.get("protocol") != "https" or fields.get("username") not in {None, "", USERNAME}:
        return None
    primary = clone_target(remote)
    authority = _authority(fields.get("host", ""))
    raw_path = fields.get("path", "")
    if raw_path.startswith("//"):
        return None
    path = "/" + raw_path.removeprefix("/")
    # Git clone/fetch 可能以规范化基址加单个结尾斜杠的形式查询凭据。
    # 除这一处外不对任何其它分隔符或路径做规范化。
    if path.endswith(".git/"):
        path = path[:-1]
    lfs_path, marker, suffix = path.partition(".git/info/lfs")
    if marker:
        if suffix == "/":
            suffix = ""
        if suffix:
            if not suffix.startswith("/"):
                return None
            unlock = _LOCK_UNLOCK.fullmatch(suffix.removeprefix("/"))
            if suffix not in {"/locks", "/locks/verify"} and not (unlock and _lock_id(unlock[1])) and not re.fullmatch(r"/(?:objects/batch|verify|objects/[0-9a-f]{64}(?:/(?:0|[1-9][0-9]{0,18}))?)", suffix):
                return None
        path = lfs_path + ".git"
    candidate = GitTarget(authority, _path(path))
    if candidate.authority != primary.authority or candidate.path.rsplit("/", 1)[0] != primary.path.rsplit("/", 1)[0]:
        return None
    return candidate


