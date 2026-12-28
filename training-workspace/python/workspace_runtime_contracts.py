"""Training Workspace 插件的中性 Runtime 契约适配层：把通用 Runtime DTO 翻译为 Workspace 领域状态。"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import uuid
from dataclasses import dataclass
from collections.abc import Mapping
from urllib.parse import urlsplit

from src.apps.core.runtime_control.contracts import (
    ContractValidationError,
    MAX_PLUGIN_ENVIRONMENT_TOTAL_BYTES,
    MAX_PLUGIN_ENVIRONMENT_VALUE_BYTES,
    RuntimeHostCapability,
    RuntimeLease as HostRuntimeLease,
    RuntimeSpec as HostRuntimeSpec,
    parse_runtime_host_capability,
    parse_runtime_lease,
    parse_runtime_spec as parse_host_runtime_spec,
    parse_runtime_start_command as parse_host_runtime_start_command,
    parse_runtime_stop_command as parse_host_runtime_stop_command,
    parse_runtime_stop_notice_command as parse_host_runtime_stop_notice_command,
)
from src.apps.core.runtime_control.reconcile_contracts import (
    RuntimeEnsureAbsentCommand as HostRuntimeEnsureAbsentCommand,
    parse_runtime_ensure_absent_command as parse_host_runtime_ensure_absent_command,
)
from src.apps.core.runtime_control.volume_contracts import (
    RuntimeRecoveryCreateCommand as HostRuntimeRecoveryCreateCommand,
    RuntimeRecoveryDeleteCommand as HostRuntimeRecoveryDeleteCommand,
    RuntimeRecoveryRestoreCommand as HostRuntimeRecoveryRestoreCommand,
    RuntimeVolumeDeleteCommand as HostRuntimeVolumeDeleteCommand,
    RuntimeVolumeMigrateCommand as HostRuntimeVolumeMigrateCommand,
    parse_runtime_volume_command as parse_host_runtime_volume_command,
)


def _to_host_identity(value: object) -> object:
    """在宿主边界把插件自有的 Workspace 标识翻译为中性宿主标识。"""
    if not isinstance(value, Mapping):
        return value
    result = dict(value)
    if "workspace_id" in result:
        if "resource_id" in result:
            raise ContractValidationError("duplicate Workspace resource identity")
        result["resource_id"] = result.pop("workspace_id")
    for field in ("volume_ref", "recovery_ref"):
        reference = result.get(field)
        if isinstance(reference, str):
            result[field] = reference.replace(
                "workspace-volume://",
                "resource-volume://",
            ).replace(
                "workspace-recovery://",
                "resource-recovery://",
            )
    secret_ref = result.get("secret_ref")
    if isinstance(secret_ref, str) and secret_ref.startswith("workspace-secret://"):
        result["secret_ref"] = secret_ref.replace(
            "workspace-secret://",
            "plugin-secret://training-workspace/",
            1,
        )
    for field, nested in tuple(result.items()):
        if isinstance(nested, Mapping):
            result[field] = _to_host_identity(nested)
        elif isinstance(nested, (list, tuple)):
            result[field] = [
                _to_host_identity(item) if isinstance(item, Mapping) else item
                for item in nested
            ]
    return result


def to_host_runtime_identity(value: object) -> object:
    """向插件测试暴露 Workspace→宿主标识翻译能力。"""
    return _to_host_identity(value)


@dataclass(frozen=True)
class RuntimeSpec:
    """Workspace 运行时规格：宿主 RuntimeSpec 的插件侧冻结视图。"""

    schema_version: int
    workspace_id: str
    owner_user_id: int
    project_id: str
    image_digest: str
    resources: object
    volume: object
    io: object
    network: object
    secret_files: tuple[object, ...]
    environment: tuple[tuple[str, str], ...]
    plugin_environment: tuple[tuple[str, str], ...]
    container_port: int
    base_path: str
    image_pull_policy: str

    @classmethod
    def from_host(cls, value: HostRuntimeSpec) -> "RuntimeSpec":
        """从宿主 RuntimeSpec 构造插件视图，并校验受管/预览/恢复模式的网络约束。

        Raises:
            ContractValidationError: 公网出口未启用 allowlist、受限恢复或隔离预览规格非法。
        """
        plugin_environment = _parse_plugin_environment(
            dict(value.plugin_environment),
            network=value.network,
        )
        if ("SM_WORKSPACE_PUBLIC_WEB_EGRESS" in dict(plugin_environment)
                and value.network.dns_policy != "allowlist"):
            raise ContractValidationError("Workspace public web needs allowlist networking")
        if "SM_WORKSPACE_RECOVERY_LIMIT_BYTES" in dict(plugin_environment) and (
            value.secret_files or value.network.dns_policy != "deny_all" or value.network.allowed_hosts
            or value.network.allowed_ports or set(dict(plugin_environment)) != {"SM_WORKSPACE_RECOVERY_LIMIT_BYTES"}
            or set(dict(value.environment)) - {"SM_RUNTIME_IDLE_TIMEOUT_SECONDS"}
        ):
            raise ContractValidationError("restricted storage recovery spec is invalid")
        if "SM_WORKSPACE_ENV_PREVIEW" in dict(plugin_environment) and (
            value.secret_files or value.network.dns_policy != "deny_all" or value.network.allowed_hosts
            or value.network.allowed_ports or set(dict(plugin_environment)) != {"SM_WORKSPACE_ENV_PREVIEW"}
            or set(dict(value.environment)) - {"SM_RUNTIME_IDLE_TIMEOUT_SECONDS"}
        ):
            raise ContractValidationError("isolated environment preview spec is invalid")
        return cls(
            schema_version=value.schema_version,
            workspace_id=value.resource_id,
            owner_user_id=value.owner_user_id,
            project_id=value.project_id,
            image_digest=value.image_digest,
            resources=value.resources,
            volume=value.volume,
            io=value.io,
            network=value.network,
            secret_files=value.secret_files,
            environment=tuple(sorted({
                **dict(value.environment),
                **dict(plugin_environment),
            }.items())),
            plugin_environment=plugin_environment,
            container_port=value.container_port,
            base_path=value.base_path,
            image_pull_policy=value.image_pull_policy,
        )

    @property
    def resource_id(self) -> str:
        """向共享 Runtime 辅助函数暴露中性宿主标识。"""
        return self.workspace_id

    def to_dict(self) -> dict[str, object]:
        """序列化为宿主侧字典；Workspace 自有环境变量不进入宿主 environment。"""
        host_environment = {
            name: value
            for name, value in self.environment
            if name not in _WORKSPACE_ENVIRONMENT_NAMES
        }
        return {
            "schema_version": self.schema_version,
            "resource_id": self.workspace_id,
            "owner_user_id": self.owner_user_id,
            "project_id": self.project_id,
            "image_digest": self.image_digest,
            "resources": self.resources.to_dict(),
            "volume": self.volume.to_dict(),
            "io": self.io.to_dict(),
            "network": self.network.to_dict(),
            "secret_files": [item.to_dict() for item in self.secret_files],
            "environment": host_environment,
            "plugin_environment": dict(self.plugin_environment),
            "container_port": self.container_port,
            "base_path": self.base_path,
            "image_pull_policy": self.image_pull_policy,
        }


_HOST_ENVIRONMENT_NAMES = frozenset({
    "SM_PANEL_PUBLIC_URL",
    "SM_RUNTIME_IDLE_TIMEOUT_SECONDS",
})
_WORKSPACE_ENVIRONMENT_NAMES = frozenset({
    "SM_WORKSPACE_ENVIRONMENT_MANAGED", "SM_WORKSPACE_RECOVERY_LIMIT_BYTES", "SM_WORKSPACE_ENV_PREVIEW",
    "SM_WORKSPACE_PROJECT_ID",
    "SM_WORKSPACE_GIT_REPOSITORY_ID",
    "SM_WORKSPACE_GIT_REMOTE_URL",
    "SM_WORKSPACE_GIT_HTTPS_REMOTE_URL",
    "SM_WORKSPACE_GIT_SSH_BROKER",
    "SM_WORKSPACE_GIT_DEFAULT_BRANCH",
    "SM_WORKSPACE_GIT_CHECKOUT_COMMIT",
    "SM_WORKSPACE_GIT_AUTHOR_NAME",
    "SM_WORKSPACE_GIT_AUTHOR_EMAIL",
    "SM_WORKSPACE_INFERENCE_ENDPOINT",
    "SM_WORKSPACE_INFERENCE_MODELS_JSON",
    "SM_WORKSPACE_INFERENCE_EGRESS_HOSTS",
    "SM_WORKSPACE_EXTENSION_MANIFEST_JSON",
    "SM_WORKSPACE_PUBLIC_WEB_EGRESS",
})
_BRANCH_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,255}$")
_GIT_AUTHOR_EMAIL = re.compile(
    r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?"
)


def _split_environment(
    value: object,
    *,
    allowed_hosts: tuple[object, ...],
    allowed_ports: tuple[object, ...],
) -> tuple[dict[str, str], dict[str, str]]:
    """把 environment 映射拆分为宿主字段与 Workspace 字段，并逐项校验取值。

    Returns:
        (宿主字段字典, Workspace 字段字典)。

    Raises:
        ContractValidationError: 出现未允许字段、取值非法或总量超限。
    """
    if not isinstance(value, Mapping):
        raise ContractValidationError("runtime_spec.environment must be an object")
    host_values: dict[str, str] = {}
    workspace_values: dict[str, str] = {}
    for name, raw in value.items():
        if name in _HOST_ENVIRONMENT_NAMES:
            host_values[name] = raw
        elif name in _WORKSPACE_ENVIRONMENT_NAMES:
            workspace_values[name] = raw
        else:
            raise ContractValidationError("runtime_spec.environment field is forbidden")
    # 项目 UUID 用于 code-server 的受权限保护控制页深链；它不携带凭证。
    # 其余十项仍是 Git、推理与受管扩展的既有上限。
    if len(workspace_values) > 16:
        raise ContractValidationError("Workspace Runtime environment is too large")
    for name, raw in workspace_values.items():
        maximum_bytes = (
            MAX_PLUGIN_ENVIRONMENT_VALUE_BYTES
            if name == "SM_WORKSPACE_EXTENSION_MANIFEST_JSON"
            else 2048
        )
        if (
            not isinstance(raw, str)
            or raw != raw.strip()
            or not raw
            or len(raw.encode("utf-8")) > maximum_bytes
        ):
            raise ContractValidationError("Workspace Runtime environment value is invalid")
        if any(ord(character) < 32 or ord(character) == 127 for character in raw):
            raise ContractValidationError("Workspace Runtime environment value is invalid")
        if name in {
            "SM_WORKSPACE_PROJECT_ID",
            "SM_WORKSPACE_GIT_REPOSITORY_ID",
        }:
            if re.fullmatch(
                r"[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
                raw,
                flags=re.IGNORECASE,
            ) is None:
                raise ContractValidationError("Workspace identity is invalid")
            continue
        if name == "SM_WORKSPACE_GIT_DEFAULT_BRANCH":
            if not _BRANCH_NAME.fullmatch(raw) or ".." in raw or raw.startswith("/"):
                raise ContractValidationError("Workspace Git branch is invalid")
            continue
        if name == "SM_WORKSPACE_GIT_SSH_BROKER":
            if raw != "1":
                raise ContractValidationError("Workspace Git SSH broker flag is invalid")
            continue
        if name in {"SM_WORKSPACE_ENVIRONMENT_MANAGED", "SM_WORKSPACE_ENV_PREVIEW", "SM_WORKSPACE_PUBLIC_WEB_EGRESS"}:
            if raw != "1":
                raise ContractValidationError("Workspace Runtime environment mode is invalid")
            continue
        if name == "SM_WORKSPACE_RECOVERY_LIMIT_BYTES":
            if not re.fullmatch(r"[1-9][0-9]{0,13}", raw) or int(raw) > 10 * 1024**4:
                raise ContractValidationError("Workspace recovery target is invalid")
            continue
        if name == "SM_WORKSPACE_GIT_CHECKOUT_COMMIT":
            if re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", raw, flags=re.IGNORECASE) is None:
                raise ContractValidationError("Workspace Git checkout commit is invalid")
            continue
        if name == "SM_WORKSPACE_GIT_AUTHOR_NAME":
            if len(raw) > 128:
                raise ContractValidationError("Workspace Git author name is invalid")
            continue
        if name == "SM_WORKSPACE_GIT_AUTHOR_EMAIL":
            if len(raw) > 254 or _GIT_AUTHOR_EMAIL.fullmatch(raw) is None:
                raise ContractValidationError("Workspace Git author email is invalid")
            continue
        if name == "SM_WORKSPACE_INFERENCE_MODELS_JSON":
            try:
                models = json.loads(raw)
            except (TypeError, ValueError) as exc:
                raise ContractValidationError("Workspace inference model catalog is invalid") from exc
            if (
                not isinstance(models, list)
                or not 1 <= len(models) <= 64
                or any(not isinstance(item, dict) for item in models)
            ):
                raise ContractValidationError("Workspace inference model catalog is invalid")
            continue
        if name == "SM_WORKSPACE_INFERENCE_ENDPOINT":
            parsed = urlsplit(raw)
            if (
                parsed.scheme not in {"https", "http"}
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.query
                or parsed.fragment
            ):
                raise ContractValidationError("Workspace inference endpoint is invalid")
            continue
        if name == "SM_WORKSPACE_INFERENCE_EGRESS_HOSTS":
            hosts = raw.split(",")
            hostname = re.compile(r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")

            def _valid_host(value: str) -> bool:
                """判断单个出口主机是否合法：小写主机名或合法 IP。"""
                if value == value.lower() and hostname.fullmatch(value) is not None:
                    return True
                try:
                    ipaddress.ip_address(value)
                except ValueError:
                    return False
                return True

            if not 1 <= len(hosts) <= 64 or len(set(hosts)) != len(hosts) or any(
                not _valid_host(host) for host in hosts
            ):
                raise ContractValidationError("Workspace inference egress hosts are invalid")
            continue
        if name == "SM_WORKSPACE_EXTENSION_MANIFEST_JSON":
            try:
                entries = json.loads(raw)
            except (TypeError, ValueError) as exc:
                raise ContractValidationError("Workspace extension manifest is invalid") from exc
            if not isinstance(entries, list) or len(entries) > 32 or any(not isinstance(item, dict) for item in entries):
                raise ContractValidationError("Workspace extension manifest is invalid")
            continue
        parsed = urlsplit(raw)
        try:
            port = parsed.port
        except ValueError as exc:
            raise ContractValidationError("Workspace Git remote URL is invalid") from exc
        hostname = parsed.hostname.lower() if parsed.hostname else None
        effective_port = port or (
            443 if parsed.scheme == "https" else 22 if parsed.scheme == "ssh" else 80
        )
        local_http = parsed.scheme == "http" and (
            hostname in {"localhost", "127.0.0.1", "::1"}
            or (hostname is not None and hostname.endswith(".localhost"))
        )
        if (
            parsed.scheme not in {"https", "http", "ssh"}
            or (name == "SM_WORKSPACE_GIT_HTTPS_REMOTE_URL" and parsed.scheme != "https")
            or (parsed.scheme == "http" and not local_http)
            or hostname not in allowed_hosts
            or effective_port not in allowed_ports
            or (
                parsed.username is not None
                and not (parsed.scheme == "ssh" and parsed.username == "git")
            )
            or parsed.password
            or parsed.query
            or parsed.fragment
            or not parsed.path.startswith("/")
            or parsed.path in {"", "/"}
        ):
            raise ContractValidationError("Workspace Git remote URL is invalid")
    if sum(len(raw.encode("utf-8")) for raw in workspace_values.values()) > MAX_PLUGIN_ENVIRONMENT_TOTAL_BYTES:
        raise ContractValidationError("Workspace Runtime environment is too large")
    return host_values, workspace_values


def _parse_plugin_environment(
    value: Mapping[str, object],
    *,
    network: object,
) -> tuple[tuple[str, str], ...]:
    """解析 plugin_environment：只允许 Workspace 自有字段，含宿主字段时拒绝。

    Raises:
        ContractValidationError: 含宿主所属字段或取值非法。
    """
    host_values, workspace_values = _split_environment(
        value,
        allowed_hosts=tuple(network.allowed_hosts),
        allowed_ports=tuple(network.allowed_ports),
    )
    if host_values:
        raise ContractValidationError(
            "plugin_environment contains a host-owned field"
        )
    return tuple(sorted(workspace_values.items()))


def parse_runtime_spec(value: object) -> RuntimeSpec:
    """解析宿主 RuntimeSpec DTO，并返回 Workspace 插件侧门面视图。"""
    if not isinstance(value, Mapping):
        raise ContractValidationError("runtime_spec must be an object")
    original = dict(_to_host_identity(value))
    raw_network = original.get("network")
    if not isinstance(raw_network, Mapping):
        raise ContractValidationError("runtime_spec.network must be an object")
    allowed_hosts = raw_network.get("allowed_hosts")
    allowed_ports = raw_network.get("allowed_ports")
    if not isinstance(allowed_hosts, (list, tuple)) or not isinstance(allowed_ports, (list, tuple)):
        raise ContractValidationError("runtime_spec.network allowlist is invalid")
    host_values, workspace_values = _split_environment(
        original.get("environment"),
        allowed_hosts=tuple(allowed_hosts),
        allowed_ports=tuple(allowed_ports),
    )
    plugin_value = original.get("plugin_environment", {})
    if not isinstance(plugin_value, Mapping):
        raise ContractValidationError("runtime_spec.plugin_environment must be an object")
    plugin_workspace = dict(_parse_plugin_environment(
        plugin_value,
        network=parse_host_runtime_spec({
            **original,
            "environment": host_values,
            "plugin_environment": {},
        }).network,
    ))
    if set(plugin_workspace) & set(workspace_values):
        raise ContractValidationError("runtime_spec plugin environment is duplicated")
    workspace_values.update(plugin_workspace)
    host_payload = dict(original)
    host_payload["environment"] = host_values
    host_payload["plugin_environment"] = workspace_values
    parsed = RuntimeSpec.from_host(parse_host_runtime_spec(host_payload))
    return parsed


@dataclass(frozen=True)
class RuntimeLease:
    """Workspace 运行时租约：宿主 RuntimeLease 的插件侧冻结视图。"""

    lease_id: str
    workspace_id: str
    placement_id: str
    placement_version: int
    host_id: str
    runtime_id: str
    holder_gateway_id: str
    fencing_epoch: int
    state: str
    issued_at: int
    renewed_at: int
    expires_at: int
    config_version: int

    @classmethod
    def from_host(cls, value: HostRuntimeLease) -> "RuntimeLease":
        """从宿主租约构造插件视图（resource_id 映射为 workspace_id）。"""
        return cls(
            lease_id=value.lease_id,
            workspace_id=value.resource_id,
            placement_id=value.placement_id,
            placement_version=value.placement_version,
            host_id=value.host_id,
            runtime_id=value.runtime_id,
            holder_gateway_id=value.holder_gateway_id,
            fencing_epoch=value.fencing_epoch,
            state=value.state,
            issued_at=value.issued_at,
            renewed_at=value.renewed_at,
            expires_at=value.expires_at,
            config_version=value.config_version,
        )

    def to_dict(self) -> dict[str, object]:
        """序列化为宿主侧字典（workspace_id 映射回 resource_id）。"""
        return {
            "lease_id": self.lease_id,
            "resource_id": self.workspace_id,
            "placement_id": self.placement_id,
            "placement_version": self.placement_version,
            "host_id": self.host_id,
            "runtime_id": self.runtime_id,
            "holder_gateway_id": self.holder_gateway_id,
            "fencing_epoch": self.fencing_epoch,
            "state": self.state,
            "issued_at": self.issued_at,
            "renewed_at": self.renewed_at,
            "expires_at": self.expires_at,
            "config_version": self.config_version,
        }


@dataclass(frozen=True)
class RuntimeStartCommand:
    """运行时启动命令：租约、规格与规格摘要的冻结组合。"""

    request_id: str
    idempotency_key: str
    lease: RuntimeLease
    spec: RuntimeSpec
    spec_sha256: str
    require_cached_image: bool = False

    def to_dict(self) -> dict[str, object]:
        """序列化为宿主侧启动命令字典；require_cached_image 仅在为真时输出。"""
        return {
            "request_id": self.request_id,
            "idempotency_key": self.idempotency_key,
            "lease": self.lease.to_dict(),
            "spec": self.spec.to_dict(),
            "spec_sha256": self.spec_sha256,
            **({"require_cached_image": True} if self.require_cached_image else {}),
        }


def parse_runtime_start_command(value: object) -> RuntimeStartCommand:
    """解析启动命令：校验 spec_sha256 与规格一致后翻译为宿主标识并重算摘要。

    Raises:
        ContractValidationError: 非对象输入或 spec_sha256 与 spec 不匹配。
    """
    if not isinstance(value, Mapping):
        raise ContractValidationError("start_command must be an object")
    raw_original = dict(value)
    raw_spec = raw_original.get("spec")
    parsed_spec = parse_runtime_spec(raw_spec)
    original_spec_hash = raw_original.get("spec_sha256")
    if not isinstance(original_spec_hash, str) or hashlib.sha256(
        json.dumps(
            dict(raw_spec),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest() != original_spec_hash:
        raise ContractValidationError("start_command.spec_sha256 does not match spec")
    spec_payload = parsed_spec.to_dict()
    normalized = dict(_to_host_identity(raw_original))
    normalized["spec"] = spec_payload
    normalized["spec_sha256"] = hashlib.sha256(
        json.dumps(
            spec_payload,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()
    command = parse_host_runtime_start_command(normalized)
    return RuntimeStartCommand(
        request_id=command.request_id,
        idempotency_key=command.idempotency_key,
        lease=RuntimeLease.from_host(command.lease),
        spec=parsed_spec,
        spec_sha256=command.spec_sha256,
        require_cached_image=command.require_cached_image,
    )


@dataclass(frozen=True)
class RuntimeStopCommand:
    """运行时停止命令：带租约、围栏纪元与宽限期的冻结参数。"""

    request_id: str
    idempotency_key: str
    lease_id: str
    workspace_id: str
    placement_version: int
    fencing_epoch: int
    grace_seconds: int
    reason: str

    def to_dict(self) -> dict[str, object]:
        """序列化为宿主侧停止命令字典（workspace_id 映射回 resource_id）。"""
        return {
            "request_id": self.request_id,
            "idempotency_key": self.idempotency_key,
            "lease_id": self.lease_id,
            "resource_id": self.workspace_id,
            "placement_version": self.placement_version,
            "fencing_epoch": self.fencing_epoch,
            "grace_seconds": self.grace_seconds,
            "reason": self.reason,
        }


def parse_runtime_stop_command(value: object) -> RuntimeStopCommand:
    """解析停止命令：翻译宿主标识后构造插件侧冻结命令。"""
    command = parse_host_runtime_stop_command(_to_host_identity(value))
    return RuntimeStopCommand(
        request_id=command.request_id,
        idempotency_key=command.idempotency_key,
        lease_id=command.lease_id,
        workspace_id=command.resource_id,
        placement_version=command.placement_version,
        fencing_epoch=command.fencing_epoch,
        grace_seconds=command.grace_seconds,
        reason=command.reason,
    )


@dataclass(frozen=True)
class RuntimeStopNoticeCommand:
    """停止预告命令：倒计时、原因与可取消标记的冻结参数。"""

    request_id: str
    idempotency_key: str
    lease_id: str
    workspace_id: str
    placement_version: int
    fencing_epoch: int
    countdown_seconds: int
    reason: str
    cancellable: bool

    def to_dict(self) -> dict[str, object]:
        """序列化为宿主侧停止预告命令字典（workspace_id 映射回 resource_id）。"""
        return {
            "request_id": self.request_id,
            "idempotency_key": self.idempotency_key,
            "lease_id": self.lease_id,
            "resource_id": self.workspace_id,
            "placement_version": self.placement_version,
            "fencing_epoch": self.fencing_epoch,
            "countdown_seconds": self.countdown_seconds,
            "reason": self.reason,
            "cancellable": self.cancellable,
        }


def parse_runtime_stop_notice_command(value: object) -> RuntimeStopNoticeCommand:
    """解析停止预告命令：翻译宿主标识后构造插件侧冻结命令。"""
    command = parse_host_runtime_stop_notice_command(_to_host_identity(value))
    return RuntimeStopNoticeCommand(
        request_id=command.request_id,
        idempotency_key=command.idempotency_key,
        lease_id=command.lease_id,
        workspace_id=command.resource_id,
        placement_version=command.placement_version,
        fencing_epoch=command.fencing_epoch,
        countdown_seconds=command.countdown_seconds,
        reason=command.reason,
        cancellable=command.cancellable,
    )


@dataclass(frozen=True)
class RuntimeEnsureAbsentCommand:
    """确保工作区不存在命令：带最大围栏纪元约束的调和解散指令。"""

    schema_version: int
    request_id: str
    workspace_id: str
    lease_id: str
    maximum_fencing_epoch: int
    placement_version: int
    reason: str

    def to_dict(self) -> dict[str, object]:
        """序列化为宿主侧调和解散命令字典（workspace_id 映射回 resource_id）。"""
        return {
            "schema_version": self.schema_version,
            "request_id": self.request_id,
            "resource_id": self.workspace_id,
            "lease_id": self.lease_id,
            "maximum_fencing_epoch": self.maximum_fencing_epoch,
            "placement_version": self.placement_version,
            "reason": self.reason,
        }


def parse_runtime_ensure_absent_command(value: object) -> RuntimeEnsureAbsentCommand:
    """解析确保不存在命令：翻译宿主标识后构造插件侧冻结命令。"""
    command = parse_host_runtime_ensure_absent_command(_to_host_identity(value))
    return RuntimeEnsureAbsentCommand(
        schema_version=command.schema_version,
        request_id=command.request_id,
        workspace_id=command.resource_id,
        lease_id=command.lease_id,
        maximum_fencing_epoch=command.maximum_fencing_epoch,
        placement_version=command.placement_version,
        reason=command.reason,
    )


class _RuntimeVolumeCommand:
    """卷类命令基类：包装宿主卷命令并把 resource_id 暴露为 workspace_id。"""

    def __init__(self, value: object) -> None:
        """保存被包装的宿主卷命令对象。"""
        self._value = value

    @property
    def schema_version(self):
        """契约结构版本号。"""
        return self._value.schema_version

    @property
    def request_id(self):
        """请求标识。"""
        return self._value.request_id

    @property
    def owner_plugin_id(self):
        """所属插件标识。"""
        return self._value.owner_plugin_id

    @property
    def placement_id(self):
        """放置标识。"""
        return self._value.placement_id

    @property
    def placement_version(self):
        """放置版本号。"""
        return self._value.placement_version

    @property
    def workspace_id(self):
        """工作区标识（宿主的 resource_id）。"""
        return self._value.resource_id

    @property
    def volume_ref(self):
        """卷引用。"""
        return self._value.volume_ref

    @property
    def source_template_id(self):
        """源模板标识。"""
        return self._value.source_template_id

    @property
    def target_template_id(self):
        """目标模板标识。"""
        return self._value.target_template_id

    @property
    def idempotency_key(self):
        """幂等键。"""
        return self._value.idempotency_key

    def to_dict(self) -> dict[str, object]:
        """透传宿主卷命令的序列化结果。"""
        return self._value.to_dict()


class RuntimeRecoveryCreateCommand(_RuntimeVolumeCommand):
    """恢复卷创建命令：携带源/目标镜像摘要与配置、卷结构版本。"""

    @property
    def source_image_digest(self):
        """源镜像摘要。"""
        return self._value.source_image_digest

    @property
    def source_extension_digest(self):
        """源扩展摘要。"""
        return self._value.source_extension_digest

    @property
    def source_config_schema_version(self):
        """源配置结构版本号。"""
        return self._value.source_config_schema_version

    @property
    def source_volume_schema_version(self):
        """源卷结构版本号。"""
        return self._value.source_volume_schema_version

    @property
    def target_config_schema_version(self):
        """目标配置结构版本号。"""
        return self._value.target_config_schema_version

    @property
    def target_volume_schema_version(self):
        """目标卷结构版本号。"""
        return self._value.target_volume_schema_version


class RuntimeVolumeMigrateCommand(_RuntimeVolumeCommand):
    """卷迁移命令：携带恢复引用与源/目标结构版本。"""

    @property
    def recovery_ref(self):
        """恢复引用。"""
        return self._value.recovery_ref

    @property
    def source_config_schema_version(self):
        """源配置结构版本号。"""
        return self._value.source_config_schema_version

    @property
    def source_volume_schema_version(self):
        """源卷结构版本号。"""
        return self._value.source_volume_schema_version

    @property
    def target_config_schema_version(self):
        """目标配置结构版本号。"""
        return self._value.target_config_schema_version

    @property
    def target_volume_schema_version(self):
        """目标卷结构版本号。"""
        return self._value.target_volume_schema_version


class RuntimeRecoveryRestoreCommand(_RuntimeVolumeCommand):
    """恢复卷还原命令：携带恢复引用与还原原因。"""

    @property
    def recovery_ref(self):
        """恢复引用。"""
        return self._value.recovery_ref

    @property
    def reason(self):
        """还原原因。"""
        return self._value.reason


class RuntimeRecoveryDeleteCommand(_RuntimeVolumeCommand):
    """恢复卷删除命令。"""

    @property
    def recovery_ref(self):
        """恢复引用。"""
        return self._value.recovery_ref


class RuntimeVolumeDeleteCommand(_RuntimeVolumeCommand):
    """卷删除命令：仅继承基类字段，无附加属性。"""

    pass


def parse_runtime_volume_command(value: object, *, operation: str):
    """按操作类型解析宿主卷命令并包装为对应的插件侧命令类型。"""
    command = parse_host_runtime_volume_command(
        _to_host_identity(value),
        operation=operation,
    )
    command_type = {
        "recovery.create": RuntimeRecoveryCreateCommand,
        "migrate": RuntimeVolumeMigrateCommand,
        "recovery.restore": RuntimeRecoveryRestoreCommand,
        "recovery.delete": RuntimeRecoveryDeleteCommand,
        "delete": RuntimeVolumeDeleteCommand,
    }[operation]
    return command_type(command)


# Cache-only Runtime image control protocol, shared by standalone Agent and Gateway.
_IMAGE_PREPARE_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_IMAGE_PREPARE_ARCH = frozenset({"x86_64", "arm64", "loongarch64"})
_IMAGE_PREPARE_FIELDS = frozenset({"host_id", "host_instance_id", "request_id", "image_digest", "architecture"})
_IMAGE_PREPARE_STATES = frozenset({"ready", "pulling", "busy", "failed"})
_IMAGE_PREPARE_ERROR = re.compile(r"image_prepare_[a-z0-9_]{1,48}")

@dataclass(frozen=True)
class RuntimeImagePrepareRequest:
    """镜像预热控制协议请求：仅缓存场景，由独立 Agent 与 Gateway 共享。"""

    host_id: str
    host_instance_id: str
    request_id: str
    image_digest: str
    architecture: str

    @classmethod
    def parse(cls, value: object) -> "RuntimeImagePrepareRequest":
        """严格解析请求字段：字段集合、UUID 身份、摘要格式与架构白名单。

        Raises:
            ValueError: 字段、身份、摘要或架构非法。
        """
        if type(value) is not dict or set(value) != _IMAGE_PREPARE_FIELDS:
            raise ValueError("image preparation request fields invalid")
        for key in ("host_id", "host_instance_id", "request_id"):
            if type(value[key]) is not str or str(uuid.UUID(value[key])) != value[key]:
                raise ValueError("image preparation request identity invalid")
        if type(value["image_digest"]) is not str or not _IMAGE_PREPARE_DIGEST.fullmatch(value["image_digest"]) or type(value["architecture"]) is not str or value["architecture"] not in _IMAGE_PREPARE_ARCH:
            raise ValueError("image preparation digest or architecture invalid")
        return cls(**value)

    def to_dict(self) -> dict[str, str]:
        """按协议字段集合序列化为字典。"""
        return {key: getattr(self, key) for key in _IMAGE_PREPARE_FIELDS}

    def command_wire(self) -> dict[str, object]:
        """构造下行控制消息线格式（schema_version=1、type=image_prepare）。"""
        return {"schema_version": 1, "type": "image_prepare", **self.to_dict()}

    @classmethod
    def parse_wire(cls, value: object) -> "RuntimeImagePrepareRequest":
        """解析下行控制消息：校验消息类型后剥离信封字段再解析请求体。

        Raises:
            ValueError: 消息身份非法。
        """
        if type(value) is not dict or value.get("schema_version") != 1 or value.get("type") != "image_prepare":
            raise ValueError("image preparation wire identity invalid")
        return cls.parse({k: v for k, v in value.items() if k not in {"schema_version", "type"}})

    def result_wire(self, *, state: str, error_code: str | None) -> dict[str, object]:
        """构造结果消息线格式，并自校验身份与状态合法性。"""
        value = {"schema_version": 1, "type": "image_prepare_result", **self.to_dict(), "state": state, "error_code": error_code}
        self.parse_result(value)
        return value

    def parse_result(self, value: object) -> dict[str, object]:
        """严格解析结果消息：字段集合、身份回填一致、状态枚举与错误码格式。

        Raises:
            ValueError: 结果身份、状态或错误码非法。
        """
        if (type(value) is not dict or set(value) != _IMAGE_PREPARE_FIELDS | {"schema_version", "type", "state", "error_code"}
                or value["schema_version"] != 1 or value["type"] != "image_prepare_result"
                or any(value[key] != getattr(self, key) for key in _IMAGE_PREPARE_FIELDS)
                or type(value["state"]) is not str or value["state"] not in _IMAGE_PREPARE_STATES):
            raise ValueError("image preparation response identity invalid")
        error = value["error_code"]
        if value["state"] == "failed":
            if type(error) is not str or not _IMAGE_PREPARE_ERROR.fullmatch(error):
                raise ValueError("image preparation response error invalid")
        elif error is not None:
            raise ValueError("image preparation response error invalid")
        return {**self.to_dict(), "state": value["state"], "error_code": error}


__all__ = [
    "ContractValidationError",
    "RuntimeEnsureAbsentCommand",
    "RuntimeHostCapability",
    "RuntimeImagePrepareRequest",
    "RuntimeLease",
    "RuntimeRecoveryCreateCommand",
    "RuntimeRecoveryDeleteCommand",
    "RuntimeRecoveryRestoreCommand",
    "RuntimeSpec",
    "RuntimeStartCommand",
    "RuntimeStopCommand",
    "RuntimeStopNoticeCommand",
    "RuntimeVolumeDeleteCommand",
    "RuntimeVolumeMigrateCommand",
    "parse_runtime_ensure_absent_command",
    "parse_runtime_host_capability",
    "parse_runtime_lease",
    "parse_runtime_spec",
    "parse_runtime_start_command",
    "parse_runtime_stop_command",
    "parse_runtime_stop_notice_command",
    "parse_runtime_volume_command",
    "to_host_runtime_identity",
]
