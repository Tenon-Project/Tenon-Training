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
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PublicKey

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
    """把 minio-object 引用解析为对象存储内的键路径。

    Args:
        value: 待解析的对象引用字符串。
        field: 出错的引用字段名，用于错误信息定位。

    Returns:
        解码后的对象键路径。

    Raises:
        WorkspaceValidationError: 引用非字符串、协议或宿主不符、含查询串或片段、
            路径为空或含 . 与 .. 路径段时抛出。
    """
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
    """把签名公钥引用解析为密钥命名空间与键名。

    Args:
        value: 形如 plugin-secret://training-workspace/extension-signing/<key> 的引用。

    Returns:
        (命名空间, 键名) 二元组。

    Raises:
        WorkspaceValidationError: 引用形状不符或含路径穿越片段时抛出。
    """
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
    """校验读取到的字节内容非空且不超过上限。

    Args:
        value: 读取到的内容。
        maximum: 允许的最大字节数。
        label: 内容用途标签，用于错误信息定位。

    Returns:
        校验通过的字节内容。

    Raises:
        WorkspaceProtocolError: 内容类型不是 bytes 或长度越界时抛出。
    """
    if type(value) is not bytes or not 1 <= len(value) <= maximum:
        raise WorkspaceProtocolError(f"workspace extension {label} is invalid")
    return value


def _verify_mldsa87(public_key: object, artifact: bytes, signature: bytes) -> None:
    """用 ML-DSA-87 公钥校验制品签名。

    Args:
        public_key: PEM 编码的公钥文本。
        artifact: 被签名的制品字节内容。
        signature: 待校验的签名字节。

    Raises:
        WorkspaceProtocolError: 公钥缺失、无法解析、算法不是 ML-DSA-87 或签名
            校验失败时抛出。
    """
    if type(public_key) is not str or not public_key:
        raise WorkspaceProtocolError("workspace extension signing key is unavailable")
    try:
        loaded = serialization.load_pem_public_key(public_key.encode("utf-8"))
    except (TypeError, ValueError) as error:
        raise WorkspaceProtocolError("workspace extension signing key is invalid") from error
    if not isinstance(loaded, MLDSA87PublicKey):
        raise WorkspaceProtocolError("workspace extension signing key must be ML-DSA-87")
    try:
        loaded.verify(signature, artifact)
    except InvalidSignature as error:
        raise WorkspaceProtocolError("workspace extension signature is invalid") from error


def _validate_vsix_archive(artifact: bytes) -> None:
    """在暂存前拒绝路径穿越、符号链接与解压炸弹式的 VSIX 归档。

    Args:
        artifact: VSIX 归档字节内容。

    Raises:
        WorkspaceProtocolError: 归档无法解析、成员数越界、成员名含绝对路径或
            穿越片段、成员是符号链接、解压后总大小超限时抛出。
    """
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
        """注入仓储与 SDK Port 依赖。

        Args:
            repository: 扩展策略、安装与来源的仓储适配器。
            read: 读取暂存来源对象的 Port 函数。
            write: 写入插件私有暂存区的 Port 函数。
            resolve_secret: 按命名空间与键名解析密钥明文的函数。
            now: 返回当前时间的可调用对象，默认取 UTC 当前时间。
        """
        self.__repository = repository
        self.__read = read
        self.__write = write
        self.__resolve_secret = resolve_secret
        self.__now = now

    @staticmethod
    def __policy_entries(policy: Mapping[str, object]) -> tuple[tuple[dict[str, object], str], ...]:
        """展开策略中的扩展条目并归并为按 ID 排序的唯一集合。

        Args:
            policy: 扩展策略记录，extensions_json 可为列表或按模式分组的映射。

        Returns:
            (描述符, 模式) 元组构成的有序元组；同一扩展 ID 重复时保留优先级更高的模式。

        Raises:
            WorkspaceProtocolError: 策略结构、条目或模式非法时抛出。
            WorkspaceConflictError: 同一扩展 ID 出现互相矛盾的描述符时抛出。
        """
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
        """判断两个描述符是否指向同一个扩展制品。"""
        return all(left.get(key) == right.get(key) for key in (
            "extension_id", "version", "sha256", "artifact_ref", "signature_ref",
        ))

    def __policy_for_installation(self, installation: Mapping[str, object]) -> tuple[dict[str, object], str] | None:
        """查找覆盖某安装记录的策略条目。

        项目级策略优先，缺失时回落到全局策略。

        Args:
            installation: 扩展安装记录。

        Returns:
            命中的 (描述符, 模式)；无匹配时返回 None。
        """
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
        """按版本锁把安装记录标记为失败并记录错误码。"""
        self.__repository.update_installation(
            str(installation["id"]),
            state="failed", error_code=error_code, applied_at=None,
            expected_version=int(installation["version_lock"]),
        )

    def reconcile(self, payload: object) -> dict[str, object]:
        """按载荷类型分派对账：应用回执、暂存整份策略或处理单条安装。

        Args:
            payload: 载荷映射，必须恰好含 receipt、policy_id 或 installation_id
                之一。

        Returns:
            对应分支的结果字典，含状态与数量信息。

        Raises:
            WorkspaceValidationError: 载荷形状或标识非法、策略或安装不可用、
                安装被策略拒绝时抛出。
            WorkspaceProtocolError: 安装被策略拒绝时的协议层错误。
        """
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
        """应用安装器回执，但不采信回执自带的时间戳。

        安装器在目标目录完成原子切换后写入这一固定形状的回执。所有行在首次
        更新前都会被校验；重放已应用过的回执不产生副作用。

        Args:
            payload: 安装器回执，字段集合固定为 schema_version、state、
                manifest_revision、applied_at、extensions。
            workspace_id: 可选的目标工作区标识；给定时要求安装记录与之匹配。

        Returns:
            含 state、manifest_revision 与 installations 计数的字典。

        Raises:
            WorkspaceValidationError: 回执形状或条目字段非法时抛出。
            WorkspaceConflictError: 回执与安装记录不匹配、工作区不同、清单版本
                已过期或安装不处于待重启状态时抛出。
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
        """校验扩展制品的摘要与签名，并复制到插件私有暂存区。

        Args:
            value: 扩展制品描述符。

        Raises:
            WorkspaceValidationError: 制品来源不可用时抛出。
            WorkspaceProtocolError: 摘要不匹配或签名校验失败时抛出。
        """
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
        _verify_mldsa87(self.__resolve_secret(namespace, key), artifact, signature)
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
