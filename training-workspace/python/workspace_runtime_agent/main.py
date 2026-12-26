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
        if not callable(endpoint_provider):
            raise TypeError("Runtime event endpoint provider is invalid")
        self._state = state_store
        self._endpoint_provider = endpoint_provider
        self._host_id = host_id
        self._host_instance_id = host_instance_id
        self._clock = clock_milliseconds or (lambda: int(time.time() * 1000))
        self._nonce_factory = nonce_factory or (lambda: str(uuid.uuid4()))

    async def __call__(self, workspace_id, fencing_epoch, usage) -> None:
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
    security_mode: str
    gateway_host: str
    gateway_port: int
    gateway_server_name: str
    gateway_fingerprint: str
    runtime_upstream_host: str
    local_git_host_gateway_host: str | None
    local_storage_host_gateway_host: str | None
    host_id: str
    host_instance_id: str
    agent_version: str
    agent_digest: str
    agent_image_reference: str
    data_root: Path
    ipc_volume_name: str
    maximum_recovery_bytes: int
    image_catalog_file: Path
    ca_file: Path
    certificate_file: Path
    private_key_file: Path
    ready_file: Path
    managed_image_repository: str = ""
    volume_backend: str = "named"
    workspace_trust_enabled: bool = False


def _integer_env(name: str, default: int, *, minimum: int, maximum: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError as error:
        raise ValueError(f"{name} must be an integer") from error
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} is outside the allowed range")
    return value


def _required(name: str) -> str:
    value = os.environ.get(name, "")
    if not value or value != value.strip():
        raise ValueError(f"{name} is required")
    return value


def _runtime_upstream_host_env() -> str:
    value = os.environ.get("WORKSPACE_RUNTIME_UPSTREAM_HOST", "127.0.0.1")
    if value not in {"127.0.0.1", "host.docker.internal"}:
        raise ValueError("WORKSPACE_RUNTIME_UPSTREAM_HOST is invalid")
    return value


def _local_git_host_gateway_host_env(*, security_mode: str, upstream_host: str) -> str | None:
    return _local_host_gateway_host_env(
        "WORKSPACE_RUNTIME_LOCAL_GIT_HOST_GATEWAY_HOST",
        security_mode=security_mode,
        upstream_host=upstream_host,
    )


def _local_storage_host_gateway_host_env(*, security_mode: str, upstream_host: str) -> str | None:
    return _local_host_gateway_host_env(
        "WORKSPACE_RUNTIME_LOCAL_STORAGE_HOST_GATEWAY_HOST",
        security_mode=security_mode,
        upstream_host=upstream_host,
    )


def _local_host_gateway_host_env(
    name: str, *, security_mode: str, upstream_host: str
) -> str | None:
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
    value = _required(name)
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value) is None:
        raise ValueError(f"{name} is invalid")
    return value


def _path_env(name: str, default: str, *, must_exist: bool) -> Path:
    path = Path(os.environ.get(name, default))
    if not path.is_absolute():
        raise ValueError(f"{name} must be an absolute path")
    if must_exist and (not path.is_file() or path.is_symlink()):
        raise ValueError(f"{name} must reference a regular file")
    return path


def _secure_directory(path: Path) -> None:
    if path.is_symlink():
        raise ValueError("Workspace Runtime data directory cannot be a symlink")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink() or not path.is_dir():
        raise ValueError("Workspace Runtime data directory is invalid")
    os.chmod(path, 0o700, follow_symlinks=False)


def _install_storage_recovery_script(control_root: Path) -> Path:
    """原子发布 Agent 自带恢复程序，不从工作区或构建镜像加载脚本。"""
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
    """Translate the Agent's own mount to the path visible to Docker daemon.

    Host deployments use the configured data root directly. Containerized Agents
    discover their own bind or volume source through the Docker socket so control
    sockets and one-shot secret files can be mounted into Runtime containers.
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
    layout = ManagedVolumeLayout.from_data_root(config.data_root)
    state_database = layout.control_root / "agent.sqlite3"
    secret_root = layout.control_root / "secrets"
    # The Agent and child Runtimes share IPC through a Docker-managed Linux
    # volume.  Docker Desktop bind mounts can create Unix sockets on macOS but
    # reject chown(2) on those sockets with EINVAL.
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
        return await _forward_broker_event(binding, payload, nonce, deadline, "inference_broker_admit")

    async def forward_broker_settlement(binding, payload, nonce, deadline):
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
        return None

    async def fence_runtime(binding) -> None:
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
        delay = 1
        while not stopped.is_set():
            try:
                await client.run_once()
            except asyncio.CancelledError:
                raise
            except (OSError, ValueError, asyncio.IncompleteReadError) as error:
                # Control payloads deliberately never include secret values.  Keep the
                # reconnect loop alive, but make validation failures diagnosable.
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
        while not stopped.is_set():
            await watchdog.tick()
            config.ready_file.touch(mode=0o600, exist_ok=True)
            await asyncio.sleep(1)

    async def volume_usage_loop() -> None:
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
