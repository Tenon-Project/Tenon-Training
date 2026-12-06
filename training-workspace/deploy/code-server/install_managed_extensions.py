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
    pass


def _https_url(value: object, field: str) -> str:
    if type(value) is not str or len(value) > 2_000:
        raise ExtensionInstallError(f"managed extension {field} is invalid")
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
        raise ExtensionInstallError(f"managed extension {field} is invalid")
    return value


def _entries(raw: str) -> list[dict[str, str]]:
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
    """Verify that every successful code-server install produced a real tree."""
    for entry in entries:
        expected = f"{entry['extension_id']}-{entry['version']}"
        candidates = [item for item in staging.iterdir() if item.name == expected]
        if len(candidates) != 1 or not candidates[0].is_dir() or candidates[0].is_symlink():
            raise ExtensionInstallError("managed extension target is corrupt")
    for item in staging.rglob("*"):
        if item.is_symlink():
            raise ExtensionInstallError("managed extension target contains a symlink")


def _extension_identity(directory: Path) -> str | None:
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
    """Carry forward user-installed extensions while dropping old managed ones.

    The persistent extensions directory is shared by code-server's normal user
    installs and the platform policy.  Replacing it with only the policy target
    would silently delete a user's extensions on every workspace restart.
    """
    if not source.exists():
        return
    for item in source.iterdir():
        if item.name == _RECEIPT_FILENAME or item.is_symlink() or not item.is_dir():
            continue
        identity = _extension_identity(item)
        # An extension without a valid manifest identity is not safe to carry
        # into the new atomic target.  It is either a stale managed directory
        # or corrupted data and must not become an implicit extension source.
        if identity is None or identity in managed_ids:
            continue
        destination = target / item.name
        shutil.copytree(item, destination, symlinks=False)


def _write_receipt(path: Path, value: dict[str, object]) -> None:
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
    """Read the only control-plane receipt format emitted by this installer."""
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
    """Build a complete target in a sibling directory, then switch it back.

    The current directory is moved to a same-filesystem rollback name before
    the verified target is moved into place.  Any failure before the switch
    leaves the old directory untouched; a failed switch restores the old
    directory before propagating the error.
    """
    parent = extensions_dir.parent
    # Runtime deployments may mount only the individual code-server data
    # directories. In that layout the image-owned parent is not writable even
    # though the extensions directory is writable. Keep the atomic sibling
    # switch when possible and use a rollback-protected in-place switch when
    # the mount topology does not allow renaming the directory itself.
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
    raw_manifest = os.environ.get("SM_WORKSPACE_EXTENSION_MANIFEST_JSON")
    # Missing manifest means the current policy is the empty set.  Reconcile
    # it as well so a revoked managed extension is removed on the next start;
    # user-installed extensions are copied forward by _reconcile_target.
    entries = _entries(raw_manifest or "")
    extensions_dir = Path(os.environ.get("SM_CODE_SERVER_EXTENSIONS_DIR", ""))
    if not extensions_dir.is_absolute() or not extensions_dir.is_dir() or not os.access(extensions_dir, os.W_OK):
        raise ExtensionInstallError("managed extension directory is unavailable")
    _reconcile_target(entries, extensions_dir=extensions_dir, code_server="code-server")
    return len(entries)


if __name__ == "__main__":
    install_from_environment()
