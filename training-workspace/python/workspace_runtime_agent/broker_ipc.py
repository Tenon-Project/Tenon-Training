"""单个租约围栏代次专用的 Broker-only 准入 IPC。

本模块刻意不与运行时集成：调用方必须显式准备绑定，并在事后显式清理每个 socket
绑定，宿主不会自动创建或删除它们。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import socket
import stat
import struct
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path


logger = logging.getLogger(__name__)


# 单条消息上限、重放 nonce 容量与单次请求的最长有效期。
_MAXIMUM_MESSAGE_BYTES = 16 * 1024
_MAXIMUM_REPLAY_NONCES = 2_048
_MAXIMUM_DEADLINE_MILLISECONDS = 30_000
# 准入请求与 admit 载荷的字段全集。
_REQUEST_FIELDS = frozenset(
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
_PAYLOAD_FIELDS = frozenset(
    {"capability", "protocol", "model_id", "request_sha256", "stream"}
)
_SETTLEMENT_FIELDS = frozenset({"run_id", "usage", "outcome"})
# 结算允许的六种结论。
_SETTLEMENT_OUTCOMES = frozenset({
    "completed", "timeout", "client_disconnect", "upstream_error", "response_limit", "usage_invalid",
})
_USAGE_FIELDS = frozenset({"input_tokens", "output_tokens", "total_tokens"})
# 协议名、模型 ID、请求摘要与绑定目录名的形态约束。
_IDENTIFIER = re.compile(r"[a-z][a-z0-9_.:-]{0,63}")
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_BINDING_DIRECTORY_NAME = re.compile(r"b-[0-9a-f]{32}")


class BrokerIpcError(RuntimeError):
    """稳定的本地配置或生命周期错误。"""


class BrokerIpcUnavailable(BrokerIpcError):
    """请求的 broker 绑定当前未激活。"""


class _RequestRejected(BrokerIpcError):
    """请求被拒绝时抛出的内部错误，携带稳定的错误码。"""

    def __init__(self, code: str) -> None:
        """以稳定的错误码构造异常。

        Args:
            code: 回给对端的错误码。
        """
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class BrokerIpcBinding:
    """一个 broker-only AF_UNIX 绑定的完整身份。

    身份由 (workspace_id, lease_id, fencing_epoch) 唯一确定，并记录工作区与 broker
    双方的 uid/gid，用于 socket 归属设置与对端凭据校验。
    """

    workspace_id: str
    lease_id: str
    fencing_epoch: int
    workspace_uid: int
    workspace_gid: int
    broker_uid: int
    broker_gid: int
    host_directory: Path
    host_socket: Path


@dataclass(frozen=True)
class BrokerIpcMount:
    """注入给 inference broker 的 socket 挂载描述。"""

    host_directory: Path
    host_socket: Path
    # 容器内的固定挂载点与 socket 路径。
    container_directory: str = "/run/tenon/broker"
    container_socket: str = "/run/tenon/broker/admit.sock"


@dataclass
class _BrokerServer:
    """单个绑定的运行时状态：监听器、活跃连接与重放 nonce 表。"""

    binding: BrokerIpcBinding
    server: asyncio.AbstractServer
    connections: set[asyncio.StreamWriter]
    replay_nonces: dict[str, int]


# 准入处理回调：接收绑定、载荷、nonce 与截止时间，返回可序列化的结果。
AdmissionHandler = Callable[
    [BrokerIpcBinding, Mapping[str, object], str, int], Awaitable[object]
]
# 对端 uid 解析回调。
PeerUidResolver = Callable[[asyncio.StreamWriter], int]
# 目录归属设置回调。
OwnerApplier = Callable[[Path, int, int], None]


def _default_peer_uid(writer: asyncio.StreamWriter) -> int:
    """在不引入第三方代码的前提下读取 Unix 对端凭据（Linux 与 macOS）。

    Args:
        writer: 已建立的连接。

    Returns:
        对端进程的 uid。

    Raises:
        BrokerIpcError: 取不到原始 socket，或平台既不支持 SO_PEERCRED 也不提供
            getpeereid。
    """
    raw_socket = writer.get_extra_info("socket")
    if raw_socket is None:
        raise BrokerIpcError("peer credentials unavailable")
    peercred = getattr(socket, "SO_PEERCRED", None)
    if peercred is not None:
        credentials = raw_socket.getsockopt(
            socket.SOL_SOCKET, peercred, struct.calcsize("3i")
        )
        _pid, uid, _gid = struct.unpack("3i", credentials)
        return int(uid)
    getpeereid = getattr(raw_socket, "getpeereid", None)
    if callable(getpeereid):
        uid, _gid = getpeereid()
        return int(uid)
    raise BrokerIpcError("peer credentials unsupported")


def _canonical_uuid(value: object) -> str:
    """校验取值是规范书写的 UUID 字符串。

    Args:
        value: 待校验取值。

    Returns:
        规范形式的小写 UUID 字符串。

    Raises:
        _RequestRejected: 取值不合规，一律以 request_invalid 拒绝。
    """
    if not isinstance(value, str):
        raise _RequestRejected("request_invalid")
    try:
        result = str(uuid.UUID(value))
    except (AttributeError, TypeError, ValueError) as error:
        raise _RequestRejected("request_invalid") from error
    if result != value:
        raise _RequestRejected("request_invalid")
    return result


def _positive_epoch(value: object, *, error_code: str) -> int:
    """校验取值是大于等于 1 的真整数（显式排除 bool）。

    Args:
        value: 待校验取值。
        error_code: 校验失败时回给对端的错误码。

    Returns:
        原样返回的整数。

    Raises:
        _RequestRejected: 取值是 bool、非整数或小于 1。
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise _RequestRejected(error_code)
    return value


def _identity_value(value: object, *, name: str) -> int:
    """校验取值是非负真整数，用作 uid/gid。

    Args:
        value: 待校验取值。
        name: 用于错误消息的身份名称。

    Returns:
        原样返回的整数。

    Raises:
        BrokerIpcError: 取值是 bool、非整数或为负。
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise BrokerIpcError(f"{name} is invalid")
    return value


def _binding_directory(
    root: Path, workspace_id: str, lease_id: str, fencing_epoch: int
) -> Path:
    """在缩短 AF_UNIX 路径的同时不削弱绑定身份。

    Args:
        root: 绑定目录的父目录。
        workspace_id: 工作区 UUID。
        lease_id: 租约 UUID。
        fencing_epoch: 围栏代次。

    Returns:
        以三元组摘要前 32 位命名的绑定目录。
    """
    material = f"{workspace_id}\x00{lease_id}\x00{fencing_epoch}".encode("ascii")
    token = hashlib.sha256(material).hexdigest()[:32]
    return root / f"b-{token}"


class AgentBrokerIpcManager:
    """为每个「工作区/租约/围栏代次」绑定持有一个 broker-only 的 AF_UNIX socket。

    工作区身份只用于确保 broker 身份与之不同；连接必须通过 broker uid 认证，因此
    工作区进程既连不上这个 socket，也读不到它的路径。
    """

    def __init__(
        self,
        *,
        root: Path,
        handler: AdmissionHandler,
        settlement_handler: AdmissionHandler | None = None,
        clock_milliseconds: Callable[[], int],
        peer_uid_resolver: PeerUidResolver = _default_peer_uid,
        apply_owner: OwnerApplier = os.chown,
    ) -> None:
        """校验根目录与各类回调，并初始化空的绑定表。

        Args:
            root: 绑定目录的父目录，必须是安全的绝对路径。
            handler: admit 请求的处理回调。
            settlement_handler: settle 请求的处理回调；缺省表示不支持结算。
            clock_milliseconds: 返回当前毫秒时间戳的回调。
            peer_uid_resolver: 对端 uid 解析回调。
            apply_owner: 目录与 socket 归属设置回调。

        Raises:
            BrokerIpcError: 根目录不安全、回调不可调用或结算回调类型错误。
        """
        if (
            not isinstance(root, Path)
            or not root.is_absolute()
            or str(root) in {"/", "/etc", "/run", "/var", "/srv"}
            or any(part in {".", ".."} for part in root.parts)
        ):
            raise BrokerIpcError("broker IPC root is unsafe")
        if not callable(handler) or not callable(clock_milliseconds):
            raise BrokerIpcError("broker IPC callbacks are invalid")
        if not callable(peer_uid_resolver) or not callable(apply_owner):
            raise BrokerIpcError("broker IPC platform callbacks are invalid")
        self._root = root
        self._handler = handler
        if settlement_handler is not None and not callable(settlement_handler):
            raise BrokerIpcError("broker settlement callback is invalid")
        self._settlement_handler = settlement_handler
        self._clock = clock_milliseconds
        self._peer_uid = peer_uid_resolver
        self._apply_owner = apply_owner
        self._bindings: dict[tuple[str, str, int], _BrokerServer] = {}
        self._lock = asyncio.Lock()

    async def prepare(
        self,
        *,
        workspace_id: str,
        lease_id: str,
        fencing_epoch: int,
        workspace_uid: int,
        workspace_gid: int,
        broker_uid: int,
        broker_gid: int,
    ) -> BrokerIpcMount:
        """为一个规范绑定创建独占的、归属 broker 的 socket。

        Args:
            workspace_id: 工作区 UUID。
            lease_id: 租约 UUID。
            fencing_epoch: 围栏代次。
            workspace_uid: 工作区进程 uid。
            workspace_gid: 工作区进程 gid。
            broker_uid: broker 进程 uid。
            broker_gid: broker 进程 gid。

        Returns:
            可注入容器的挂载描述；同一绑定的重复调用返回同一挂载。

        Raises:
            BrokerIpcError: 标识不合规、broker 身份与工作区身份相同、socket 路径
                超长、绑定身份冲突、目录已存在，或创建/授权失败。
        """
        workspace = _canonical_uuid(workspace_id)
        lease = _canonical_uuid(lease_id)
        epoch = _positive_epoch(fencing_epoch, error_code="binding_invalid")
        workspace_uid = _identity_value(workspace_uid, name="workspace uid")
        workspace_gid = _identity_value(workspace_gid, name="workspace gid")
        broker_uid = _identity_value(broker_uid, name="broker uid")
        broker_gid = _identity_value(broker_gid, name="broker gid")
        if broker_uid == workspace_uid or broker_gid == workspace_gid:
            raise BrokerIpcError("broker identity must differ from workspace identity")
        directory = _binding_directory(self._root, workspace, lease, epoch)
        binding = BrokerIpcBinding(
            workspace_id=workspace,
            lease_id=lease,
            fencing_epoch=epoch,
            workspace_uid=workspace_uid,
            workspace_gid=workspace_gid,
            broker_uid=broker_uid,
            broker_gid=broker_gid,
            host_directory=directory,
            host_socket=directory / "admit.sock",
        )
        if len(os.fsencode(binding.host_socket)) > 100:
            raise BrokerIpcError("broker IPC socket path exceeds safe limit")
        key = (workspace, lease, epoch)
        async with self._lock:
            current = self._bindings.get(key)
            if current is not None:
                if current.binding == binding:
                    return self._mount(binding)
                raise BrokerIpcError("broker IPC binding identity conflicts")
            self._reject_existing_directory(binding)
            self._create_binding_directory(binding)
            try:
                server = await asyncio.start_unix_server(
                    lambda reader, writer: self._schedule_client(key, reader, writer),
                    path=binding.host_socket,
                    limit=_MAXIMUM_MESSAGE_BYTES + 1,
                )
                os.chmod(binding.host_socket, 0o600)
                self._apply_owner(binding.host_socket, broker_uid, broker_gid)
            except BaseException:
                self._remove_binding_directory(binding)
                raise
            self._bindings[key] = _BrokerServer(
                binding=binding,
                server=server,
                connections=set(),
                replay_nonces={},
            )
            return self._mount(binding)

    async def cleanup(
        self,
        *,
        workspace_id: str,
        lease_id: str,
        fencing_epoch: int,
    ) -> None:
        """关闭并清理指定绑定的监听器、全部活跃连接与绑定目录。

        Args:
            workspace_id: 工作区 UUID。
            lease_id: 租约 UUID。
            fencing_epoch: 围栏代次。
        """
        workspace = _canonical_uuid(workspace_id)
        lease = _canonical_uuid(lease_id)
        epoch = _positive_epoch(fencing_epoch, error_code="binding_invalid")
        key = (workspace, lease, epoch)
        async with self._lock:
            runtime = self._bindings.pop(key, None)
            if runtime is None:
                return
        runtime.server.close()
        await runtime.server.wait_closed()
        writers = tuple(runtime.connections)
        runtime.connections.clear()
        for writer in writers:
            writer.close()
        await asyncio.gather(
            *(writer.wait_closed() for writer in writers), return_exceptions=True
        )
        self._remove_binding_directory(runtime.binding)

    async def close(self) -> None:
        """逐个清理当前持有的全部绑定。"""
        for workspace, lease, epoch in tuple(self._bindings):
            await self.cleanup(
                workspace_id=workspace, lease_id=lease, fencing_epoch=epoch
            )

    async def cleanup_workspace_through(
        self,
        workspace_id: str,
        maximum_fencing_epoch: int,
    ) -> int:
        """移除一个工作区的旧 broker socket，绝不触及较新的围栏代次。

        Args:
            workspace_id: 工作区 UUID。
            maximum_fencing_epoch: 允许清理的最大围栏代次。

        Returns:
            本次实际清理的绑定数量。
        """
        workspace = _canonical_uuid(workspace_id)
        maximum = _positive_epoch(
            maximum_fencing_epoch, error_code="binding_invalid"
        )
        keys = tuple(
            key for key in self._bindings
            if key[0] == workspace and key[2] <= maximum
        )
        for _workspace, lease, epoch in keys:
            await self.cleanup(
                workspace_id=workspace, lease_id=lease, fencing_epoch=epoch
            )
        return len(keys)

    async def reconcile_orphans(self) -> int:
        """清理 Agent 崩溃后遗留的 broker socket。

        调用本方法之前，启动流程已经把所有 broker 承载的运行时全部 fenced。这里
        仍要求在 broker 命名空间内匹配精确的哈希目录形态，并走正常清理流程；根目录
        下与之无关的条目一律不触碰。

        Returns:
            本次清理的遗留绑定目录数量。

        Raises:
            BrokerIpcError: 根目录不是目录、是符号链接，或某个遗留目录形态不安全。
        """
        async with self._lock:
            try:
                root_metadata = self._root.lstat()
            except FileNotFoundError:
                return 0
            if not stat.S_ISDIR(root_metadata.st_mode) or self._root.is_symlink():
                raise BrokerIpcError("broker IPC root is unsafe")
            active_directories = {
                server.binding.host_directory for server in self._bindings.values()
            }
            entries = tuple(self._root.iterdir())
            stale_directories = tuple(
                path
                for path in entries
                if path not in active_directories
                and _BINDING_DIRECTORY_NAME.fullmatch(path.name) is not None
            )
            skipped = sum(
                _BINDING_DIRECTORY_NAME.fullmatch(path.name) is None
                for path in entries
            )
            if skipped:
                logger.debug("Skipped %d entries outside broker IPC namespace", skipped)
            for directory in stale_directories:
                self._remove_stale_binding_directory(directory)
            return len(stale_directories)

    async def binding(
        self, *, workspace_id: str, lease_id: str, fencing_epoch: int
    ) -> BrokerIpcBinding:
        """查询指定绑定的身份。

        Args:
            workspace_id: 工作区 UUID。
            lease_id: 租约 UUID。
            fencing_epoch: 围栏代次。

        Returns:
            该绑定的完整身份信息。

        Raises:
            BrokerIpcUnavailable: 该绑定不存在。
        """
        key = (
            _canonical_uuid(workspace_id),
            _canonical_uuid(lease_id),
            _positive_epoch(fencing_epoch, error_code="binding_invalid"),
        )
        async with self._lock:
            current = self._bindings.get(key)
            if current is None:
                raise BrokerIpcUnavailable("broker IPC binding unavailable")
            return current.binding

    def _schedule_client(
        self,
        key: tuple[str, str, int],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """为新连接登记运行时并派发处理任务。

        Args:
            key: 绑定键 (workspace_id, lease_id, fencing_epoch)。
            reader: 连接读取端。
            writer: 连接写入端。
        """
        runtime = self._bindings.get(key)
        if runtime is None:
            writer.close()
            return
        runtime.connections.add(writer)
        task = asyncio.create_task(self._handle_client(runtime, reader, writer))
        task.add_done_callback(self._consume_exception)

    @staticmethod
    def _consume_exception(task: asyncio.Task[object]) -> None:
        """取出任务异常以避免未取回告警，不向对端反射任何细节。"""
        if task.cancelled():
            return
        try:
            task.exception()
        except (asyncio.CancelledError, Exception):
            pass

    async def _handle_client(
        self,
        runtime: _BrokerServer,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """处理单条连接：校验对端凭据、解析请求、调用处理器并回写响应。

        任何解析、平台或处理器失败都只回稳定的错误码，不反射内部细节；无论成功或
        失败都会关闭连接。

        Args:
            runtime: 该连接所属绑定的运行时状态。
            reader: 连接读取端。
            writer: 连接写入端。
        """
        request: Mapping[str, object] | None = None
        try:
            try:
                if self._peer_uid(writer) != runtime.binding.broker_uid:
                    return
            except Exception:
                return
            raw = await self._read_one(reader)
            request = self._parse_request(runtime, raw)
            remaining_milliseconds = request["deadline"] - self._now()
            if remaining_milliseconds <= 0:
                raise _RequestRejected("deadline_exceeded")
            timeout = remaining_milliseconds / 1000
            try:
                handler = (
                    self._handler
                    if request["type"] == "admit"
                    else self._settlement_handler
                )
                if handler is None:
                    raise _RequestRejected("request_type_invalid")
                data = await asyncio.wait_for(
                    handler(
                        runtime.binding,
                        request["payload"],
                        request["nonce"],
                        request["deadline"],
                    ),
                    timeout=timeout,
                )
            except asyncio.TimeoutError:
                raise _RequestRejected("deadline_exceeded") from None
            except Exception:
                raise _RequestRejected("handler_failed") from None
            await self._write_response(writer, self._response(runtime.binding, request, data=data))
        except _RequestRejected as error:
            try:
                await self._write_response(
                    writer, self._response(runtime.binding, request, error_code=error.code)
                )
            except (ConnectionError, BrokerIpcError):
                pass
        except (asyncio.IncompleteReadError, ConnectionError, OSError, BrokerIpcError):
            # 刻意不把解析或平台细节反射给对端。
            if request is not None:
                try:
                    await self._write_response(
                        writer,
                        self._response(runtime.binding, request, error_code="request_invalid"),
                    )
                except (ConnectionError, BrokerIpcError):
                    pass
        finally:
            runtime.connections.discard(writer)
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass

    async def _read_one(self, reader: asyncio.StreamReader) -> bytes:
        """读取并校验单行请求报文，剥掉行尾换行后返回。

        Args:
            reader: 连接读取端。

        Returns:
            不含行尾换行的原始报文。

        Raises:
            _RequestRejected: 读取超时或超限、报文为空、缺少行尾换行。
        """
        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=31)
        except (asyncio.LimitOverrunError, ValueError) as error:
            raise _RequestRejected("request_too_large") from error
        if not raw:
            raise _RequestRejected("request_invalid")
        if len(raw) > _MAXIMUM_MESSAGE_BYTES:
            raise _RequestRejected("request_too_large")
        if not raw.endswith(b"\n"):
            raise _RequestRejected("request_invalid")
        return raw[:-1]

    def _parse_request(self, runtime: _BrokerServer, raw: bytes) -> dict[str, object]:
        """解析并严格校验一条请求，同时登记 nonce 以防重放。

        Args:
            runtime: 该连接所属绑定的运行时状态。
            raw: 原始请求报文。

        Returns:
            规范化后的请求字典，字段已替换为校验通过的取值。

        Raises:
            _RequestRejected: JSON 非法、字段集合不符、绑定不匹配、nonce 非法或
                已重放、重放表已满、截止时间越界、类型不受支持或载荷非法。
        """
        try:
            value = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise _RequestRejected("request_invalid") from error
        if not isinstance(value, Mapping) or set(value) != _REQUEST_FIELDS:
            raise _RequestRejected("request_invalid")
        request = dict(value)
        workspace = _canonical_uuid(request["workspace_id"])
        lease = _canonical_uuid(request["lease_id"])
        epoch = _positive_epoch(request["fencing_epoch"], error_code="request_invalid")
        if (
            workspace != runtime.binding.workspace_id
            or lease != runtime.binding.lease_id
            or epoch != runtime.binding.fencing_epoch
        ):
            raise _RequestRejected("binding_mismatch")
        nonce = _canonical_uuid(request["nonce"])
        deadline = request["deadline"]
        now = self._now()
        if (
            isinstance(deadline, bool)
            or not isinstance(deadline, int)
            or deadline <= now
            or deadline > now + _MAXIMUM_DEADLINE_MILLISECONDS
        ):
            raise _RequestRejected("deadline_invalid")
        if request["type"] not in {"admit", "settle"}:
            raise _RequestRejected("request_type_invalid")
        payload = (
            self._validate_payload(request["payload"])
            if request["type"] == "admit"
            else self._validate_settlement(request["payload"])
        )
        self._prune_nonces(runtime, now)
        if nonce in runtime.replay_nonces:
            raise _RequestRejected("nonce_replayed")
        if len(runtime.replay_nonces) >= _MAXIMUM_REPLAY_NONCES:
            raise _RequestRejected("nonce_capacity_exceeded")
        runtime.replay_nonces[nonce] = deadline
        request.update(
            workspace_id=workspace,
            lease_id=lease,
            fencing_epoch=epoch,
            nonce=nonce,
            deadline=deadline,
            payload=payload,
        )
        return request

    @staticmethod
    def _validate_payload(value: object) -> dict[str, object]:
        """校验 admit 载荷的字段集合与各字段形态。

        Args:
            value: 待校验载荷。

        Returns:
            浅拷贝后的载荷字典。

        Raises:
            _RequestRejected: 字段集合不符，或能力名、协议名、模型 ID、请求摘要
                或 stream 标记不合规。
        """
        if not isinstance(value, Mapping) or set(value) != _PAYLOAD_FIELDS:
            raise _RequestRejected("payload_invalid")
        payload = dict(value)
        if (
            not isinstance(payload["capability"], str)
            or not 43 <= len(payload["capability"]) <= 256
            or not payload["capability"].isascii()
            or any(character.isspace() for character in payload["capability"])
            or not isinstance(payload["protocol"], str)
            or _IDENTIFIER.fullmatch(payload["protocol"]) is None
            or not isinstance(payload["model_id"], str)
            or _MODEL_ID.fullmatch(payload["model_id"]) is None
            or not isinstance(payload["request_sha256"], str)
            or _SHA256.fullmatch(payload["request_sha256"]) is None
            or not isinstance(payload["stream"], bool)
        ):
            raise _RequestRejected("payload_invalid")
        return payload

    @staticmethod
    def _validate_settlement(value: object) -> dict[str, object]:
        """校验结算载荷，并要求 total_tokens 等于输入与输出之和。

        Args:
            value: 待校验载荷。

        Returns:
            usage 已拷为独立字典的结算载荷。

        Raises:
            _RequestRejected: 字段集合不符、run_id 非规范 UUID、结论不受支持、
                usage 字段或取值不合规，或 token 总量不自洽。
        """
        if not isinstance(value, Mapping) or set(value) != _SETTLEMENT_FIELDS:
            raise _RequestRejected("payload_invalid")
        payload = dict(value)
        if (
            not isinstance(payload["run_id"], str)
            or _canonical_uuid(payload["run_id"]) != payload["run_id"]
            or not isinstance(payload["outcome"], str)
            or payload["outcome"] not in _SETTLEMENT_OUTCOMES
            or not isinstance(payload["usage"], Mapping)
            or set(payload["usage"]) != _USAGE_FIELDS
            or any(type(item) is not int or item < 0 for item in payload["usage"].values())
            or payload["usage"]["total_tokens"] != (
                payload["usage"]["input_tokens"] + payload["usage"]["output_tokens"]
            )
        ):
            raise _RequestRejected("payload_invalid")
        return {**payload, "usage": dict(payload["usage"])}

    @staticmethod
    def _response(
        binding: BrokerIpcBinding,
        request: Mapping[str, object] | None,
        *,
        data: object | None = None,
        error_code: str | None = None,
    ) -> dict[str, object]:
        """构造回写给对端的响应字典。

        Args:
            binding: 该连接所属绑定的身份。
            request: 已解析的请求；解析失败时为 None。
            data: 成功时的业务结果。
            error_code: 失败时的稳定错误码。

        Returns:
            含绑定身份、nonce 与 ok/data 或 error_code 的响应字典。
        """
        result: dict[str, object] = {
            "workspace_id": binding.workspace_id,
            "lease_id": binding.lease_id,
            "fencing_epoch": binding.fencing_epoch,
            "nonce": request.get("nonce") if request is not None else None,
            "ok": error_code is None,
        }
        if error_code is None:
            result["data"] = data
        else:
            result["error_code"] = error_code
        return result

    @staticmethod
    async def _write_response(writer: asyncio.StreamWriter, value: object) -> None:
        """把响应编码为单行 JSON 并写出。

        Args:
            writer: 连接写入端。
            value: 待编码的响应对象。

        Raises:
            BrokerIpcError: 响应无法 JSON 序列化，或编码后超出硬上限。
        """
        try:
            encoded = json.dumps(
                value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
        except (TypeError, ValueError) as error:
            raise BrokerIpcError("response is not JSON") from error
        if len(encoded) + 1 > _MAXIMUM_MESSAGE_BYTES:
            raise BrokerIpcError("response exceeds hard limit")
        writer.write(encoded + b"\n")
        await writer.drain()

    def _create_binding_directory(self, binding: BrokerIpcBinding) -> None:
        """创建根目录与绑定目录并把归属设为 broker。

        Args:
            binding: 待创建的绑定身份。

        Raises:
            BrokerIpcError: 已存在的同名路径不是目录或是符号链接。
        """
        # 根目录与绑定目录都归属 broker，防止工作区 uid 在 prepare 之后替换
        # socket 或其父目录。
        for path in (self._root, binding.host_directory):
            try:
                path.mkdir(mode=0o710)
            except FileExistsError:
                metadata = path.lstat()
                if not stat.S_ISDIR(metadata.st_mode) or path.is_symlink():
                    raise BrokerIpcError("broker IPC directory is unsafe")
            os.chmod(path, 0o710)
            self._apply_owner(path, binding.broker_uid, binding.broker_gid)

    @staticmethod
    def _reject_existing_directory(binding: BrokerIpcBinding) -> None:
        """绑定目录已存在时拒绝继续，避免复用他人目录。

        Args:
            binding: 待检查的绑定身份。

        Raises:
            BrokerIpcError: 绑定目录已存在。
        """
        try:
            binding.host_directory.lstat()
        except FileNotFoundError:
            return
        raise BrokerIpcError("broker IPC binding directory already exists")

    def _remove_binding_directory(self, binding: BrokerIpcBinding) -> None:
        """删除该绑定自己的目录。

        Args:
            binding: 待清理的绑定身份。

        Raises:
            BrokerIpcError: 目录形态不安全或含未预期的条目。
        """
        self._remove_stale_binding_directory(binding.host_directory)

    @staticmethod
    def _remove_stale_binding_directory(directory: Path) -> None:
        """以最小信任面清理一个绑定目录。

        只允许 admit.sock 与空的 settlement-retry.jsonl；出现其它条目、socket 不是
        socket、重试文件非空或路径为符号链接时一律拒绝，绝不递归删除。

        Args:
            directory: 待清理的绑定目录。

        Raises:
            BrokerIpcError: 目录形态不安全、条目超出允许集合、socket 或重试文件
                类型不符，或重试队列非空。
        """
        try:
            metadata = directory.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(metadata.st_mode) or directory.is_symlink():
            raise BrokerIpcError("broker IPC binding directory is unsafe")
        entries = tuple(directory.iterdir())
        # 在受支持的主机上，asyncio 的 UnixServer 关闭时会自行 unlink 文件系统
        # socket，因此空目录才是预期的清理形态。
        if not entries:
            directory.rmdir()
            return
        allowed = {"admit.sock", "settlement-retry.jsonl"}
        if any(entry.name not in allowed for entry in entries) or "admit.sock" not in {entry.name for entry in entries}:
            raise BrokerIpcError("broker IPC binding directory is unsafe")
        socket_path = directory / "admit.sock"
        socket_metadata = socket_path.lstat()
        if not stat.S_ISSOCK(socket_metadata.st_mode) or socket_path.is_symlink():
            raise BrokerIpcError("broker IPC socket is unsafe")
        retry_path = directory / "settlement-retry.jsonl"
        if "settlement-retry.jsonl" in {entry.name for entry in entries}:
            retry_metadata = retry_path.lstat()
            if not stat.S_ISREG(retry_metadata.st_mode):
                raise BrokerIpcError("broker settlement retry file is unsafe")
            if retry_metadata.st_size:
                raise BrokerIpcError("broker settlement retry queue is not empty")
            retry_path.unlink()
        socket_path.unlink()
        directory.rmdir()

    @staticmethod
    def _mount(binding: BrokerIpcBinding) -> BrokerIpcMount:
        """由绑定身份派生出注入容器的挂载描述。

        Args:
            binding: 绑定的完整身份。

        Returns:
            宿主路径与容器内固定路径组成的挂载描述。
        """
        return BrokerIpcMount(
            host_directory=binding.host_directory,
            host_socket=binding.host_socket,
        )

    @staticmethod
    def _prune_nonces(runtime: _BrokerServer, now: int) -> None:
        """丢弃截止时间已过的 nonce，保持重放表有界。

        Args:
            runtime: 该绑定的运行时状态。
            now: 当前毫秒时间戳。
        """
        runtime.replay_nonces = {
            nonce: deadline
            for nonce, deadline in runtime.replay_nonces.items()
            if deadline > now
        }

    def _now(self) -> int:
        """读取并校验当前毫秒时间戳。

        Returns:
            大于等于 1 的整数毫秒时间戳。

        Raises:
            BrokerIpcError: 时钟回调返回 bool、非整数或非正数。
        """
        value = self._clock()
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise BrokerIpcError("broker IPC clock is invalid")
        return value


__all__ = [
    "AgentBrokerIpcManager",
    "BrokerIpcBinding",
    "BrokerIpcError",
    "BrokerIpcMount",
    "BrokerIpcUnavailable",
]
