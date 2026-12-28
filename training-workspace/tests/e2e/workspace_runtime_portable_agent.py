"""Docker Desktop 可移植 E2E 专用的工作区运行时 Agent 适配层。

在不改动生产 Agent 语义的前提下，替换掉 macOS 上无法成立的边界：AF_UNIX
套接字改用带一次性令牌的 TCP 中继、宿主不支持的 IO 限流参数被剔除、cgroup
内存高水位改由 Docker 虚拟机侧承载，并为浏览器 E2E 注入受限的本地回环路由。
所有替换都要求显式的可移植测试开关。
"""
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
# 可移植 Agent 以该别名加入每个工作区的私有网络。Docker Desktop 运行时无法
# 通过 host.docker.internal 访问 Agent 容器：该名字终结在 Docker 虚拟机宿主，
# 而不是 Agent 的回环监听器。此名字仅对单个工作区网络可见，且每个连接都必须
# 用挂载的一次性令牌认证。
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
    """一次 IPC 桥接的生命周期资源：监听器、令牌与活跃写端。"""

    server: asyncio.AbstractServer
    token: str
    token_path: Path
    host_socket: Path
    writers: set[asyncio.StreamWriter]


class PortableDockerDesktopIpcManager(AgentRuntimeIpcManager):
    """仅供测试使用的、面向 Docker Desktop 的带认证 TCP 转 Unix 套接字中继。

    Docker Desktop 无法把 macOS 进程上的 AF_UNIX 绑定挂载转发进 Linux 虚拟机
    容器。生产 IPC 管理器保持不变：本可移植适配层绑定一个短生命周期的回环
    端口，要求先提供唯一挂载令牌才会打开既有的对端校验 Unix 套接字，并让
    令牌与监听器随运行时的围栏纪元一同销毁。
    """

    def __init__(self, *, root: Path, **kwargs: object) -> None:
        """初始化 IPC 根目录与桥接令牌根目录。

        Args:
            root: 生产 IPC 管理器使用的根目录。
            **kwargs: 透传给父类的其余参数。
        """
        _require_test_only_mode()
        super().__init__(root=root, **kwargs)
        # IPC 套接字仍留在 Docker 管理的卷中，但桥接令牌必须放在 Agent 数据
        # 挂载下，Docker 守护进程才能绑定它。
        self._bridge_root = _portable_bridge_data_root(root)
        self._bridges: dict[tuple[str, int], _PortableIpcBridge] = {}

    async def prepare(self, command):
        """写入一次性桥接令牌并启动 TCP 监听，返回带桥接字段的挂载描述。

        Args:
            command: 运行时启动命令。

        Returns:
            追加了桥接主机、端口与令牌路径的 IPC 挂载描述。

        Raises:
            RuntimeError: 监听器不可用或端口非法时。
        """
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
                # 监听器只能从临时的私有工作区网络访问。绑定回环会在 Docker
                # Desktop 上暴露一个运行时无法路由到的端口。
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
        """关闭桥接监听器、断开全部写端并删除令牌，再委托父类清理。"""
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
        """回收孤儿 IPC 资源，并同步清理过期的桥接令牌。"""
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
        """登记桥接客户端连接；超出并发上限时直接关闭。"""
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
        """校验桥接前导令牌后把客户端流量中继到上游 Unix 套接字。"""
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
        """在客户端与上游之间双向转发字节，任一侧结束即取消另一侧。"""
        async def relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            """单向持续转发，读到流结束即返回。"""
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
        """返回该工作区与围栏纪元对应的桥接令牌文件路径。"""
        return self._bridge_root / workspace_id / f"{fencing_epoch}.token"

    @staticmethod
    def _write_token(path: Path, token: str) -> None:
        """以仅属主可读、拒绝覆盖的方式写入桥接令牌。

        Args:
            path: 令牌文件路径。
            token: 令牌内容。

        Raises:
            RuntimeError: 父目录是符号链接或不是目录时。
        """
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
        """安全删除桥接令牌文件及其空父目录，拒绝符号链接与普通文件之外的对象。

        Raises:
            RuntimeError: 路径是符号链接或不是普通文件时。
        """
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
        """删除与有效围栏纪元不匹配的过期桥接令牌，并校验目录结构安全。"""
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
    """断言显式开启可移植 E2E 测试开关，否则拒绝继续。

    Raises:
        RuntimeError: 未设置可移植 E2E 标志为 1 时。
    """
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
    """剔除 Docker Desktop 宿主不支持的设备级 IO 限流参数。

    Args:
        argv: 生产编译器输出的 docker 命令行参数。

    Returns:
        去掉 IO 限流参数后的参数元组。

    Raises:
        ValueError: 参数重复、缺少取值、取值非法，或只出现部分限流参数
            （违反生产编译器契约）时。
    """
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
    # 生产编译器只在底层托管卷后端暴露块设备时才输出这四项设备参数。Docker
    # Desktop 的卷不具备该条件，因此四项完全缺失是合法的，不能因此把成功的
    # 计划变成仅可移植测试的失败；只出现部分则仍属生产编译器契约违规。
    if seen and seen != _IO_THROTTLE_OPTIONS:
        missing = ", ".join(sorted(_IO_THROTTLE_OPTIONS - seen))
        raise ValueError(
            f"production compiler emitted incomplete IO throttles: {missing}"
        )
    return tuple(result)


def insert_portable_create_options(
    argv: tuple[str, ...], options: tuple[str, ...]
) -> tuple[str, ...]:
    """在不可变的镜像引用之前插入仅供测试使用的 docker create 选项。

    Docker 只接受镜像引用之前的全部 create 选项。保持最后一个参数不变，也
    就保留了生产适配器的编译器绑定校验，而不为 Docker Desktop 削弱它。

    Args:
        argv: 生产编译器输出的 docker 命令行参数。
        options: 待插入的选项参数。

    Returns:
        插入选项后的参数元组。

    Raises:
        RuntimePolicyError: create 计划或选项不合法时。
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
    """仅移除被 TCP 桥接取代的那一个 Unix 套接字卷挂载。

    Args:
        argv: docker 命令行参数。

    Returns:
        去掉目标挂载后的参数元组。

    Raises:
        RuntimePolicyError: 挂载参数不完整，或目标挂载不是恰好一个时。
    """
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
    """返回本地浏览器 E2E 所需的最小 Docker Desktop 网桥参数。

    浏览器通过 HTTP 80 端口访问稳定的本地公共端点。在 Docker 运行时内部，
    回环样式的名字会先解析到运行时自身的回环，Docker DNS 来不及套用 Nginx
    别名。因此 E2E 只在容器启动前，为精确的本地主机注入当前 Nginx 私有出口
    地址。生产编译器的输出永远不会包含这类仅回环的网桥。

    Args:
        environment: 运行时规格中的环境变量键值对。

    Returns:
        需要追加到 docker create 的参数元组；无需网桥时为空元组。

    Raises:
        RuntimePolicyError: 面板 URL 或入口 IP 不合法、不安全时。
    """
    _require_test_only_mode()
    values = dict(environment)
    panel_url = str(values.get("SM_PANEL_PUBLIC_URL") or "")
    parsed = urlsplit(panel_url)
    # 非浏览器的可移植用例继续演练生产编译器，不追加任何宿主别名或不安全
    # 传输开关。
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
        # 早期的可移植夹具把 Django 开发端口写进了运行时模板。唯一受支持的
        # 公共端点是 Nginx 的 :80；在本测试 Agent 内归一化该仅回环的遗留取值。
        *(("--env", "SM_PANEL_PUBLIC_URL=http://localhost")
          if legacy_loopback_port else ()),
        "--env",
        f"{_PORTABLE_E2E_INGRESS_IP_FLAG}={ingress_ip}",
        "--env",
        f"{_PORTABLE_LOOPBACK_HTTP_FLAG}=1",
        # 生产运行时把所有非回环流量都送经仅 TLS 的出口代理。这个精确的临时
        # HTTP 源是本地浏览器 E2E 的例外。仅供测试的编译器会在启动前把该临时
        # 主机名解析到带标签的 E2E 入口。
        "--env",
        f"NO_PROXY=127.0.0.1,localhost"
        + (f",{parsed.hostname}" if parsed.hostname != "localhost" else ""),
    )


def portable_ipc_bridge_overrides(ipc_mount: RuntimeIpcMount | None) -> tuple[str, ...]:
    """只向 Docker Desktop 中继暴露一个已挂载的、按运行时隔离的令牌。

    Args:
        ipc_mount: IPC 挂载描述；为 None 时不产生任何参数。

    Returns:
        需要追加到 docker create 的环境与挂载参数元组。

    Raises:
        RuntimePolicyError: 桥接字段不合法、令牌文件缺失或权限/大小不符时。
    """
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
    """把可移植令牌路径换算成 Docker 守护进程命名空间下的路径。

    Args:
        token_path: Agent 侧看到的令牌路径。

    Returns:
        守护进程视角下的绑定路径；无法换算时原样返回。

    Raises:
        RuntimePolicyError: 令牌相对路径为空，或守护进程数据根不合法时。
    """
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
    """返回桥接令牌的存放根目录，并校验数据根路径安全。

    Args:
        ipc_root: 生产 IPC 根目录。

    Returns:
        桥接令牌根目录。

    Raises:
        RuntimePolicyError: 配置的数据根不是安全的绝对目录时。
    """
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
    """在真实探测结果上补齐 Docker 虚拟机内无法从 macOS 观察到的能力。

    Args:
        checks: 生产探测得到的能力字典。

    Returns:
        补齐后的能力字典。

    Raises:
        RuntimeError: 容器运行时不可用时。
    """
    if checks.get("container") is not True:
        raise RuntimeError("portable E2E requires a working container runtime")
    return {
        **checks,
        # Docker Desktop 在 Linux 虚拟机内执行托管容器，macOS 测试进程无法
        # 观察该虚拟机的 cgroup 文件系统。
        "cgroup_v2": True,
    }


def portable_probe_system(*, data_root: Path) -> dict[str, bool]:
    """执行生产系统探测并叠加 Docker 虚拟机能力模拟。"""
    _require_test_only_mode()
    return emulate_docker_vm_capabilities(
        production_probe_system(data_root=data_root)
    )


class PortableIoDeviceResolver:
    """返回语法合法的占位设备路径，随后由可移植编译器剔除。"""

    def __init__(self, *, executable: str, **_: object) -> None:
        """校验 findmnt 可执行文件契约未漂移。

        Args:
            executable: findmnt 可执行文件路径。

        Raises:
            RuntimeError: 未开启可移植测试模式时。
            ValueError: 可执行文件名不是 findmnt 时。
        """
        _require_test_only_mode()
        if Path(executable).name != "findmnt":
            raise ValueError("portable findmnt executable contract drifted")

    def resolve(self, path: Path) -> str:
        """校验工作区路径合法后返回占位设备路径。

        Raises:
            ValueError: 路径不是绝对路径、不是目录或是符号链接时。
        """
        resolved = path.resolve()
        if not resolved.is_absolute() or not resolved.is_dir() or resolved.is_symlink():
            raise ValueError("portable Workspace path is invalid")
        return "/dev/null"


class PortableDockerDesktopMemoryHighController:
    """仅供测试使用的、面向 Docker Desktop Linux 虚拟机的 cgroup-v2 桥接。

    生产 Agent 通过 Linux 宿主 cgroup 文件系统校验并写入 ``memory.high``。
    macOS 刻意没有对应的 ``/proc`` 目录树；Docker Desktop 改为把编译器的
    ``--memory-reservation`` 应用到虚拟机侧的容器 cgroup。这里保持相同的请求
    校验，但绝不假装 macOS 进程能检视虚拟机内部。本类只由下方显式的可移植
    E2E 入口安装。
    """

    def apply(self, *, container_id: str, pid: int, memory_high_bytes: int) -> None:
        """校验内存高水位请求参数合法；实际限制由 Docker 侧参数承载。

        Raises:
            RuntimeError: 未开启可移植测试模式时。
            RuntimePolicyError: 容器 ID、进程号或内存字节数越界时。
        """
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
    """委托生产编译器，只剔除宿主不支持的 IO 限流参数。"""

    def __init__(self, policy) -> None:
        """构造内部的生产编译器实例。"""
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
        """编译运行时计划并叠加可移植所需的参数增删。

        Returns:
            调整后的运行时计划。
        """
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
    """构造生产运行时策略，并强制使用宿主侧可执行的主机 Docker CLI。

    Raises:
        RuntimeError: 未开启可移植测试模式，或 Docker 可执行文件路径不满足
            契约（非绝对路径、名字不是 docker、不可执行、与生产解析结果不一致）时。
    """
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
    """在生产生命周期管理器外包一层异常堆栈打印，便于 E2E 排障。"""

    async def start(self, command):
        """启动运行时，失败时打印完整堆栈后再抛出。"""
        try:
            return await super().start(command)
        except BaseException:
            traceback.print_exc()
            raise

    async def stop(self, command):
        """停止运行时；IPC 不可用时按显式开关降级为强制停止。"""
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
    """透传生产命令协议，并在失败或检视托管容器时输出诊断信息。"""

    def __init__(self) -> None:
        """构造被委托的子进程命令执行器。"""
        self._delegate = SubprocessCommandRunner()

    async def run(self, argv, *, timeout, input_bytes: bytes | None = None):
        """执行一条 Docker 命令，必要时打印失败详情或容器检视摘要。

        Args:
            argv: 命令参数元组。
            timeout: 超时秒数。
            input_bytes: 需要经标准输入注入的字节；为 None 时不注入。

        Returns:
            子进程命令结果。
        """
        # 保留生产命令协议，包括用于同工作区 UID 渲染进程监听器存证的有界
        # 标准输入。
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
    """同步执行卷管理命令并输出失败诊断信息。"""

    def run(self, argv, *, timeout):
        """以同步子进程方式执行命令并包装为 Docker 命令结果。"""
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
    """使用同步诊断执行器的托管卷助手。"""

    def __init__(self, **kwargs) -> None:
        """以同步诊断卷执行器构造父类。"""
        super().__init__(runner=SyncDiagnosticVolumeRunner(), **kwargs)


class PortableDockerRuntimeAdapter(ProductionDockerRuntimeAdapter):
    """把可移植 E2E 运行时接入其预先创建的本地入口。

    生产编译器总是通过出口代理绑定入口。Docker Desktop 支持该拓扑，因此可
    移植 Agent 保留它。浏览器 E2E 只在启动前追加一条临时的回环路由，因为
    Docker Desktop 无法访问宿主上仅回环的已发布端点。
    """

    async def _before_runtime_start(self, plan, container_ref) -> None:
        """在启动前确保出口网络就绪，并按需连接测试 Agent 与浏览器出口网络。"""
        if self._egress_network != "sm-workspace-egress":
            raise RuntimePolicyError("portable E2E egress network is invalid")
        await self._ensure_egress_network()
        await self._connect_test_agent(plan.network_name)
        # 预览环境没有面板与 Git 目标，因此可移植测试的浏览器出口旁路不得
        # 挂到它的用户容器上。
        if "SM_WORKSPACE_ENV_PREVIEW=1" in plan.argv:
            return
        await self._checked(
            (self._executable, "network", "connect", self._egress_network, container_ref),
            action="connect portable Runtime browser E2E network",
        )

    async def start(self, plan):
        """启动运行时；失败时先断开测试 Agent 再抛出。"""
        try:
            return await super().start(plan)
        except BaseException:
            await self._disconnect_test_agent(plan.network_name)
            raise

    async def stop_workspace(self, workspace_id, fencing_epoch, grace_seconds) -> None:
        """停止工作区前先断开测试 Agent 的网络连接。"""
        await self._disconnect_test_agent(f"{self._network_prefix}-{workspace_id}")
        await super().stop_workspace(workspace_id, fencing_epoch, grace_seconds)

    async def fence_workspace(self, workspace_id, accepted_epoch) -> None:
        """围栏工作区前先断开测试 Agent 的网络连接。"""
        await self._disconnect_test_agent(f"{self._network_prefix}-{workspace_id}")
        await super().fence_workspace(workspace_id, accepted_epoch)

    async def reconcile(self, valid_bindings):
        """校验编译器持有的网络期间摘除仅测试端点，之后只为存活的绑定恢复。"""
        # 可移植 Agent 加入每工作区私有网络只为访问出口代理。生产 Agent 与其
        # 宿主同机，因此基类的孤儿检查在那边能正确拒绝未知端点。这里先摘掉
        # 这个仅测试端点，再校验编译器持有的网络，最后只为幸存的运行时绑定
        # 重新接回。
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
        """列出当前存在的工作区私有网络名称。"""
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
        """把测试 Agent 容器以桥接别名接入指定工作区网络。"""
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
        """把测试 Agent 容器从指定网络摘除；未连接视为成功。"""
        result = await self._run(
            (self._executable, "network", "disconnect", network_name, _portable_agent_container_ref())
        )
        if result.returncode not in {0, 1}:
            raise RuntimePolicyError("portable E2E Agent network cleanup failed")


class PortableAgentTunnelEndpoint(ProductionAgentTunnelEndpoint):
    """仅供测试使用的、经每工作区入口代理的数据面通道。"""

    def __init__(self, **kwargs: object) -> None:
        """把上游解析器与允许主机固定为出口代理主机与端口。"""
        _require_test_only_mode()
        kwargs["runtime_upstream_host_resolver"] = lambda _binding: _PORTABLE_EGRESS_PROXY_HOST
        kwargs["runtime_upstream_port_resolver"] = lambda _binding: _PORTABLE_EGRESS_PROXY_PORT
        kwargs["runtime_upstream_allowed_hosts"] = frozenset({_PORTABLE_EGRESS_PROXY_HOST})
        kwargs["runtime_upstream_host"] = _PORTABLE_EGRESS_PROXY_HOST
        super().__init__(**kwargs)


def _portable_agent_container_ref() -> str:
    """返回当前 Agent 容器的标识，用于网络接挂操作。

    Raises:
        RuntimePolicyError: 容器标识不是十六进制串时。
    """
    _require_test_only_mode()
    container_ref = str(os.environ.get("HOSTNAME") or "")
    if re.fullmatch(r"[0-9a-f]{12,64}", container_ref) is None:
        raise RuntimePolicyError("portable E2E Agent container identity is invalid")
    return container_ref


def diagnostic_docker_runtime_adapter(**kwargs):
    """构造带诊断执行器与内存高水位控制器的可移植运行时适配器。

    Raises:
        RuntimeError: 未开启可移植测试模式，或试图覆盖出口代理模式时。
    """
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
    """用可移植适配层替换生产组件后启动 Agent 主流程。"""
    _require_test_only_mode()
    from workspace_runtime_agent import main as agent_main

    agent_main.FindmntIoDeviceResolver = PortableIoDeviceResolver
    agent_main.DockerRuntimePlanCompiler = PortableDockerRuntimePlanCompiler
    # Agent 运行在 Linux Docker 虚拟机内并使用具名 IPC 卷。保留生产的 Unix
    # 套接字与内核对端凭据：宿主侧 TCP 中继持有的是 Agent 的 UID，而不是
    # 工作区进程的 UID。
    agent_main.AgentTunnelEndpoint = PortableAgentTunnelEndpoint
    agent_main.AgentRuntimePolicy = portable_agent_policy
    agent_main.RuntimeLifecycleManager = DiagnosticRuntimeLifecycleManager
    agent_main.DockerRuntimeAdapter = diagnostic_docker_runtime_adapter
    agent_main.DockerManagedVolumeHelper = DiagnosticManagedVolumeHelper
    agent_main.probe_system = portable_probe_system
    config = agent_main.load_config()
    # Agent 与子运行时通过 Docker 管理的 Linux 卷共享 IPC。Agent 自身在此处
    # 也运行在容器内，因此生产的 /run 路径可写并继续留在该卷上（绝不用 macOS
    # 绑定挂载，其 Docker Desktop virtiofs 会拒绝在 Unix 套接字上 chmod/chown）。
    # 测试夹具会把该 IPC 卷挂载到这个精确路径。
    await agent_main.run(
        config, ipc_root=Path("/run/workspace-runtime-agent/ipc")
    )


def main() -> None:
    """异步入口：运行可移植 Agent 主流程。"""
    asyncio.run(_run())


if __name__ == "__main__":
    main()
