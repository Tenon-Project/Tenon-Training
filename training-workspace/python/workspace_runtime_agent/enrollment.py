"""Workspace Runtime Host 的注册流程：生成 CSR、采集能力、换取证书并落盘凭据。"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import platform
import re
import shutil
import ssl
import subprocess
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from workspace_runtime_contracts import (
    parse_runtime_host_capability,
)
from workspace_runtime_pki import (
    generate_runtime_pki_key,
    is_allowed_runtime_pki_public_key,
    public_keys_equal,
    signing_hash_algorithm,
    verify_x509_certificate_signature,
)


# Agent 镜像摘要的形态约束。
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
# 宿主能力探测项的必需字段集合。
_CHECK_FIELDS = frozenset(
    {
        "container",
        "non_root",
        "cgroup_v2",
        "disk_hard_quota",
        "inode_quota",
        "io_limit",
        "network_namespace",
        "reverse_proxy",
        "reverse_tunnel",
    }
)
# 多种拼写到统一内部架构名的归一化映射。
_ARCHITECTURE_ALIASES = {
    "amd64": "x86_64",
    "x86_64": "x86_64",
    "aarch64": "arm64",
    "arm64": "arm64",
    "loong64": "loongarch64",
    "loongarch64": "loongarch64",
}


def _canonical_uuid(value: object, field: str) -> str:
    """校验取值是规范书写的 UUID 字符串。

    Args:
        value: 待校验取值。
        field: 字段名，仅用于错误信息定位。

    Returns:
        原样返回的规范 UUID 字符串。

    Raises:
        ValueError: 取值非字符串、无法解析或不是规范写法。
    """
    if not isinstance(value, str):
        raise ValueError(f"{field} is invalid")
    try:
        canonical = str(uuid.UUID(value))
    except ValueError as error:
        raise ValueError(f"{field} is invalid") from error
    if canonical != value:
        raise ValueError(f"{field} is invalid")
    return value


def build_enrollment_csr(
    host_id: str,
    host_instance_id: str,
):
    """为宿主实例生成注册用的私钥与 PKCS#10 证书签名请求。

    Args:
        host_id: 宿主 UUID。
        host_instance_id: 宿主实例 UUID。

    Returns:
        (私钥对象, PEM 编码的 CSR) 二元组；CSR 的 SAN 携带 SPIFFE 风格 URI。

    Raises:
        ValueError: 任一标识不是规范 UUID。
    """
    host = _canonical_uuid(host_id, "host_id")
    instance = _canonical_uuid(host_instance_id, "host_instance_id")
    key = generate_runtime_pki_key()
    uri = (
        "spiffe://tenon/runtime/host/"
        f"{host}/instance/{instance}"
    )
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(
            x509.Name(
                [
                    x509.NameAttribute(
                        NameOID.COMMON_NAME,
                        f"runtime-agent-{host}",
                    )
                ]
            )
        )
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.UniformResourceIdentifier(uri)]
            ),
            critical=False,
        )
        .sign(key, algorithm=signing_hash_algorithm(key))
    )
    return key, csr.public_bytes(serialization.Encoding.PEM)


def capability_report(
    *,
    host_id: str,
    host_instance_id: str,
    agent_version: str,
    agent_digest: str,
    architecture: str,
    challenge: str,
    storage_modes: tuple[str, ...],
    reported_at: int,
    checks: dict[str, bool],
) -> dict[str, object]:
    """组装并校验宿主能力报告，返回契约规范化的字典。

    Args:
        host_id: 宿主 UUID。
        host_instance_id: 宿主实例 UUID。
        agent_version: Agent 版本号。
        agent_digest: Agent 镜像摘要。
        architecture: 归一化后的宿主架构。
        challenge: 控制面下发的 challenge。
        storage_modes: 支持的存储模式元组。
        reported_at: 上报时刻的秒级时间戳。
        checks: 能力探测结果；含 storage_backend 时额外允许 disk_quota_metric。

    Returns:
        经契约解析后的能力报告字典。

    Raises:
        ValueError: 探测项字段集合不符，或必需项不是布尔值。
    """
    optional = {"storage_backend", "disk_quota_metric"} if "storage_backend" in checks else set()
    if set(checks) != _CHECK_FIELDS | optional or any(
        not isinstance(checks[field], bool) for field in _CHECK_FIELDS
    ):
        raise ValueError("Runtime Host probe checks are invalid")
    value = {
        "schema_version": 1,
        "contract": "runtime.v1",
        "host_id": host_id,
        "host_instance_id": host_instance_id,
        "agent_version": agent_version,
        "agent_digest": agent_digest,
        "architecture": architecture,
        "challenge": challenge,
        "reported_at": reported_at,
        **checks,
        "storage_modes": list(storage_modes),
    }
    return parse_runtime_host_capability(value).to_dict()


def probe_system(*, data_root: Path, volume_backend: str | None = None,
                 daemon_data_root: Path | None = None, agent_image: str | None = None) -> dict[str, bool]:
    """探测宿主的安全与隔离能力，返回逐项布尔结果。

    按所选卷后端额外执行真实验证：loop_ext4 与 zfs_dataset 都会实际校验配额与
    Docker 挂载可见性，通过后才把 disk_hard_quota 置为真。

    Args:
        data_root: Runtime 数据根目录，必须是绝对路径。
        volume_backend: 卷后端；为 None 时读环境变量，缺省 named。
        daemon_data_root: Docker 守护进程侧的数据根，用于跨命名空间校验。
        agent_image: Agent 镜像引用，供后端校验容器使用。

    Returns:
        能力探测项到布尔值的映射。

    Raises:
        ValueError: 数据根非绝对路径、卷后端非法，或后端校验缺少必需前提。
    """
    if not data_root.is_absolute():
        raise ValueError("Runtime data root must be absolute")
    docker_ready = _command_succeeds(
        ("docker", "info", "--format", "{{.ServerVersion}}")
    )
    controllers = _read_text(Path("/sys/fs/cgroup/cgroup.controllers"))
    cgroup_v2 = bool(controllers)
    backend = volume_backend or os.environ.get("WORKSPACE_RUNTIME_VOLUME_BACKEND", "named")
    if backend not in {"named", "loop_ext4", "zfs_dataset"}:
        raise ValueError("Runtime volume backend is invalid")
    hard_quota = False
    if backend == "loop_ext4":
        from .managed_volume_backend import verify_loop_backend
        docker = shutil.which("docker")
        if not docker:
            raise ValueError("Runtime loop volume probe requires Docker")
        verify_loop_backend(data_root=data_root, daemon_data_root=daemon_data_root or data_root,
                            docker_executable=docker, agent_image=agent_image or os.environ.get("WORKSPACE_RUNTIME_AGENT_IMAGE", ""))
        hard_quota = True
    if backend == "zfs_dataset":
        from .zfs_dataset import ZfsDatasetClient, verify_zfs_backend
        docker = shutil.which("docker")
        if not docker or (daemon_data_root is not None and daemon_data_root != data_root):
            raise ValueError("ZFS Runtime Host requires Docker and a shared absolute data path")
        helper = ZfsDatasetClient(Path(os.environ.get("WORKSPACE_RUNTIME_ZFS_SOCKET", "/run/workspace-zfs/helper.sock")))
        verify_zfs_backend(data_root=data_root, manager=helper, docker_executable=docker,
                           agent_image=agent_image or os.environ.get("WORKSPACE_RUNTIME_AGENT_IMAGE", ""))
        hard_quota = True
    return {
        "container": docker_ready,
        # 不可变且经白名单约束的 Agent 编译器总会为 Workspace 容器提供数值的
        # 非 root UID/GID，因此该项跟随 Docker 可用性。
        "non_root": docker_ready,
        "cgroup_v2": cgroup_v2,
        # Docker 命名卷刻意支持所有本地 Linux 文件系统，
        # 不提供文件系统级的按卷 ENOSPC 隔离。
        "disk_hard_quota": hard_quota,
        "inode_quota": hard_quota and backend != "zfs_dataset",
        **({"storage_backend": "zfs_dataset", "disk_quota_metric": "referenced_bytes"} if backend == "zfs_dataset" else {}),
        "io_limit": cgroup_v2 and "io" in controllers.split(),
        "network_namespace": docker_ready and Path("/proc/self/ns/net").exists(),
        "reverse_proxy": True,
        "reverse_tunnel": True,
    }


def require_security_capabilities(
    security_mode: str,
    checks: dict[str, bool],
) -> None:
    """按安全模式校验宿主能力是否达到强制门槛。

    trusted_single_tenant 只要求容器、非 root、cgroup v2 与反向代理；
    hostile_multi_tenant 额外要求除 reverse_tunnel 之外的全部探测项通过。

    Args:
        security_mode: 安全模式名称。
        checks: 能力探测结果。

    Raises:
        ValueError: 安全模式非法、探测项集合不符、基础能力未通过，或硬隔离能力未通过。
    """
    if security_mode not in {"trusted_single_tenant", "hostile_multi_tenant"}:
        raise ValueError("Runtime Host security mode is invalid")
    optional = {"storage_backend", "disk_quota_metric"} if "storage_backend" in checks else set()
    if set(checks) != _CHECK_FIELDS | optional or any(
        not isinstance(checks[field], bool) for field in _CHECK_FIELDS
    ):
        raise ValueError("Runtime Host security capability set is invalid")
    base_required = {"container", "non_root", "cgroup_v2", "reverse_proxy"}
    if any(not checks[field] for field in base_required):
        raise ValueError("Runtime Host base capability check failed")
    required = _CHECK_FIELDS - {"reverse_tunnel"}
    if security_mode == "hostile_multi_tenant" and any(
        not checks[field] for field in required
    ):
        raise ValueError("Runtime Host hard isolation capability check failed")


def create_panel_ssl_context(
    ca_file: str | Path | None = None,
) -> ssl.SSLContext:
    """构造校验 Panel 身份的 SSL 上下文。

    Args:
        ca_file: 自定义 Panel CA 文件路径；为 None 时使用系统默认信任库。

    Returns:
        强制证书校验与主机名校验的 SSLContext。

    Raises:
        ValueError: CA 文件不是 1 MiB 以内的绝对路径普通文件、无法加载，或加载后未强制校验。
    """
    if ca_file is None:
        return ssl.create_default_context()
    path = Path(ca_file).expanduser()
    if (
        not path.is_absolute()
        or path.is_symlink()
        or not path.is_file()
        or not 1 <= path.stat().st_size <= 1024 * 1024
    ):
        raise ValueError("Panel CA must be an absolute regular file")
    try:
        context = ssl.create_default_context(cafile=str(path))
    except (OSError, ssl.SSLError) as error:
        raise ValueError("Panel CA is invalid") from error
    if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
        raise ValueError("Panel TLS verification is not enforced")
    return context


def enroll_runtime_host(
    *,
    panel_url: str,
    enrollment: dict[str, object],
    agent_version: str,
    agent_digest: str,
    output_dir: str | Path,
    data_root: str | Path = "/srv/tenon/workspace-runtime",
    panel_ca_file: str | Path | None = None,
    exchange=None,
    checks: dict[str, bool] | None = None,
    clock=lambda: dt.datetime.now(dt.UTC),
) -> dict[str, str]:
    """执行一次完整的宿主注册：换取证书、校验响应并把凭据落盘。

    输出目录必须是新建或空目录；任一步骤失败时会清空本次创建的目录内容后重新抛出。

    Args:
        panel_url: Panel 的 HTTPS 基址。
        enrollment: 控制面下发的注册文档。
        agent_version: Agent 版本号。
        agent_digest: Agent 镜像摘要。
        output_dir: 凭据输出目录。
        data_root: Runtime 数据根目录。
        panel_ca_file: 自定义 Panel CA 文件路径。
        exchange: 自定义交换回调，便于测试注入；为 None 时走真实 HTTPS。
        checks: 预先采集的能力探测结果；为 None 时现场探测并校验架构一致。
        clock: 带时区的当前时间回调。

    Returns:
        环境变量名到取值的映射，可直接写入 workspace-runtime.env。

    Raises:
        ValueError: 注册文档、摘要、时钟、过期时间、架构或能力探测不合规。
        FileExistsError: 输出目录非空，拒绝覆盖既有注册产物。
        RuntimeError: 与 Panel 的注册交换失败或响应非法。
    """
    endpoint = _enrollment_endpoint(panel_url)
    fields = {
        "host_id",
        "host_instance_id",
        "architecture",
        "storage_modes",
        "token",
        "challenge",
        "expires_at",
    }
    if not isinstance(enrollment, dict) or set(enrollment) != fields:
        raise ValueError("Runtime Host enrollment document is invalid")
    host_id = _canonical_uuid(enrollment["host_id"], "host_id")
    instance_id = _canonical_uuid(
        enrollment["host_instance_id"], "host_instance_id"
    )
    if not isinstance(agent_digest, str) or not _DIGEST.fullmatch(agent_digest):
        raise ValueError("Runtime Agent digest is invalid")
    now = clock()
    if not isinstance(now, dt.datetime) or now.tzinfo is None:
        raise ValueError("Runtime enrollment clock must be timezone-aware")
    try:
        expires_at = dt.datetime.fromisoformat(enrollment["expires_at"])
    except (TypeError, ValueError) as error:
        raise ValueError("Runtime Host enrollment expiry is invalid") from error
    if expires_at.tzinfo is None or expires_at <= now:
        raise ValueError("Runtime Host enrollment is expired")
    architecture = enrollment["architecture"]
    if os.environ.get("WORKSPACE_RUNTIME_VOLUME_BACKEND") in {"loop_ext4", "zfs_dataset"} and tuple(enrollment["storage_modes"]) != ("node_local",):
        raise ValueError("hard-quota Runtime Host only supports node_local storage")
    if checks is None:
        actual_architecture = _ARCHITECTURE_ALIASES.get(platform.machine().lower())
        expected_architecture = _ARCHITECTURE_ALIASES.get(str(architecture).lower())
        if actual_architecture is None or actual_architecture != expected_architecture:
            raise ValueError("Runtime Host architecture differs from enrollment")
        checks = probe_system(data_root=Path(data_root))
    target, created = _prepare_output(Path(output_dir))
    private_key, csr_pem = build_enrollment_csr(host_id, instance_id)
    capability = capability_report(
        host_id=host_id,
        host_instance_id=instance_id,
        agent_version=agent_version,
        agent_digest=agent_digest,
        architecture=architecture,
        challenge=enrollment["challenge"],
        storage_modes=tuple(enrollment["storage_modes"]),
        reported_at=int(now.timestamp()),
        checks=checks,
    )
    payload = {
        "token": enrollment["token"],
        "csr_pem": csr_pem.decode("ascii"),
        "capability": capability,
    }
    try:
        if exchange is None:
            response = _https_exchange(
                endpoint,
                payload,
                ssl_context=create_panel_ssl_context(panel_ca_file),
            )
        else:
            response = exchange(endpoint, payload)
        data = _validate_exchange_response(
            response,
            host_id=host_id,
            host_instance_id=instance_id,
            private_key=private_key,
            now=now,
        )
        result = {
            "WORKSPACE_RUNTIME_HOST_ID": host_id,
            "WORKSPACE_RUNTIME_HOST_INSTANCE_ID": instance_id,
            "WORKSPACE_RUNTIME_AGENT_DIGEST": agent_digest,
            "WORKSPACE_GATEWAY_SERVER_NAME": data["gateway_server_name"],
            "WORKSPACE_GATEWAY_HOST": data["gateway_control_host"],
            "WORKSPACE_GATEWAY_CERTIFICATE_SHA256": data[
                "gateway_certificate_sha256"
            ],
            "WORKSPACE_GATEWAY_CONTROL_PORT": str(data["gateway_control_port"]),
            "WORKSPACE_RUNTIME_CA_FILE": str((target / "ca.pem").resolve()),
            "WORKSPACE_AGENT_CERTIFICATE_FILE": str(
                (target / "agent.pem").resolve()
            ),
            "WORKSPACE_AGENT_PRIVATE_KEY_FILE": str(
                (target / "agent.key").resolve()
            ),
        }
        files = {
            "ca.pem": (data["ca_certificate_pem"].encode("ascii"), 0o644),
            "agent.pem": (data["certificate_pem"].encode("ascii"), 0o644),
            "agent.key": (
                private_key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                ),
                0o600,
            ),
            "workspace-runtime.env": (
                ("\n".join(f"{key}={value}" for key, value in sorted(result.items())) + "\n").encode(),
                0o600,
            ),
        }
        for name, (content, mode) in files.items():
            _exclusive_write(target / name, content, mode)
        return result
    except BaseException:
        if created:
            for child in target.iterdir():
                child.unlink()
            target.rmdir()
        raise


def _validate_exchange_response(
    response,
    *,
    host_id,
    host_instance_id,
    private_key,
    now,
):
    """校验 Panel 返回的注册响应：身份一致、网关信息合规、证书链与用途正确。

    Args:
        response: 交换回调返回的原始响应。
        host_id: 期望的宿主 UUID。
        host_instance_id: 期望的宿主实例 UUID。
        private_key: 本地生成的私钥，用于核对证书公钥一致。
        now: 带时区的当前时间，用于判断证书是否过期。

    Returns:
        校验通过的响应 data 字典。

    Raises:
        ValueError: 响应字段集合不符、身份不一致、网关信息非法、证书密钥类型或
            公钥不匹配、签发者不符、签名校验失败、用途或 SAN 不符，或证书已过期。
    """
    fields = {
        "host_id",
        "host_instance_id",
        "certificate_pem",
        "ca_certificate_pem",
        "certificate_expires_at",
        "gateway_server_name",
        "gateway_control_host",
        "gateway_certificate_sha256",
        "gateway_control_port",
    }
    if (
        not isinstance(response, dict)
        or set(response) != {"data"}
        or not isinstance(response["data"], dict)
        or set(response["data"]) != fields
    ):
        raise ValueError("Runtime enrollment response fields are invalid")
    data = response["data"]
    if data["host_id"] != host_id or data["host_instance_id"] != host_instance_id:
        raise ValueError("Runtime enrollment response identity differs")
    if (
        not isinstance(data["gateway_certificate_sha256"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", data["gateway_certificate_sha256"])
        or isinstance(data["gateway_control_port"], bool)
        or not isinstance(data["gateway_control_port"], int)
        or not 1 <= data["gateway_control_port"] <= 65535
        or not isinstance(data["gateway_control_host"], str)
        or not 1 <= len(data["gateway_control_host"]) <= 253
        or any(character in data["gateway_control_host"] for character in "/?#@ \r\n")
    ):
        raise ValueError("Runtime Gateway identity is invalid")
    certificate = x509.load_pem_x509_certificate(data["certificate_pem"].encode())
    ca_certificate = x509.load_pem_x509_certificate(
        data["ca_certificate_pem"].encode()
    )
    if not is_allowed_runtime_pki_public_key(certificate.public_key()):
        raise ValueError("Runtime Agent certificate key type is invalid")
    if not public_keys_equal(certificate.public_key(), private_key.public_key()):
        raise ValueError("Runtime Agent certificate key differs")
    if certificate.issuer != ca_certificate.subject:
        raise ValueError("Runtime Agent certificate issuer differs")
    try:
        verify_x509_certificate_signature(ca_certificate.public_key(), certificate)
    except Exception as error:
        raise ValueError("Runtime Agent certificate signature is invalid") from error
    eku = certificate.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    if eku != x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]):
        raise ValueError("Runtime Agent certificate usage is invalid")
    expected_uri = (
        "spiffe://tenon/runtime/host/"
        f"{host_id}/instance/{host_instance_id}"
    )
    san = certificate.extensions.get_extension_for_class(
        x509.SubjectAlternativeName
    ).value
    if san.get_values_for_type(x509.UniformResourceIdentifier) != [expected_uri]:
        raise ValueError("Runtime Agent certificate identity differs")
    if certificate.not_valid_after_utc <= now:
        raise ValueError("Runtime Agent certificate is expired")
    return data


def _enrollment_endpoint(panel_url: str) -> str:
    """把 Panel 基址规范化为注册接口地址。

    Args:
        panel_url: Panel 基址，必须是纯 HTTPS 源且路径为空或根路径。

    Returns:
        注册接口的完整 URL。

    Raises:
        ValueError: scheme 非 HTTPS、缺主机名、带凭据/查询/片段，或路径不是空或根路径。
    """
    parsed = urlsplit(str(panel_url or ""))
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Runtime Host enrollment requires a trusted HTTPS origin")
    return panel_url.rstrip("/") + "/api/runtime/enroll"


def _https_exchange(
    url: str,
    payload: dict[str, object],
    *,
    ssl_context: ssl.SSLContext,
) -> dict[str, object]:
    """向 Panel 注册接口 POST 一次 JSON 请求并解析响应。

    Args:
        url: 注册接口地址。
        payload: 请求载荷。
        ssl_context: 用于校验 Panel 身份的 SSL 上下文。

    Returns:
        解析出的响应字典。

    Raises:
        RuntimeError: 请求失败、状态码非 200、响应超过 128 KiB，或响应不是 JSON 对象。
    """
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(
            request,
            timeout=15,
            context=ssl_context,
        ) as response:
            encoded = response.read(128 * 1024 + 1)
            if response.status != 200 or len(encoded) > 128 * 1024:
                raise RuntimeError("Runtime enrollment server response is invalid")
    except (OSError, urllib.error.HTTPError) as error:
        raise RuntimeError("Runtime enrollment request failed") from error
    try:
        value = json.loads(encoded)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeError("Runtime enrollment response is invalid") from error
    if not isinstance(value, dict):
        raise RuntimeError("Runtime enrollment response is invalid")
    return value


def _prepare_output(target: Path) -> tuple[Path, bool]:
    """准备注册产物输出目录，要求它是空目录且不以软链接形式存在。

    Args:
        target: 目标目录路径。

    Returns:
        (展开后的目录路径, 是否由本次调用新建) 二元组。

    Raises:
        ValueError: 目标目录是软链接或不是普通目录。
        FileExistsError: 目录已存在且非空，拒绝覆盖既有注册产物。
    """
    target = target.expanduser()
    if target.is_symlink():
        raise ValueError("output_dir cannot be a symbolic link")
    created = False
    try:
        target.mkdir(parents=True, mode=0o700)
        created = True
    except FileExistsError:
        pass
    if not target.is_dir() or target.is_symlink():
        raise ValueError("output_dir must be a regular directory")
    os.chmod(target, 0o700)
    if any(target.iterdir()):
        raise FileExistsError("refusing to overwrite Runtime Agent enrollment output")
    return target, created


def _exclusive_write(path: Path, value: bytes, mode: int) -> None:
    """以 O_EXCL 独占方式写入文件并 fsync 落盘，失败时清理残留。

    Args:
        path: 目标文件路径，必须尚不存在。
        value: 待写入的字节内容。
        mode: 文件权限模式。

    Raises:
        FileExistsError: 文件已存在。
        OSError: 写入或落盘失败。
    """
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(descriptor, "wb", closefd=True) as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(path, mode)
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        path.unlink(missing_ok=True)
        raise


def _command_succeeds(arguments: tuple[str, ...]) -> bool:
    """在 5 秒超时内执行一条探测命令，只关心是否成功。

    Args:
        arguments: 命令与参数元组，首项为可执行文件名。

    Returns:
        命令存在且返回码为 0 时返回 True；可执行文件缺失、超时或异常时返回 False。
    """
    if shutil.which(arguments[0]) is None:
        return False
    try:
        return subprocess.run(
            arguments,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=5,
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False



def _read_text(path: Path) -> str:
    """读取小文本文件，任何不可读情形都降级为空串。

    Args:
        path: 目标文件路径。

    Returns:
        文件内容；路径不是普通文件、是软链接、超过 64 KiB 或读取失败时返回空串。
    """
    try:
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 64 * 1024:
            return ""
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def main() -> int:
    """命令行入口：从注册文档执行一次宿主注册。

    Returns:
        注册成功返回 0；注册文档非法时以 SystemExit 退出。
    """
    parser = argparse.ArgumentParser(description="Enroll a Workspace Runtime Host")
    parser.add_argument("--panel-url", required=True)
    parser.add_argument("--enrollment-file", required=True, type=Path)
    parser.add_argument("--agent-digest", required=True)
    parser.add_argument("--agent-version", default="1.0.0")
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument(
        "--data-root",
        default=Path("/srv/tenon/workspace-runtime"),
        type=Path,
    )
    parser.add_argument("--panel-ca-file", type=Path)
    arguments = parser.parse_args()
    if (
        not arguments.enrollment_file.is_file()
        or arguments.enrollment_file.is_symlink()
        or arguments.enrollment_file.stat().st_size > 16 * 1024
    ):
        raise SystemExit("enrollment file is invalid")
    enrollment = json.loads(arguments.enrollment_file.read_text(encoding="utf-8"))
    enroll_runtime_host(
        panel_url=arguments.panel_url,
        enrollment=enrollment,
        agent_version=arguments.agent_version,
        agent_digest=arguments.agent_digest,
        output_dir=arguments.output_dir,
        data_root=arguments.data_root,
        panel_ca_file=arguments.panel_ca_file,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "build_enrollment_csr",
    "capability_report",
    "create_panel_ssl_context",
    "enroll_runtime_host",
    "probe_system",
    "require_security_capabilities",
]
