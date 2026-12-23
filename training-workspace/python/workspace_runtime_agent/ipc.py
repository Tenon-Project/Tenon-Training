from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import stat
import struct
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from workspace_runtime_contracts import RuntimeStartCommand
from workspace_git_ssh import GitSshRequest
from .git_ssh_broker import GitBootstrapIdentity, GitSshBroker, GitSshRateLimit


class RuntimeIpcError(RuntimeError):
    pass


class RuntimeIpcUnavailable(RuntimeIpcError):
    pass


class _RequestRejected(RuntimeIpcError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


_MESSAGE_FIELDS = frozenset(
    {
        "workspace_id",
        "lease_id",
        "fencing_epoch",
        "nonce",
        "deadline",
        "type",
        "payload",
    }
)
_ACTIVITY_KINDS = frozenset(
    {"editor", "document", "focus", "terminal", "task", "debug"}
)
_STOP_REASONS = frozenset(
    {
        "user_requested",
        "idle_timeout",
        "max_runtime",
        "security_update",
        "admin_forced",
        "lease_lost",
        "workspace_deleted",
    }
)
# R32d：stop_notice 预警排除 lease_lost / workspace_deleted
# （Runtime 可能不可达，发通知只会阻塞 reconcile）。
_STOP_NOTICE_REASONS = frozenset(
    {
        "user_requested",
        "idle_timeout",
        "max_runtime",
        "security_update",
        "admin_forced",
    }
)
_MAXIMUM_MESSAGE_BYTES = 256 * 1024
_MAXIMUM_DEADLINE_MILLISECONDS = 30_000
# stop_notice ack 是即时响应，仍受 30 秒上限；stop_notice 倒计时必须至少
# 保留 120 秒，才能满足 UI、扩展和终端的提前预警契约。
_STOP_NOTICE_ACK_TIMEOUT_SECONDS = 30
_MAXIMUM_CONNECTIONS_PER_RUNTIME = 8
_MAXIMUM_REPLAY_NONCES = 2048
_EVENT_RATE_WINDOW_MILLISECONDS = 60_000
_MAXIMUM_ACTIONS_PER_WINDOW = 12
_MAXIMUM_ACTIVITIES_PER_WINDOW = 120
_MAXIMUM_ACTIVITY_COUNT = 1_000_000
_ACTIVITY_STATUS_FIELDS = frozenset(
    {
        "dirty_state",
        "unsaved_file_count",
        "git_change_count",
        "active_terminal_count",
        "active_task_count",
        "debug_active",
    }
)


@dataclass(frozen=True)
class RuntimeIpcBinding:
    workspace_id: str
    lease_id: str
    fencing_epoch: int
    placement_version: int
    uid: int
    gid: int
    host_directory: Path
    host_socket: Path


@dataclass(frozen=True)
class RuntimeIpcMount:
    host_directory: Path
    host_socket: Path
    container_directory: str = "/run/tenon"
    container_socket: str = "/run/tenon/control.sock"
    # Production always uses the Unix socket.  The optional metadata is
    # reserved for an explicitly test-only Docker Desktop relay and is never
    # populated by AgentRuntimeIpcManager.
    bridge_host: str | None = None
    bridge_port: int | None = None
    bridge_token_host_path: Path | None = None
    bridge_token_container_path: str = "/run/secrets/workspace-ipc-bridge-token"


@dataclass
class _RegisteredExtension:
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    write_lock: asyncio.Lock
    extension_version: str


@dataclass
class _RuntimeServer:
    binding: RuntimeIpcBinding
    server: asyncio.AbstractServer
    connections: set[asyncio.StreamWriter]
    replay_nonces: dict[str, int]
    action_timestamps: deque[int]
    activity_timestamps: deque[int]
    pending_prepare_stop: dict[str, asyncio.Future]
    pending_stop_notices: dict[str, asyncio.Future]
    registered_event: asyncio.Event
    registered: _RegisteredExtension | None = None
    git_broker_enabled: bool = False
    bootstrap_git: GitBootstrapIdentity | None = None
    git_streams: set[asyncio.Task] = field(default_factory=set)
    git_bandwidth: GitSshRateLimit | None = None


RuntimeEventHandler = Callable[
    [RuntimeIpcBinding, str, object, str, int], Awaitable[object]
]
PeerUidResolver = Callable[[asyncio.StreamWriter], int]
OwnerApplier = Callable[[Path, int, int], None]


def _canonical_uuid(value: object) -> str:
    if not isinstance(value, str):
        raise _RequestRejected("message_invalid")
    try:
        canonical = str(uuid.UUID(value))
    except (AttributeError, TypeError, ValueError) as error:
        raise _RequestRejected("message_invalid") from error
    if canonical != value:
        raise _RequestRejected("message_invalid")
    return canonical


def _default_peer_uid(writer: asyncio.StreamWriter) -> int:
    raw_socket = writer.get_extra_info("socket")
    if raw_socket is None:
        raise RuntimeIpcError("Workspace IPC peer socket is unavailable")
    try:
        peer_credentials_option = socket.SO_PEERCRED
    except AttributeError:
        peer_credentials_option = None
    if peer_credentials_option is not None:
        credentials = raw_socket.getsockopt(
            socket.SOL_SOCKET,
            peer_credentials_option,
            struct.calcsize("3i"),
        )
        _pid, uid, _gid = struct.unpack("3i", credentials)
        return int(uid)
    getpeereid = raw_socket.getpeereid
    if callable(getpeereid):
        uid, _gid = getpeereid()
        return int(uid)
    raise RuntimeIpcError("Workspace IPC peer credentials are unsupported")


class AgentRuntimeIpcManager:
    def __init__(
        self,
        *,
        root: Path,
        event_handler: RuntimeEventHandler,
        clock_milliseconds: Callable[[], int],
        peer_uid_resolver: PeerUidResolver = _default_peer_uid,
        apply_owner: OwnerApplier = os.chown,
    ) -> None:
        if (
            not isinstance(root, Path)
            or not root.is_absolute()
            or str(root) in {"/", "/etc", "/run", "/var", "/srv", "/tmp"}
            or any(part in {".", ".."} for part in root.parts)
        ):
            raise RuntimeIpcError("Workspace IPC root is unsafe")
        if not callable(event_handler) or not callable(clock_milliseconds):
            raise RuntimeIpcError("Workspace IPC callbacks are invalid")
        self._root = root
        self._event_handler = event_handler
        self._clock = clock_milliseconds
        self._peer_uid = peer_uid_resolver
        self._apply_owner = apply_owner
        self._runtimes: dict[str, _RuntimeServer] = {}
        self._lock = asyncio.Lock()

    async def prepare(self, command: RuntimeStartCommand) -> RuntimeIpcMount:
        if not isinstance(command, RuntimeStartCommand):
            raise TypeError("command must be RuntimeStartCommand")
        workspace_id = command.spec.workspace_id
        binding = RuntimeIpcBinding(
            workspace_id=workspace_id,
            lease_id=command.lease.lease_id,
            fencing_epoch=command.lease.fencing_epoch,
            placement_version=command.lease.placement_version,
            uid=command.spec.volume.uid,
            gid=command.spec.volume.gid,
            host_directory=(
                self._root / workspace_id / str(command.lease.fencing_epoch)
            ),
            host_socket=(
                self._root
                / workspace_id
                / str(command.lease.fencing_epoch)
                / "control.sock"
            ),
        )
        # Linux sockaddr_un.sun_path is normally 108 bytes.  Failing here gives
        # operators a deterministic configuration error instead of a partial start.
        if len(os.fsencode(binding.host_socket)) > 100:
            raise RuntimeIpcError("Workspace IPC socket path exceeds the safe limit")
        async with self._lock:
            current = self._runtimes.get(workspace_id)
            if current is not None:
                if current.binding == binding:
                    return self._mount(current.binding)
                raise RuntimeIpcError("Workspace already has another IPC epoch")
            self._recover_orphaned_binding(binding)
            self._create_binding_directory(binding)
            try:
                server = await asyncio.start_unix_server(
                    lambda reader, writer: self._schedule_client(
                        workspace_id, reader, writer
                    ),
                    path=binding.host_socket,
                    limit=_MAXIMUM_MESSAGE_BYTES + 1,
                )
                os.chmod(binding.host_socket, 0o600)
                self._apply_owner(binding.host_socket, binding.uid, binding.gid)
            except BaseException:
                self._remove_binding_directory(binding)
                raise
            self._runtimes[workspace_id] = _RuntimeServer(
                binding=binding,
                server=server,
                connections=set(),
                replay_nonces={},
                action_timestamps=deque(),
                activity_timestamps=deque(),
                pending_prepare_stop={},
                pending_stop_notices={},
                registered_event=asyncio.Event(),
                git_broker_enabled=dict(command.spec.environment).get("SM_WORKSPACE_GIT_SSH_BROKER") == "1",
                git_bandwidth=GitSshRateLimit(command.spec.network.egress_bps),
            )
            return self._mount(binding)

    async def configure_git_bootstrap(self, command: RuntimeStartCommand, key_file: Path, hosts_file: Path) -> None:
        """只向启动中的 bound repository 只读操作提供 Agent 密钥。"""
        runtime = self._runtimes.get(command.spec.workspace_id)
        if (runtime is None or not runtime.git_broker_enabled or runtime.binding.lease_id != command.lease.lease_id
                or runtime.binding.fencing_epoch != command.lease.fencing_epoch
                or command.lease.state not in {"acquiring", "active"}):
            raise RuntimeIpcError("workspace Git bootstrap binding is invalid")
        env = dict(command.spec.environment)
        runtime.bootstrap_git = GitBootstrapIdentity(
            GitSshRequest.from_remote(env["SM_WORKSPACE_GIT_REMOTE_URL"], "read"), key_file, hosts_file,
        )

    async def finish_git_bootstrap(self, workspace_id: str, fencing_epoch: int) -> None:
        """IDE 开始对外服务前关闭受限的启动读路径。"""
        runtime = self._runtimes.get(workspace_id)
        if runtime is None or runtime.binding.fencing_epoch != fencing_epoch:
            raise RuntimeIpcError("workspace Git bootstrap binding is invalid")
        runtime.bootstrap_git = None

    async def wait_registered(
        self,
        *,
        workspace_id: str,
        lease_id: str,
        fencing_epoch: int,
        timeout_seconds: int,
    ) -> str:
        workspace = _canonical_uuid(workspace_id)
        lease = _canonical_uuid(lease_id)
        if (
            isinstance(fencing_epoch, bool)
            or not isinstance(fencing_epoch, int)
            or fencing_epoch < 1
            or isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, int)
            or not 1 <= timeout_seconds <= 300
        ):
            raise RuntimeIpcError("Workspace extension readiness request is invalid")
        runtime = self._runtimes.get(workspace)
        if runtime is None or (
            runtime.binding.lease_id != lease
            or runtime.binding.fencing_epoch != fencing_epoch
        ):
            raise RuntimeIpcUnavailable("Workspace IPC runtime binding is unavailable")
        try:
            await asyncio.wait_for(
                runtime.registered_event.wait(),
                timeout=timeout_seconds,
            )
        except asyncio.TimeoutError as error:
            raise RuntimeIpcUnavailable(
                "Workspace platform extension registration timed out"
            ) from error
        current = self._runtimes.get(workspace)
        extension = runtime.registered
        if (
            current is not runtime
            or extension is None
            or extension.writer.is_closing()
        ):
            raise RuntimeIpcUnavailable("Workspace platform extension is unavailable")
        return extension.extension_version

    async def prepare_stop(
        self,
        *,
        workspace_id: str,
        lease_id: str,
        fencing_epoch: int,
        reason: str,
        timeout_seconds: int,
    ) -> Mapping[str, object]:
        workspace = _canonical_uuid(workspace_id)
        lease = _canonical_uuid(lease_id)
        if (
            isinstance(fencing_epoch, bool)
            or not isinstance(fencing_epoch, int)
            or fencing_epoch < 1
            or isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, int)
            or not 1 <= timeout_seconds <= 30
            or reason not in _STOP_REASONS
        ):
            raise RuntimeIpcError("prepare_stop request is invalid")
        runtime = self._runtimes.get(workspace)
        if runtime is None or (
            runtime.binding.lease_id != lease
            or runtime.binding.fencing_epoch != fencing_epoch
        ):
            raise RuntimeIpcUnavailable("Workspace IPC runtime binding is unavailable")
        extension = runtime.registered
        if extension is None or extension.writer.is_closing():
            raise RuntimeIpcUnavailable("Workspace platform extension is unavailable")
        if runtime.pending_prepare_stop:
            raise RuntimeIpcError("Workspace prepare_stop is already pending")
        nonce = str(uuid.uuid4())
        deadline = self._now() + timeout_seconds * 1000
        future = asyncio.get_running_loop().create_future()
        runtime.pending_prepare_stop[nonce] = future
        request = {
            "workspace_id": workspace,
            "lease_id": lease,
            "fencing_epoch": fencing_epoch,
            "nonce": nonce,
            "deadline": deadline,
            "type": "prepare_stop",
            "payload": {"reason": reason},
        }
        try:
            async with extension.write_lock:
                await self._write(extension.writer, request)
            result = await asyncio.wait_for(future, timeout=timeout_seconds)
        except asyncio.TimeoutError as error:
            raise RuntimeIpcUnavailable("Workspace prepare_stop timed out") from error
        finally:
            runtime.pending_prepare_stop.pop(nonce, None)
        if not isinstance(result, Mapping):
            raise RuntimeIpcError("Workspace prepare_stop result is invalid")
        return dict(result)

    async def send_stop_notice(
        self,
        *,
        workspace_id: str,
        lease_id: str,
        fencing_epoch: int,
        reason: str,
        countdown_seconds: int,
        cancellable: bool,
        timeout_seconds: int = 10,
    ) -> Mapping[str, object]:
        """向 code-server 扩展推送 120 秒倒计时预警。

        :param workspace_id: 工作区 UUID。
        :param lease_id: 租约 UUID。
        :param fencing_epoch: 隔离代次。
        :param reason: 停止原因（必须属于 ``_STOP_NOTICE_REASONS``）。
        :param countdown_seconds: 倒计时秒数（120-600）。
        :param cancellable: 是否允许扩展回 ack 后由用户取消。
        :param timeout_seconds: ack 超时秒数（默认 10 秒）。
        :returns: 扩展 ack 结果；扩展不可达或超时时返回空字典，不抛异常。
        """
        workspace = _canonical_uuid(workspace_id)
        lease = _canonical_uuid(lease_id)
        if (
            isinstance(fencing_epoch, bool)
            or not isinstance(fencing_epoch, int)
            or fencing_epoch < 1
            or isinstance(countdown_seconds, bool)
            or not isinstance(countdown_seconds, int)
            or not 120 <= countdown_seconds <= 600
            or not isinstance(cancellable, bool)
            or isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, int)
            or not 1 <= timeout_seconds <= _STOP_NOTICE_ACK_TIMEOUT_SECONDS
            or reason not in _STOP_NOTICE_REASONS
        ):
            raise RuntimeIpcError("stop_notice request is invalid")
        runtime = self._runtimes.get(workspace)
        if runtime is None or (
            runtime.binding.lease_id != lease
            or runtime.binding.fencing_epoch != fencing_epoch
        ):
            # lease_lost / workspace_deleted 等不可达场景：返回空字典，不阻塞 reconcile。
            return {}
        extension = runtime.registered
        if extension is None or extension.writer.is_closing():
            return {}
        if runtime.pending_stop_notices:
            raise RuntimeIpcError("Workspace stop_notice is already pending")
        nonce = str(uuid.uuid4())
        deadline = self._now() + timeout_seconds * 1000
        future = asyncio.get_running_loop().create_future()
        runtime.pending_stop_notices[nonce] = future
        request = {
            "workspace_id": workspace,
            "lease_id": lease,
            "fencing_epoch": fencing_epoch,
            "nonce": nonce,
            "deadline": deadline,
            "type": "stop_notice",
            "payload": {
                "reason": reason,
                "countdown_seconds": countdown_seconds,
                "cancellable": cancellable,
                "effective_at": self._now(),
            },
        }
        try:
            async with extension.write_lock:
                await self._write(extension.writer, request)
            result = await asyncio.wait_for(future, timeout=timeout_seconds)
        except (asyncio.TimeoutError, RuntimeError):
            # 扩展未在窗口内回 ack：静默跳过，不阻塞 reconcile。
            return {}
        finally:
            runtime.pending_stop_notices.pop(nonce, None)
        if not isinstance(result, Mapping):
            return {}
        return dict(result)

    async def cleanup(self, workspace_id: str, fencing_epoch: int) -> None:
        workspace = _canonical_uuid(workspace_id)
        if (
            isinstance(fencing_epoch, bool)
            or not isinstance(fencing_epoch, int)
            or fencing_epoch < 1
        ):
            raise RuntimeIpcError("Workspace IPC fencing epoch is invalid")
        async with self._lock:
            runtime = self._runtimes.get(workspace)
            if runtime is None:
                self._remove_epoch_if_present(workspace, fencing_epoch)
                return
            if runtime.binding.fencing_epoch != fencing_epoch:
                if fencing_epoch < runtime.binding.fencing_epoch:
                    self._remove_epoch_if_present(workspace, fencing_epoch)
                    return
                raise RuntimeIpcError("Workspace IPC cleanup epoch is newer")
            self._runtimes.pop(workspace, None)
            runtime.registered_event.set()
        runtime.server.close()
        await runtime.server.wait_closed()
        for future in runtime.pending_prepare_stop.values():
            if not future.done():
                future.set_exception(
                    RuntimeIpcUnavailable("Workspace IPC runtime was cleaned up")
                )
        runtime.pending_prepare_stop.clear()
        for future in runtime.pending_stop_notices.values():
            if not future.done():
                future.set_exception(
                    RuntimeIpcUnavailable("Workspace IPC runtime was cleaned up")
                )
        runtime.pending_stop_notices.clear()
        connections = tuple(runtime.connections)
        runtime.connections.clear()
        git_streams = tuple(runtime.git_streams)
        for task in git_streams:
            task.cancel()
        for writer in connections:
            writer.close()
        await asyncio.gather(
            *(writer.wait_closed() for writer in connections),
            return_exceptions=True,
        )
        await asyncio.gather(*git_streams, return_exceptions=True)
        self._remove_binding_directory(runtime.binding)

    async def cleanup_through(
        self,
        workspace_id: str,
        maximum_fencing_epoch: int,
    ) -> None:
        workspace = _canonical_uuid(workspace_id)
        if (
            isinstance(maximum_fencing_epoch, bool)
            or not isinstance(maximum_fencing_epoch, int)
            or maximum_fencing_epoch < 1
        ):
            raise RuntimeIpcError("Workspace IPC maximum epoch is invalid")
        async with self._lock:
            runtime = self._runtimes.get(workspace)
            if (
                runtime is not None
                and runtime.binding.fencing_epoch > maximum_fencing_epoch
            ):
                raise RuntimeIpcError("newer Workspace IPC cannot be cleaned up")
            active_epoch = (
                runtime.binding.fencing_epoch if runtime is not None else None
            )
        if active_epoch is not None:
            await self.cleanup(workspace, active_epoch)
        async with self._lock:
            workspace_path = self._root / workspace
            try:
                metadata = workspace_path.lstat()
            except FileNotFoundError:
                return
            if not stat.S_ISDIR(metadata.st_mode) or workspace_path.is_symlink():
                raise RuntimeIpcError("Workspace IPC entry is unsafe")
            epochs = tuple(
                sorted(workspace_path.iterdir(), key=lambda item: item.name)
            )
            if len(epochs) > 1024:
                raise RuntimeIpcError("Workspace IPC entry exceeds hard limit")
            for epoch in epochs:
                try:
                    fencing_epoch = int(epoch.name)
                except ValueError as error:
                    raise RuntimeIpcError("Workspace IPC epoch is unsafe") from error
                if (
                    fencing_epoch < 1
                    or str(fencing_epoch) != epoch.name
                    or epoch.is_symlink()
                    or not epoch.is_dir()
                ):
                    raise RuntimeIpcError("Workspace IPC epoch is unsafe")
                if fencing_epoch <= maximum_fencing_epoch:
                    self._remove_epoch_if_present(workspace, fencing_epoch)

    async def close(self) -> None:
        runtimes = tuple(
            (runtime.binding.workspace_id, runtime.binding.fencing_epoch)
            for runtime in self._runtimes.values()
        )
        for workspace_id, fencing_epoch in runtimes:
            await self.cleanup(workspace_id, fencing_epoch)

    async def reconcile_orphans(self, valid_epochs: Mapping[str, int]) -> int:
        if not isinstance(valid_epochs, Mapping):
            raise TypeError("valid IPC epochs must be a mapping")
        normalized: dict[str, int] = {}
        for workspace_id, fencing_epoch in valid_epochs.items():
            workspace = _canonical_uuid(workspace_id)
            if (
                isinstance(fencing_epoch, bool)
                or not isinstance(fencing_epoch, int)
                or fencing_epoch < 1
            ):
                raise RuntimeIpcError("valid IPC fencing epoch is invalid")
            normalized[workspace] = fencing_epoch
        async with self._lock:
            if not self._root.exists():
                return 0
            if self._root.is_symlink() or not self._root.is_dir():
                raise RuntimeIpcError("Workspace IPC root is unsafe")
            removed = 0
            workspaces = tuple(
                sorted(self._root.iterdir(), key=lambda item: item.name)
            )
            if len(workspaces) > 100_000:
                raise RuntimeIpcError("Workspace IPC root exceeds hard limit")
            for workspace in workspaces:
                workspace_id = _canonical_uuid(workspace.name)
                if workspace.is_symlink() or not workspace.is_dir():
                    raise RuntimeIpcError("Workspace IPC entry is unsafe")
                epochs = tuple(
                    sorted(workspace.iterdir(), key=lambda item: item.name)
                )
                if len(epochs) > 1024:
                    raise RuntimeIpcError("Workspace IPC entry exceeds hard limit")
                for epoch in epochs:
                    try:
                        fencing_epoch = int(epoch.name)
                    except ValueError as error:
                        raise RuntimeIpcError(
                            "Workspace IPC epoch is unsafe"
                        ) from error
                    if (
                        fencing_epoch < 1
                        or str(fencing_epoch) != epoch.name
                        or epoch.is_symlink()
                        or not epoch.is_dir()
                    ):
                        raise RuntimeIpcError("Workspace IPC epoch is unsafe")
                    if normalized.get(workspace_id) == fencing_epoch:
                        continue
                    self._remove_epoch_if_present(workspace_id, fencing_epoch)
                    removed += 1
            return removed

    def _schedule_client(
        self,
        workspace_id: str,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        runtime = self._runtimes.get(workspace_id)
        if runtime is None or len(runtime.connections) >= _MAXIMUM_CONNECTIONS_PER_RUNTIME:
            writer.close()
            return
        runtime.connections.add(writer)
        task = asyncio.create_task(self._handle_client(runtime, reader, writer))
        task.add_done_callback(self._consume_client_exception)

    @staticmethod
    def _consume_client_exception(task: asyncio.Task) -> None:
        if task.cancelled():
            return
        try:
            task.exception()
        except (asyncio.CancelledError, Exception):
            return

    async def _handle_client(
        self,
        runtime: _RuntimeServer,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        registered = False
        raw: bytes = b""
        request: Mapping[str, object] | None = None
        try:
            try:
                peer_uid = self._peer_uid(writer)
            except Exception:
                return
            if peer_uid != runtime.binding.uid:
                return
            raw = await self._read(reader)
            request = self._parse_message(runtime, raw)
            message_type = request["type"]
            if message_type == "register":
                self._validate_payload(message_type, request["payload"])
                if runtime.registered is not None:
                    raise _RequestRejected("extension_already_registered")
                extension = _RegisteredExtension(
                    reader=reader,
                    writer=writer,
                    write_lock=asyncio.Lock(),
                    extension_version=request["payload"]["extension_version"],
                )
                runtime.registered = extension
                registered = True
                await self._write(
                    writer,
                    self._response(runtime.binding, request, data={"registered": True}),
                )
                runtime.registered_event.set()
                await self._serve_registered(runtime, extension)
                return
            self._validate_payload(message_type, request["payload"])
            if message_type == "prepare_stop_result":
                raise _RequestRejected("prepare_stop_not_pending")
            self._enforce_event_rate(runtime, message_type)
            if message_type == "git_ssh_stream":
                if not runtime.git_broker_enabled:
                    raise _RequestRejected("git_ssh_broker_unavailable")

                async def event(name: str, value: Mapping[str, object], nonce: str, deadline: int) -> object:
                    # 客户端绝不能经 action API 自己申请公钥；此处仅 Agent 调用。
                    return await self._event_handler(runtime.binding, "action",
                        {"name": name, "input": dict(value)}, nonce, deadline)

                async def ready() -> None:
                    await self._write(writer, self._response(runtime.binding, request, data={"ready": True}))

                task = asyncio.current_task()
                if task is None:
                    raise _RequestRejected("git_ssh_broker_unavailable")
                runtime.git_streams.add(task)
                try:
                    await GitSshBroker(event=event, now_milliseconds=self._clock,
                                       bandwidth=runtime.git_bandwidth).run(
                        GitSshRequest.parse(request["payload"]), reader, writer,
                        ready=ready, bootstrap=runtime.bootstrap_git,
                    )
                except (ConnectionError, OSError, PermissionError, RuntimeError, ValueError):
                    # 认证失败或二进制数据面异常均关闭连接，不输出凭据或内部命令。
                    pass
                finally:
                    runtime.git_streams.discard(task)
                return
            data = await self._event_handler(
                runtime.binding,
                message_type,
                request["payload"],
                request["nonce"],
                request["deadline"],
            )
            await self._write(
                writer,
                self._response(runtime.binding, request, data=data),
            )
        except _RequestRejected as error:
            request_value = request
            if not isinstance(request_value, Mapping):
                try:
                    candidate = json.loads(raw)
                except (TypeError, UnicodeDecodeError, json.JSONDecodeError):
                    candidate = None
                if isinstance(candidate, Mapping):
                    request_value = candidate
            if isinstance(request_value, Mapping):
                try:
                    await self._write(
                        writer,
                        self._response(
                            runtime.binding,
                            request_value,
                            error_code=error.code,
                        ),
                    )
                except (ConnectionError, RuntimeIpcError):
                    pass
        except (asyncio.IncompleteReadError, ConnectionError, RuntimeIpcError):
            pass
        finally:
            if registered and runtime.registered is not None:
                if runtime.registered.writer is writer:
                    runtime.registered = None
                    runtime.registered_event.clear()
                    for future in runtime.pending_prepare_stop.values():
                        if not future.done():
                            future.set_exception(
                                RuntimeIpcUnavailable(
                                    "Workspace platform extension disconnected"
                                )
                            )
                    for future in runtime.pending_stop_notices.values():
                        if not future.done():
                            future.set_exception(
                                RuntimeIpcUnavailable(
                                    "Workspace platform extension disconnected"
                                )
                            )
            runtime.connections.discard(writer)
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass

    async def binding(
        self,
        workspace_id: str,
        fencing_epoch: int,
    ) -> RuntimeIpcBinding:
        workspace = _canonical_uuid(workspace_id)
        async with self._lock:
            runtime = self._runtimes.get(workspace)
            if runtime is None or runtime.binding.fencing_epoch != fencing_epoch:
                raise RuntimeIpcUnavailable("Workspace IPC runtime binding is unavailable")
            return runtime.binding

    async def _serve_registered(
        self,
        runtime: _RuntimeServer,
        extension: _RegisteredExtension,
    ) -> None:
        while not extension.reader.at_eof():
            raw = await self._read(extension.reader, timeout_seconds=None)
            request = self._parse_message(runtime, raw)
            if request["type"] == "prepare_stop_result":
                self._validate_payload("prepare_stop_result", request["payload"])
                future = runtime.pending_prepare_stop.get(request["nonce"])
                if future is None or future.done():
                    raise _RequestRejected("prepare_stop_not_pending")
                future.set_result(dict(request["payload"]))
            elif request["type"] == "stop_notice_ack":
                self._validate_payload("stop_notice_ack", request["payload"])
                future = runtime.pending_stop_notices.get(request["nonce"])
                if future is None or future.done():
                    raise _RequestRejected("stop_notice_not_pending")
                future.set_result(dict(request["payload"]))
            else:
                raise _RequestRejected("registered_message_unsupported")

    async def _read(
        self,
        reader: asyncio.StreamReader,
        *,
        timeout_seconds: float | None = 35,
    ) -> bytes:
        try:
            if timeout_seconds is None:
                value = await reader.readline()
            else:
                value = await asyncio.wait_for(
                    reader.readline(),
                    timeout=timeout_seconds,
                )
        except (asyncio.LimitOverrunError, ValueError) as error:
            raise RuntimeIpcError("Workspace IPC message exceeds hard limit") from error
        if not value or not value.endswith(b"\n") or len(value) > _MAXIMUM_MESSAGE_BYTES:
            raise RuntimeIpcError("Workspace IPC message is incomplete or oversized")
        return value[:-1]

    def _parse_message(
        self, runtime: _RuntimeServer, raw: bytes
    ) -> dict[str, object]:
        try:
            value = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise RuntimeIpcError("Workspace IPC message is invalid JSON") from error
        if not isinstance(value, Mapping) or set(value) != _MESSAGE_FIELDS:
            raise RuntimeIpcError("Workspace IPC message fields are invalid")
        request = dict(value)
        try:
            workspace_id = _canonical_uuid(request["workspace_id"])
            lease_id = _canonical_uuid(request["lease_id"])
        except _RequestRejected:
            raise
        epoch = request["fencing_epoch"]
        if (
            workspace_id != runtime.binding.workspace_id
            or lease_id != runtime.binding.lease_id
            or isinstance(epoch, bool)
            or not isinstance(epoch, int)
            or epoch != runtime.binding.fencing_epoch
        ):
            request["workspace_id"] = workspace_id
            request["lease_id"] = lease_id
            raise _RequestRejected("stale_runtime")
        nonce = _canonical_uuid(request["nonce"])
        deadline = request["deadline"]
        now = self._now()
        if (
            isinstance(deadline, bool)
            or not isinstance(deadline, int)
            or deadline < now
            or deadline > now + _MAXIMUM_DEADLINE_MILLISECONDS
        ):
            raise _RequestRejected("deadline_invalid")
        self._prune_nonces(runtime, now)
        if nonce in runtime.replay_nonces:
            raise _RequestRejected("nonce_replayed")
        if len(runtime.replay_nonces) >= _MAXIMUM_REPLAY_NONCES:
            raise _RequestRejected("nonce_capacity_exceeded")
        message_type = request["type"]
        if not isinstance(message_type, str) or message_type not in {
            "register",
            "activity",
            "action",
            "prepare_stop_result",
            "stop_notice_ack",
            "git_ssh_stream",
        }:
            raise _RequestRejected("message_type_unsupported")
        runtime.replay_nonces[nonce] = deadline
        request["workspace_id"] = workspace_id
        request["lease_id"] = lease_id
        request["nonce"] = nonce
        return request

    @staticmethod
    def _validate_payload(message_type: str, payload: object) -> None:
        if not isinstance(payload, Mapping):
            raise _RequestRejected("payload_invalid")
        value = dict(payload)
        if message_type == "register":
            if set(value) != {"protocol_version", "extension_version"}:
                raise _RequestRejected("payload_invalid")
            version = value["extension_version"]
            if (
                value["protocol_version"] != 1
                or not isinstance(version, str)
                or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
            ):
                raise _RequestRejected("extension_incompatible")
            return
        if message_type == "activity":
            if set(value) not in (
                {"kind", "occurred_at"},
                {"kind", "occurred_at", "status"},
            ):
                raise _RequestRejected("payload_invalid")
            occurred_at = value["occurred_at"]
            if (
                not isinstance(value["kind"], str)
                or value["kind"] not in _ACTIVITY_KINDS
                or not isinstance(occurred_at, str)
                or not 20 <= len(occurred_at) <= 40
                or not occurred_at.endswith("Z")
            ):
                raise _RequestRejected("payload_invalid")
            if "status" in value:
                status = value["status"]
                if not isinstance(status, Mapping) or set(status) != _ACTIVITY_STATUS_FIELDS:
                    raise _RequestRejected("payload_invalid")
                if status["dirty_state"] not in {"unknown", "clean", "dirty"}:
                    raise _RequestRejected("payload_invalid")
                for field in (
                    "unsaved_file_count",
                    "git_change_count",
                    "active_terminal_count",
                    "active_task_count",
                ):
                    count = status[field]
                    if (
                        isinstance(count, bool)
                        or not isinstance(count, int)
                        or not 0 <= count <= _MAXIMUM_ACTIVITY_COUNT
                    ):
                        raise _RequestRejected("payload_invalid")
                if not isinstance(status["debug_active"], bool):
                    raise _RequestRejected("payload_invalid")
                dirty_count = status["unsaved_file_count"] + status["git_change_count"]
                if status["dirty_state"] == "clean" and dirty_count != 0:
                    raise _RequestRejected("payload_invalid")
                if status["dirty_state"] == "dirty" and dirty_count == 0:
                    raise _RequestRejected("payload_invalid")
            return
        if message_type == "action":
            if (
                set(value) != {"name", "input"}
                or not isinstance(value["name"], str)
                or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", value["name"])
                or value["name"].startswith("git_ssh_")
                or not isinstance(value["input"], Mapping)
            ):
                raise _RequestRejected("payload_invalid")
            return
        if message_type == "git_ssh_stream":
            try:
                GitSshRequest.parse(value)
            except (TypeError, ValueError):
                raise _RequestRejected("payload_invalid") from None
            return
        if message_type == "prepare_stop_result":
            if (
                set(value) != {"saved", "dirty"}
                or not isinstance(value["saved"], bool)
                or not isinstance(value["dirty"], Mapping)
            ):
                raise _RequestRejected("payload_invalid")
            return
        if message_type == "stop_notice_ack":
            if set(value) != {"received"} or not isinstance(value["received"], bool):
                raise _RequestRejected("payload_invalid")
            return
        raise _RequestRejected("message_type_unsupported")

    def _enforce_event_rate(
        self,
        runtime: _RuntimeServer,
        message_type: str,
    ) -> None:
        if message_type in {"action", "git_ssh_stream"}:
            timestamps = runtime.action_timestamps
            limit = _MAXIMUM_ACTIONS_PER_WINDOW
            error_code = "action_rate_limited"
        elif message_type == "activity":
            timestamps = runtime.activity_timestamps
            limit = _MAXIMUM_ACTIVITIES_PER_WINDOW
            error_code = "activity_rate_limited"
        else:
            return
        now = self._now()
        window_start = now - _EVENT_RATE_WINDOW_MILLISECONDS
        while timestamps and timestamps[0] <= window_start:
            timestamps.popleft()
        if len(timestamps) >= limit:
            raise _RequestRejected(error_code)
        timestamps.append(now)

    @staticmethod
    def _response(
        binding: RuntimeIpcBinding,
        request: Mapping[str, object],
        *,
        data: object | None = None,
        error_code: str | None = None,
    ) -> dict[str, object]:
        response: dict[str, object] = {
            "workspace_id": binding.workspace_id,
            "lease_id": binding.lease_id,
            "fencing_epoch": binding.fencing_epoch,
            "nonce": request.get("nonce"),
            "ok": error_code is None,
        }
        if error_code is None:
            response["data"] = data
        else:
            response["error_code"] = error_code
        return response

    @staticmethod
    async def _write(writer: asyncio.StreamWriter, value: object) -> None:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(encoded) + 1 > _MAXIMUM_MESSAGE_BYTES:
            raise RuntimeIpcError("Workspace IPC response exceeds hard limit")
        writer.write(encoded + b"\n")
        await writer.drain()

    def _create_binding_directory(self, binding: RuntimeIpcBinding) -> None:
        self._ensure_directory(self._root, mode=0o700)
        workspace = self._root / binding.workspace_id
        self._ensure_directory(workspace, mode=0o700)
        try:
            binding.host_directory.mkdir(mode=0o700)
        except FileExistsError as error:
            raise RuntimeIpcError("Workspace IPC epoch directory already exists") from error
        self._apply_owner(binding.host_directory, binding.uid, binding.gid)

    def _recover_orphaned_binding(self, binding: RuntimeIpcBinding) -> None:
        try:
            metadata = binding.host_directory.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(metadata.st_mode) or binding.host_directory.is_symlink():
            raise RuntimeIpcError("Workspace IPC epoch directory is unsafe")
        entries = tuple(binding.host_directory.iterdir())
        if not entries:
            self._remove_binding_directory(binding)
            return
        if len(entries) != 1 or entries[0] != binding.host_socket:
            raise RuntimeIpcError("Workspace IPC epoch contains an unsafe entry")
        socket_metadata = binding.host_socket.lstat()
        if not stat.S_ISSOCK(socket_metadata.st_mode) or binding.host_socket.is_symlink():
            raise RuntimeIpcError("Workspace IPC epoch contains an unsafe entry")
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(0.2)
        try:
            probe.connect(str(binding.host_socket))
        except (ConnectionRefusedError, FileNotFoundError):
            pass
        except OSError as exc:
            raise RuntimeIpcError(
                "Workspace IPC socket ownership is indeterminate"
            ) from exc
        else:
            raise RuntimeIpcError("Workspace IPC socket belongs to an active Agent")
        finally:
            probe.close()
        self._remove_binding_directory(binding)

    @staticmethod
    def _ensure_directory(path: Path, *, mode: int) -> None:
        try:
            path.mkdir(mode=mode)
        except FileExistsError:
            metadata = path.lstat()
            if not stat.S_ISDIR(metadata.st_mode) or path.is_symlink():
                raise RuntimeIpcError("Workspace IPC directory is unsafe")
            os.chmod(path, mode)

    def _remove_epoch_if_present(self, workspace_id: str, fencing_epoch: int) -> None:
        binding = RuntimeIpcBinding(
            workspace_id=workspace_id,
            lease_id=str(uuid.UUID(int=0)),
            fencing_epoch=fencing_epoch,
            placement_version=1,
            uid=0,
            gid=0,
            host_directory=self._root / workspace_id / str(fencing_epoch),
            host_socket=self._root / workspace_id / str(fencing_epoch) / "control.sock",
        )
        self._remove_binding_directory(binding)

    def _remove_binding_directory(self, binding: RuntimeIpcBinding) -> None:
        directory = binding.host_directory
        try:
            metadata = directory.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(metadata.st_mode) or directory.is_symlink():
            raise RuntimeIpcError("Workspace IPC epoch directory is unsafe")
        for child in directory.iterdir():
            child_metadata = child.lstat()
            if child.name != "control.sock" or not stat.S_ISSOCK(child_metadata.st_mode):
                raise RuntimeIpcError("Workspace IPC epoch contains an unsafe entry")
            child.unlink()
        directory.rmdir()
        workspace = directory.parent
        try:
            workspace.rmdir()
        except OSError:
            pass

    @staticmethod
    def _mount(binding: RuntimeIpcBinding) -> RuntimeIpcMount:
        return RuntimeIpcMount(
            host_directory=binding.host_directory,
            host_socket=binding.host_socket,
        )

    @staticmethod
    def _prune_nonces(runtime: _RuntimeServer, now: int) -> None:
        runtime.replay_nonces = {
            nonce: deadline
            for nonce, deadline in runtime.replay_nonces.items()
            if deadline >= now
        }

    def _now(self) -> int:
        value = self._clock()
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise RuntimeIpcError("Workspace IPC clock is invalid")
        return value


__all__ = [
    "AgentRuntimeIpcManager",
    "RuntimeIpcBinding",
    "RuntimeIpcError",
    "RuntimeIpcMount",
    "RuntimeIpcUnavailable",
]
