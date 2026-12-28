#!/usr/bin/env python3
"""下载并安装已由 Workspace 控制面签名的 VSIX。

该程序只信任启动时生成的短期下载 URL、只读取受管 public key secret，且在
调用 code-server 前先校验完整内容哈希与 Ed25519 detached signature。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4
from zipfile import BadZipFile, ZipFile


_EXTENSION_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}\.[a-z0-9][a-z0-9-]{0,63}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_PUBLIC_KEY_ROOT = Path("/run/secrets/workspace-extension-keys")
_RECEIPT_FILENAME = ".tenon-managed-extensions.json"
_RECEIPT_SCHEMA_VERSION = 1
_MAX_VSIX_MEMBERS = 4096
_MAX_VSIX_UNCOMPRESSED_BYTES = 512 * 1024 * 1024


class ExtensionInstallError(RuntimeError):
    """受管扩展下载、校验或安装环节失败时抛出的错误。"""


def _https_url(value: object, field: str) -> str:
    """校验单个受管扩展 URL 是否为安全的纯 HTTPS 地址。

    Args:
        value: 待校验的原始值，允许为任意类型。
        field: 字段名，仅用于错误信息定位。

    Returns:
        校验通过后的原始 URL 字符串。

    Raises:
        ExtensionInstallError: 值不是字符串、超长，或 scheme/主机/凭据/片段不合规。
    """
    if type(value) is not str or len(value) > 2_000:
        raise ExtensionInstallError(f"managed extension {field} is invalid")
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
        raise ExtensionInstallError(f"managed extension {field} is invalid")
    return value


def _entries(raw: str) -> list[dict[str, str]]:
    """解析并逐条校验控制面下发的受管扩展清单 JSON。

    Args:
        raw: 清单原文，空串表示策略为空集。

    Returns:
        规范化后的条目列表，每项含扩展 ID、版本、哈希、下载地址、签名地址与公钥路径。

    Raises:
        ExtensionInstallError: JSON 非法、条目字段缺失或越界、公钥路径不在受信任目录、清单存在重复扩展。
    """
    if not raw:
        return []
    try:
        values = json.loads(raw)
    except ValueError as error:
        raise ExtensionInstallError("managed extension manifest is invalid") from error
    if not isinstance(values, list) or len(values) > 32:
        raise ExtensionInstallError("managed extension manifest is invalid")
    result: list[dict[str, str]] = []
    for value in values:
        if not isinstance(value, dict) or set(value) - {
            "extension_id", "version", "sha256", "artifact_url", "signature_url", "public_key_path",
            "installation_id", "manifest_revision",
        } or not {
            "extension_id", "version", "sha256", "artifact_url", "signature_url", "public_key_path",
        }.issubset(value):
            raise ExtensionInstallError("managed extension entry is invalid")
        extension_id, version, sha256, public_key_path = (
            value["extension_id"], value["version"], value["sha256"], value["public_key_path"],
        )
        key_path = Path(public_key_path)
        if (
            type(extension_id) is not str
            or _EXTENSION_ID.fullmatch(extension_id) is None
            or type(version) is not str
            or re.fullmatch(r"\d+\.\d+\.\d+", version) is None
            or type(sha256) is not str
            or _SHA256.fullmatch(sha256) is None
            or not key_path.is_absolute()
            or key_path.parent != _PUBLIC_KEY_ROOT
            or key_path.suffix != ".pem"
        ):
            raise ExtensionInstallError("managed extension entry is invalid")
        result.append({
            "extension_id": extension_id,
            "version": version,
            "sha256": sha256,
            "artifact_url": _https_url(value["artifact_url"], "artifact_url"),
            "signature_url": _https_url(value["signature_url"], "signature_url"),
            "public_key_path": str(key_path),
        })
        if "installation_id" in value:
            installation_id = value["installation_id"]
            if type(installation_id) is not str or not 1 <= len(installation_id) <= 160:
                raise ExtensionInstallError("managed extension installation id is invalid")
            result[-1]["installation_id"] = installation_id
        if "manifest_revision" in value:
            revision = value["manifest_revision"]
            if type(revision) is not str or not revision.isdigit():
                raise ExtensionInstallError("managed extension manifest revision is invalid")
            result[-1]["manifest_revision"] = revision
    if len({item["extension_id"] for item in result}) != len(result):
        raise ExtensionInstallError("managed extension manifest has duplicates")
    return result


def _download(url: str, destination: Path, *, maximum_bytes: int = 256 * 1024 * 1024) -> None:
    """按大小上限分块下载受管扩展制品到本地路径。

    Args:
        url: 制品下载地址。
        destination: 落盘目标路径。
        maximum_bytes: 允许下载的最大字节数，超出即中断。

    Raises:
        ExtensionInstallError: 超过大小限制或下载过程发生任何异常。
    """
    request = urllib.request.Request(url, headers={"User-Agent": "Tenon-Workspace"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response, destination.open("wb") as output:
            total = 0
            while True:
                chunk = response.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > maximum_bytes:
                    raise ExtensionInstallError("managed extension artifact exceeds size limit")
                output.write(chunk)
    except ExtensionInstallError:
        raise
    except Exception as error:
        raise ExtensionInstallError("managed extension download failed") from error


def _validate_vsix_archive(artifact: Path) -> None:
    """校验 VSIX 归档的成员数量、路径安全与解压后总大小。

    Args:
        artifact: 已下载的 VSIX 文件路径。

    Raises:
        ExtensionInstallError: 归档无法解析、成员数越界、存在绝对路径/空段/软链接成员，或解压总大小超限。
    """
    try:
        with ZipFile(artifact) as archive:
            members = archive.infolist()
    except (BadZipFile, OSError) as error:
        raise ExtensionInstallError("managed extension VSIX is invalid") from error
    if not 1 <= len(members) <= _MAX_VSIX_MEMBERS:
        raise ExtensionInstallError("managed extension VSIX is invalid")
    expanded = 0
    for member in members:
        name = member.filename
        mode = member.external_attr >> 16
        if (
            not name
            or name.startswith(("/", "\\"))
            or "\\" in name
            or any(part in {"", ".", ".."} for part in name.rstrip("/").split("/"))
            or mode & 0o170000 == 0o120000
            or member.file_size < 0
        ):
            raise ExtensionInstallError("managed extension VSIX is invalid")
        expanded += member.file_size
        if expanded > _MAX_VSIX_UNCOMPRESSED_BYTES:
            raise ExtensionInstallError("managed extension VSIX exceeds size limit")


def _install(entry: dict[str, str], *, extensions_dir: Path, code_server: str) -> None:
    """下载单个扩展制品，校验哈希与 Ed25519 签名后调用 code-server 安装。

    Args:
        entry: 已通过清单校验的单条扩展记录。
        extensions_dir: 安装目标扩展目录，此处传入的是暂存目录。
        code_server: code-server 可执行文件路径。

    Raises:
        ExtensionInstallError: 公钥不可读或权限过宽、哈希不一致、签名校验失败或安装命令失败。
    """
    key_path = Path(entry["public_key_path"])
    if not key_path.is_file() or not os.access(key_path, os.R_OK) or key_path.stat().st_mode & 0o022:
        raise ExtensionInstallError("managed extension public key is unavailable")
    with tempfile.TemporaryDirectory(prefix="sm-managed-extension-") as temporary:
        root = Path(temporary)
        artifact, signature = root / "extension.vsix", root / "extension.vsix.sig"
        _download(entry["artifact_url"], artifact)
        _download(entry["signature_url"], signature, maximum_bytes=64 * 1024)
        digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
        if digest != entry["sha256"]:
            raise ExtensionInstallError("managed extension sha256 differs")
        _validate_vsix_archive(artifact)
        verified = subprocess.run(
            ["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", str(key_path), "-rawin", "-in", str(artifact), "-sigfile", str(signature)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if verified.returncode != 0:
            raise ExtensionInstallError("managed extension signature verification failed")
        installed = subprocess.run(
            [code_server, "--install-extension", str(artifact), "--force", "--extensions-dir", str(extensions_dir)],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if installed.returncode != 0:
            raise ExtensionInstallError("managed extension installation failed")


def _manifest_revision(entries: list[dict[str, str]]) -> int:
    """确定本次应用的清单修订号，并在环境变量与清单声明冲突时报错。

    Args:
        entries: 已通过校验的扩展条目列表。

    Returns:
        非负的清单修订号。

    Raises:
        ExtensionInstallError: 多个条目声明了不同修订号，或修订号无法解析为整数、为负数。
    """
    declared = {entry["manifest_revision"] for entry in entries if "manifest_revision" in entry}
    raw = os.environ.get("SM_WORKSPACE_EXTENSION_MANIFEST_REVISION")
    if raw is None:
        if len(declared) > 1:
            raise ExtensionInstallError("managed extension manifest revisions conflict")
        raw = next(iter(declared), "0")
    elif declared and declared != {raw}:
        raise ExtensionInstallError("managed extension manifest revisions conflict")
    try:
        revision = int(raw)
    except (TypeError, ValueError) as error:
        raise ExtensionInstallError("managed extension manifest revision is invalid") from error
    if revision < 0:
        raise ExtensionInstallError("managed extension manifest revision is invalid")
    return revision


def _receipt(entries: list[dict[str, str]], revision: int) -> dict[str, object]:
    """构造本次安装的控制面回执内容。

    Args:
        entries: 本次成功安装的扩展条目。
        revision: 对应的清单修订号。

    Returns:
        可直接序列化为回执文件的字典，含模式版本、状态、修订号、扩展列表与时间戳。
    """
    installed: list[dict[str, str]] = []
    for entry in sorted(entries, key=lambda item: item["extension_id"]):
        item = {
            "extension_id": entry["extension_id"],
            "version": entry["version"],
            "sha256": entry["sha256"],
        }
        if "installation_id" in entry:
            item["installation_id"] = entry["installation_id"]
        installed.append(item)
    return {
        "schema_version": _RECEIPT_SCHEMA_VERSION,
        "state": "applied",
        "manifest_revision": revision,
        "extensions": installed,
        "applied_at": datetime.now(timezone.utc).isoformat(),
    }


def _validate_staged_target(entries: list[dict[str, str]], staging: Path) -> None:
    """校验暂存目录中每个成功安装的扩展都产出了真实目录树。

    Args:
        entries: 本次安装的扩展条目。
        staging: 暂存目录路径。

    Raises:
        ExtensionInstallError: 期望的「扩展 ID-版本」目录缺失、不唯一、不是目录或为软链接，或树内存在任何软链接。
    """
    for entry in entries:
        expected = f"{entry['extension_id']}-{entry['version']}"
        candidates = [item for item in staging.iterdir() if item.name == expected]
        if len(candidates) != 1 or not candidates[0].is_dir() or candidates[0].is_symlink():
            raise ExtensionInstallError("managed extension target is corrupt")
    for item in staging.rglob("*"):
        if item.is_symlink():
            raise ExtensionInstallError("managed extension target contains a symlink")


def _extension_identity(directory: Path) -> str | None:
    """从扩展目录的 package.json 推导「发布者.名称」形式的扩展身份。

    Args:
        directory: 扩展目录路径。

    Returns:
        合法的扩展身份字符串；清单缺失、格式非法或身份不符合命名规则时返回 None。
    """
    package = directory / "package.json"
    try:
        value = json.loads(package.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    publisher = value.get("publisher")
    name = value.get("name")
    if type(publisher) is not str or type(name) is not str:
        return None
    identity = f"{publisher}.{name}"
    return identity if _EXTENSION_ID.fullmatch(identity) else None


def _copy_user_extensions(source: Path, target: Path, managed_ids: set[str]) -> None:
    """把用户自行安装的扩展搬迁到新的原子目标目录，同时丢弃旧的受管扩展。

    持久化扩展目录由 code-server 的普通用户安装与平台策略共用。若只用策略目标
    整体替换该目录，每次工作区重启都会静默删除用户自己安装的扩展。

    Args:
        source: 现有扩展目录。
        target: 新暂存目录。
        managed_ids: 需要排除的受管扩展身份集合。
    """
    if not source.exists():
        return
    for item in source.iterdir():
        if item.name == _RECEIPT_FILENAME or item.is_symlink() or not item.is_dir():
            continue
        identity = _extension_identity(item)
        # 没有合法清单身份的扩展不能被搬进新的原子目标。它要么是过期的受管
        # 目录，要么是损坏数据，都不能成为隐式的扩展来源。
        if identity is None or identity in managed_ids:
            continue
        destination = target / item.name
        shutil.copytree(item, destination, symlinks=False)


def _write_receipt(path: Path, value: dict[str, object]) -> None:
    """以原子替换方式写入受管扩展回执文件。

    Args:
        path: 回执目标路径，文件名必须是约定的回执名。
        value: 待写入的回执内容。

    Raises:
        ExtensionInstallError: 路径名不符合约定，或临时文件写入/替换失败。
    """
    if path.name != _RECEIPT_FILENAME:
        raise ExtensionInstallError("managed extension receipt path is invalid")
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        temporary.write_text(json.dumps(value, separators=(",", ":"), sort_keys=True), encoding="utf-8")
        temporary.chmod(0o600)
        os.replace(temporary, path)
    except OSError as error:
        raise ExtensionInstallError("managed extension receipt could not be written") from error
    finally:
        temporary.unlink(missing_ok=True)


def read_application_receipt(path: Path) -> dict[str, object]:
    """读取并校验本安装器输出的唯一控制面回执格式。

    Args:
        path: 回执文件路径。

    Returns:
        校验通过的回执字典。

    Raises:
        ExtensionInstallError: 路径名不合规、文件不可读、结构或字段取值不符合回执模式。
    """
    if not isinstance(path, Path) or path.name != _RECEIPT_FILENAME:
        raise ExtensionInstallError("managed extension receipt path is invalid")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ExtensionInstallError("managed extension receipt is invalid") from error
    if (
        not isinstance(value, dict)
        or value.get("schema_version") != _RECEIPT_SCHEMA_VERSION
        or value.get("state") != "applied"
        or type(value.get("manifest_revision")) is not int
        or value["manifest_revision"] < 0
        or not isinstance(value.get("extensions"), list)
        or type(value.get("applied_at")) is not str
    ):
        raise ExtensionInstallError("managed extension receipt is invalid")
    for item in value["extensions"]:
        if not isinstance(item, dict):
            raise ExtensionInstallError("managed extension receipt is invalid")
        required = {"extension_id", "version", "sha256"}
        allowed = required | {"installation_id"}
        if set(item) not in (required, allowed):
            raise ExtensionInstallError("managed extension receipt is invalid")
        if (
            type(item["extension_id"]) is not str or _EXTENSION_ID.fullmatch(item["extension_id"]) is None
            or type(item["version"]) is not str or re.fullmatch(r"\d+\.\d+\.\d+", item["version"]) is None
            or type(item["sha256"]) is not str or _SHA256.fullmatch(item["sha256"]) is None
            or ("installation_id" in item and (type(item["installation_id"]) is not str or not item["installation_id"]))
        ):
            raise ExtensionInstallError("managed extension receipt is invalid")
    return value


def _reconcile_target(entries: list[dict[str, str]], *, extensions_dir: Path, code_server: str) -> dict[str, object]:
    """在相邻目录中构建完整的扩展目标目录，再切换回原位置。

    已验证的目标目录就位前，当前目录会先被移动到同一文件系统内的回滚名。切换
    之前的任何失败都不会触碰旧目录；切换本身失败时先恢复旧目录再向上抛出错误。

    Args:
        entries: 本次策略要求安装的扩展条目。
        extensions_dir: 持久化扩展目录。
        code_server: code-server 可执行文件路径。

    Returns:
        本次成功应用并写入的回执内容。

    Raises:
        ExtensionInstallError: 目标构建、校验、回执写入或目录切换失败。
    """
    parent = extensions_dir.parent
    # 运行时部署可能只挂载 code-server 的各个数据目录。这种布局下镜像所属的父
    # 目录不可写，而扩展目录本身可写。尽量保留原子相邻切换；当挂载拓扑不允许
    # 重命名目录本身时，改用带回滚保护的原地切换。
    atomic_switch = os.access(parent, os.W_OK)
    staging_parent = parent if atomic_switch else extensions_dir
    staging = Path(tempfile.mkdtemp(prefix=f".{extensions_dir.name}.staging-", dir=staging_parent))
    backup_root = parent if atomic_switch else extensions_dir
    backup = backup_root / f".{extensions_dir.name}.rollback-{os.getpid()}-{uuid4().hex}"
    try:
        previous_managed: set[str] = set()
        receipt_path = extensions_dir / _RECEIPT_FILENAME
        if receipt_path.exists():
            try:
                previous = read_application_receipt(receipt_path)
            except ExtensionInstallError:
                previous = {"extensions": []}
            previous_managed = {
                item["extension_id"]
                for item in previous.get("extensions", [])
                if isinstance(item, dict) and isinstance(item.get("extension_id"), str)
            }
        _copy_user_extensions(extensions_dir, staging, previous_managed | {item["extension_id"] for item in entries})
        for entry in entries:
            _install(entry, extensions_dir=staging, code_server=code_server)
        _validate_staged_target(entries, staging)
        receipt = _receipt(entries, _manifest_revision(entries))
        _write_receipt(staging / _RECEIPT_FILENAME, receipt)
        if atomic_switch:
            os.replace(extensions_dir, backup)
            try:
                os.replace(staging, extensions_dir)
            except OSError:
                os.replace(backup, extensions_dir)
                raise
            shutil.rmtree(backup)
        else:
            managed_ids = previous_managed | {item["extension_id"] for item in entries}
            moved_old: list[Path] = []
            moved_new: list[Path] = []
            backup.mkdir(mode=0o700)
            try:
                for item in extensions_dir.iterdir():
                    identity = _extension_identity(item) if item.is_dir() and not item.is_symlink() else None
                    if item.name == _RECEIPT_FILENAME or identity in managed_ids:
                        destination = backup / item.name
                        os.replace(item, destination)
                        moved_old.append(destination)
                for item in staging.iterdir():
                    identity = _extension_identity(item) if item.is_dir() and not item.is_symlink() else None
                    if item.name == _RECEIPT_FILENAME or identity in {entry["extension_id"] for entry in entries}:
                        destination = extensions_dir / item.name
                        os.replace(item, destination)
                        moved_new.append(destination)
            except OSError:
                for item in reversed(moved_new):
                    if item.is_dir() and not item.is_symlink():
                        shutil.rmtree(item, ignore_errors=True)
                    else:
                        item.unlink(missing_ok=True)
                for item in moved_old:
                    os.replace(item, extensions_dir / item.name)
                shutil.rmtree(backup, ignore_errors=True)
                raise
            shutil.rmtree(backup)
            shutil.rmtree(staging)
        return receipt
    except ExtensionInstallError:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        raise
    except OSError as error:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        raise ExtensionInstallError("managed extension target switch failed") from error


def install_from_environment() -> int:
    """从环境变量读取受管扩展策略并对齐扩展目录，返回已安装扩展数量。

    Returns:
        本次策略中扩展条目的数量。

    Raises:
        ExtensionInstallError: 清单非法，或扩展目录不可用。
    """
    raw_manifest = os.environ.get("SM_WORKSPACE_EXTENSION_MANIFEST_JSON")
    # 清单缺失意味着当前策略是空集。同样要对齐一次，这样被撤销的受管扩展会在
    # 下次启动时被移除；用户自行安装的扩展由 _reconcile_target 搬迁保留。
    entries = _entries(raw_manifest or "")
    extensions_dir = Path(os.environ.get("SM_CODE_SERVER_EXTENSIONS_DIR", ""))
    if not extensions_dir.is_absolute() or not extensions_dir.is_dir() or not os.access(extensions_dir, os.W_OK):
        raise ExtensionInstallError("managed extension directory is unavailable")
    _reconcile_target(entries, extensions_dir=extensions_dir, code_server="code-server")
    return len(entries)


if __name__ == "__main__":
    install_from_environment()
