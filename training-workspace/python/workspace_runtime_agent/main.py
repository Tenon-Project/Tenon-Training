"""Workspace Runtime Agent 的进程装配与主循环。

本模块把配置装载、部署自检、启动对账、反向隧道、租约看门狗、卷用量上报与扩展回执
重放串成一个进程；配置全部来自受信宿主注入的环境变量，缺失或越界即 fail-fast。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import platform
import re
import shutil
import signal
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from workspace_runtime_contracts import RuntimeStopCommand
from workspace_runtime_gateway.control import (
    RuntimePeerCertificateVerifier,
    create_agent_client_ssl_context,
)

from .adapters import DockerRuntimeAdapter, SubprocessCommandRunner
from .image_preparation import RuntimeImagePreparer
from .client import AgentReverseTunnelClient
from .control import LeaseLostPolicy, RuntimeLeaseWatchdog
from .enrollment import probe_system, require_security_capabilities
from .git_mirror import LocalBareRepoMirrorCache
from .ipc import AgentRuntimeIpcManager, RuntimeIpcUnavailable
from .renderer_process import peer_process, verify_extension_peer
from .broker_ipc import AgentBrokerIpcManager, BrokerIpcUnavailable
from .managed_volume_backend import (
    DockerNamedVolumeManager,
    LocalLoopVolumeHelper,
    PortableManagedVolumeBackend,
)
from .managed_volume_contracts import ManagedVolumeLayout, ManagedVolumeRecord
from .reconcile import AgentStartupReconciler
from .runtime import (
    AgentRuntimePolicy,
    AgentRuntimeSecretBundleStore,
    AgentSecretMaterializer,
    DockerRuntimePlanCompiler,
    RuntimeLifecycleManager,
)
from .state import AgentStateStore
from .startup_gates import (
    StartupGateError,
    verify_host_runtime_namespace,
    verify_ipc_volume_mount,
)
from .tunnel import (
    AgentControlMessageRouter,
    AgentRuntimeBinding,
    AgentRuntimeBindingRegistry,
    AgentRuntimeEventBinding,
    AgentTunnelEndpoint,
)
from .volumes import WorkspaceVolumeController
from .offline_volume_conversion import deployment_lock, assert_no_unfinished_conversion


logger = logging.getLogger(__name__)


async def _deliver_volume_usage_once(
    *,
    state_store,
    volume_controller,
    report_volume_usage,
) -> tuple[int, int]:
    """扫描一轮全部工作区的卷用量并上报，单个失败不影响其余。

    Args:
        state_store: Agent 本地状态存储。
        volume_controller: 工作区卷控制器。
        report_volume_usage: 上报回调。

    Returns:
        (成功上报数, 失败数)。
    """
    records = await asyncio.to_thread(state_store.list_volume_usage_candidates)
    delivered = 0
    failed = 0
    for record in records:
        try:
            usage = await volume_controller.pending_usage(record.workspace_id)
            if usage is None:
                if record.state != "running":
                    continue
                usage = await volume_controller.usage(record.workspace_id)
            await report_volume_usage(
                record.workspace_id,
                record.highest_fencing_epoch,
                usage,
            )
            await volume_controller.mark_usage_delivered(
                record.workspace_id,
                usage["generation"],
            )
            delivered += 1
        except asyncio.CancelledError:
            raise
        except Exception as error:
            failed += 1
            logger.warning(
                "Workspace Runtime volume usage delivery failed for %s: %s: %s",
                record.workspace_id,
                type(error).__name__,
                " ".join(str(error).split())[:256],
            )
    return delivered, failed


class _AgentVolumeUsageReporter:
    """把卷用量以运行时事件形式经控制隧道上报给 Gateway。"""

    # Gateway 和 Panel 都拒绝超过自身当前时钟 30 秒的事件。不能把客户端
    # deadline 恰好置为这个上限，否则任意正向时钟偏差都会使首次卷扫描
    # 触发协议拒绝；15 秒仍为一次本地 IPC/隧道往返保留了充分预算。
    _EVENT_DEADLINE_MILLISECONDS = 15_000

    def __init__(
        self,
        *,
        state_store,
        endpoint_provider,
        host_id: str,
        host_instance_id: str,
        clock_milliseconds=None,
        nonce_factory=None,
    ) -> None:
        """记录状态存储、隧道端点提供者与宿主身份。

        Args:
            state_store: Agent 本地状态存储。
            endpoint_provider: 返回当前隧道端点的回调，未就绪时返回 None。
            host_id: 宿主 ID。
            host_instance_id: 宿主实例 ID。
            clock_milliseconds: 毫秒时钟回调，缺省用系统时间。
            nonce_factory: nonce 生成回调，缺省用 UUID4。

        Raises:
            TypeError: endpoint_provider 不可调用。
        """
        if not callable(endpoint_provider):
            raise TypeError("Runtime event endpoint provider is invalid")
        self._state = state_store
        self._endpoint_provider = endpoint_provider
        self._host_id = host_id
        self._host_instance_id = host_instance_id
        self._clock = clock_milliseconds or (lambda: int(time.time() * 1000))
        self._nonce_factory = nonce_factory or (lambda: str(uuid.uuid4()))

    async def __call__(self, workspace_id, fencing_epoch, usage) -> None:
        """上报一次卷用量，并先确认本地绑定仍与传入代次一致。

        Args:
            workspace_id: 工作区 ID。
            fencing_epoch: 该用量的围栏代次。
            usage: 卷用量字典。

        Raises:
            RuntimeIpcUnavailable: 控制隧道不可用，或本地绑定缺失、代次不符、
                租约或放置版本不合规。
        """
        endpoint = self._endpoint_provider()
        if endpoint is None:
            raise RuntimeIpcUnavailable("Runtime control tunnel is unavailable")
        record = await asyncio.to_thread(self._state.get, workspace_id)
        if (
            record is None
            or record.highest_fencing_epoch != fencing_epoch
            or not record.lease_id
            or record.placement_version < 1
        ):
            raise RuntimeIpcUnavailable("Runtime accounting binding is unavailable")
        binding = AgentRuntimeEventBinding(
            workspace_id=record.workspace_id,
            host_id=self._host_id,
            host_instance_id=self._host_instance_id,
            lease_id=record.lease_id,
            fencing_epoch=record.highest_fencing_epoch,
            placement_version=record.placement_version,
        )
        now = int(self._clock())
        await endpoint.send_runtime_event(
            binding,
            "volume_usage",
            {
                "logical_bytes_used": usage["logical_bytes_used"],
                "physical_bytes_used": usage["physical_bytes_used"],
                "inodes_used": usage["inodes_used"],
                "generation": usage["generation"],
                "measured_at": usage["measured_at"],
            },
            self._nonce_factory(),
            now + self._EVENT_DEADLINE_MILLISECONDS,
        )


def _lease_loss_stop_command(
    binding,
    *,
    request_id: str,
) -> RuntimeStopCommand:
    """由租约绑定构造一次「租约丢失」的强制停止命令。

    幂等键绑定到租约与代次，因此同一代次的重复围栏不会重复产生副作用。

    Args:
        binding: 运行时绑定。
        request_id: 本次请求 ID。

    Returns:
        宽限为 0 秒的停止命令。
    """
    return RuntimeStopCommand(
        request_id=request_id,
        idempotency_key=(
            f"lease-fence:{binding.lease_id}:{binding.fencing_epoch}"
        ),
        lease_id=binding.lease_id,
        workspace_id=binding.workspace_id,
        placement_version=binding.placement_version,
        fencing_epoch=binding.fencing_epoch,
        grace_seconds=0,
        reason="lease_lost",
    )


@dataclass(frozen=True)
class AgentConfig:
    """从环境变量装载的 Agent 启动配置。"""

    # 安全模式：trusted_single_tenant 或 hostile_multi_tenant。
    security_mode: str
    gateway_host: str
    gateway_port: int
    # TLS SNI 用的 Gateway 主机名。
    gateway_server_name: str
    # 固定的 Gateway 证书指纹，用于防中间人。
    gateway_fingerprint: str
    # 运行时上游地址，只允许回环或 host.docker.internal。
    runtime_upstream_host: str
    local_git_host_gateway_host: str | None
    local_storage_host_gateway_host: str | None
    host_id: str
    host_instance_id: str
    agent_version: str
    agent_digest: str
    agent_image_reference: str
    data_root: Path
    # Agent 与子运行时共享 IPC 所用的 Docker 卷名。
    ipc_volume_name: str
    maximum_recovery_bytes: int
    image_catalog_file: Path
    ca_file: Path
    certificate_file: Path
    private_key_file: Path
    # 就绪标记文件，健康检查据此判断存活。
    ready_file: Path
    managed_image_repository: str = ""
    volume_backend: str = "named"
    workspace_trust_enabled: bool = False


def _integer_env(name: str, default: int, *, minimum: int, maximum: int) -> int:
    """读取整型环境变量并校验区间。

    Args:
        name: 环境变量名。
        default: 缺省值。
        minimum: 允许的最小值。
        maximum: 允许的最大值。

    Returns:
        区间内的整数值。

    Raises:
        ValueError: 取值无法解析或越界。
    """
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError as error:
        raise ValueError(f"{name} must be an integer") from error
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} is outside the allowed range")
    return value


def _required(name: str) -> str:
    """读取必填环境变量，要求非空且无首尾空白。

    Args:
        name: 环境变量名。

    Returns:
        环境变量取值。

    Raises:
        ValueError: 变量缺失、为空或含首尾空白。
    """
    value = os.environ.get(name, "")
    if not value or value != value.strip():
        raise ValueError(f"{name} is required")
    return value


def _runtime_upstream_host_env() -> str:
    """读取运行时上游地址，只允许回环地址或 host.docker.internal。

    Returns:
        上游主机名。

    Raises:
        ValueError: 取值不在允许集合内。
    """
    value = os.environ.get("WORKSPACE_RUNTIME_UPSTREAM_HOST", "127.0.0.1")
    if value not in {"127.0.0.1", "host.docker.internal"}:
        raise ValueError("WORKSPACE_RUNTIME_UPSTREAM_HOST is invalid")
    return value


def _local_git_host_gateway_host_env(*, security_mode: str, upstream_host: str) -> str | None:
    """读取本机 Git 宿主网关主机名。

    Args:
        security_mode: 当前安全模式。
        upstream_host: 运行时上游地址。

    Returns:
        主机名；未配置时返回 None。

    Raises:
        ValueError: 未处于本机可信运行时，或主机名形态非法。
    """
    return _local_host_gateway_host_env(
        "WORKSPACE_RUNTIME_LOCAL_GIT_HOST_GATEWAY_HOST",
        security_mode=security_mode,
        upstream_host=upstream_host,
    )


def _local_storage_host_gateway_host_env(*, security_mode: str, upstream_host: str) -> str | None:
    """读取本机存储宿主网关主机名。

    Args:
        security_mode: 当前安全模式。
        upstream_host: 运行时上游地址。

    Returns:
        主机名；未配置时返回 None。

    Raises:
        ValueError: 未处于本机可信运行时，或主机名形态非法。
    """
    return _local_host_gateway_host_env(
        "WORKSPACE_RUNTIME_LOCAL_STORAGE_HOST_GATEWAY_HOST",
        security_mode=security_mode,
        upstream_host=upstream_host,
    )


def _local_host_gateway_host_env(
    name: str, *, security_mode: str, upstream_host: str
) -> str | None:
    """读取「本机可信运行时」专属的宿主网关主机名并校验其域名形态。

    Args:
        name: 环境变量名。
        security_mode: 当前安全模式。
        upstream_host: 运行时上游地址。

    Returns:
        主机名；未配置时返回 None。

    Raises:
        ValueError: 安全模式不是 trusted_single_tenant、上游不是
            host.docker.internal，或主机名不是合规的小写域名。
    """
    value = os.environ.get(name, "")
    if not value:
        return None
    if security_mode != "trusted_single_tenant" or upstream_host != "host.docker.internal":
        raise ValueError(
            f"{name} requires the local trusted runtime"
        )
    if (
        value != value.lower()
        or len(value) > 253
        or "." not in value
        or any(character.isspace() for character in value)
        or not re.fullmatch(
            r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
            r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?",
            value,
        )
    ):
        raise ValueError(f"{name} is invalid")
    return value


def _docker_volume_name_env(name: str) -> str:
    """读取必填的 Docker 卷名并校验其形态。

    Args:
        name: 环境变量名。

    Returns:
        合规的卷名。

    Raises:
        ValueError: 变量缺失、为空，或不符合 Docker 卷名规则。
    """
    value = _required(name)
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value) is None:
        raise ValueError(f"{name} is invalid")
    return value


def _path_env(name: str, default: str, *, must_exist: bool) -> Path:
    """读取路径型环境变量。

    Args:
        name: 环境变量名。
        default: 缺省路径。
        must_exist: 是否要求该路径是已存在的普通文件。

    Returns:
        解析出的路径。

    Raises:
        ValueError: 路径不是绝对路径，或要求存在却不是非符号链接的普通文件。
    """
    path = Path(os.environ.get(name, default))
    if not path.is_absolute():
        raise ValueError(f"{name} must be an absolute path")
    if must_exist and (not path.is_file() or path.is_symlink()):
        raise ValueError(f"{name} must reference a regular file")
    return path


def _secure_directory(path: Path) -> None:
    """以 0700 创建目录，并拒绝符号链接。

    Args:
        path: 目标目录。

    Raises:
        ValueError: 路径本身是符号链接，或创建后仍不是普通目录。
    """
    if path.is_symlink():
        raise ValueError("Workspace Runtime data directory cannot be a symlink")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink() or not path.is_dir():
        raise ValueError("Workspace Runtime data directory is invalid")
    os.chmod(path, 0o700, follow_symlinks=False)


def _install_storage_recovery_script(control_root: Path) -> Path:
    """原子发布 Agent 自带恢复程序，不从工作区或构建镜像加载脚本。

    Args:
        control_root: 控制面目录，作为脚本的落盘位置。

    Returns:
        发布后的脚本路径。

    Raises:
        ValueError: 控制目录不安全、目标已是符号链接，或源文件读取失败。
    """
    _secure_directory(control_root)
    source = Path(__file__).with_name("storage_recovery.py")
    target = control_root / "storage-recovery.py"
    if target.is_symlink():
        raise ValueError("storage recovery script cannot be a symlink")
    fd, temporary = tempfile.mkstemp(prefix="storage-recovery-", dir=control_root)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(source.read_bytes())
            output.flush()
            os.fchmod(output.fileno(), 0o444)
            os.fsync(output.fileno())
        os.replace(temporary, target)
        directory = os.open(control_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return target


def load_config() -> AgentConfig:
    """从环境变量装载并校验全部 Agent 配置。

    Returns:
        校验通过的配置对象。

    Raises:
        ValueError: 安全模式、卷后端、Agent 摘要与镜像引用、数据根、Gateway 参数、
            宿主身份、恢复配额或证书路径不合规；或 ZFS 后端与敌意多租户模式冲突。
    """
    mode = os.environ.get("WORKSPACE_RUNTIME_SECURITY_MODE", "")
    if mode not in {"trusted_single_tenant", "hostile_multi_tenant"}:
        raise ValueError("Workspace Runtime Agent security mode is invalid")
    volume_backend = os.environ.get("WORKSPACE_RUNTIME_VOLUME_BACKEND", "named")
    if volume_backend not in {"named", "loop_ext4", "zfs_dataset"}:
        raise ValueError("Workspace Runtime volume backend is invalid")
    if volume_backend == "zfs_dataset" and mode != "trusted_single_tenant":
        raise ValueError("ZFS dataset backend cannot provide per-workspace inode quotas for hostile multi-tenant hosts")
    agent_digest = _required("WORKSPACE_RUNTIME_AGENT_DIGEST")
    agent_image_reference = _required("WORKSPACE_RUNTIME_AGENT_IMAGE")
    if not agent_image_reference.endswith(f"@{agent_digest}"):
        raise ValueError("Workspace Runtime Agent image digest differs")
    data_root = _path_env(
        "WORKSPACE_RUNTIME_DATA_ROOT",
        "/srv/tenon/workspace-runtime",
        must_exist=False,
    )
    upstream_host = _runtime_upstream_host_env()
    return AgentConfig(
        security_mode=mode,
        gateway_host=_required("WORKSPACE_GATEWAY_HOST"),
        gateway_port=_integer_env(
            "WORKSPACE_GATEWAY_CONTROL_PORT", 8443, minimum=1, maximum=65535
        ),
        gateway_server_name=_required("WORKSPACE_GATEWAY_SERVER_NAME"),
        gateway_fingerprint=_required("WORKSPACE_GATEWAY_CERTIFICATE_SHA256"),
        runtime_upstream_host=upstream_host,
        local_git_host_gateway_host=_local_git_host_gateway_host_env(
            security_mode=mode,
            upstream_host=upstream_host,
        ),
        local_storage_host_gateway_host=_local_storage_host_gateway_host_env(
            security_mode=mode,
            upstream_host=upstream_host,
        ),
        host_id=str(uuid.UUID(_required("WORKSPACE_RUNTIME_HOST_ID"))),
        host_instance_id=str(uuid.UUID(_required("WORKSPACE_RUNTIME_HOST_INSTANCE_ID"))),
        agent_version=os.environ.get("WORKSPACE_RUNTIME_AGENT_VERSION", "1.0.0"),
        agent_digest=agent_digest,
        agent_image_reference=agent_image_reference,
        data_root=data_root,
        ipc_volume_name=_docker_volume_name_env(
            "WORKSPACE_RUNTIME_IPC_VOLUME_NAME"
        ),
        maximum_recovery_bytes=_integer_env(
            "WORKSPACE_RUNTIME_RECOVERY_MAX_BYTES",
            100 * 1024**3,
            minimum=1024**2,
            maximum=10 * 1024**4,
        ),
        image_catalog_file=_path_env(
            "WORKSPACE_RUNTIME_IMAGE_CATALOG_FILE",
            "/run/secrets/workspace_runtime_image_catalog",
            must_exist=True,
        ),
        managed_image_repository=os.environ.get("WORKSPACE_RUNTIME_MANAGED_IMAGE_REPOSITORY", ""),
        volume_backend=volume_backend,
        workspace_trust_enabled=bool(_integer_env(
            "WORKSPACE_RUNTIME_WORKSPACE_TRUST_ENABLED", 0, minimum=0, maximum=1
        )),
        ca_file=_path_env(
            "WORKSPACE_RUNTIME_CA_FILE",
            "/run/secrets/workspace_runtime_ca",
            must_exist=True,
        ),
        certificate_file=_path_env(
            "WORKSPACE_AGENT_CERTIFICATE_FILE",
            "/run/secrets/workspace_agent_certificate",
            must_exist=True,
        ),
        private_key_file=_path_env(
            "WORKSPACE_AGENT_PRIVATE_KEY_FILE",
            "/run/secrets/workspace_agent_private_key",
            must_exist=True,
        ),
        ready_file=_path_env(
            "WORKSPACE_RUNTIME_AGENT_READY_FILE",
            "/run/workspace-runtime-agent/ready",
            must_exist=False,
        ),
    )


def load_image_catalog(path: Path) -> tuple[tuple[str, str], ...]:
    """装载并校验受管镜像目录（摘要到引用的映射）。

    Args:
        path: 目录文件路径。

    Returns:
        (摘要, 引用) 元组序列。

    Raises:
        ValueError: 文件超过 1 MiB、结构或版本不合规、条目数越界，或条目字段不符。
    """
    if path.stat().st_size > 1024 * 1024:
        raise ValueError("Runtime image catalog exceeds the hard size limit")
    value = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_version", "images"}
        or value["schema_version"] != 1
        or not isinstance(value["images"], list)
        or not 1 <= len(value["images"]) <= 128
    ):
        raise ValueError("Runtime image catalog is invalid")
    result = []
    for entry in value["images"]:
        if not isinstance(entry, dict) or set(entry) != {"digest", "reference"}:
            raise ValueError("Runtime image catalog entry is invalid")
        result.append((entry["digest"], entry["reference"]))
    return tuple(result)


def _docker_executable() -> str:
    """定位 docker 可执行文件的绝对路径。

    Returns:
        docker 的绝对路径。

    Raises:
        ValueError: PATH 中找不到 docker，或解析结果不是名为 docker 的绝对路径。
    """
    candidate = shutil.which("docker")
    if candidate is None:
        raise ValueError("Docker executable is unavailable")
    path = Path(candidate)
    if not path.is_absolute() or path.name != "docker":
        raise ValueError("Docker executable is invalid")
    return str(path)


def _docker_daemon_data_root(
    data_root: Path,
    docker_executable: str,
    *,
    container_id: str | None = None,
    run=subprocess.run,
) -> Path:
    """把 Agent 自己的挂载路径翻译成 Docker daemon 可见的路径。

    宿主部署直接使用配置的数据根。容器化部署则通过 Docker socket 找出自身的 bind
    或卷来源，使控制 socket 与一次性 secret 文件能被挂进运行时容器。

    Args:
        data_root: Agent 视角的数据根。
        docker_executable: docker 可执行文件路径。
        container_id: 显式指定的容器 ID；缺省时用 HOSTNAME 推断。
        run: 子进程执行回调，便于测试注入。

    Returns:
        daemon 视角的数据根；无法唯一确定时回退为 Agent 视角的路径。
    """
    identifier = container_id if container_id is not None else os.environ.get("HOSTNAME", "")
    identifiers: list[str] = []
    if re.fullmatch(r"[0-9a-f]{12,64}", identifier):
        identifiers.append(identifier)
    else:
        try:
            listed = run(
                [docker_executable, "ps", "--quiet"],
                check=True,
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return data_root
        identifiers.extend(
            value
            for value in listed.stdout.splitlines()
            if re.fullmatch(r"[0-9a-f]{12,64}", value)
        )
    sources: list[Path] = []
    for current_id in identifiers:
        try:
            completed = run(
                [docker_executable, "inspect", "--format", "{{json .Mounts}}", current_id],
                check=True,
                capture_output=True,
                text=True,
                timeout=5,
            )
            mounts = json.loads(completed.stdout)
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            continue
        if not isinstance(mounts, list):
            continue
        for mount in mounts:
            if not isinstance(mount, dict):
                continue
            source = mount.get("Source")
            if (
                mount.get("Type") not in {"bind", "volume"}
                or mount.get("Destination") != str(data_root)
                or not isinstance(source, str)
            ):
                continue
            candidate = Path(source)
            if (
                not candidate.is_absolute()
                or any(part in {".", ".."} for part in candidate.parts)
                or "," in source
                or any(character.isspace() for character in source)
            ):
                return data_root
            sources.append(candidate)
    return sources[0] if len(sources) == 1 else data_root


async def run(config: AgentConfig, *, ipc_root: Path | None = None) -> None:
    """装配全部组件并运行主循环，直到收到停止信号或某个任务先结束。

    启动阶段依次完成：目录安全化、迁移未完成校验、后端一致性校验、系统能力探测、
    恢复脚本发布、部署自检门；随后建立隧道端点、IPC 管理器、卷控制器与生命周期管理
    器，执行启动对账，最后并发跑隧道、看门狗、卷用量与扩展回执四个循环。

    Args:
        config: 已校验的 Agent 配置。
        ipc_root: IPC 根目录覆盖值，缺省用标准路径。

    Raises:
        ValueError: 目录、后端状态、系统能力或配置不合规。
        StartupGateError: 部署自检门失败。
        RuntimeError: 对账后的运行时无法被唯一观测。
    """
    layout = ManagedVolumeLayout.from_data_root(config.data_root)
    state_database = layout.control_root / "agent.sqlite3"
    secret_root = layout.control_root / "secrets"
    # Agent 与子运行时通过 Docker 托管的 Linux 卷共享 IPC。Docker Desktop 的 bind
    # 挂载可以在 macOS 上创建 Unix socket，但会对这些 socket 的 chown(2) 返回
    # EINVAL，因此这里默认使用受 Docker 管理的卷。
    ipc_root = ipc_root or Path("/run/workspace-runtime-agent/ipc")
    for directory in (
        layout.data_root,
        layout.image_root,
        layout.mount_root,
        layout.state_root,
        layout.control_root,
        layout.maintenance_root,
        secret_root,
        ipc_root,
    ):
        _secure_directory(directory)
    assert_no_unfinished_conversion(layout.control_root)
    config.ready_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    runtime_executable = _docker_executable()
    daemon_data_root = _docker_daemon_data_root(
        layout.data_root,
        runtime_executable,
    )
    if config.volume_backend in {"loop_ext4", "zfs_dataset"} and daemon_data_root != layout.data_root:
        raise ValueError("Workspace Runtime hard-quota volume requires one shared absolute host path")
    # 旧命名卷不能仅靠修改配置变成 loop 镜像：缺少源镜像时停止部署，不创建空卷。
    for state in layout.state_root.glob("*/volume.json"):
        if state.is_symlink() or state.parent.is_symlink() or state.stat().st_size > 64 * 1024:
            raise ValueError("Workspace Runtime volume backend state is invalid")
        record = ManagedVolumeRecord.from_json(json.loads(state.read_text(encoding="utf-8")))
        image_path = layout.image_path(record.volume_id)
        exists = image_path.is_file() and not image_path.is_symlink()
        if (record.storage_backend == "zfs_dataset") != (config.volume_backend == "zfs_dataset") or exists != (config.volume_backend == "loop_ext4"):
            raise ValueError("Workspace Runtime storage backend change requires explicit data migration")
    checks = (probe_system(data_root=layout.data_root, volume_backend=config.volume_backend,
                           daemon_data_root=daemon_data_root, agent_image=config.agent_image_reference)
              if config.volume_backend in {"loop_ext4", "zfs_dataset"} else probe_system(data_root=layout.data_root))
    require_security_capabilities(config.security_mode, checks)
    recovery_script = _install_storage_recovery_script(layout.control_root)
    policy = AgentRuntimePolicy(
        runtime_executable=runtime_executable,
        image_references=load_image_catalog(config.image_catalog_file),
        managed_image_repository=config.managed_image_repository,
        workspace_trust_enabled=config.workspace_trust_enabled,
        storage_recovery_script=str(daemon_data_root / "control" / recovery_script.name),
        network_name="sm-workspace",
        workspace_root=str(layout.mount_root),
        secret_root=str(secret_root),
        ipc_root=str(ipc_root),
        daemon_secret_root=str(daemon_data_root / "control" / "secrets"),
        git_mirror_root=str(layout.data_root / "git-mirror"),
        daemon_git_mirror_root=str(daemon_data_root / "git-mirror"),
        ipc_volume_name=config.ipc_volume_name,
        require_ipc=True,
        local_git_host_gateway_host=config.local_git_host_gateway_host,
        local_storage_host_gateway_host=config.local_storage_host_gateway_host,
    )
    # 部署自检：IPC 卷挂载、宿主 PID/cgroup 命名空间与 cgroupfs 可写性
    # 必须在接受任何运行时 start 请求前验证，否则失败只会以晦涩形态
    # 出现在运行时 start 链中（缺 IPC 卷挂载 → volume-subpath lstat
    # 失败；缺 --pid host / cgroupfs 只读 → cgroup identity /
    # memory.high 失败）。失败即退出，宿主保持未就绪。
    gate_runner = SubprocessCommandRunner()
    try:
        await verify_host_runtime_namespace(
            docker_executable=runtime_executable,
            image_reference=config.agent_image_reference,
            runner=gate_runner,
        )
        await verify_ipc_volume_mount(
            docker_executable=runtime_executable,
            image_reference=config.agent_image_reference,
            volume_name=config.ipc_volume_name,
            ipc_root=ipc_root,
            runner=gate_runner,
        )
    except StartupGateError as error:
        logger.error("Workspace Runtime startup gate failed: %s", error)
        raise
    secret_bundles = AgentRuntimeSecretBundleStore()
    endpoint_ref: dict[str, AgentTunnelEndpoint] = {}

    async def forward_runtime_event(binding, event_type, payload, nonce, deadline):
        """把运行时事件经当前控制隧道转发给 Gateway。

        Args:
            binding: 运行时事件绑定。
            event_type: 事件类型名。
            payload: 事件载荷。
            nonce: 幂等 nonce。
            deadline: 截止时间戳（毫秒）。

        Returns:
            控制面返回的响应。

        Raises:
            RuntimeIpcUnavailable: 控制隧道尚未就绪。
        """
        endpoint = endpoint_ref.get("endpoint")
        if endpoint is None:
            raise RuntimeIpcUnavailable("Runtime control tunnel is unavailable")
        return await endpoint.send_runtime_event(
            binding,
            event_type,
            payload,
            nonce,
            deadline,
        )

    runtime_ipcs = AgentRuntimeIpcManager(
        root=ipc_root,
        event_handler=forward_runtime_event,
        clock_milliseconds=lambda: int(time.time() * 1000),
    )
    bindings = AgentRuntimeBindingRegistry()

    async def _forward_broker_event(binding, payload, nonce, deadline, action_name):
        """把 Broker 的 IPC 请求以动作事件形式转发给控制面。

        Args:
            binding: Broker 侧的绑定身份。
            payload: 请求载荷。
            nonce: 幂等 nonce。
            deadline: 截止时间戳（毫秒）。
            action_name: 对应的控制面动作名。

        Returns:
            控制面返回的响应。

        Raises:
            BrokerIpcUnavailable: 控制隧道或路由不可用，或绑定已过期。
        """
        endpoint = endpoint_ref.get("endpoint")
        route = bindings.route(binding.workspace_id)
        if endpoint is None or route is None:
            raise BrokerIpcUnavailable("Broker control tunnel is unavailable")
        if route.lease_id != binding.lease_id or route.fencing_epoch != binding.fencing_epoch:
            raise BrokerIpcUnavailable("Broker control binding is stale")
        return await endpoint.send_runtime_event(
            AgentRuntimeEventBinding(
                workspace_id=route.workspace_id, host_id=route.host_id,
                host_instance_id=route.host_instance_id, lease_id=route.lease_id,
                fencing_epoch=route.fencing_epoch, placement_version=route.placement_version,
            ),
            "action", {"name": action_name, "input": dict(payload)}, nonce, deadline,
        )

    async def forward_broker_admission(binding, payload, nonce, deadline):
        """转发一次 Broker 准入请求。"""
        return await _forward_broker_event(binding, payload, nonce, deadline, "inference_broker_admit")

    async def forward_broker_settlement(binding, payload, nonce, deadline):
        """转发一次 Broker 结算请求。"""
        return await _forward_broker_event(binding, payload, nonce, deadline, "inference_broker_settle")

    broker_ipcs = AgentBrokerIpcManager(
        root=ipc_root, handler=forward_broker_admission,
        settlement_handler=forward_broker_settlement,
        clock_milliseconds=lambda: int(time.time() * 1000),
    )
    if config.volume_backend == "zfs_dataset":
        from .zfs_dataset import ZfsDatasetClient, ZfsManagedVolumeBackend
        manager = ZfsDatasetClient(Path(os.environ.get("WORKSPACE_RUNTIME_ZFS_SOCKET", "/run/workspace-zfs/helper.sock")))
        managed_backend = ZfsManagedVolumeBackend(layout=layout, manager=manager)
    else:
        managed_backend = PortableManagedVolumeBackend(
            layout=layout,
            helper=LocalLoopVolumeHelper(layout) if config.volume_backend == "loop_ext4" else None,
            docker_volume_manager=(DockerNamedVolumeManager(docker_executable=policy.runtime_executable,
                                                            scanner_image=config.agent_image_reference)
                                   if config.volume_backend == "named" else None),
        )
    volume_controller = WorkspaceVolumeController(
        layout=layout,
        managed_backend=managed_backend,
        maximum_recovery_bytes=config.maximum_recovery_bytes,
    )
    state_store = AgentStateStore(state_database)
    report_volume_usage = _AgentVolumeUsageReporter(
        state_store=state_store,
        endpoint_provider=lambda: endpoint_ref.get("endpoint"),
        host_id=config.host_id,
        host_instance_id=config.host_instance_id,
    )
    runtime_adapter = DockerRuntimeAdapter(
        runtime_executable=policy.runtime_executable,
        network_prefix=policy.network_name,
        observe_image_cache=True,
    )
    image_preparer = RuntimeImagePreparer(runtime_executable=policy.runtime_executable,
        architecture=platform.machine().lower(), reference_for_digest=policy.image_reference,
        runner=SubprocessCommandRunner())
    async def verify_renderer_authority(binding, writer):
        """确认 code-server 权威进程的对端确实属于该受管运行时。

        Args:
            binding: 运行时 IPC 绑定。
            writer: 已建立的连接。

        Returns:
            校验通过时返回 (对端 PID, 进程启动时间)；绑定与本地状态不符或校验
            失败时返回 None。
        """
        pid = peer_process(writer, binding.uid)
        if pid is None:
            return None
        record = await asyncio.to_thread(state_store.get, binding.workspace_id)
        if (
            record is None or record.state != "running" or record.lease_id != binding.lease_id
            or record.highest_fencing_epoch != binding.fencing_epoch
            or record.placement_version != binding.placement_version
            or not record.container_id
        ):
            return None
        identity = await runtime_adapter.verify_renderer_server(record, pid, binding.uid, binding.gid)
        current = await asyncio.to_thread(state_store.get, binding.workspace_id)
        if (
            current is None or current.state != "running"
            or current.lease_id != record.lease_id
            or current.highest_fencing_epoch != record.highest_fencing_epoch
            or current.placement_version != record.placement_version
            or current.container_id != record.container_id
            or current.runtime_id != record.runtime_id
        ):
            return None
        return identity

    async def verify_renderer_extension(binding, writer, server_identity, expected_process):
        """确认扩展侧对端的进程身份与已授权的权威进程一致。

        Args:
            binding: 运行时 IPC 绑定。
            writer: 已建立的连接。
            server_identity: 已校验通过的权威进程身份。
            expected_process: 期望的进程身份。

        Returns:
            一致返回 True；取不到对端 PID 或不一致时返回 False。
        """
        pid = peer_process(writer, binding.uid)
        if pid is None:
            return False
        return await asyncio.to_thread(
            verify_extension_peer, server_identity=server_identity, peer_pid=pid,
            expected_process=expected_process,
        )

    runtime_ipcs.set_server_authority_verifier(verify_renderer_authority, verify_renderer_extension)
    secret_controller = AgentSecretMaterializer(
        root=secret_root,
        resolve=secret_bundles.consume,
    )
    startup_reconcile = await AgentStartupReconciler(
        state=state_store,
        runtime=runtime_adapter,
        volumes=volume_controller,
        secrets=secret_controller,
        ipcs=runtime_ipcs,
        broker_ipcs=broker_ipcs,
        clock=lambda: int(time.time()),
    ).run()
    lifecycle = RuntimeLifecycleManager(
        state=state_store,
        runtime=runtime_adapter,
        volumes=volume_controller,
        compiler=DockerRuntimePlanCompiler(policy),
        clock=lambda: int(time.time()),
        secrets=secret_controller,
        ipcs=runtime_ipcs,
        broker_ipcs=broker_ipcs,
        report_volume_usage=report_volume_usage,
        # 复用受控数据根下的 bare repository cache。RuntimeLifecycleManager
        # 在 Secret 物化后用同一把 deploy key 验证 mirror，命中时才会把该
        # 目录以只读 bind mount 注入 code-server；因此不会把 Agent 宿主
        # 目录或未校验的 Git 路径暴露给 Workspace。
        git_mirror_cache=LocalBareRepoMirrorCache(data_root=layout.data_root),
        image_preparer=image_preparer,
    )
    async def revoke_route(binding) -> None:
        """租约丢失时的路由吊销钩子；路由随绑定注销自然失效，故为空实现。

        Args:
            binding: 运行时绑定。
        """
        return None

    async def fence_runtime(binding) -> None:
        """租约丢失后强制围栏该运行时，并注销其绑定。

        Args:
            binding: 运行时绑定。
        """
        result = await lifecycle.stop(
            _lease_loss_stop_command(
                binding,
                request_id=str(uuid.uuid4()),
            )
        )
        bindings.unregister(
            binding.workspace_id,
            fencing_epoch=result.fencing_epoch,
        )

    watchdog = RuntimeLeaseWatchdog(
        policy=LeaseLostPolicy(30, 180, 180),
        clock=time.time,
        revoke_route=revoke_route,
        fence_runtime=fence_runtime,
    )
    for record in startup_reconcile.recovered_runtime_records:
        runtime_ipcs.mark_recovered_epoch(record.workspace_id, record.highest_fencing_epoch)
        observation = await runtime_adapter.inspect_workspace(record.workspace_id)
        if (
            observation is None
            or observation.container_port is None
            or observation.local_port is None
        ):
            raise RuntimeError("reconciled Runtime inspection is unavailable")
        binding = AgentRuntimeBinding(
            workspace_id=record.workspace_id,
            host_id=config.host_id,
            host_instance_id=config.host_instance_id,
            lease_id=record.lease_id,
            fencing_epoch=record.highest_fencing_epoch,
            placement_version=record.placement_version,
            container_port=observation.container_port,
            state="running",
            local_port=observation.local_port,
        )
        bindings.register(binding)
        try:
            watchdog.register(
                workspace_id=record.workspace_id,
                lease_id=record.lease_id,
                fencing_epoch=record.highest_fencing_epoch,
                placement_version=record.placement_version,
                storage_mode=record.storage_mode,
                expires_at=record.lease_expires_at,
            )
        except BaseException:
            bindings.unregister(
                record.workspace_id,
                fencing_epoch=record.highest_fencing_epoch,
            )
            raise
    async def persist_lease_renewal(renewed_lease) -> None:
        """把续租后的到期时间落回本地状态存储。

        Args:
            renewed_lease: 已续租的租约信息。
        """
        await asyncio.to_thread(
            state_store.renew_lease,
            workspace_id=renewed_lease.workspace_id,
            lease_id=renewed_lease.lease_id,
            fencing_epoch=renewed_lease.fencing_epoch,
            placement_version=renewed_lease.placement_version,
            expires_at=int(renewed_lease.expires_at),
            now=int(time.time()),
        )

    delivered_extension_receipts: dict[str, int] = {}

    async def deliver_extension_receipt(
        *, workspace_id: str, lease_id: str, fencing_epoch: int, placement_version: int,
    ) -> bool:
        """把待下发的扩展回执经控制面送达工作区，同一修订版只成功送达一次。

        Args:
            workspace_id: 工作区 ID。
            lease_id: 租约 ID。
            fencing_epoch: 围栏代次。
            placement_version: 放置版本。

        Returns:
            送达完成或本就无需送达时返回 True。

        Raises:
            RuntimeError: 控制面响应结构不合规，或未确认已应用。
        """
        receipt = await volume_controller.read_extension_receipt(workspace_id)
        if receipt is None:
            return True
        revision = receipt["manifest_revision"]
        if delivered_extension_receipts.get(workspace_id) == revision:
            return True
        response = await forward_runtime_event(
            AgentRuntimeEventBinding(
                workspace_id=workspace_id,
                host_id=config.host_id,
                host_instance_id=config.host_instance_id,
                lease_id=lease_id,
                fencing_epoch=fencing_epoch,
                placement_version=placement_version,
            ),
            "action",
            {"name": "extension_receipt", "input": {"receipt": receipt}},
            str(uuid.uuid4()),
            int(time.time() * 1000) + 15_000,
        )
        if not isinstance(response, dict) or response.get("state") != "applied":
            raise RuntimeError("workspace extension receipt response is invalid")
        delivered_extension_receipts[workspace_id] = revision
        return True

    async def start_runtime(command):
        """启动运行时，并在成功后尽力下发扩展回执。

        回执下发失败只记警告不改启动结论，由周期任务继续重放。

        Args:
            command: 启动命令。

        Returns:
            生命周期管理器返回的启动结果。
        """
        result = await lifecycle.start(command)
        try:
            await deliver_extension_receipt(
                workspace_id=command.spec.workspace_id,
                lease_id=command.lease.lease_id,
                fencing_epoch=command.lease.fencing_epoch,
                placement_version=command.lease.placement_version,
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # 启动成功不应被短暂的控制面断线拖成失败；周期任务会继续重放。
            logger.warning(
                "Workspace extension receipt delivery deferred for %s: %s",
                command.spec.workspace_id,
                type(error).__name__,
            )
        return result

    router = AgentControlMessageRouter(
        host_id=config.host_id,
        host_instance_id=config.host_instance_id,
        watchdog=watchdog,
        bindings=bindings,
        start_runtime=start_runtime,
        stop_runtime=lifecycle.stop,
        ensure_runtime_absent=lifecycle.ensure_absent,
        take_start_failure=lifecycle.take_start_failure,
        create_recovery_point=volume_controller.create_recovery_point,
        migrate_volume=volume_controller.migrate_volume,
        restore_recovery_point=volume_controller.restore_recovery_point,
        delete_recovery_point=volume_controller.delete_recovery_point,
        delete_volume=volume_controller.delete_volume,
        persist_lease_renewal=persist_lease_renewal,
        secret_bundles=secret_bundles,
        notify_stop_imminent=lifecycle.notify_stop_imminent,
        prepare_image=image_preparer.prepare,
    )

    async def refresh_runtime_port(binding: AgentRuntimeBinding) -> int:
        """在新建入口流前重新确认运行时身份，并返回当前已发布的回环端口。

        Args:
            binding: 运行时绑定。

        Returns:
            当前宿主回环侧端口。

        Raises:
            RuntimeError: 受管运行时不可用，或本地状态与观测在任一字段上与绑定不符。
        """
        record = await asyncio.to_thread(state_store.get, binding.workspace_id)
        observation = await runtime_adapter.inspect_workspace(binding.workspace_id)
        if record is None or observation is None:
            raise RuntimeError("managed Runtime is unavailable during port refresh")
        if (
            record.state != "running"
            or record.workspace_id != binding.workspace_id
            or record.lease_id != binding.lease_id
            or record.highest_fencing_epoch != binding.fencing_epoch
            or record.placement_version != binding.placement_version
            or record.container_id != observation.container_id
            or record.runtime_id != observation.runtime_id
            or record.spec_sha256 != observation.spec_sha256
            or observation.workspace_id != binding.workspace_id
            or observation.fencing_epoch != binding.fencing_epoch
            or observation.placement_version != binding.placement_version
            or observation.container_port != binding.container_port
            or observation.local_port is None
            or not observation.managed
            or not observation.running
            or not observation.healthy
        ):
            raise RuntimeError("managed Runtime differs during port refresh")
        return observation.local_port

    endpoint = AgentTunnelEndpoint(
        bindings=bindings,
        control_router=router,
        maximum_streams_per_host=2048,
        maximum_streams_per_workspace=32,
        maximum_frame_bytes=64 * 1024,
        maximum_window_bytes=4 * 1024**2,
        maximum_pending_bytes_per_stream=2 * 1024**2,
        runtime_upstream_host=config.runtime_upstream_host,
        refresh_runtime_port=refresh_runtime_port,
    )
    endpoint_ref["endpoint"] = endpoint
    certificate_verifier = RuntimePeerCertificateVerifier(
        ca_certificates_pem=(config.ca_file.read_bytes(),)
    )
    client = AgentReverseTunnelClient(
        gateway_host=config.gateway_host,
        gateway_port=config.gateway_port,
        server_hostname=config.gateway_server_name,
        ssl_context=create_agent_client_ssl_context(
            ca_file=config.ca_file,
            certificate_file=config.certificate_file,
            private_key_file=config.private_key_file,
        ),
        certificate_verifier=certificate_verifier,
        expected_gateway_fingerprint_sha256=config.gateway_fingerprint,
        host_id=config.host_id,
        host_instance_id=config.host_instance_id,
        agent_version=config.agent_version,
        agent_digest=config.agent_digest,
        bindings=bindings,
        endpoint=endpoint,
        clock=lambda: int(time.time()),
        capability_checks=checks if config.volume_backend in {'loop_ext4', 'zfs_dataset'} else None,
        image_preparation_supported=bool(_integer_env(
            'WORKSPACE_RUNTIME_IMAGE_PREPARATION_V1', 0, minimum=0, maximum=1
        )),
    )
    stopped = asyncio.Event()

    async def tunnel_loop() -> None:
        """反向隧道主循环：断线后按指数退避重连，直到收到停止信号。"""
        delay = 1
        while not stopped.is_set():
            try:
                await client.run_once()
            except asyncio.CancelledError:
                raise
            except (OSError, ValueError, asyncio.IncompleteReadError) as error:
                # 控制载荷刻意不含任何 secret 取值。这里保持重连循环存活，但让校验
                # 失败可被诊断。
                logger.warning(
                    "Workspace Runtime control tunnel disconnected: %s: %s",
                    type(error).__name__,
                    " ".join(str(error).split())[:256],
                )
                delay = min(delay * 2, 30)
            else:
                delay = 1
            if not stopped.is_set():
                await asyncio.sleep(delay)

    async def watchdog_loop() -> None:
        """每秒推进一次租约看门狗，并刷新就绪标记文件。"""
        while not stopped.is_set():
            await watchdog.tick()
            config.ready_file.touch(mode=0o600, exist_ok=True)
            await asyncio.sleep(1)

    async def volume_usage_loop() -> None:
        """每 60 秒扫描一轮卷用量并上报，单轮失败不影响后续轮次。"""
        while not stopped.is_set():
            await asyncio.sleep(60)
            if stopped.is_set():
                return
            try:
                await _deliver_volume_usage_once(
                    state_store=state_store,
                    volume_controller=volume_controller,
                    report_volume_usage=report_volume_usage,
                )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.warning(
                    "Workspace Runtime volume usage scan loop failed: %s",
                    type(error).__name__,
                )

    async def extension_receipt_loop() -> None:
        """每 5 秒为全部运行中的绑定重放扩展回执。"""
        while not stopped.is_set():
            await asyncio.sleep(5)
            for binding in bindings.snapshot():
                if binding.state != "running":
                    continue
                try:
                    await deliver_extension_receipt(
                        workspace_id=binding.workspace_id,
                        lease_id=binding.lease_id,
                        fencing_epoch=binding.fencing_epoch,
                        placement_version=binding.placement_version,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    logger.warning(
                        "Workspace extension receipt delivery failed for %s: %s",
                        binding.workspace_id,
                        type(error).__name__,
                    )

    config.ready_file.touch(mode=0o600, exist_ok=True)
    tasks = (
        asyncio.create_task(tunnel_loop()),
        asyncio.create_task(watchdog_loop()),
        asyncio.create_task(volume_usage_loop()),
        asyncio.create_task(extension_receipt_loop()),
    )
    for task in tasks:
        task.add_done_callback(lambda _: stopped.set())
    loop = asyncio.get_running_loop()
    for name in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(name, stopped.set)
    try:
        await stopped.wait()
    finally:
        await client.close()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await image_preparer.close()
        await runtime_ipcs.close()
        await broker_ipcs.close()
        config.ready_file.unlink(missing_ok=True)


def healthcheck() -> int:
    """按就绪标记文件的年龄判断 Agent 是否健康。

    Returns:
        标记文件存在且年龄不超过 10 秒返回 0；否则返回 1。
    """
    ready_file = _path_env(
        "WORKSPACE_RUNTIME_AGENT_READY_FILE",
        "/run/workspace-runtime-agent/ready",
        must_exist=False,
    )
    try:
        age = time.time() - ready_file.stat().st_mtime
    except OSError:
        return 1
    return 0 if 0 <= age <= 10 else 1


def main() -> int:
    """命令行入口：健康检查、配置自检或持部署锁运行 Agent。

    Returns:
        进程退出码，正常路径为 0。

    Raises:
        ValueError: 配置或镜像目录不合规。
    """
    parser = argparse.ArgumentParser(description="Workspace Runtime Agent")
    parser.add_argument("--healthcheck", action="store_true")
    parser.add_argument("--check-config", action="store_true")
    arguments = parser.parse_args()
    if arguments.healthcheck:
        return healthcheck()
    config = load_config()
    catalog = load_image_catalog(config.image_catalog_file)
    runtime_executable = _docker_executable()
    layout = ManagedVolumeLayout.from_data_root(config.data_root)
    daemon_data_root = _docker_daemon_data_root(config.data_root, runtime_executable)
    AgentRuntimePolicy(
        runtime_executable=runtime_executable,
        image_references=catalog,
        managed_image_repository=config.managed_image_repository,
        workspace_trust_enabled=config.workspace_trust_enabled,
        network_name="sm-workspace",
        workspace_root=str(layout.mount_root),
        secret_root=str(layout.control_root / "secrets"),
        ipc_root="/run/workspace-runtime-agent/ipc",
        daemon_secret_root=str(daemon_data_root / "control" / "secrets"),
        git_mirror_root=str(layout.data_root / "git-mirror"),
        daemon_git_mirror_root=str(daemon_data_root / "git-mirror"),
        ipc_volume_name=config.ipc_volume_name,
        require_ipc=True,
        local_git_host_gateway_host=config.local_git_host_gateway_host,
        local_storage_host_gateway_host=config.local_storage_host_gateway_host,
    )
    if arguments.check_config:
        return 0
    with deployment_lock(layout.control_root):
        asyncio.run(run(config))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
