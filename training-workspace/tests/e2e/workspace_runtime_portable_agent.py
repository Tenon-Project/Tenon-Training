from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import os
import re
import secrets
import stat
import subprocess
import traceback
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from workspace_runtime_agent.adapters import (
    DockerRuntimeAdapter as ProductionDockerRuntimeAdapter,
    SubprocessCommandRunner,
)
from workspace_runtime_agent.managed_volume_backend import (
    DockerCommandResult,
    DockerManagedVolumeHelper as ProductionDockerManagedVolumeHelper,
)
from workspace_runtime_agent.enrollment import probe_system as production_probe_system
from workspace_runtime_agent.ipc import AgentRuntimeIpcManager, RuntimeIpcMount, RuntimeIpcUnavailable
from workspace_runtime_agent.runtime import (
    AgentRuntimePolicy as ProductionAgentRuntimePolicy,
    DockerRuntimePlanCompiler as ProductionDockerRuntimePlanCompiler,
    RuntimeLifecycleManager as ProductionRuntimeLifecycleManager,
    RuntimePolicyError,
)
from workspace_runtime_agent.tunnel import AgentTunnelEndpoint as ProductionAgentTunnelEndpoint


_PORTABLE_E2E_FLAG = "WORKSPACE_RUNTIME_PORTABLE_E2E"
_PORTABLE_FORCE_STOP_FLAG = "WORKSPACE_RUNTIME_PORTABLE_FORCE_STOP_WITHOUT_IPC"
_PORTABLE_LOCAL_GIT_HOST = re.compile(
    r"^(?:localhost|workspace-[0-9a-f]{12}\.localhost)$"
)
_PORTABLE_LOOPBACK_HTTP_FLAG = "SM_WORKSPACE_E2E_ALLOW_LOOPBACK_HTTP"
_PORTABLE_E2E_INGRESS_IP_FLAG = "WORKSPACE_RUNTIME_PORTABLE_E2E_INGRESS_IP"
_PORTABLE_LEGACY_PANEL_PORT = 8000
# The portable Agent joins each private Workspace network with this alias.
# A Docker Desktop runtime cannot reach the Agent container through
# host.docker.internal: that name terminates at the Docker VM host, not at the
# Agent's loopback listener.  Keep this name private to the per-Workspace
# network and authenticate every connection with the mounted one-time token.
_PORTABLE_IPC_BRIDGE_HOST = "sm-workspace-agent-ipc"
_PORTABLE_IPC_BRIDGE_TOKEN_PATH = "/run/secrets/workspace-ipc-bridge-token"
_PORTABLE_IPC_BRIDGE_PREAMBLE = b"SMIPC1 "
_PORTABLE_IPC_BRIDGE_CONNECTION_LIMIT = 8
_PORTABLE_IPC_BRIDGE_TOKEN_BYTES = 32
_PORTABLE_EGRESS_PROXY_HOST = "sm-egress-proxy"
_PORTABLE_EGRESS_PROXY_PORT = 8080
_IO_THROTTLE_OPTIONS = frozenset(
    {
        "--device-read-bps",
        "--device-write-bps",
        "--device-read-iops",
        "--device-write-iops",
    }
)


@dataclass
class _PortableIpcBridge:
    server: asyncio.AbstractServer
    token: str
    token_path: Path
    host_socket: Path
    writers: set[asyncio.StreamWriter]


class PortableDockerDesktopIpcManager(AgentRuntimeIpcManager):
    """Test-only authenticated TCP-to-UDS relay for Docker Desktop.

    Docker Desktop cannot forward an AF_UNIX bind mount from the macOS process
    to a Linux VM container.  Keep the production IPC manager unchanged: this
    portable E2E adapter binds a short-lived loopback port, requires a unique
    mounted token before it opens the existing peer-checked Unix socket, and
    tears down both token and listener with the runtime fencing epoch.
    """

    def __init__(self, *, root: Path, **kwargs: object) -> None:
        _require_test_only_mode()
        super().__init__(root=root, **kwargs)
        # IPC sockets stay in the Docker-managed volume, but the bridge token
        # must live under the Agent data mount so the Docker daemon can bind it.
        self._bridge_root = _portable_bridge_data_root(root)
        self._bridges: dict[tuple[str, int], _PortableIpcBridge] = {}

    async def prepare(self, command):
        mount = await super().prepare(command)
        binding = await self.binding(
            command.spec.workspace_id,
            command.lease.fencing_epoch,
        )
        token = secrets.token_urlsafe(_PORTABLE_IPC_BRIDGE_TOKEN_BYTES)
        token_path = self._bridge_token_path(
            binding.workspace_id,
            binding.fencing_epoch,
        )
        self._write_token(token_path, token)
        try:
            server = await asyncio.start_server(
                lambda reader, writer: self._schedule_bridge_client(
                    binding.workspace_id,
                    binding.fencing_epoch,
                    reader,
                    writer,
                ),
                # The listener is reachable only from the ephemeral private
                # Workspace network.  Binding loopback here would expose a
                # port that the Runtime cannot route to on Docker Desktop.
                host="0.0.0.0",
                port=0,
                limit=512,
            )
            sockets = tuple(server.sockets or ())
            if len(sockets) != 1:
                raise RuntimeError("portable IPC bridge listener is unavailable")
            port = int(sockets[0].getsockname()[1])
            if not 1024 <= port <= 65535:
                raise RuntimeError("portable IPC bridge listener port is invalid")
            self._bridges[(binding.workspace_id, binding.fencing_epoch)] = (
                _PortableIpcBridge(
                    server=server,
                    token=token,
                    token_path=token_path,
                    host_socket=binding.host_socket,
                    writers=set(),
                )
            )
        except BaseException:
            self._remove_token(token_path)
            await super().cleanup(binding.workspace_id, binding.fencing_epoch)
            raise
        return replace(
            mount,
            bridge_host=_PORTABLE_IPC_BRIDGE_HOST,
            bridge_port=port,
            bridge_token_host_path=token_path,
            bridge_token_container_path=_PORTABLE_IPC_BRIDGE_TOKEN_PATH,
        )

    async def cleanup(self, workspace_id: str, fencing_epoch: int) -> None:
        bridge = self._bridges.pop((workspace_id, fencing_epoch), None)
        if bridge is not None:
            bridge.server.close()
            await bridge.server.wait_closed()
            writers = tuple(bridge.writers)
            bridge.writers.clear()
            for writer in writers:
                writer.close()
            await asyncio.gather(
                *(writer.wait_closed() for writer in writers),
                return_exceptions=True,
            )
            self._remove_token(bridge.token_path)
        await super().cleanup(workspace_id, fencing_epoch)

    async def reconcile_orphans(self, valid_epochs) -> int:
        removed = await super().reconcile_orphans(valid_epochs)
        await asyncio.to_thread(
            self._reconcile_bridge_tokens,
            valid_epochs,
        )
        return removed

    def _schedule_bridge_client(
        self,
        workspace_id: str,
        fencing_epoch: int,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        bridge = self._bridges.get((workspace_id, fencing_epoch))
        if bridge is None or len(bridge.writers) >= _PORTABLE_IPC_BRIDGE_CONNECTION_LIMIT:
            writer.close()
            return
        bridge.writers.add(writer)
        task = asyncio.create_task(self._handle_bridge_client(bridge, reader, writer))
        task.add_done_callback(self._consume_client_exception)

    async def _handle_bridge_client(
        self,
        bridge: _PortableIpcBridge,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        upstream_writer: asyncio.StreamWriter | None = None
        try:
            preamble = await asyncio.wait_for(reader.readline(), timeout=5)
            expected = _PORTABLE_IPC_BRIDGE_PREAMBLE + bridge.token.encode("ascii") + b"\n"
            if not hmac.compare_digest(preamble, expected):
                return
            upstream_reader, upstream_writer = await asyncio.open_unix_connection(
                bridge.host_socket
            )
            await self._relay_pair(reader, writer, upstream_reader, upstream_writer)
        except (asyncio.TimeoutError, ConnectionError, OSError):
            return
        finally:
            bridge.writers.discard(writer)
            writer.close()
            if upstream_writer is not None:
                upstream_writer.close()
            await asyncio.gather(
                writer.wait_closed(),
                *(() if upstream_writer is None else (upstream_writer.wait_closed(),)),
                return_exceptions=True,
            )

    @staticmethod
    async def _relay_pair(
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        upstream_reader: asyncio.StreamReader,
        upstream_writer: asyncio.StreamWriter,
    ) -> None:
        async def relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            while True:
                chunk = await reader.read(64 * 1024)
                if not chunk:
                    return
                writer.write(chunk)
                await writer.drain()

        client_to_upstream = asyncio.create_task(relay(client_reader, upstream_writer))
        upstream_to_client = asyncio.create_task(relay(upstream_reader, client_writer))
        done, pending = await asyncio.wait(
            (client_to_upstream, upstream_to_client),
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        await asyncio.gather(*done, *pending, return_exceptions=True)

    def _bridge_token_path(self, workspace_id: str, fencing_epoch: int) -> Path:
        return self._bridge_root / workspace_id / f"{fencing_epoch}.token"

    @staticmethod
    def _write_token(path: Path, token: str) -> None:
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        metadata = path.parent.lstat()
        if path.parent.is_symlink() or not stat.S_ISDIR(metadata.st_mode):
            raise RuntimeError("portable IPC bridge directory is unsafe")
        os.chmod(path.parent, 0o700)
        descriptor = os.open(
            path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o400,
        )
        try:
            os.write(descriptor, token.encode("ascii") + b"\n")
            os.fchmod(descriptor, 0o400)
        finally:
            os.close(descriptor)

    @staticmethod
    def _remove_token(path: Path) -> None:
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            return
        if path.is_symlink() or not stat.S_ISREG(metadata.st_mode):
            raise RuntimeError("portable IPC bridge token is unsafe")
        path.unlink()
        try:
            path.parent.rmdir()
            path.parent.parent.rmdir()
        except OSError:
            return

    def _reconcile_bridge_tokens(self, valid_epochs) -> None:
        if not self._bridge_root.exists():
            return
        root_metadata = self._bridge_root.lstat()
        if self._bridge_root.is_symlink() or not stat.S_ISDIR(root_metadata.st_mode):
            raise RuntimeError("portable IPC bridge root is unsafe")
        normalized = {}
        for workspace_id, fencing_epoch in valid_epochs.items():
            workspace = str(UUID(workspace_id))
            if workspace != workspace_id or (
                isinstance(fencing_epoch, bool)
                or not isinstance(fencing_epoch, int)
                or fencing_epoch < 1
            ):
                raise RuntimeError("portable IPC bridge reconcile epoch is invalid")
            normalized[workspace] = fencing_epoch
        stale_tokens: list[Path] = []
        for workspace_directory in sorted(self._bridge_root.iterdir()):
            if workspace_directory.is_symlink() or not workspace_directory.is_dir():
                raise RuntimeError("portable IPC bridge workspace directory is unsafe")
            workspace_id = str(UUID(workspace_directory.name))
            if workspace_id != workspace_directory.name:
                raise RuntimeError("portable IPC bridge workspace id is invalid")
            for token_path in sorted(workspace_directory.iterdir()):
                if token_path.is_symlink() or not stat.S_ISREG(token_path.lstat().st_mode):
                    raise RuntimeError("portable IPC bridge token is unsafe")
                if not token_path.name.endswith(".token"):
                    raise RuntimeError("portable IPC bridge token name is invalid")
                try:
                    fencing_epoch = int(token_path.stem)
                except ValueError as error:
                    raise RuntimeError("portable IPC bridge token epoch is invalid") from error
                if fencing_epoch < 1:
                    raise RuntimeError("portable IPC bridge token epoch is invalid")
                if normalized.get(workspace_id) != fencing_epoch:
                    stale_tokens.append(token_path)
        for token_path in stale_tokens:
            self._remove_token(token_path)


def _require_test_only_mode() -> None:
    if os.environ.get(_PORTABLE_E2E_FLAG) != "1":
        raise RuntimeError(
            "portable Workspace Runtime is test-only; "
            f"set {_PORTABLE_E2E_FLAG}=1 explicitly"
        )


def portable_forced_stop_command(command):
    """Docker Desktop 无法透传宿主 Unix socket 时显式降级为强制停止。"""
    _require_test_only_mode()
    if os.environ.get(_PORTABLE_FORCE_STOP_FLAG) != "1":
        raise RuntimeError(
            "portable force-stop fallback requires "
            f"{_PORTABLE_FORCE_STOP_FLAG}=1"
        )
    return replace(command, reason="admin_forced")


def remove_host_unsupported_io_throttles(argv: tuple[str, ...]) -> tuple[str, ...]:
    result: list[str] = []
    seen: set[str] = set()
    index = 0
    while index < len(argv):
        item = argv[index]
        if item not in _IO_THROTTLE_OPTIONS:
            result.append(item)
            index += 1
            continue
        if item in seen:
            raise ValueError(f"duplicate portable IO throttle option: {item}")
        if index + 1 >= len(argv):
            raise ValueError(f"portable IO throttle option is missing a value: {item}")
        value = argv[index + 1]
        if not value.startswith("/dev/") or ":" not in value:
            raise ValueError(f"portable IO throttle value is invalid: {item}")
        seen.add(item)
        index += 2
    # The production compiler emits the four device options only when the
    # underlying managed-volume backend exposes a block device.  Docker
    # Desktop volumes do not, so an entirely absent set is valid and must not
    # turn a successful plan into a portable-test-only failure.  A partial set
    # remains a production compiler contract violation.
    if seen and seen != _IO_THROTTLE_OPTIONS:
        missing = ", ".join(sorted(_IO_THROTTLE_OPTIONS - seen))
        raise ValueError(
            f"production compiler emitted incomplete IO throttles: {missing}"
        )
    return tuple(result)


def insert_portable_create_options(
    argv: tuple[str, ...], options: tuple[str, ...]
) -> tuple[str, ...]:
    """Insert test-only Docker create options before the immutable image.

    Docker accepts all create options before the image reference only.  Keeping
    that final argument intact also preserves the production adapter's
    compiler-bound validation instead of weakening it for Docker Desktop.
    """
    if (
        len(argv) < 3
        or argv[1] != "create"
        or not isinstance(argv[-1], str)
        or not argv[-1]
    ):
        raise RuntimePolicyError("portable Docker create plan is invalid")
    if any(not isinstance(option, str) or not option for option in options):
        raise RuntimePolicyError("portable Docker create options are invalid")
    return (*argv[:-1], *options, argv[-1])


def remove_portable_ipc_volume_mount(
    argv: tuple[str, ...],
) -> tuple[str, ...]:
    """Remove only the Unix-socket volume mount replaced by the TCP bridge."""
    result: list[str] = []
    removed = 0
    index = 0
    while index < len(argv):
        item = argv[index]
        if item != "--mount":
            result.append(item)
            index += 1
            continue
        if index + 1 >= len(argv):
            raise RuntimePolicyError("portable Runtime mount is incomplete")
        mount = argv[index + 1]
        if (
            "type=volume," in mount
            and "dst=/run/tenon,readonly," in mount
            and "volume-subpath=" in mount
        ):
            removed += 1
            index += 2
            continue
        result.extend((item, mount))
        index += 2
    if removed != 1:
        raise RuntimePolicyError("portable Runtime IPC volume mount is invalid")
    return tuple(result)


def portable_local_git_network_overrides(
    environment: tuple[tuple[str, str], ...],
) -> tuple[str, ...]:
    """Return the narrow Docker Desktop bridge required by the local browser E2E.

    The browser reaches the stable local public endpoint through HTTP port 80.
    Inside a Docker runtime, loopback-style names resolve to the runtime's own
    loopback before Docker DNS can apply the Nginx alias. The E2E therefore
    injects only the current Nginx private egress address for the exact local
    host before the container starts. Production compiler output never
    contains this loopback-only bridge.
    """
    _require_test_only_mode()
    values = dict(environment)
    panel_url = str(values.get("SM_PANEL_PUBLIC_URL") or "")
    parsed = urlsplit(panel_url)
    # Non-browser portable tests continue to exercise the production compiler
    # without adding any host alias or insecure-transport switch.
    if parsed.scheme != "http":
        return ()
    try:
        port = parsed.port if parsed.port is not None else 80
    except ValueError as exc:
        raise RuntimePolicyError("portable Panel URL has an invalid port") from exc
    legacy_loopback_port = port == _PORTABLE_LEGACY_PANEL_PORT
    if (
        parsed.hostname is None
        or _PORTABLE_LOCAL_GIT_HOST.fullmatch(parsed.hostname) is None
        or port != 80 and not legacy_loopback_port
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
    ):
        raise RuntimePolicyError("portable local Panel URL is invalid")
    ingress_raw = str(os.environ.get(_PORTABLE_E2E_INGRESS_IP_FLAG) or "").strip()
    try:
        ingress_ip = ipaddress.ip_address(ingress_raw)
    except ValueError as exc:
        raise RuntimePolicyError("portable local ingress IP is invalid") from exc
    if (
        ingress_ip.version != 4
        or not ingress_ip.is_private
        or ingress_ip.is_loopback
        or ingress_ip.is_link_local
        or ingress_ip.is_multicast
        or ingress_ip.is_unspecified
    ):
        raise RuntimePolicyError("portable local ingress IP is unsafe")
    return (
        "--add-host",
        f"{parsed.hostname}:{ingress_ip}",
        # Earlier portable fixtures stored the Django development port in a
        # runtime template. The only supported public endpoint is Nginx :80;
        # normalize that exact loopback-only legacy value inside this test Agent.
        *(("--env", "SM_PANEL_PUBLIC_URL=http://localhost")
          if legacy_loopback_port else ()),
        "--env",
        f"{_PORTABLE_E2E_INGRESS_IP_FLAG}={ingress_ip}",
        "--env",
        f"{_PORTABLE_LOOPBACK_HTTP_FLAG}=1",
        # The production runtime sends all non-loopback traffic through its
        # TLS-only egress proxy.  This exact temporary HTTP origin is a local
        # browser-E2E exception.  The test-only compiler resolves its exact
        # temporary hostname to the labelled E2E ingress before startup.
        "--env",
        f"NO_PROXY=127.0.0.1,localhost"
        + (f",{parsed.hostname}" if parsed.hostname != "localhost" else ""),
    )


def portable_ipc_bridge_overrides(ipc_mount: RuntimeIpcMount | None) -> tuple[str, ...]:
    """Expose only a mounted, per-runtime token to the Docker Desktop relay."""
    if ipc_mount is None:
        return ()
    fields = (
        ipc_mount.bridge_host,
        ipc_mount.bridge_port,
        ipc_mount.bridge_token_host_path,
        ipc_mount.bridge_token_container_path,
    )
    if fields == (None, None, None, "/run/secrets/workspace-ipc-bridge-token"):
        return ()
    token_path = ipc_mount.bridge_token_host_path
    if (
        ipc_mount.bridge_host != _PORTABLE_IPC_BRIDGE_HOST
        or isinstance(ipc_mount.bridge_port, bool)
        or not isinstance(ipc_mount.bridge_port, int)
        or not 1024 <= ipc_mount.bridge_port <= 65535
        or not isinstance(token_path, Path)
        or not token_path.is_absolute()
        or any(part in {".", ".."} for part in token_path.parts)
        or ipc_mount.bridge_token_container_path != _PORTABLE_IPC_BRIDGE_TOKEN_PATH
    ):
        raise RuntimePolicyError("portable IPC bridge mount is invalid")
    try:
        metadata = token_path.lstat()
    except FileNotFoundError as error:
        raise RuntimePolicyError("portable IPC bridge token is unavailable") from error
    if (
        token_path.is_symlink()
        or not stat.S_ISREG(metadata.st_mode)
        or stat.S_IMODE(metadata.st_mode) != 0o400
        or metadata.st_size != 44
    ):
        raise RuntimePolicyError("portable IPC bridge token is unsafe")
    daemon_token_path = portable_docker_desktop_daemon_bind_path(token_path)
    return (
        "--env",
        f"SM_WORKSPACE_IPC_BRIDGE_HOST={_PORTABLE_IPC_BRIDGE_HOST}",
        "--env",
        f"SM_WORKSPACE_IPC_BRIDGE_PORT={ipc_mount.bridge_port}",
        "--env",
        f"SM_WORKSPACE_IPC_BRIDGE_TOKEN_FILE={_PORTABLE_IPC_BRIDGE_TOKEN_PATH}",
        "--mount",
        (
            f"type=bind,src={daemon_token_path},"
            f"dst={_PORTABLE_IPC_BRIDGE_TOKEN_PATH},readonly"
        ),
    )


def portable_docker_desktop_daemon_bind_path(token_path: Path) -> Path:
    """Resolve a portable token path in the Docker daemon's namespace."""
    _require_test_only_mode()
    configured = str(os.environ.get("WORKSPACE_RUNTIME_DATA_ROOT") or "").strip()
    if not configured:
        return token_path
    data_root = Path(configured)
    try:
        relative = token_path.relative_to(data_root)
    except ValueError:
        return token_path
    if not relative.parts:
        raise RuntimePolicyError("portable IPC bridge token path is invalid")
    from workspace_runtime_agent.main import _docker_daemon_data_root

    docker_executable = str(
        os.environ.get("WORKSPACE_RUNTIME_DOCKER_EXECUTABLE") or "/usr/bin/docker"
    )
    daemon_data_root = _docker_daemon_data_root(data_root, docker_executable)
    if (
        not daemon_data_root.is_absolute()
        or any(part in {".", ".."} for part in daemon_data_root.parts)
    ):
        raise RuntimePolicyError("portable Docker daemon data root is invalid")
    return daemon_data_root / relative


def _portable_bridge_data_root(ipc_root: Path) -> Path:
    configured = str(os.environ.get("WORKSPACE_RUNTIME_DATA_ROOT") or "").strip()
    if not configured:
        return ipc_root.parent / "portable-ipc-bridge"
    data_root = Path(configured)
    if (
        not data_root.is_absolute()
        or any(part in {".", ".."} for part in data_root.parts)
        or not data_root.is_dir()
        or data_root.is_symlink()
    ):
        raise RuntimePolicyError("portable Agent data root is invalid")
    return data_root / "control" / "portable-ipc-bridge"


def emulate_docker_vm_capabilities(
    checks: dict[str, bool],
) -> dict[str, bool]:
    if checks.get("container") is not True:
        raise RuntimeError("portable E2E requires a working container runtime")
    return {
        **checks,
        # Docker Desktop executes the managed container inside its Linux VM;
        # the macOS test process cannot observe that VM's cgroup filesystem.
        "cgroup_v2": True,
    }


def portable_probe_system(*, data_root: Path) -> dict[str, bool]:
    _require_test_only_mode()
    return emulate_docker_vm_capabilities(
        production_probe_system(data_root=data_root)
    )


class PortableIoDeviceResolver:
    """Returns a syntactically valid placeholder removed by the portable compiler."""

    def __init__(self, *, executable: str, **_: object) -> None:
        _require_test_only_mode()
        if Path(executable).name != "findmnt":
            raise ValueError("portable findmnt executable contract drifted")

    def resolve(self, path: Path) -> str:
        resolved = path.resolve()
        if not resolved.is_absolute() or not resolved.is_dir() or resolved.is_symlink():
            raise ValueError("portable Workspace path is invalid")
        return "/dev/null"


class PortableDockerDesktopMemoryHighController:
    """Test-only cgroup-v2 bridge for Docker Desktop's Linux VM.

    The production Agent verifies and writes ``memory.high`` through the Linux
    host cgroup filesystem.  macOS deliberately has no matching ``/proc``
    tree; Docker Desktop instead applies the compiler's
    ``--memory-reservation`` to the VM-side container cgroup.  Keep the same
    request validation, but never pretend that the macOS process can inspect
    the VM internals.  This class is installed only by the explicit portable
    E2E entry point below.
    """

    def apply(self, *, container_id: str, pid: int, memory_high_bytes: int) -> None:
        _require_test_only_mode()
        if (
            re.fullmatch(r"[0-9a-f]{64}", container_id) is None
            or isinstance(pid, bool)
            or not 1 <= pid <= 2**31 - 1
            or isinstance(memory_high_bytes, bool)
            or not 1 <= memory_high_bytes <= 8 * 1024**3
        ):
            raise RuntimePolicyError("portable Docker Desktop memory.high request is invalid")


class PortableDockerRuntimePlanCompiler:
    """Delegates to the production compiler and removes only unsupported host IO flags."""

    def __init__(self, policy) -> None:
        _require_test_only_mode()
        self._production = ProductionDockerRuntimePlanCompiler(policy)

    def compile(
        self,
        command,
        mount,
        secret_mounts=(),
        ipc_mount=None,
        broker_ipc_mount=None,
        git_mirror_path=None,
    ):
        plan = self._production.compile(
            command,
            mount,
            secret_mounts=secret_mounts,
            ipc_mount=ipc_mount,
            broker_ipc_mount=broker_ipc_mount,
            git_mirror_path=git_mirror_path,
        )
        portable_options = portable_local_git_network_overrides(
            command.spec.environment
        )
        portable_options += portable_ipc_bridge_overrides(ipc_mount)
        argv = remove_host_unsupported_io_throttles(plan.argv)
        if ipc_mount is not None and ipc_mount.bridge_host is not None:
            argv = remove_portable_ipc_volume_mount(argv)
        return replace(
            plan,
            argv=insert_portable_create_options(
                argv,
                portable_options,
            ),
        )


def portable_agent_policy(*, runtime_executable: str, **kwargs):
    _require_test_only_mode()
    executable = Path(
        os.environ.get("WORKSPACE_RUNTIME_DOCKER_EXECUTABLE", "")
    )
    if (
        not executable.is_absolute()
        or executable.name != "docker"
        or not executable.is_file()
        or not os.access(executable, os.X_OK)
    ):
        raise RuntimeError(
            "WORKSPACE_RUNTIME_DOCKER_EXECUTABLE must reference an executable "
            "host Docker CLI"
        )
    production_executable = Path(runtime_executable)
    if (
        not production_executable.is_absolute()
        or production_executable.name != "docker"
        or not production_executable.is_file()
        or not os.access(production_executable, os.X_OK)
        or production_executable.resolve() != executable.resolve()
    ):
        raise RuntimeError("production Agent Docker executable contract drifted")
    return ProductionAgentRuntimePolicy(
        runtime_executable=str(executable),
        **kwargs,
    )


class DiagnosticRuntimeLifecycleManager(ProductionRuntimeLifecycleManager):
    async def start(self, command):
        try:
            return await super().start(command)
        except BaseException:
            traceback.print_exc()
            raise

    async def stop(self, command):
        try:
            return await super().stop(command)
        except RuntimeIpcUnavailable:
            forced = portable_forced_stop_command(command)
            print(
                "portable Runtime IPC unavailable; retrying as admin_forced",
                flush=True,
            )
            try:
                return await super().stop(forced)
            except BaseException:
                traceback.print_exc()
                raise
        except BaseException:
            traceback.print_exc()
            raise


class DiagnosticCommandRunner:
    def __init__(self) -> None:
        self._delegate = SubprocessCommandRunner()

    async def run(self, argv, *, timeout, input_bytes: bytes | None = None):
        # Preserve the production command protocol, including bounded stdin
        # used for renderer listener attestation by the same workspace UID.
        result = (
            await self._delegate.run(argv, timeout=timeout)
            if input_bytes is None else
            await self._delegate.run(argv, timeout=timeout, input_bytes=input_bytes)
        )
        if result.returncode != 0:
            print(
                "portable Docker command failed:\n"
                f"argv={list(argv)!r}\n"
                f"stderr={result.stderr[-8000:]}",
                flush=True,
            )
        elif "inspect" in argv and "{{json .}}" in argv and result.stdout:
            try:
                inspected = json.loads(result.stdout)
                labels = inspected.get("Config", {}).get("Labels") or {}
                if labels.get("sm.workspace.managed") == "true":
                    config = inspected.get("Config") or {}
                    print(
                        "portable Runtime inspection:\n"
                        + json.dumps(
                            {
                                "args": inspected.get("Args"),
                                "command": config.get("Cmd"),
                                "entrypoint": config.get("Entrypoint"),
                                "image": config.get("Image"),
                                "state": inspected.get("State"),
                                "ports": inspected.get("NetworkSettings", {}).get("Ports"),
                                "mounts": inspected.get("Mounts"),
                                "path": inspected.get("Path"),
                                "user": config.get("User"),
                            },
                            sort_keys=True,
                        ),
                        flush=True,
                    )
            except (TypeError, ValueError):
                pass
        return result


class SyncDiagnosticVolumeRunner:
    def run(self, argv, *, timeout):
        completed = subprocess.run(
            tuple(argv),
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
        result = DockerCommandResult(
            returncode=completed.returncode,
            stdout=completed.stdout.decode("utf-8", errors="replace"),
            stderr=completed.stderr.decode("utf-8", errors="replace"),
        )
        if result.returncode != 0:
            print(
                "portable managed-volume helper failed:\n"
                f"argv={list(argv)!r}\n"
                f"stdout={result.stdout[-8000:]}\n"
                f"stderr={result.stderr[-8000:]}",
                flush=True,
            )
        return result


class DiagnosticManagedVolumeHelper(ProductionDockerManagedVolumeHelper):
    def __init__(self, **kwargs) -> None:
        super().__init__(runner=SyncDiagnosticVolumeRunner(), **kwargs)


class PortableDockerRuntimeAdapter(ProductionDockerRuntimeAdapter):
    """Connect a portable E2E Runtime to its pre-created local ingress.

    The production compiler always binds ingress through the egress proxy.
    Docker Desktop supports that topology, so the portable Agent retains it.
    The browser E2E adds one temporary loopback route before startup because
    Docker Desktop cannot reach the host's loopback-only published endpoint.
    """

    async def _before_runtime_start(self, plan, container_ref) -> None:
        if self._egress_network != "sm-workspace-egress":
            raise RuntimePolicyError("portable E2E egress network is invalid")
        await self._ensure_egress_network()
        await self._connect_test_agent(plan.network_name)
        # Preview has no Panel or Git destinations, so the portable test
        # browser egress bypass must not attach its user container.
        if "SM_WORKSPACE_ENV_PREVIEW=1" in plan.argv:
            return
        await self._checked(
            (self._executable, "network", "connect", self._egress_network, container_ref),
            action="connect portable Runtime browser E2E network",
        )

    async def start(self, plan):
        try:
            return await super().start(plan)
        except BaseException:
            await self._disconnect_test_agent(plan.network_name)
            raise

    async def stop_workspace(self, workspace_id, fencing_epoch, grace_seconds) -> None:
        await self._disconnect_test_agent(f"{self._network_prefix}-{workspace_id}")
        await super().stop_workspace(workspace_id, fencing_epoch, grace_seconds)

    async def fence_workspace(self, workspace_id, accepted_epoch) -> None:
        await self._disconnect_test_agent(f"{self._network_prefix}-{workspace_id}")
        await super().fence_workspace(workspace_id, accepted_epoch)

    async def reconcile(self, valid_bindings):
        # The portable Agent joins the per-Workspace private network only to
        # reach the egress proxy.  Production Agents are local to their Host,
        # so the base orphan check correctly rejects unknown endpoints there.
        # Detach this test-only endpoint while validating the compiler-owned
        # network, then restore it only for Runtime bindings that survived.
        candidate_ids = frozenset(valid_bindings)
        network_names = await self._test_agent_network_names()
        for network_name in network_names:
            await self._disconnect_test_agent(network_name)
        removed = await super().reconcile(valid_bindings)
        removed_set = set(removed)
        for workspace_id in sorted(candidate_ids - removed_set):
            await self._connect_test_agent(f"{self._network_prefix}-{workspace_id}")
        return removed

    async def _test_agent_network_names(self) -> tuple[str, ...]:
        result = await self._run(
            (self._executable, "network", "ls", "--format", "{{.Name}}")
        )
        if result.returncode != 0:
            raise RuntimePolicyError("portable E2E Agent network inventory failed")
        prefix = f"{self._network_prefix}-"
        names = set()
        for line in result.stdout.splitlines():
            name = line.strip()
            if not name.startswith(prefix):
                continue
            try:
                UUID(name[len(prefix):])
            except ValueError:
                continue
            names.add(name)
        return tuple(sorted(names))

    async def _connect_test_agent(self, network_name: str) -> None:
        await self._checked(
            (
                self._executable,
                "network",
                "connect",
                "--alias",
                _PORTABLE_IPC_BRIDGE_HOST,
                network_name,
                _portable_agent_container_ref(),
            ),
            action="connect portable E2E Agent to Workspace network",
        )

    async def _disconnect_test_agent(self, network_name: str) -> None:
        result = await self._run(
            (self._executable, "network", "disconnect", network_name, _portable_agent_container_ref())
        )
        if result.returncode not in {0, 1}:
            raise RuntimePolicyError("portable E2E Agent network cleanup failed")


class PortableAgentTunnelEndpoint(ProductionAgentTunnelEndpoint):
    """Test-only data-plane path through the per-Workspace ingress proxy."""

    def __init__(self, **kwargs: object) -> None:
        _require_test_only_mode()
        kwargs["runtime_upstream_host_resolver"] = lambda _binding: _PORTABLE_EGRESS_PROXY_HOST
        kwargs["runtime_upstream_port_resolver"] = lambda _binding: _PORTABLE_EGRESS_PROXY_PORT
        kwargs["runtime_upstream_allowed_hosts"] = frozenset({_PORTABLE_EGRESS_PROXY_HOST})
        kwargs["runtime_upstream_host"] = _PORTABLE_EGRESS_PROXY_HOST
        super().__init__(**kwargs)


def _portable_agent_container_ref() -> str:
    _require_test_only_mode()
    container_ref = str(os.environ.get("HOSTNAME") or "")
    if re.fullmatch(r"[0-9a-f]{12,64}", container_ref) is None:
        raise RuntimePolicyError("portable E2E Agent container identity is invalid")
    return container_ref


def diagnostic_docker_runtime_adapter(**kwargs):
    _require_test_only_mode()
    if "require_egress_proxy" in kwargs:
        raise RuntimeError("portable Agent egress mode must not be overridden")
    return PortableDockerRuntimeAdapter(
        **kwargs,
        runner=DiagnosticCommandRunner(),
        require_egress_proxy=True,
        memory_high_controller=PortableDockerDesktopMemoryHighController(),
    )


async def _run() -> None:
    _require_test_only_mode()
    from workspace_runtime_agent import main as agent_main

    agent_main.FindmntIoDeviceResolver = PortableIoDeviceResolver
    agent_main.DockerRuntimePlanCompiler = PortableDockerRuntimePlanCompiler
    # The Agent runs inside the Linux Docker VM with a named IPC volume.
    # Preserve the production Unix socket and kernel peer credentials: a
    # host-side TCP relay has the Agent UID, not the Workspace process UID.
    agent_main.AgentTunnelEndpoint = PortableAgentTunnelEndpoint
    agent_main.AgentRuntimePolicy = portable_agent_policy
    agent_main.RuntimeLifecycleManager = DiagnosticRuntimeLifecycleManager
    agent_main.DockerRuntimeAdapter = diagnostic_docker_runtime_adapter
    agent_main.DockerManagedVolumeHelper = DiagnosticManagedVolumeHelper
    agent_main.probe_system = portable_probe_system
    config = agent_main.load_config()
    # The Agent and child Runtimes share IPC through a Docker-managed Linux
    # volume.  The Agent itself runs in a container here, so the production
    # /run path is writable and stays on the volume (never the macOS bind
    # mount, whose Docker Desktop virtiofs rejects chmod/chown on Unix
    # sockets).  The test fixture mounts the IPC volume at this exact path.
    await agent_main.run(
        config, ipc_root=Path("/run/workspace-runtime-agent/ipc")
    )


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
