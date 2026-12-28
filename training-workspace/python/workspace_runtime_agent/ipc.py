"""Workspace Runtime Agent 的 IPC 服务端：Unix socket 控制面、扩展注册、事件转发与 fencing 绑定管理。"""

from __future__ import annotations

import asyncio
import json
import logging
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
from .renderer_lifecycle import RendererLifecycle, RendererLifecycleError, generation_key


logger = logging.getLogger(__name__)


class RuntimeIpcError(RuntimeError):
    """Workspace IPC 领域错误基类。"""

    pass


class RuntimeIpcUnavailable(RuntimeIpcError):
    """Workspace IPC 运行时不可用错误（绑定缺失、超时或连接中断）。"""

    pass


class RuntimeEventRejected(RuntimeIpcError):
    """事件处理被业务侧拒绝，携带机器可读错误码。"""

    def __init__(self, error_code: str) -> None:
        """记录拒绝错误码并构造错误消息。"""
        self.error_code = error_code
        super().__init__(f'Runtime event rejected: {error_code}')


class _RequestRejected(RuntimeIpcError):
    """协议层拒绝的错误，携带机器可读错误码。"""

    def __init__(self, code: str) -> None:
        """记录协议拒绝错误码。"""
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
        "user_confirmed",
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
_SAVE_CHECK_FAILURE_REASONS = frozenset({
    "identity_unavailable", "identity_changed", "documents_unavailable",
    "dirty_documents", "save_timeout", "save_failed", "save_rejected",
    "deadline_elapsed",
})
_MAXIMUM_EXTENSION_SESSIONS = 8
_MAXIMUM_CONNECTIONS_PER_RUNTIME = 16
_MAXIMUM_REPLAY_NONCES = 2048
_EVENT_RATE_WINDOW_MILLISECONDS = 60_000
_MAXIMUM_ACTIONS_PER_WINDOW = 12
_MAXIMUM_TRAINING_READS_PER_WORKSPACE = 60
_MAXIMUM_TRAINING_READS_PER_OWNER = 90
_MAXIMUM_TRAINING_READS_PER_HOST = 240
_TRAINING_READ_KINDS = frozenset({
    'capacity', 'experiments', 'environments', 'versions', 'datasets', 'revisions',
    'jobs', 'project_jobs', 'job_detail', 'stdout', 'stderr', 'project_stream', 'job_log_stream', 'log_history',
})
_TRAINING_READ_PARENT_KINDS = frozenset({'versions', 'revisions', 'job_detail', 'stdout', 'stderr', 'job_log_stream', 'log_history'})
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
    """IPC 绑定：工作区、租约、fencing 纪元与宿主 socket 路径的冻结组合。"""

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
    """IPC 挂载描述：宿主与容器内的 socket 路径映射（bridge 字段仅测试专用）。"""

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
    """已注册的 code-server 扩展连接：读写流、写锁与会话标识。"""

    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    write_lock: asyncio.Lock
    extension_version: str
    session_id: str
    renderer_bound: bool = False


@dataclass
class _RuntimeServer:
    """单个工作区 fencing 纪元的 IPC 服务端状态：绑定、连接、限流窗口与渲染器生命周期。"""

    binding: RuntimeIpcBinding
    owner_user_id: int
    server: asyncio.AbstractServer
    connections: set[asyncio.StreamWriter]
    replay_nonces: dict[str, int]
    action_timestamps: deque[int]
    training_read_timestamps: deque[int]
    activity_timestamps: deque[int]
    pending_prepare_stop: dict[str, tuple[_RegisteredExtension, asyncio.Future]]
    pending_stop_notices: dict[str, tuple[_RegisteredExtension, asyncio.Future]]
    registered_event: asyncio.Event
    sessions: dict[str, _RegisteredExtension | None] = field(default_factory=dict)
    registration_generation: int = 0
    registration_overflow: bool = False
    renderer_history_incomplete: bool = False
    renderer_lifecycle: RendererLifecycle = field(default_factory=RendererLifecycle)
    server_authority_identity: tuple[int, int] | None = None
    pending_renderer_events: int = 0
    git_broker_enabled: bool = False
    bootstrap_git: GitBootstrapIdentity | None = None
    git_streams: set[asyncio.Task] = field(default_factory=set)
    git_bandwidth: GitSshRateLimit | None = None


RuntimeEventHandler = Callable[
    [RuntimeIpcBinding, str, object, str, int], Awaitable[object]
]
PeerUidResolver = Callable[[asyncio.StreamWriter], int]
OwnerApplier = Callable[[Path, int, int], None]
ServerAuthorityVerifier = Callable[[RuntimeIpcBinding, asyncio.StreamWriter], Awaitable[tuple[int, int] | None]]
ExtensionAuthorityVerifier = Callable[
    [RuntimeIpcBinding, asyncio.StreamWriter, tuple[int, int], tuple[int, int]], Awaitable[bool]
]


def _canonical_uuid(value: object) -> str:
    """校验并返回规范小写连字符 UUID 文本，非法时抛出协议拒绝错误。

    Raises:
        _RequestRejected: 值不是规范 UUID 文本。
    """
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
    """从 Unix socket 对端凭据（SO_PEERCRED/getpeereid）解析连接方 UID。

    Raises:
        RuntimeIpcError: 对端 socket 不可用或凭据机制不支持。
    """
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
    """宿主侧 IPC 管理器：按 fencing 纪元管理各工作区的 Unix socket 服务端。"""

    def __init__(
        self,
        *,
        root: Path,
        event_handler: RuntimeEventHandler,
        clock_milliseconds: Callable[[], int],
        peer_uid_resolver: PeerUidResolver = _default_peer_uid,
        apply_owner: OwnerApplier = os.chown,
        server_authority_verifier: ServerAuthorityVerifier | None = None,
        extension_authority_verifier: ExtensionAuthorityVerifier | None = None,
    ) -> None:
        """校验根目录安全性与回调可调用性，初始化管理器状态。

        Raises:
            RuntimeIpcError: 根目录不安全或回调非法。
        """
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
        self._server_authority_verifier = server_authority_verifier
        self._extension_authority_verifier = extension_authority_verifier
        self._runtimes: dict[str, _RuntimeServer] = {}
        self._recovered_epochs: set[tuple[str, int]] = set()
        # Owner is established by the authenticated start specification, never
        # a client IPC field. The host-wide deque is bounded by its own limit.
        self._training_read_history: deque[tuple[int, int]] = deque()
        self._lock = asyncio.Lock()

    def mark_recovered_epoch(self, workspace_id: str, fencing_epoch: int) -> None:
        """登记已恢复的 (工作区, fencing 纪元)，用于标记渲染器历史不完整。

        Raises:
            RuntimeIpcError: 身份非法或该纪元已有活跃服务端。
        """
        workspace = _canonical_uuid(workspace_id)
        if type(fencing_epoch) is not int or fencing_epoch < 1 or workspace in self._runtimes:
            raise RuntimeIpcError("Workspace recovered IPC identity is invalid")
        self._recovered_epochs.add((workspace, fencing_epoch))

    def set_server_authority_verifier(
        self, verifier: ServerAuthorityVerifier, extension_verifier: ExtensionAuthorityVerifier,
    ) -> None:
        """在尚无运行时且未设置过校验器时注入渲染器权威校验器。

        Raises:
            RuntimeIpcError: 已有运行中运行时、已设置过校验器或校验器不可调用。
        """
        if (self._runtimes or self._server_authority_verifier is not None
                or self._extension_authority_verifier is not None
                or not callable(verifier) or not callable(extension_verifier)):
            raise RuntimeIpcError("Workspace renderer authority cannot be replaced")
        self._server_authority_verifier = verifier
        self._extension_authority_verifier = extension_verifier

    @staticmethod
    def _retire_renderer_sessions(runtime: _RuntimeServer) -> None:
        """退役已断开的渲染器会话并推进注册代次。"""
        disconnected = {session for session, extension in runtime.sessions.items() if extension is None}
        for session in runtime.renderer_lifecycle.retire_disconnected(disconnected):
            runtime.sessions.pop(session)
            runtime.registration_generation += 1

    async def _renderer_server_event(
        self, runtime: _RuntimeServer, writer: asyncio.StreamWriter, payload: Mapping[str, object],
    ) -> None:
        """处理渲染器权威事件：校验进程身份、记录权威标识并驱动生命周期状态机。

        Raises:
            _RequestRejected: 权威校验器缺失、身份非法或生命周期事件非法。
        """
        verifier = self._server_authority_verifier
        if verifier is None:
            raise _RequestRejected("renderer_authority_unavailable")
        runtime.pending_renderer_events += 1
        try:
            try:
                identity = await verifier(runtime.binding, writer)
            except (OSError, RuntimeError, ValueError):
                identity = None
        finally:
            runtime.pending_renderer_events -= 1
        if (
            self._runtimes.get(runtime.binding.workspace_id) is not runtime
            or not isinstance(identity, tuple) or len(identity) != 2
            or any(type(value) is not int or value < 1 for value in identity)
            or (
                runtime.server_authority_identity is not None
                and runtime.server_authority_identity != identity
            )
        ):
            raise _RequestRejected("renderer_authority_unavailable")
        runtime.server_authority_identity = identity
        try:
            runtime.renderer_lifecycle.server_event(payload)
        except RendererLifecycleError as error:
            if payload.get("event") in {"renderer_open", "generation_open"}:
                runtime.registration_overflow = True
                runtime.registration_generation += 1
            logger.warning("Workspace renderer authority event rejected")
            raise _RequestRejected("renderer_lifecycle_invalid") from error
        runtime.registration_generation += 1
        self._retire_renderer_sessions(runtime)

    async def prepare(self, command: RuntimeStartCommand) -> RuntimeIpcMount:
        """为启动命令准备 IPC 绑定：创建纪元目录、启动 Unix socket 服务端并返回挂载描述。

        同绑定同所有者重复调用幂等返回；已存在其他纪元时拒绝。

        Raises:
            TypeError: 命令类型错误。
            RuntimeIpcError: socket 路径超长、根目录不安全或存在冲突纪元。
        """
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
                if current.binding == binding and current.owner_user_id == command.spec.owner_user_id:
                    return self._mount(current.binding)
                raise RuntimeIpcError("Workspace already has another IPC epoch")
            orphan_recovered = self._recover_orphaned_binding(binding)
            history_incomplete = orphan_recovered or (
                (workspace_id, binding.fencing_epoch) in self._recovered_epochs
            )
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
                owner_user_id=command.spec.owner_user_id,
                server=server,
                connections=set(),
                replay_nonces={},
                action_timestamps=deque(),
                training_read_timestamps=deque(),
                activity_timestamps=deque(),
                pending_prepare_stop={},
                pending_stop_notices={},
                registered_event=asyncio.Event(),
                renderer_history_incomplete=history_incomplete,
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
        """等待平台扩展完成注册，返回已注册扩展的版本号。

        Raises:
            RuntimeIpcError: 请求参数非法。
            RuntimeIpcUnavailable: 绑定不可用、注册超时或扩展已断开。
        """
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
        extension = next((item for item in runtime.sessions.values()
                          if item is not None and not item.writer.is_closing()), None)
        if current is not runtime or extension is None:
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
        """停止前保存检查：向全部已注册扩展发起 prepare_stop 并聚合保存状态。

        会话覆盖不完整或渲染器历史缺失时拒绝停止，避免丢失未保存内容。

        Raises:
            RuntimeIpcError: 请求参数非法或已有 prepare_stop 挂起。
            RuntimeIpcUnavailable: 绑定不可用、会话覆盖不完整或扩展响应不可用。
        """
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
        if runtime.pending_prepare_stop:
            raise RuntimeIpcError("Workspace prepare_stop is already pending")
        if runtime.renderer_history_incomplete:
            logger.warning("Workspace stop save check reason=renderer_history_incomplete")
            raise RuntimeIpcUnavailable("Workspace renderer history unavailable after recovery")
        self._retire_renderer_sessions(runtime)
        extensions = tuple(runtime.sessions.values())
        complete = runtime.renderer_lifecycle.complete(set(runtime.sessions))
        if (
            not complete or runtime.registration_overflow or runtime.pending_renderer_events
            or any(item is None or item.writer.is_closing() for item in extensions)
            or (not extensions and not runtime.renderer_lifecycle.confirmed_retirement)
        ):
            logger.warning(
                "Workspace stop save check reason=session_coverage_incomplete known_sessions=%d disconnected_sessions=%d overflow=%s",
                len(extensions), sum(item is None or item.writer.is_closing() for item in extensions),
                runtime.registration_overflow,
            )
            raise RuntimeIpcUnavailable("Workspace extension session coverage is incomplete")
        if not extensions:
            # Every observed renderer has a proven terminal retirement.
            return {"saved": True, "dirty": {"dirty_documents": [], "collection_failed": False}}
        generation = runtime.registration_generation
        results = await self._exchange_registered(
            runtime, tuple(item for item in extensions if item is not None),
            runtime.pending_prepare_stop, "prepare_stop", {"reason": reason}, timeout_seconds,
        )
        if (
            self._runtimes.get(workspace) is not runtime
            or runtime.registration_generation != generation
            or runtime.registration_overflow or runtime.pending_renderer_events
            or not runtime.renderer_lifecycle.complete(set(runtime.sessions))
            or any(item is None or item.writer.is_closing() for item in runtime.sessions.values())
        ):
            logger.warning("Workspace stop save check reason=session_membership_changed")
            raise RuntimeIpcUnavailable("Workspace extension sessions changed during prepare_stop")
        return self._aggregate_prepare_stop(results)

    async def _exchange_registered(
        self, runtime: _RuntimeServer, extensions: tuple[_RegisteredExtension, ...],
        pending: dict[str, tuple[_RegisteredExtension, asyncio.Future]],
        message_type: str, payload: Mapping[str, object], timeout_seconds: int,
    ) -> list[Mapping[str, object]]:
        """向多个已注册扩展并发交换请求/响应，统一处理超时、断连与清理。

        Returns:
            与扩展一一对应的响应字典列表。

        Raises:
            RuntimeIpcUnavailable: 响应超时、传输失败或扩展断开。
            RuntimeIpcError: 响应不是映射类型。
        """
        deadline = self._now() + timeout_seconds * 1000
        requests = []
        for extension in extensions:
            nonce = str(uuid.uuid4())
            future = asyncio.get_running_loop().create_future()
            pending[nonce] = (extension, future)
            requests.append((extension, nonce, future))

        async def exchange(extension, nonce, future):
            """构造单扩展请求消息、写入并等待对应 future 的响应。"""
            request = {
                "workspace_id": runtime.binding.workspace_id,
                "lease_id": runtime.binding.lease_id,
                "fencing_epoch": runtime.binding.fencing_epoch,
                "nonce": nonce,
                "deadline": deadline,
                "type": message_type,
                "payload": dict(payload),
            }
            async with extension.write_lock:
                await self._write(extension.writer, request)
            result = await future
            if not isinstance(result, Mapping):
                raise RuntimeIpcError("Workspace extension response is invalid")
            return result

        tasks = [asyncio.create_task(exchange(*request)) for request in requests]
        try:
            return await asyncio.wait_for(asyncio.gather(*tasks), timeout=timeout_seconds)
        except (asyncio.TimeoutError, ConnectionError, OSError) as error:
            if message_type == "prepare_stop":
                logger.warning("Workspace stop save check reason=%s",
                               "response_timeout" if isinstance(error, asyncio.TimeoutError) else "response_transport_failed")
            raise RuntimeIpcUnavailable("Workspace extension response unavailable") from error
        except RuntimeIpcUnavailable:
            if message_type == "prepare_stop":
                logger.warning("Workspace stop save check reason=extension_disconnected")
            raise
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for _, nonce, future in requests:
                pending.pop(nonce, None)
                if not future.done():
                    future.cancel()
                elif not future.cancelled():
                    future.exception()

    @staticmethod
    def _aggregate_prepare_stop(results: list[Mapping[str, object]]) -> Mapping[str, object]:
        """聚合多扩展 prepare_stop 结果：单会话透传原响应，多会话仅输出有界诊断状态。

        Raises:
            RuntimeIpcError: 脏文档摘要结构非法。
        """
        # Preserve the single-session response contract. For multiple sessions
        # report only aggregate, bounded diagnostic state, never document paths.
        saved = True
        document_dirty = False
        collection_failed = False
        failures: dict[str, int] = {}
        for result in results:
            dirty = result.get("dirty")
            if not isinstance(dirty, Mapping):
                raise RuntimeIpcError("Workspace dirty summary is invalid")
            documents = dirty.get("dirty_documents")
            truncated = dirty.get("dirty_documents_truncated", False)
            failed = dirty.get("collection_failed", False)
            if (
                not isinstance(documents, list)
                or any(not isinstance(item, str) for item in documents)
                or not isinstance(truncated, bool)
                or not isinstance(failed, bool)
            ):
                raise RuntimeIpcError("Workspace dirty summary is invalid")
            document_dirty = document_dirty or bool(documents) or truncated
            collection_failed = collection_failed or failed
            session_saved = result.get("saved") is True
            if not session_saved or documents or truncated or failed:
                reported_reason = dirty.get("save_check_reason")
                if isinstance(reported_reason, str) and reported_reason in _SAVE_CHECK_FAILURE_REASONS:
                    reason = reported_reason
                elif documents or truncated:
                    reason = "dirty_documents"
                elif failed:
                    reason = "documents_collection_failed"
                else:
                    reason = "save_refused"
                failures[reason] = failures.get(reason, 0) + 1
            saved = saved and session_saved
        saved = saved and not document_dirty and not collection_failed
        if not saved:
            logger.warning(
                "Workspace stop save check reason=unsafe_documents sessions=%d failed_sessions=%d dirty=%s collection_failed=%s reasons=%s",
                len(results), sum(failures.values()), document_dirty, collection_failed,
                ",".join(f"{reason}:{count}" for reason, count in sorted(failures.items())),
            )
        if len(results) == 1:
            return {**results[0], "saved": saved}
        return {
            "saved": saved,
            "dirty": {
                "dirty_documents": [],
                "dirty_documents_truncated": document_dirty,
                "collection_failed": collection_failed,
            },
        }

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
        extensions = tuple(item for item in runtime.sessions.values()
                           if item is not None and not item.writer.is_closing())
        if not extensions:
            return {}
        if runtime.pending_stop_notices:
            raise RuntimeIpcError("Workspace stop_notice is already pending")
        try:
            results = await self._exchange_registered(
                runtime, extensions, runtime.pending_stop_notices, "stop_notice",
                {
                    "reason": reason, "countdown_seconds": countdown_seconds,
                    "cancellable": cancellable, "effective_at": self._now(),
                }, timeout_seconds,
            )
        except RuntimeError:
            return {}
        return {"received": all(result.get("received") is True for result in results)}

    async def cleanup(self, workspace_id: str, fencing_epoch: int) -> None:
        """清理指定纪元的 IPC 运行时：关闭服务端、取消挂起 future、断开连接并删除绑定目录。

        Raises:
            RuntimeIpcError: 纪元非法或目标纪元比当前绑定更新。
        """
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
        for _, future in runtime.pending_prepare_stop.values():
            if not future.done():
                future.set_exception(
                    RuntimeIpcUnavailable("Workspace IPC runtime was cleaned up")
                )
        runtime.pending_prepare_stop.clear()
        for _, future in runtime.pending_stop_notices.values():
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
        """清理工作区不超过指定纪元的全部 IPC 绑定目录（先清理活跃运行时再扫目录）。

        Raises:
            RuntimeIpcError: 纪元非法、存在更新纪元或目录结构不安全。
        """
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
        """关闭管理器：依次清理全部运行中的 IPC 运行时。"""
        runtimes = tuple(
            (runtime.binding.workspace_id, runtime.binding.fencing_epoch)
            for runtime in self._runtimes.values()
        )
        for workspace_id, fencing_epoch in runtimes:
            await self.cleanup(workspace_id, fencing_epoch)

    async def reconcile_orphans(self, valid_epochs: Mapping[str, int]) -> int:
        """对账孤儿绑定：删除不在有效纪元映射中的目录，返回删除数量。

        Raises:
            TypeError: 有效纪元不是映射。
            RuntimeIpcError: 纪元非法、根目录不安全或超出硬上限。
        """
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
            skipped = 0
            for workspace in workspaces:
                try:
                    workspace_id = _canonical_uuid(workspace.name)
                except _RequestRejected:
                    skipped += 1
                    continue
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
            if skipped:
                logger.debug("Skipped %d entries outside workspace IPC namespace", skipped)
            return removed

    def _schedule_client(
        self,
        workspace_id: str,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """接入新连接：校验运行时存在与连接上限，超限时标记注册溢出并拒绝。"""
        runtime = self._runtimes.get(workspace_id)
        if runtime is None:
            writer.close()
            return
        if len(runtime.connections) >= _MAXIMUM_CONNECTIONS_PER_RUNTIME:
            try:
                same_owner = self._peer_uid(writer) == runtime.binding.uid
            except Exception:
                same_owner = False
            if same_owner:
                runtime.registration_overflow = True
                runtime.registration_generation += 1
            writer.close()
            return
        runtime.connections.add(writer)
        task = asyncio.create_task(self._handle_client(runtime, reader, writer))
        task.add_done_callback(self._consume_client_exception)

    @staticmethod
    def _consume_client_exception(task: asyncio.Task) -> None:
        """消费客户端任务的异常，避免未取回异常告警（取消的任务直接忽略）。"""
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
        """处理单个客户端连接：UID 校验、注册、消息分派与断连清理。

        注册消息走扩展会话流程；其余消息经限流后交给事件处理器或 Git SSH 代理。
        """
        extension: _RegisteredExtension | None = None
        disconnect_reason = "peer_eof"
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
                payload = request["payload"]
                session_id = payload.get("session_id") or str(uuid.uuid4())
                if runtime.sessions.get(session_id) is not None:
                    raise _RequestRejected("extension_already_registered")
                if session_id not in runtime.sessions and len(runtime.sessions) >= _MAXIMUM_EXTENSION_SESSIONS:
                    runtime.registration_overflow = True
                    runtime.registration_generation += 1
                    logger.warning("Workspace extension registration rejected reason=session_capacity known_sessions=%d", len(runtime.sessions))
                    raise _RequestRejected("extension_session_limit")
                renderer_bound = "renderer_id" in payload
                if not renderer_bound and runtime.renderer_lifecycle.has_session(session_id):
                    raise _RequestRejected("renderer_lifecycle_invalid")
                if renderer_bound:
                    try:
                        expected = runtime.renderer_lifecycle.expected_process(payload)
                    except RendererLifecycleError as error:
                        raise _RequestRejected("renderer_lifecycle_invalid") from error
                    verifier = self._extension_authority_verifier
                    server_identity = runtime.server_authority_identity
                    if verifier is None or server_identity is None:
                        raise _RequestRejected("renderer_authority_unavailable")
                    runtime.pending_renderer_events += 1
                    try:
                        accepted = await verifier(runtime.binding, writer, server_identity, expected)
                    finally:
                        runtime.pending_renderer_events -= 1
                    if (
                        accepted is not True or self._runtimes.get(runtime.binding.workspace_id) is not runtime
                        or runtime.server_authority_identity != server_identity
                        or runtime.sessions.get(session_id) is not None
                    ):
                        raise _RequestRejected("renderer_authority_unavailable")
                    try:
                        if runtime.renderer_lifecycle.expected_process(payload) != expected:
                            raise RendererLifecycleError("renderer process identity changed")
                        runtime.renderer_lifecycle.bind_session(payload)
                        if session_id in runtime.sessions:
                            runtime.renderer_lifecycle.session_reconnected(session_id)
                    except RendererLifecycleError as error:
                        raise _RequestRejected("renderer_lifecycle_invalid") from error
                extension = _RegisteredExtension(
                    reader=reader,
                    writer=writer,
                    write_lock=asyncio.Lock(),
                    extension_version=request["payload"]["extension_version"],
                    session_id=session_id,
                    renderer_bound=renderer_bound,
                )
                runtime.sessions[session_id] = extension
                runtime.registration_generation += 1
                await self._write(
                    writer,
                    self._response(runtime.binding, request, data={"registered": True}),
                )
                runtime.registered_event.set()
                await self._serve_registered(runtime, extension)
                return
            self._validate_payload(message_type, request["payload"])
            if message_type == "renderer_lifecycle":
                await self._renderer_server_event(runtime, writer, request["payload"])
                await self._write(writer, self._response(runtime.binding, request, data={"accepted": True}))
                return
            if message_type in {"session_final_clean", "session_ready"}:
                raise _RequestRejected("registered_message_required")
            if message_type == "prepare_stop_result":
                raise _RequestRejected("prepare_stop_not_pending")
            self._enforce_event_rate(runtime, message_type, request["payload"])
            if message_type == "git_ssh_stream":
                if not runtime.git_broker_enabled:
                    raise _RequestRejected("git_ssh_broker_unavailable")

                async def event(name: str, value: Mapping[str, object], nonce: str, deadline: int) -> object:
                    """经事件处理器调用 action API（客户端不得自行申请公钥）。"""
                    # 客户端绝不能经 action API 自己申请公钥；此处仅 Agent 调用。
                    return await self._event_handler(runtime.binding, "action",
                        {"name": name, "input": dict(value)}, nonce, deadline)

                async def ready() -> None:
                    """向客户端回送 Git SSH 流就绪响应。"""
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
            try:
                data = await self._event_handler(
                    runtime.binding,
                    message_type,
                    request["payload"],
                    request["nonce"],
                    request["deadline"],
                )
            except RuntimeEventRejected as error:
                if message_type == 'action' and self._is_training_read(request["payload"]):
                    code = {
                        'runtime_event_binding_stale': 'workspace_session_stale',
                        'runtime_event_payload_invalid': 'invalid_request',
                    }.get(error.error_code, 'runtime_unavailable')
                    raise _RequestRejected(code) from error
                raise
            except RuntimeIpcUnavailable as error:
                if message_type == 'action' and self._is_training_read(request["payload"]):
                    raise _RequestRejected('runtime_unavailable') from error
                raise
            await self._write(
                writer,
                self._response(runtime.binding, request, data=data),
            )
        except _RequestRejected as error:
            disconnect_reason = "protocol_rejected"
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
        except (asyncio.IncompleteReadError, ConnectionError):
            disconnect_reason = "transport_error"
        except RuntimeIpcError:
            disconnect_reason = "peer_eof" if reader.at_eof() else "stream_invalid"
        finally:
            if extension is not None and runtime.sessions.get(extension.session_id) is extension:
                # A closed Unix socket does not prove its editor buffers are gone.
                # Only re-registration of the same session restores coverage.
                runtime.sessions[extension.session_id] = None
                runtime.registration_generation += 1
                if self._runtimes.get(runtime.binding.workspace_id) is runtime:
                    logger.warning(
                        "Workspace extension session unavailable reason=%s known_sessions=%d active_sessions=%d",
                        disconnect_reason, len(runtime.sessions),
                        sum(item is not None and not item.writer.is_closing() for item in runtime.sessions.values()),
                    )
                self._retire_renderer_sessions(runtime)
                if not any(runtime.sessions.values()):
                    runtime.registered_event.clear()
                for pending in (runtime.pending_prepare_stop, runtime.pending_stop_notices):
                    for owner, future in pending.values():
                        if owner is extension and not future.done():
                            future.set_exception(RuntimeIpcUnavailable(
                                "Workspace platform extension disconnected"
                            ))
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
        """返回指定纪元的 IPC 绑定，不可用时抛出不可用错误。

        Raises:
            RuntimeIpcUnavailable: 绑定不存在或纪元不匹配。
        """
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
        """服务已注册扩展的上行消息：prepare_stop 结果、会话就绪/终态清理与停止预告 ack。

        Raises:
            _RequestRejected: 消息不在挂起请求中、载荷非法或类型不受支持。
        """
        while not extension.reader.at_eof():
            raw = await self._read(extension.reader, timeout_seconds=None)
            request = self._parse_message(runtime, raw)
            if request["type"] == "prepare_stop_result":
                self._validate_payload("prepare_stop_result", request["payload"])
                pending = runtime.pending_prepare_stop.get(request["nonce"])
                if pending is None or pending[0] is not extension or pending[1].done():
                    raise _RequestRejected("prepare_stop_not_pending")
                pending[1].set_result(dict(request["payload"]))
            elif request["type"] in {"session_final_clean", "session_ready"}:
                message_type = request["type"]
                payload = request["payload"]
                self._validate_payload(message_type, payload)
                if not extension.renderer_bound or payload["session_id"] != extension.session_id:
                    raise _RequestRejected("renderer_lifecycle_invalid")
                try:
                    if message_type == "session_final_clean":
                        runtime.renderer_lifecycle.session_final_clean(extension.session_id)
                    else:
                        runtime.renderer_lifecycle.session_ready(extension.session_id)
                except RendererLifecycleError as error:
                    raise _RequestRejected("renderer_lifecycle_invalid") from error
                runtime.registration_generation += 1
                self._retire_renderer_sessions(runtime)
                async with extension.write_lock:
                    await self._write(extension.writer, self._response(
                        runtime.binding, request, data={"accepted": True},
                    ))
            elif request["type"] == "stop_notice_ack":
                self._validate_payload("stop_notice_ack", request["payload"])
                pending = runtime.pending_stop_notices.get(request["nonce"])
                if pending is None or pending[0] is not extension or pending[1].done():
                    raise _RequestRejected("stop_notice_not_pending")
                pending[1].set_result(dict(request["payload"]))
            else:
                raise _RequestRejected("registered_message_unsupported")

    async def _read(
        self,
        reader: asyncio.StreamReader,
        *,
        timeout_seconds: float | None = 35,
    ) -> bytes:
        """读取一行 JSON 消息（可带超时），校验完整性与大小上限后去掉换行返回。

        Raises:
            RuntimeIpcError: 超出硬限制、消息不完整或超长。
        """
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
        """解析并校验 IPC 消息：字段集合、绑定一致性、deadline、nonce 防重放与类型白名单。

        Returns:
            规范化后的请求字典（UUID 字段已回填规范文本）。

        Raises:
            RuntimeIpcError: JSON 非法、字段集合不符或消息超限。
            _RequestRejected: 绑定过期、deadline 非法、nonce 重放或类型不受支持。
        """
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
            "renderer_lifecycle",
            "session_final_clean",
            "session_ready",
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
        """按消息类型严格校验载荷字段集合与取值。

        Raises:
            _RequestRejected: 载荷结构、取值非法或消息类型不受支持。
        """
        if not isinstance(payload, Mapping):
            raise _RequestRejected("payload_invalid")
        value = dict(payload)
        if message_type == "register":
            if set(value) not in (
                {"protocol_version", "extension_version"},
                {"protocol_version", "extension_version", "session_id"},
                {"protocol_version", "extension_version", "session_id", "renderer_id",
                 "management_id", "generation", "extension_id"},
            ):
                raise _RequestRejected("payload_invalid")
            if "session_id" in value:
                _canonical_uuid(value["session_id"])
            if "renderer_id" in value:
                try:
                    generation_key(value)
                except RendererLifecycleError as error:
                    raise _RequestRejected("payload_invalid") from error
            version = value["extension_version"]
            if (
                value["protocol_version"] != 1
                or not isinstance(version, str)
                or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
            ):
                raise _RequestRejected("extension_incompatible")
            return
        if message_type == "renderer_lifecycle":
            # The authority validates the exact event shape after kernel peer verification.
            return
        if message_type == "session_final_clean":
            if (
                set(value) != {"session_id", "unsaved_file_count", "collection_complete"}
                or type(value.get("unsaved_file_count")) is not int
                or value["unsaved_file_count"] != 0 or value["collection_complete"] is not True
            ):
                raise _RequestRejected("payload_invalid")
            _canonical_uuid(value["session_id"])
            return
        if message_type == "session_ready":
            if set(value) != {"session_id", "collection_complete"} or value.get("collection_complete") is not True:
                raise _RequestRejected("payload_invalid")
            _canonical_uuid(value["session_id"])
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

    @staticmethod
    def _is_training_read(payload: object) -> bool:
        """判断 action 载荷是否为受管 training_read 查询（用于独立限流）。"""
        if (not isinstance(payload, Mapping) or set(payload) != {'name', 'input'}
                or payload.get('name') != 'training_read' or not isinstance(payload.get('input'), Mapping)):
            return False
        query = payload['input']
        kind = query.get('kind')
        if type(kind) is not str or kind not in _TRAINING_READ_KINDS:
            return False
        parent = kind in _TRAINING_READ_PARENT_KINDS
        fields = {'kind', 'page', 'id'} if parent else {'kind', 'page'}
        if kind == 'log_history':
            fields |= {'after_seq', 'offset'}
            if type(query.get('after_seq')) is not int or not -2 <= query['after_seq'] <= 2**31-1 or type(query.get('offset')) is not int or not 0 <= query['offset'] <= 2**21:
                return False
        if set(query) != fields:
            return False
        if type(query['page']) is not int or not 1 <= query['page'] <= 10_000:
            return False
        if parent:
            try:
                _canonical_uuid(query['id'])
            except _RequestRejected:
                return False
        return True

    def _enforce_training_read_rate(self, runtime: _RuntimeServer) -> None:
        """对 training_read 施加工作区/属主/宿主三层滑动窗口限流。

        Raises:
            _RequestRejected: 任一窗口超限。
        """
        now = self._now()
        window_start = now - _EVENT_RATE_WINDOW_MILLISECONDS
        history = self._training_read_history
        timestamps = runtime.training_read_timestamps
        while history and history[0][0] <= window_start:
            history.popleft()
        while timestamps and timestamps[0] <= window_start:
            timestamps.popleft()
        owner_user_id = runtime.owner_user_id
        if (len(timestamps) >= _MAXIMUM_TRAINING_READS_PER_WORKSPACE
                or len(history) >= _MAXIMUM_TRAINING_READS_PER_HOST
                or sum(owner == owner_user_id for _, owner in history) >= _MAXIMUM_TRAINING_READS_PER_OWNER):
            raise _RequestRejected('training_read_rate_limited')
        timestamps.append(now)
        history.append((now, owner_user_id))

    def _enforce_event_rate(
        self,
        runtime: _RuntimeServer,
        message_type: str,
        payload: object,
    ) -> None:
        """对 action/git_ssh_stream/activity 消息施加滑动窗口限流。

        Raises:
            _RequestRejected: 窗口超限。
        """
        if message_type == 'action' and self._is_training_read(payload):
            self._enforce_training_read_rate(runtime)
            return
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
        """构造与请求 nonce 对应的响应字典（成功带 data，失败带 error_code）。"""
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
        """将对象序列化为单行 JSON 写入连接，超出硬限制时拒绝。

        Raises:
            RuntimeIpcError: 响应超过消息大小上限。
        """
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
        """创建纪元绑定目录树并设置属主；纪元目录已存在时拒绝。

        Raises:
            RuntimeIpcError: 纪元目录已存在。
        """
        self._ensure_directory(self._root, mode=0o700)
        workspace = self._root / binding.workspace_id
        self._ensure_directory(workspace, mode=0o700)
        try:
            binding.host_directory.mkdir(mode=0o700)
        except FileExistsError as error:
            raise RuntimeIpcError("Workspace IPC epoch directory already exists") from error
        self._apply_owner(binding.host_directory, binding.uid, binding.gid)

    def _recover_orphaned_binding(self, binding: RuntimeIpcBinding) -> bool:
        """恢复孤儿纪元目录：确认 socket 无活跃属主后删除；返回是否发生恢复。

        Raises:
            RuntimeIpcError: 目录结构不安全或 socket 归属不可判定/仍活跃。
        """
        try:
            metadata = binding.host_directory.lstat()
        except FileNotFoundError:
            return False
        if not stat.S_ISDIR(metadata.st_mode) or binding.host_directory.is_symlink():
            raise RuntimeIpcError("Workspace IPC epoch directory is unsafe")
        entries = tuple(binding.host_directory.iterdir())
        if not entries:
            self._remove_binding_directory(binding)
            return True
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
        return True

    @staticmethod
    def _ensure_directory(path: Path, *, mode: int) -> None:
        """确保目录存在且为安全目录，必要时校正权限位。

        Raises:
            RuntimeIpcError: 已存在路径不是安全目录（符号链接或非目录）。
        """
        try:
            path.mkdir(mode=mode)
        except FileExistsError:
            metadata = path.lstat()
            if not stat.S_ISDIR(metadata.st_mode) or path.is_symlink():
                raise RuntimeIpcError("Workspace IPC directory is unsafe")
            os.chmod(path, mode)

    def _remove_epoch_if_present(self, workspace_id: str, fencing_epoch: int) -> None:
        """按工作区与纪元构造占位绑定并删除对应目录（存在才删）。"""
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
        """安全删除纪元绑定目录：仅允许 control.sock 子项，随后删除空的工作区目录。

        Raises:
            RuntimeIpcError: 目录或子项结构不安全。
        """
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
        """由绑定构造容器挂载描述（生产恒用 Unix socket）。"""
        return RuntimeIpcMount(
            host_directory=binding.host_directory,
            host_socket=binding.host_socket,
        )

    @staticmethod
    def _prune_nonces(runtime: _RuntimeServer, now: int) -> None:
        """清理已过期 deadline 的 nonce 重放记录。"""
        runtime.replay_nonces = {
            nonce: deadline
            for nonce, deadline in runtime.replay_nonces.items()
            if deadline >= now
        }

    def _now(self) -> int:
        """读取注入时钟的毫秒值并校验为正的整数。

        Raises:
            RuntimeIpcError: 时钟返回值非法。
        """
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
