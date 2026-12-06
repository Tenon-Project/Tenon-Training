"""在 Runtime 外验证并暂存受管 VSIX 制品。

Worker 只接受策略或安装记录 ID；浏览器、Workspace 容器都不能向这里传 URL、
签名或公钥。成功后对象被复制到插件私有、内容寻址的暂存区，Runtime 仅允许
领取该暂存区的短期下载 URL。
"""
from __future__ import annotations

from hashlib import sha256
from io import BytesIO
from datetime import datetime, timezone
from typing import Mapping
from urllib.parse import unquote, urlsplit
from zipfile import BadZipFile, ZipFile

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from ..exceptions import (
    WorkspaceConflictError,
    WorkspaceProtocolError,
    WorkspaceValidationError,
)
from .inference_contract import parse_extension_artifact


_MAX_ARTIFACT_BYTES = 256 * 1024 * 1024
_MAX_SIGNATURE_BYTES = 64 * 1024
_MAX_VSIX_MEMBERS = 4096
_MAX_VSIX_UNCOMPRESSED_BYTES = 512 * 1024 * 1024
_POLICY_MODES = frozenset({"default", "allow", "deny"})


def _object_key(value: object, *, field: str) -> str:
    if type(value) is not str:
        raise WorkspaceValidationError(f"{field} is invalid")
    parsed = urlsplit(value)
    parts = tuple(unquote(item) for item in parsed.path.split("/") if item)
    if (
        parsed.scheme != "minio-object"
        or parsed.netloc != "training-workspace"
        or parsed.query
        or parsed.fragment
        or not parts
        or any(item in {".", ".."} for item in parts)
    ):
        raise WorkspaceValidationError(f"{field} is invalid")
    return "/".join(parts)


def _secret_lookup(value: object) -> tuple[str, str]:
    if type(value) is not str:
        raise WorkspaceValidationError("extension public key reference is invalid")
    parsed = urlsplit(value)
    parts = tuple(unquote(item) for item in parsed.path.split("/") if item)
    if (
        parsed.scheme != "plugin-secret"
        or parsed.netloc != "training-workspace"
        or len(parts) != 2
        or parts[0] != "extension-signing"
        or any(item in {".", ".."} for item in parts)
    ):
        raise WorkspaceValidationError("extension public key reference is invalid")
    return parts


def _bytes(value: object, *, maximum: int, label: str) -> bytes:
    if type(value) is not bytes or not 1 <= len(value) <= maximum:
        raise WorkspaceProtocolError(f"workspace extension {label} is invalid")
    return value


def _verify_ed25519(public_key: object, artifact: bytes, signature: bytes) -> None:
    if type(public_key) is not str or not public_key:
        raise WorkspaceProtocolError("workspace extension signing key is unavailable")
    try:
        loaded = serialization.load_pem_public_key(public_key.encode("utf-8"))
    except (TypeError, ValueError) as error:
        raise WorkspaceProtocolError("workspace extension signing key is invalid") from error
    if not isinstance(loaded, Ed25519PublicKey):
        raise WorkspaceProtocolError("workspace extension signing key must be Ed25519")
    try:
        loaded.verify(signature, artifact)
    except InvalidSignature as error:
        raise WorkspaceProtocolError("workspace extension signature is invalid") from error


def _validate_vsix_archive(artifact: bytes) -> None:
    """Reject archive traversal, symlinks and decompression bombs before staging."""
    try:
        with ZipFile(BytesIO(artifact)) as archive:
            members = archive.infolist()
    except BadZipFile as error:
        raise WorkspaceProtocolError("workspace extension VSIX is invalid") from error
    if not 1 <= len(members) <= _MAX_VSIX_MEMBERS:
        raise WorkspaceProtocolError("workspace extension VSIX is invalid")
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
            raise WorkspaceProtocolError("workspace extension VSIX is invalid")
        expanded += member.file_size
        if expanded > _MAX_VSIX_UNCOMPRESSED_BYTES:
            raise WorkspaceProtocolError("workspace extension VSIX exceeds size limit")


class WorkspaceExtensionReconcileService:
    """Worker 适配器；所有 I/O 均通过插件 SDK Port。"""

    __slots__ = ("__repository", "__read", "__write", "__resolve_secret", "__now")

    def __init__(self, repository, *, read, write, resolve_secret, now=lambda: datetime.now(timezone.utc)) -> None:
        self.__repository = repository
        self.__read = read
        self.__write = write
        self.__resolve_secret = resolve_secret
        self.__now = now

    @staticmethod
    def __policy_entries(policy: Mapping[str, object]) -> tuple[tuple[dict[str, object], str], ...]:
        raw = policy.get("extensions_json")
        grouped: list[tuple[object, object]] = []
        if isinstance(raw, list):
            grouped = [(item, None) for item in raw]
        elif isinstance(raw, Mapping):
            for mode in ("default", "allow", "deny"):
                values = raw.get(mode, [])
                if not isinstance(values, list):
                    raise WorkspaceProtocolError("workspace extension policy is invalid")
                grouped.extend((item, mode) for item in values)
        else:
            raise WorkspaceProtocolError("workspace extension policy is invalid")
        normalized: dict[str, tuple[dict[str, object], str]] = {}
        priority = {"default": 1, "allow": 2, "deny": 3}
        for value, grouped_mode in grouped:
            if not isinstance(value, Mapping):
                raise WorkspaceProtocolError("workspace extension policy is invalid")
            descriptor = dict(value)
            mode = descriptor.get("mode", descriptor.get("policy", grouped_mode or "default"))
            if type(mode) is not str or mode not in _POLICY_MODES:
                raise WorkspaceProtocolError("workspace extension policy mode is invalid")
            descriptor.pop("mode", None)
            descriptor.pop("policy", None)
            try:
                parse_extension_artifact(descriptor)
            except ValueError as error:
                raise WorkspaceProtocolError("workspace extension policy is invalid") from error
            extension_id = str(descriptor["extension_id"])
            previous = normalized.get(extension_id)
            if previous is not None:
                old_descriptor, old_mode = previous
                if not WorkspaceExtensionReconcileService.__same_artifact(old_descriptor, descriptor):
                    raise WorkspaceConflictError("workspace extension policy conflicts with itself")
                if priority[mode] <= priority[old_mode]:
                    continue
            normalized[extension_id] = (descriptor, mode)
        return tuple(normalized[key] for key in sorted(normalized))

    @staticmethod
    def __same_artifact(left: Mapping[str, object], right: Mapping[str, object]) -> bool:
        return all(left.get(key) == right.get(key) for key in (
            "extension_id", "version", "sha256", "artifact_ref", "signature_ref",
        ))

    def __policy_for_installation(self, installation: Mapping[str, object]) -> tuple[dict[str, object], str] | None:
        policies = self.__repository.list_policies()
        project_id = installation.get("project_id")
        project_policies = [
            policy for policy in policies
            if isinstance(policy, Mapping) and policy.get("state") == "active"
            and policy.get("project_id") == project_id
        ]
        candidates = project_policies or [
            policy for policy in policies
            if isinstance(policy, Mapping) and policy.get("state") == "active"
            and policy.get("project_id") is None
        ]
        for policy in candidates:
            for descriptor, mode in self.__policy_entries(policy):
                if descriptor.get("extension_id") == installation.get("extension_id") and self.__same_artifact(descriptor, installation):
                    return descriptor, mode
        return None

    def __mark_failed(self, installation: Mapping[str, object], error_code: str) -> None:
        self.__repository.update_installation(
            str(installation["id"]),
            state="failed", error_code=error_code, applied_at=None,
            expected_version=int(installation["version_lock"]),
        )

    def reconcile(self, payload: object) -> dict[str, object]:
        if not isinstance(payload, Mapping) or len(payload) != 1:
            raise WorkspaceValidationError("workspace extension reconcile payload is invalid")
        if "receipt" in payload:
            return self.apply_receipt(payload["receipt"])
        if "policy_id" in payload:
            policy_id = payload["policy_id"]
            if type(policy_id) is not str:
                raise WorkspaceValidationError("workspace extension policy id is invalid")
            policy = self.__repository.get_policy(policy_id)
            if policy is None or policy.get("state") != "active":
                raise WorkspaceValidationError("workspace extension policy is unavailable")
            policy_entries = self.__policy_entries(policy)
            for descriptor, _mode in policy_entries:
                self.__stage(descriptor)
            return {"policy_id": policy_id, "state": "verified", "extensions": len(policy_entries)}
        if "installation_id" in payload:
            installation_id = payload["installation_id"]
            if type(installation_id) is not str:
                raise WorkspaceValidationError("workspace extension installation id is invalid")
            installation = self.__repository.get_installation(installation_id)
            if installation is None:
                raise WorkspaceValidationError("workspace extension installation is unavailable")
            policy_entry = self.__policy_for_installation(installation)
            if policy_entry is None or policy_entry[1] == "deny":
                self.__mark_failed(installation, "policy_denied")
                raise WorkspaceProtocolError("workspace extension installation is denied by policy")
            descriptor = policy_entry[0]
            try:
                self.__stage(descriptor)
            except Exception:
                self.__mark_failed(installation, "verification_failed")
                raise
            updated = self.__repository.update_installation(
                installation_id,
                state="pending_restart",
                error_code="",
                applied_at=None,
                expected_version=int(installation["version_lock"]),
            )
            return {"installation_id": installation_id, "state": updated["state"]}
        raise WorkspaceValidationError("workspace extension reconcile payload is invalid")

    def apply_receipt(self, payload: object, *, workspace_id: str | None = None) -> dict[str, object]:
        """Apply the installer receipt without trusting its timestamp.

        The installer writes this exact shape after the target directory has
        been atomically switched.  All rows are validated before the first
        update; replaying an already-applied receipt is side-effect free.
        """
        if not isinstance(payload, Mapping) or set(payload) != {
            "schema_version", "state", "manifest_revision", "applied_at", "extensions",
        }:
            raise WorkspaceValidationError("workspace extension application receipt is invalid")
        if (
            payload.get("schema_version") != 1 or payload.get("state") != "applied"
            or type(payload.get("manifest_revision")) is not int
            or payload["manifest_revision"] < 0
            or type(payload.get("applied_at")) is not str
            or not isinstance(payload.get("extensions"), list)
            or len(payload["extensions"]) > 32
        ):
            raise WorkspaceValidationError("workspace extension application receipt is invalid")
        rows: list[tuple[Mapping[str, object], Mapping[str, object]]] = []
        installation_ids: set[str] = set()
        for item in payload["extensions"]:
            if not isinstance(item, Mapping):
                raise WorkspaceValidationError("workspace extension application receipt is invalid")
            required = {"extension_id", "version", "sha256"}
            allowed = required | {"installation_id"}
            if set(item) not in (required, allowed):
                raise WorkspaceValidationError("workspace extension application receipt is invalid")
            installation_id = item.get("installation_id")
            if installation_id is None:
                continue
            if type(installation_id) is not str or not installation_id or installation_id in installation_ids:
                raise WorkspaceValidationError("workspace extension application receipt is invalid")
            installation_ids.add(installation_id)
            installation = self.__repository.get_installation(installation_id)
            if installation is None or any(
                item.get(key) != installation.get(key)
                for key in ("extension_id", "version", "sha256")
            ):
                raise WorkspaceConflictError("workspace extension application receipt does not match installation")
            if workspace_id is not None and installation.get("workspace_id") != workspace_id:
                raise WorkspaceConflictError("workspace extension application receipt workspace differs")
            policy_revision = installation.get("policy_revision")
            if type(policy_revision) is int and policy_revision != payload["manifest_revision"]:
                raise WorkspaceConflictError("workspace extension application receipt is stale")
            if installation.get("state") not in {"pending_restart", "applied"}:
                raise WorkspaceConflictError("workspace extension installation is not pending")
            rows.append((item, installation))
        for _item, installation in rows:
            if installation.get("state") == "applied":
                continue
            self.__repository.update_installation(
                str(installation["id"]), state="applied", error_code="",
                applied_at=self.__now(), expected_version=int(installation["version_lock"]),
            )
        return {
            "state": "applied", "manifest_revision": payload["manifest_revision"],
            "installations": len(rows),
        }

    def __stage(self, value: object) -> None:
        spec = parse_extension_artifact(value)
        sources = self.__repository.list_sources(active_only=True)
        source = next(
            (
                item for item in sources
                if spec.artifact_ref.startswith(str(item.get("artifact_prefix", "")).rstrip("/") + "/")
                and spec.signature_ref.startswith(str(item.get("artifact_prefix", "")).rstrip("/") + "/")
            ),
            None,
        )
        if source is None:
            raise WorkspaceValidationError("workspace extension source is unavailable")
        artifact = _bytes(self.__read(_object_key(spec.artifact_ref, field="artifact_ref"), max_bytes=_MAX_ARTIFACT_BYTES), maximum=_MAX_ARTIFACT_BYTES, label="artifact")
        signature = _bytes(self.__read(_object_key(spec.signature_ref, field="signature_ref"), max_bytes=_MAX_SIGNATURE_BYTES), maximum=_MAX_SIGNATURE_BYTES, label="signature")
        if sha256(artifact).hexdigest() != spec.sha256:
            raise WorkspaceProtocolError("workspace extension digest is invalid")
        namespace, key = _secret_lookup(source.get("public_key_ref"))
        _verify_ed25519(self.__resolve_secret(namespace, key), artifact, signature)
        _validate_vsix_archive(artifact)
        source_name = str(source["name"])
        self.__write(
            f"managed-extensions/{source_name}/{spec.sha256}.vsix",
            artifact,
            content_type="application/vsix",
        )
        self.__write(
            f"managed-extensions/{source_name}/{spec.sha256}.sig",
            signature,
            content_type="application/octet-stream",
        )


__all__ = ("WorkspaceExtensionReconcileService",)
