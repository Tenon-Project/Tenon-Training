"""工作区运行时隧道的多路复用协议实现：帧编解码、流注册表与流量控制。

单条 TLS 连接上承载多条逻辑流，每条流独立做窗口流量控制；OPEN/DATA/WINDOW_UPDATE/
CLOSE 走串行有序路径，控制帧走有界队列加协议专属快路径，PING/PONG 用于保活。
所有帧引用未知流或超限时按 fail-closed 处理。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import struct
import uuid
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass


logger = logging.getLogger(__name__)


class TunnelProtocolError(ValueError):
    """隧道协议帧或载荷不合规。"""

    pass


class TunnelStreamRejected(RuntimeError):
    """合法流无法到达其本地上游，但不必中断整条隧道。"""


class TunnelStreamReplay(RuntimeError):
    """隧道流 ID 重复使用。"""

    pass


class StaleTunnelStream(RuntimeError):
    """流的租约或放置绑定已过时。"""

    pass


class TunnelBindingError(RuntimeError):
    """流声明的宿主、端口或传输方式与路由绑定不一致。"""

    pass


class TunnelCapacityExceeded(RuntimeError):
    """宿主或工作区的隧道流容量已耗尽。"""

    pass


class TunnelFlowControlError(RuntimeError):
    """隧道流控违规，如窗口耗尽或增量越界。"""

    pass


@dataclass(frozen=True)
class TunnelFrame:
    """一个已解码的隧道帧。"""

    # 帧类型编号与载荷字节。
    frame_type: int
    payload: bytes


class TunnelFrameCodec:
    """隧道帧的读写编解码器，负责魔数、版本、类型与体积校验。"""

    MAGIC = b"WRT1"
    VERSION = 1
    OPEN = 1
    DATA = 2
    WINDOW_UPDATE = 3
    CLOSE = 4
    PING = 5
    PONG = 6
    CONTROL = 7
    _HEADER = struct.Struct("!4sBBI")

    def __init__(self, *, maximum_payload_bytes: int) -> None:
        """记录载荷硬上限并初始化写锁。

        Args:
            maximum_payload_bytes: 单帧载荷上限，取值 1 KiB 到 16 MiB。

        Raises:
            ValueError: 上限不是合规整数或越界。
        """
        if (
            isinstance(maximum_payload_bytes, bool)
            or not isinstance(maximum_payload_bytes, int)
            or not 1024 <= maximum_payload_bytes <= 16 * 1024**2
        ):
            raise ValueError("maximum tunnel payload is invalid")
        self._maximum = maximum_payload_bytes
        self._write_lock = asyncio.Lock()

    async def read(self, reader: asyncio.StreamReader) -> TunnelFrame:
        """从读取流中解析一个完整帧。

        Args:
            reader: 连接读取流。

        Returns:
            解码后的帧。

        Raises:
            TunnelProtocolError: 魔数或版本不符、帧类型非法或载荷超限。
        """
        header = await reader.readexactly(self._HEADER.size)
        magic, version, frame_type, length = self._HEADER.unpack(header)
        if magic != self.MAGIC or version != self.VERSION:
            raise TunnelProtocolError("tunnel frame header is invalid")
        if frame_type not in {
            self.OPEN,
            self.DATA,
            self.WINDOW_UPDATE,
            self.CLOSE,
            self.PING,
            self.PONG,
            self.CONTROL,
        }:
            raise TunnelProtocolError("tunnel frame type is invalid")
        if length > self._maximum:
            raise TunnelProtocolError("tunnel frame payload exceeds hard limit")
        payload = await reader.readexactly(length)
        return TunnelFrame(frame_type=frame_type, payload=payload)

    async def write(
        self,
        writer: asyncio.StreamWriter,
        frame_type: int,
        payload: bytes,
    ) -> None:
        """在写锁保护下原子写出一帧的头部与载荷。

        Args:
            writer: 连接写入流。
            frame_type: 帧类型编号。
            payload: 帧载荷，不得超过硬上限。

        Raises:
            TunnelProtocolError: 载荷不是字节串或超出硬上限。
        """
        if not isinstance(payload, bytes) or len(payload) > self._maximum:
            raise TunnelProtocolError("tunnel frame payload exceeds hard limit")
        header = self._HEADER.pack(self.MAGIC, self.VERSION, frame_type, len(payload))
        async with self._write_lock:
            writer.write(header)
            writer.write(payload)
            await writer.drain()


# stream_open 报文允许的字段集合，字段集必须精确匹配。
_FIELDS = frozenset(
    {
        "schema_version",
        "protocol",
        "stream_id",
        "host_id",
        "host_instance_id",
        "workspace_id",
        "lease_id",
        "fencing_epoch",
        "placement_version",
        "container_port",
        "plane",
        "initial_window_bytes",
    }
)
# 流 ID 的词形约束。
_STREAM_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")


def _uuid(value: object, field: str) -> str:
    """校验取值是规范写法的 UUID 字符串。

    Args:
        value: 待校验取值。
        field: 用于错误消息的字段名。

    Returns:
        原样返回的 UUID 字符串。

    Raises:
        TunnelProtocolError: 取值不是字符串、无法解析或书写不规范。
    """
    if not isinstance(value, str):
        raise TunnelProtocolError(f"{field} must be a UUID")
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError) as error:
        raise TunnelProtocolError(f"{field} must be a UUID") from error
    if str(parsed) != value:
        raise TunnelProtocolError(f"{field} must use canonical UUID form")
    return value


def _integer(value: object, field: str, *, maximum: int) -> int:
    """校验取值是落在 1 到上界闭区间内的整数。

    Args:
        value: 待校验取值。
        field: 用于错误消息的字段名。
        maximum: 允许的最大值。

    Returns:
        原样返回的整数。

    Raises:
        TunnelProtocolError: 取值是 bool、类型不符或越界。
    """
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise TunnelProtocolError(f"{field} is outside the allowed range")
    return value


@dataclass(frozen=True)
class RuntimeRouteBinding:
    """工作区当前生效的运行时路由绑定。"""

    # 目标工作区与宿主标识。
    workspace_id: str
    host_id: str
    host_instance_id: str
    # 租约标识与并发三元组中的前两项。
    lease_id: str
    fencing_epoch: int
    placement_version: int
    # 上游容器端口与传输方式。
    container_port: int
    transport: str


@dataclass(frozen=True)
class TunnelStreamOpen:
    """一条隧道流的 OPEN 报文，含身份、绑定与初始窗口。"""

    # 协议版本与协议名。
    schema_version: int
    protocol: str
    # 流 ID 与宿主、宿主实例、工作区、租约标识。
    stream_id: str
    host_id: str
    host_instance_id: str
    workspace_id: str
    lease_id: str
    # fencing epoch、placement_version 与上游容器端口。
    fencing_epoch: int
    placement_version: int
    container_port: int
    # 所属平面（data 或 control）与初始发送窗口字节数。
    plane: str
    initial_window_bytes: int


def parse_tunnel_stream_open(value: object) -> TunnelStreamOpen:
    """严格解析并校验 stream_open 报文。

    Args:
        value: 待解析的报文对象。

    Returns:
        校验通过的流开启指令。

    Raises:
        TunnelProtocolError: 报文不是对象、字段越界或短缺、版本或协议不符、
            流 ID 词形非法、平面非法，或各标识与数值不合规。
    """
    if not isinstance(value, Mapping):
        raise TunnelProtocolError("stream_open must be an object")
    payload = dict(value)
    unknown = sorted(set(payload) - _FIELDS)
    if unknown:
        raise TunnelProtocolError(f"stream_open unknown field: {unknown[0]}")
    missing = sorted(_FIELDS - set(payload))
    if missing:
        raise TunnelProtocolError(f"stream_open missing field: {missing[0]}")
    if payload["schema_version"] != 1:
        raise TunnelProtocolError("schema_version is unsupported")
    if payload["protocol"] != "workspace-runtime-tunnel.v1":
        raise TunnelProtocolError("protocol is unsupported")
    stream_id = payload["stream_id"]
    if not isinstance(stream_id, str) or not _STREAM_ID.fullmatch(stream_id):
        raise TunnelProtocolError("stream_id is invalid")
    plane = payload["plane"]
    if plane not in {"data", "control"}:
        raise TunnelProtocolError("plane is invalid")
    return TunnelStreamOpen(
        schema_version=1,
        protocol="workspace-runtime-tunnel.v1",
        stream_id=stream_id,
        host_id=_uuid(payload["host_id"], "host_id"),
        host_instance_id=_uuid(payload["host_instance_id"], "host_instance_id"),
        workspace_id=_uuid(payload["workspace_id"], "workspace_id"),
        lease_id=_uuid(payload["lease_id"], "lease_id"),
        fencing_epoch=_integer(payload["fencing_epoch"], "fencing_epoch", maximum=2**63 - 1),
        placement_version=_integer(payload["placement_version"], "placement_version", maximum=2**63 - 1),
        container_port=_integer(payload["container_port"], "container_port", maximum=65535),
        plane=plane,
        initial_window_bytes=_integer(payload["initial_window_bytes"], "initial_window_bytes", maximum=16 * 1024**2),
    )


class ManagedTunnelStream:
    """受管理的单条隧道流，持有剩余发送额度并支持窗口等待与唤醒。"""

    def __init__(
        self,
        registry,
        command: TunnelStreamOpen,
        *,
        maximum_window_bytes: int,
        maximum_frame_bytes: int,
    ) -> None:
        """以初始窗口额度初始化流状态与条件变量。

        Args:
            registry: 所属流注册表，关闭时回调其回收逻辑。
            command: 流开启指令。
            maximum_window_bytes: 窗口硬上限。
            maximum_frame_bytes: 单帧硬上限。
        """
        self.command = command
        self.send_credit = command.initial_window_bytes
        self._registry = registry
        self._maximum_window = maximum_window_bytes
        self._maximum_frame = maximum_frame_bytes
        self._condition = asyncio.Condition()
        self._closed = False

    async def consume_send_credit(self, size: int) -> None:
        """非阻塞地扣减发送额度，额度不足即失败。

        Args:
            size: 待扣减的字节数，须在 1 到单帧上限之间。

        Raises:
            TunnelFlowControlError: 帧尺寸非法、流已关闭或剩余额度不足。
        """
        if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= self._maximum_frame:
            raise TunnelFlowControlError("tunnel frame size is invalid")
        async with self._condition:
            if self._closed:
                raise TunnelFlowControlError("tunnel stream is closed")
            if size > self.send_credit:
                raise TunnelFlowControlError("tunnel send window is exhausted")
            self.send_credit -= size

    async def acquire_send_credit(self, size: int, *, timeout: float) -> None:
        """等待足够发送额度后扣减，超时即失败。

        Args:
            size: 待扣减的字节数，须在 1 到单帧上限之间。
            timeout: 最长等待秒数。

        Raises:
            TunnelFlowControlError: 帧尺寸非法、流已关闭或等待超时。
        """
        if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= self._maximum_frame:
            raise TunnelFlowControlError("tunnel frame size is invalid")

        async def wait() -> None:
            """等待发送额度充足或流关闭，然后扣减本次帧字节。"""
            async with self._condition:
                await self._condition.wait_for(
                    lambda: self._closed or self.send_credit >= size
                )
                if self._closed:
                    raise TunnelFlowControlError("tunnel stream is closed")
                self.send_credit -= size

        try:
            await asyncio.wait_for(wait(), timeout=timeout)
        except asyncio.TimeoutError as error:
            raise TunnelFlowControlError("tunnel send window timed out") from error

    async def update_send_window(self, increment: int) -> None:
        """按对端上报的增量扩充发送额度并唤醒等待者。

        Args:
            increment: 额度增量，须为正整数。

        Raises:
            TunnelFlowControlError: 增量非法、流已关闭或扩充后超出窗口硬上限。
        """
        if isinstance(increment, bool) or not isinstance(increment, int) or increment < 1:
            raise TunnelFlowControlError("window increment is invalid")
        async with self._condition:
            if self._closed:
                raise TunnelFlowControlError("tunnel stream is closed")
            if self.send_credit + increment > self._maximum_window:
                raise TunnelFlowControlError("tunnel send window exceeds hard limit")
            self.send_credit += increment
            self._condition.notify_all()

    async def close(self) -> None:
        """置关闭标记、唤醒全部等待者并向注册表登记回收，可重复调用。"""
        async with self._condition:
            if self._closed:
                return
            self._closed = True
            self._condition.notify_all()
        await self._registry._close(self.command)


class TunnelStreamRegistry:
    """隧道流注册表：校验路由绑定、防流 ID 重放并强制宿主与工作区容量上限。"""

    def __init__(
        self,
        *,
        route_resolver: Callable[[str], RuntimeRouteBinding | None],
        maximum_streams_per_host: int,
        maximum_streams_per_workspace: int,
        maximum_window_bytes: int,
        maximum_frame_bytes: int,
        maximum_control_streams_per_host: int = 8,
    ) -> None:
        """校验各项上限并初始化空的流表与计数。

        Args:
            route_resolver: 按工作区 ID 解析当前生效路由的回调。
            maximum_streams_per_host: 单宿主数据面流上限。
            maximum_streams_per_workspace: 单工作区数据面流上限。
            maximum_window_bytes: 单流窗口硬上限。
            maximum_frame_bytes: 单帧硬上限。
            maximum_control_streams_per_host: 单宿主控制面流上限。

        Raises:
            ValueError: 任一上限不是正整数，或单帧上限超过窗口上限。
        """
        values = (
            maximum_streams_per_host,
            maximum_streams_per_workspace,
            maximum_control_streams_per_host,
            maximum_window_bytes,
            maximum_frame_bytes,
        )
        if any(isinstance(item, bool) or not isinstance(item, int) or item < 1 for item in values):
            raise ValueError("tunnel limits must be positive integers")
        if maximum_frame_bytes > maximum_window_bytes:
            raise ValueError("maximum frame cannot exceed stream window")
        self._resolver = route_resolver
        self._host_limits = {
            "data": maximum_streams_per_host,
            "control": maximum_control_streams_per_host,
        }
        self._workspace_limit = maximum_streams_per_workspace
        self._maximum_window = maximum_window_bytes
        self._maximum_frame = maximum_frame_bytes
        self._used_stream_ids: set[str] = set()
        self._active: dict[str, ManagedTunnelStream] = {}
        self._by_host: defaultdict[tuple[str, str], int] = defaultdict(int)
        self._by_workspace: defaultdict[tuple[str, str], int] = defaultdict(int)
        self._lock = asyncio.Lock()

    @property
    def active_streams(self) -> int:
        """当前活动流数量。"""
        return len(self._active)

    async def open(self, command: TunnelStreamOpen) -> ManagedTunnelStream:
        """校验路由绑定与容量后登记一条新流。

        Args:
            command: 流开启指令。

        Returns:
            新登记的受管理流。

        Raises:
            StaleTunnelStream: 工作区无活跃路由，或租约、放置绑定已过时。
            TunnelBindingError: 宿主、宿主实例、端口不一致或路由传输方式非法。
            TunnelFlowControlError: 初始窗口超出硬上限。
            TunnelStreamReplay: 流 ID 已被使用过。
            TunnelCapacityExceeded: 宿主或工作区的流容量已耗尽。
        """
        binding = self._resolver(command.workspace_id)
        if binding is None:
            raise StaleTunnelStream("Workspace has no active Runtime route")
        if binding.fencing_epoch != command.fencing_epoch or binding.placement_version != command.placement_version or binding.lease_id != command.lease_id:
            raise StaleTunnelStream("stream lease or placement binding is stale")
        if (
            binding.host_id != command.host_id
            or binding.host_instance_id != command.host_instance_id
            or binding.container_port != command.container_port
        ):
            raise TunnelBindingError("stream host or port binding differs")
        if binding.transport not in {"direct", "reverse_tunnel"}:
            raise TunnelBindingError("route transport is invalid")
        if command.initial_window_bytes > self._maximum_window:
            raise TunnelFlowControlError("initial tunnel window exceeds hard limit")
        async with self._lock:
            if command.stream_id in self._used_stream_ids:
                raise TunnelStreamReplay("tunnel stream id was already used")
            host_key = (command.plane, command.host_id)
            workspace_key = (command.plane, command.workspace_id)
            if self._by_host[host_key] >= self._host_limits[command.plane]:
                raise TunnelCapacityExceeded("host tunnel stream capacity is exhausted")
            if command.plane == "data" and self._by_workspace[workspace_key] >= self._workspace_limit:
                raise TunnelCapacityExceeded("Workspace tunnel stream capacity is exhausted")
            stream = ManagedTunnelStream(
                self,
                command,
                maximum_window_bytes=self._maximum_window,
                maximum_frame_bytes=self._maximum_frame,
            )
            self._used_stream_ids.add(command.stream_id)
            self._active[command.stream_id] = stream
            self._by_host[host_key] += 1
            self._by_workspace[workspace_key] += 1
            return stream

    async def _close(self, command: TunnelStreamOpen) -> None:
        """从活动表移除流并回退宿主与工作区计数，重复调用安全。

        Args:
            command: 被关闭流的开启指令。
        """
        async with self._lock:
            if self._active.pop(command.stream_id, None) is None:
                return
            for counters, key in (
                (self._by_host, (command.plane, command.host_id)),
                (self._by_workspace, (command.plane, command.workspace_id)),
            ):
                counters[key] -= 1
                if counters[key] == 0:
                    del counters[key]


class TunnelMultiplexer:
    """单连接多路复用器：驱动帧循环、维护流表并派发数据、控制与保活事件。"""

    def __init__(
        self,
        *,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        registry: TunnelStreamRegistry,
        on_data,
        on_open=None,
        on_close=None,
        on_control=None,
        on_control_fast_path=None,
        on_pong=None,
        maximum_frame_bytes: int,
        maximum_pending_bytes_per_stream: int | None = None,
        maximum_control_pending_bytes: int | None = None,
        send_credit_timeout_seconds: float = 30,
    ) -> None:
        """校验各项上限并初始化流表、控制队列与帧编解码器。

        Args:
            reader: 连接读取流。
            writer: 连接写入流。
            registry: 流注册表。
            on_data: 数据处理回调，接收流指令与载荷。
            on_open: 对端开启流时的回调，缺省为 None。
            on_close: 流关闭完成后的回调，缺省为 None。
            on_control: 宿主控制帧的串行处理回调。
            on_control_fast_path: 控制帧快路径回调，返回是否已处理；缺省为 None。
            on_pong: PONG 回调，缺省为 None。
            maximum_frame_bytes: 单帧硬上限，不小于 1 KiB。
            maximum_pending_bytes_per_stream: 单流待处理字节上限，缺省为单帧的四倍。
            maximum_control_pending_bytes: 控制队列待处理字节上限，缺省按四帧槽位取。
            send_credit_timeout_seconds: 等待发送额度的超时秒数。

        Raises:
            ValueError: 帧上限过小、待处理上限或控制队列上限不合规，或超时为非正数。
            TypeError: 快路径或 PONG 回调不可调用。
        """
        if maximum_frame_bytes < 1024:
            raise ValueError("maximum_frame_bytes is too small")
        self._reader = reader
        self._writer = writer
        self._registry = registry
        self._on_data = on_data
        self._on_open = on_open
        self._on_close = on_close
        self._on_control = on_control
        if on_control_fast_path is not None and not callable(on_control_fast_path):
            raise TypeError("tunnel control fast-path handler must be callable")
        self._on_control_fast_path = on_control_fast_path
        if on_pong is not None and not callable(on_pong):
            raise TypeError("tunnel PONG handler must be callable")
        self._on_pong = on_pong
        self._maximum_data = maximum_frame_bytes
        pending_limit = (
            maximum_pending_bytes_per_stream
            if maximum_pending_bytes_per_stream is not None
            else maximum_frame_bytes * 4
        )
        if (
            isinstance(pending_limit, bool)
            or not isinstance(pending_limit, int)
            or pending_limit < maximum_frame_bytes
            or pending_limit > 16 * 1024**2
        ):
            raise ValueError("maximum pending bytes per stream is invalid")
        self._maximum_pending = pending_limit
        if send_credit_timeout_seconds <= 0:
            raise ValueError("send credit timeout is invalid")
        self._send_credit_timeout = send_credit_timeout_seconds
        # 控制帧会形成短的请求响应突发：Agent 在收到用量事件响应后立刻发送启动
        # 结果。因此 64 KiB 的单帧上限不能把控制队列悄悄压成单帧队列；队列保持
        # 有界，但默认预留四个帧槽位（仍受 16 MiB 硬上限约束）。
        control_pending_limit = maximum_control_pending_bytes
        if control_pending_limit is None:
            control_pending_limit = min(
                16 * 1024**2,
                max(64 * 1024, maximum_frame_bytes * 4),
            )
        if (
            isinstance(control_pending_limit, bool)
            or not isinstance(control_pending_limit, int)
            or control_pending_limit < maximum_frame_bytes
            or control_pending_limit > 16 * 1024**2
        ):
            raise ValueError("maximum control pending bytes is invalid")
        self._maximum_control_pending = control_pending_limit
        self._control_pending_bytes = 0
        self._control_queue: asyncio.Queue[bytes] = asyncio.Queue(
            maxsize=max(1, control_pending_limit // maximum_frame_bytes)
        )
        self._control_worker: asyncio.Task | None = None
        self._codec = TunnelFrameCodec(
            maximum_payload_bytes=maximum_frame_bytes + 512
        )
        self._streams: dict[str, ManagedTunnelStream] = {}
        self._inbound_workers: dict[str, _InboundStreamWorker] = {}
        self._closing_stream_ids: set[str] = set()
        self._close_notified: set[str] = set()
        self._remote_close_tasks: set[asyncio.Task] = set()
        self._stream_cleanup_tasks: set[asyncio.Task] = set()
        self._closed = False
        self._close_task: asyncio.Task[None] | None = None

    async def open_stream(self, command: TunnelStreamOpen) -> ManagedTunnelStream:
        """向对端开启一条流，失败时回滚本地登记与消费者。

        Args:
            command: 流开启指令。

        Returns:
            已登记的受管理流。

        Raises:
            TunnelProtocolError: 隧道连接已关闭。
            StaleTunnelStream: 路由绑定缺失或已过时。
            TunnelStreamReplay: 流 ID 重复。
            TunnelCapacityExceeded: 容量已耗尽。
        """
        if self._closed:
            raise TunnelProtocolError("tunnel connection is closed")
        stream = await self._registry.open(command)
        self._streams[command.stream_id] = stream
        self._start_inbound_worker(command)
        payload = json.dumps(
            {
                "schema_version": command.schema_version,
                "protocol": command.protocol,
                "stream_id": command.stream_id,
                "host_id": command.host_id,
                "host_instance_id": command.host_instance_id,
                "workspace_id": command.workspace_id,
                "lease_id": command.lease_id,
                "fencing_epoch": command.fencing_epoch,
                "placement_version": command.placement_version,
                "container_port": command.container_port,
                "plane": command.plane,
                "initial_window_bytes": command.initial_window_bytes,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        try:
            await self._codec.write(self._writer, TunnelFrameCodec.OPEN, payload)
        except BaseException:
            self._streams.pop(command.stream_id, None)
            await self._stop_inbound_worker(command.stream_id)
            await stream.close()
            raise
        return stream

    async def send_data(self, stream_id: str, payload: bytes) -> None:
        """在取得发送额度后向指定流发送一个数据帧。

        Args:
            stream_id: 目标流 ID。
            payload: 数据载荷，非空且不超过单帧上限。

        Raises:
            TunnelProtocolError: 流不存在或载荷非法。
            TunnelFlowControlError: 等待发送额度超时。
        """
        stream = self._streams.get(stream_id)
        if stream is None:
            raise TunnelProtocolError("unknown tunnel stream")
        if not payload or len(payload) > self._maximum_data:
            raise TunnelProtocolError("tunnel data frame is invalid")
        await stream.acquire_send_credit(
            len(payload), timeout=self._send_credit_timeout
        )
        await self._codec.write(
            self._writer,
            TunnelFrameCodec.DATA,
            self._encode_stream_payload(stream_id, payload),
        )

    async def send_control(self, payload: bytes) -> None:
        """立即发送一个宿主控制帧，不经过控制队列。

        Args:
            payload: 控制帧载荷，非空且不超过单帧上限。

        Raises:
            TunnelProtocolError: 隧道连接已关闭或载荷非法。
        """
        if self._closed:
            raise TunnelProtocolError("tunnel connection is closed")
        if not payload or len(payload) > self._maximum_data:
            raise TunnelProtocolError("Host control frame is invalid")
        await self._codec.write(
            self._writer,
            TunnelFrameCodec.CONTROL,
            payload,
        )

    async def send_ping(self, payload: bytes) -> None:
        """发送 16 字节的保活 PING。

        Args:
            payload: 16 字节的探测载荷，对端以 PONG 原样回传。

        Raises:
            ValueError: 载荷长度不是 16 字节。
            TunnelProtocolError: 隧道连接已关闭。
        """
        if not isinstance(payload, bytes) or len(payload) != 16:
            raise ValueError("tunnel PING payload must be 16 bytes")
        if self._closed:
            raise TunnelProtocolError("tunnel connection is closed")
        await self._codec.write(self._writer, TunnelFrameCodec.PING, payload)

    async def close_stream(self, stream_id: str) -> None:
        """为本地关闭注册同一次受保护的流回收任务。"""
        stream = self._streams.pop(stream_id, None)
        if stream is None:
            return
        self._closing_stream_ids.add(stream_id)
        task = asyncio.create_task(self._finish_local_close(stream_id, stream, asyncio.current_task()))
        self._track_stream_cleanup(task)
        await asyncio.shield(task)

    async def _finish_local_close(
        self, stream_id: str, stream: ManagedTunnelStream, initiator: asyncio.Task | None
    ) -> None:
        """发送关闭帧，并避免回收任务等待触发关闭的消费者。"""
        try:
            await self._codec.write(
                self._writer,
                TunnelFrameCodec.CLOSE,
                self._encode_stream_payload(stream_id, b""),
            )
        finally:
            await self._finalize_stream_close(stream_id, stream, initiator=initiator)

    async def serve(self) -> None:
        """启动控制消费者并进入帧读取循环，连接结束或异常时关闭整个多路复用器。"""
        if self._control_worker is None:
            self._control_worker = asyncio.create_task(self._consume_control())
        try:
            while not self._closed:
                frame = await self._codec.read(self._reader)
                await self._handle(frame)
        except (asyncio.IncompleteReadError, ConnectionError):
            return
        finally:
            await self.close()

    async def _handle(self, frame: TunnelFrame) -> None:
        """按帧类型派发：开流、数据、窗口更新、关闭、保活与控制。

        引用未知流但处于关闭中的帧被静默忽略，其余未知流引用按协议错误处理。

        Args:
            frame: 已解码的帧。

        Raises:
            TunnelProtocolError: 帧载荷非法、引用未知流，或控制队列超限。
        """
        if frame.frame_type == TunnelFrameCodec.OPEN:
            try:
                payload = json.loads(frame.payload)
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise TunnelProtocolError("tunnel OPEN payload is invalid") from error
            command = parse_tunnel_stream_open(payload)
            stream = await self._registry.open(command)
            self._streams[command.stream_id] = stream
            self._start_inbound_worker(command, initialize=True)
            return
        if frame.frame_type == TunnelFrameCodec.DATA:
            stream_id, payload = self._decode_stream_payload(frame.payload)
            if not payload or len(payload) > self._maximum_data:
                raise TunnelProtocolError("tunnel DATA payload is invalid")
            if stream_id not in self._streams:
                if (
                    stream_id in self._closing_stream_ids
                    or stream_id in self._close_notified
                ):
                    return
                raise TunnelProtocolError(
                    "frame references an unknown tunnel stream"
                )
            await self._enqueue_inbound(stream_id, payload)
            return
        if frame.frame_type == TunnelFrameCodec.WINDOW_UPDATE:
            stream_id, payload = self._decode_stream_payload(frame.payload)
            if len(payload) != 4:
                raise TunnelProtocolError("tunnel window update is invalid")
            stream = self._streams.get(stream_id)
            if stream is None:
                if (
                    stream_id in self._closing_stream_ids
                    or stream_id in self._close_notified
                ):
                    return
                raise TunnelProtocolError(
                    "frame references an unknown tunnel stream"
                )
            await stream.update_send_window(struct.unpack("!I", payload)[0])
            return
        if frame.frame_type == TunnelFrameCodec.CLOSE:
            stream_id, payload = self._decode_stream_payload(frame.payload)
            if payload:
                raise TunnelProtocolError("tunnel CLOSE payload is invalid")
            stream = self._streams.pop(stream_id, None)
            if stream is not None:
                self._closing_stream_ids.add(stream_id)
                task = asyncio.create_task(
                    self._finish_remote_close(stream_id, stream)
                )
                self._remote_close_tasks.add(task)
                task.add_done_callback(self._remote_close_tasks.discard)
            return
        if frame.frame_type == TunnelFrameCodec.PING:
            if len(frame.payload) != 16:
                raise TunnelProtocolError("tunnel PING payload is invalid")
            await self._codec.write(self._writer, TunnelFrameCodec.PONG, frame.payload)
            return
        if frame.frame_type == TunnelFrameCodec.PONG:
            if len(frame.payload) != 16:
                raise TunnelProtocolError("tunnel PONG payload is invalid")
            if self._on_pong is not None:
                await self._on_pong(frame.payload)
            return
        if frame.frame_type == TunnelFrameCodec.CONTROL:
            if self._on_control is None:
                raise TunnelProtocolError("Host control handler is unavailable")
            # 运行时事件的响应要唤醒可能正卡在串行控制工作线程上执行长耗时
            # 启停命令的 Agent。有界快路径允许协议专属且已完整校验的响应唤醒该
            # 等待者，同时不让通用控制命令绕过顺序与队列上限。
            if self._on_control_fast_path is not None:
                handled = await self._on_control_fast_path(frame.payload)
                if not isinstance(handled, bool):
                    raise TunnelProtocolError(
                        "Host control fast-path result is invalid"
                    )
                if handled:
                    return
            if (
                self._control_pending_bytes + len(frame.payload)
                > self._maximum_control_pending
                or self._control_queue.full()
            ):
                raise TunnelProtocolError("Host control queue exceeded hard limit")
            self._control_pending_bytes += len(frame.payload)
            self._control_queue.put_nowait(frame.payload)

    async def close(self) -> None:
        """所有关闭调用等待同一次清理，调用者取消不会中断连接回收。"""

        if self._close_task is None:
            self._closed = True
            self._close_task = asyncio.create_task(self._close_connection())
        current = asyncio.current_task()
        if current is self._close_task or current is self._control_worker or current in self._stream_cleanup_tasks:
            return
        await asyncio.shield(self._close_task)

    async def _close_connection(self) -> None:
        """终止控制消费者、关闭传输并回收全部活动流。"""

        control_worker = self._control_worker
        if control_worker is not None and control_worker is not asyncio.current_task():
            if not control_worker.done():
                control_worker.cancel()
            await asyncio.gather(control_worker, return_exceptions=True)
        self._control_worker = None
        self._writer.close()
        try:
            await asyncio.wait_for(self._writer.wait_closed(), timeout=2)
        except (asyncio.TimeoutError, ConnectionError):
            transport = self._writer.transport
            if transport is not None:
                transport.abort()
        await self._close_streams()

    async def _consume_control(self) -> None:
        """串行消费控制队列，任何处理异常都 fail-closed 中断传输。

        每条载荷无论成功与否都回退待处理字节并标记任务完成，避免计数泄漏。
        """
        try:
            while True:
                payload = await self._control_queue.get()
                try:
                    await self._on_control(payload)
                finally:
                    self._control_pending_bytes -= len(payload)
                    self._control_queue.task_done()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # 保持 fail-closed 断连，同时只输出有界的错误摘要，确保其中不会
            # 出现控制载荷或密钥明文。
            logger.warning(
                "Workspace Runtime control frame rejected: %s: %s",
                type(error).__name__,
                " ".join(str(error).split())[:256],
            )
            transport = self._writer.transport
            if transport is not None:
                transport.abort()

    async def _close_streams(self) -> None:
        """取消在途的远端关闭任务，并逐一回收全部活动流直至清理干净。"""
        close_tasks = tuple(self._remote_close_tasks)
        self._remote_close_tasks.clear()
        for task in close_tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*close_tasks, return_exceptions=True)
        streams = tuple(self._streams.values())
        self._streams.clear()
        for stream in streams:
            self._track_stream_cleanup(asyncio.create_task(
                self._finalize_stream_close(stream.command.stream_id, stream)))
        while self._stream_cleanup_tasks:
            cleanup_tasks = tuple(self._stream_cleanup_tasks)
            await asyncio.gather(*cleanup_tasks, return_exceptions=True)
            self._stream_cleanup_tasks.difference_update(cleanup_tasks)

    def _track_stream_cleanup(self, task: asyncio.Task) -> None:
        """跟踪所有已移出活动集合的流回收任务。"""
        self._stream_cleanup_tasks.add(task)
        task.add_done_callback(self._stream_cleanup_tasks.discard)

    async def _notify_close(self, command: TunnelStreamOpen) -> None:
        """对流 ID 只发一次关闭通知，避免重复回调消费者。

        Args:
            command: 被关闭流的开启指令。
        """
        if command.stream_id in self._close_notified:
            return
        self._close_notified.add(command.stream_id)
        if self._on_close is not None:
            await self._on_close(command)

    async def _finish_remote_close(
        self, stream_id: str, stream: ManagedTunnelStream
    ) -> None:
        """等待该流消费者排空队列（最多 5 秒），随后收尾回收，屏蔽外部取消。

        Args:
            stream_id: 被关闭的流 ID。
            stream: 对应的受管理流。
        """
        try:
            worker = self._inbound_workers.get(stream_id)
            if worker is not None:
                try:
                    await asyncio.wait_for(worker.queue.join(), timeout=5)
                except asyncio.TimeoutError:
                    pass
        finally:
            task = asyncio.create_task(self._finalize_stream_close(stream_id, stream))
            self._track_stream_cleanup(task)
            await asyncio.shield(task)

    async def _finalize_stream_close(
        self, stream_id: str, stream: ManagedTunnelStream, *, initiator: asyncio.Task | None = None
    ) -> None:
        """完成已从活动集合移除的流资源回收。"""
        try:
            await self._stop_inbound_worker(stream_id, initiator=initiator)
            await stream.close()
            await self._notify_close(stream.command)
        finally:
            self._closing_stream_ids.discard(stream_id)

    def _start_inbound_worker(self, command: TunnelStreamOpen, *, initialize: bool = False) -> None:
        """为单流建立有界消费者，并按需初始化上游。"""
        if command.stream_id in self._inbound_workers:
            raise TunnelProtocolError("tunnel stream worker already exists")
        maximum_items = max(1, self._maximum_pending // self._maximum_data)
        worker = _InboundStreamWorker(
            command=command,
            queue=asyncio.Queue(maxsize=maximum_items),
        )
        self._inbound_workers[command.stream_id] = worker
        worker.task = asyncio.create_task(self._consume_inbound(worker, initialize=initialize))

    async def _enqueue_inbound(self, stream_id: str, payload: bytes) -> None:
        """把入站载荷排入该流的有界队列，超限则关闭该流。

        Args:
            stream_id: 目标流 ID。
            payload: 入站数据载荷。

        Raises:
            TunnelProtocolError: 该流的消费者不可用。
        """
        worker = self._inbound_workers.get(stream_id)
        if worker is None:
            raise TunnelProtocolError("tunnel stream worker is unavailable")
        if (
            worker.pending_bytes + len(payload) > self._maximum_pending
            or worker.queue.full()
        ):
            await self.close_stream(stream_id)
            return
        worker.pending_bytes += len(payload)
        worker.queue.put_nowait(payload)

    async def _consume_inbound(self, worker: _InboundStreamWorker, *, initialize: bool = False) -> None:
        """按流串行处理初始化及数据，保持主机控制帧可读。"""
        opening = initialize
        try:
            if initialize and self._on_open is not None:
                await self._on_open(worker.command)
            opening = False
            while True:
                payload = await worker.queue.get()
                try:
                    await self._on_data(worker.command, payload)
                    increment = struct.pack("!I", len(payload))
                    await self._codec.write(
                        self._writer,
                        TunnelFrameCodec.WINDOW_UPDATE,
                        self._encode_stream_payload(
                            worker.command.stream_id, increment
                        ),
                    )
                finally:
                    worker.pending_bytes -= len(payload)
                    worker.queue.task_done()
        except asyncio.CancelledError:
            raise
        except TunnelStreamRejected:
            await self.close_stream(worker.command.stream_id)
        except Exception:
            await self.close_stream(worker.command.stream_id)
            if opening:
                transport = self._writer.transport
                if transport is not None:
                    transport.abort()

    async def _stop_inbound_worker(self, stream_id: str, *, initiator: asyncio.Task | None = None) -> None:
        """停止流消费者，避免与触发本次回收的任务相互等待。"""
        worker = self._inbound_workers.pop(stream_id, None)
        if worker is None or worker.task is None:
            return
        if worker.task is asyncio.current_task() or worker.task is initiator:
            return
        if not worker.task.done():
            worker.task.cancel()
        await asyncio.gather(worker.task, return_exceptions=True)

    def _required_stream(self, stream_id: str) -> ManagedTunnelStream:
        """取回指定流，不存在时按协议错误拒绝。

        Args:
            stream_id: 目标流 ID。

        Returns:
            对应的受管理流。

        Raises:
            TunnelProtocolError: 流不存在。
        """
        stream = self._streams.get(stream_id)
        if stream is None:
            raise TunnelProtocolError("frame references an unknown tunnel stream")
        return stream

    @staticmethod
    def _encode_stream_payload(stream_id: str, payload: bytes) -> bytes:
        """把流 ID 以单字节长度前缀的形式前置到载荷上。

        Args:
            stream_id: ASCII 流 ID，长度不超过 128 字节。
            payload: 待前置的载荷。

        Returns:
            长度前缀 + 流 ID + 载荷。

        Raises:
            TunnelProtocolError: 流 ID 超过 128 字节。
        """
        identifier = stream_id.encode("ascii")
        if len(identifier) > 128:
            raise TunnelProtocolError("stream id is too long")
        return bytes((len(identifier),)) + identifier + payload

    @staticmethod
    def _decode_stream_payload(payload: bytes) -> tuple[str, bytes]:
        """从载荷中解出长度前缀的流 ID 与剩余数据。

        Args:
            payload: 编码后的载荷。

        Returns:
            流 ID 与剩余载荷组成的元组。

        Raises:
            TunnelProtocolError: 载荷为空、长度前缀为 0 或越界、流 ID 非 ASCII，
                或流 ID 词形非法。
        """
        if not payload or payload[0] == 0 or len(payload) < payload[0] + 1:
            raise TunnelProtocolError("stream frame binding is invalid")
        try:
            stream_id = payload[1 : payload[0] + 1].decode("ascii")
        except UnicodeDecodeError as error:
            raise TunnelProtocolError("stream frame id is invalid") from error
        if not _STREAM_ID.fullmatch(stream_id):
            raise TunnelProtocolError("stream frame id is invalid")
        return stream_id, payload[payload[0] + 1 :]


@dataclass
class _InboundStreamWorker:
    """单流入站消费者的可变状态。"""

    # 对应的流开启指令。
    command: TunnelStreamOpen
    # 有界载荷队列与当前待处理字节数。
    queue: asyncio.Queue[bytes]
    pending_bytes: int = 0
    # 消费任务句柄，回收时据此取消。
    task: asyncio.Task | None = None
