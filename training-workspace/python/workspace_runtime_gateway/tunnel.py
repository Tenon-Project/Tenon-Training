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
    pass


class TunnelStreamRejected(RuntimeError):
    """A valid stream cannot reach its local upstream without aborting the tunnel."""


class TunnelStreamReplay(RuntimeError):
    pass


class StaleTunnelStream(RuntimeError):
    pass


class TunnelBindingError(RuntimeError):
    pass


class TunnelCapacityExceeded(RuntimeError):
    pass


class TunnelFlowControlError(RuntimeError):
    pass


@dataclass(frozen=True)
class TunnelFrame:
    frame_type: int
    payload: bytes


class TunnelFrameCodec:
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
        if (
            isinstance(maximum_payload_bytes, bool)
            or not isinstance(maximum_payload_bytes, int)
            or not 1024 <= maximum_payload_bytes <= 16 * 1024**2
        ):
            raise ValueError("maximum tunnel payload is invalid")
        self._maximum = maximum_payload_bytes
        self._write_lock = asyncio.Lock()

    async def read(self, reader: asyncio.StreamReader) -> TunnelFrame:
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
        if not isinstance(payload, bytes) or len(payload) > self._maximum:
            raise TunnelProtocolError("tunnel frame payload exceeds hard limit")
        header = self._HEADER.pack(self.MAGIC, self.VERSION, frame_type, len(payload))
        async with self._write_lock:
            writer.write(header)
            writer.write(payload)
            await writer.drain()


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
_STREAM_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")


def _uuid(value: object, field: str) -> str:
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
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise TunnelProtocolError(f"{field} is outside the allowed range")
    return value


@dataclass(frozen=True)
class RuntimeRouteBinding:
    workspace_id: str
    host_id: str
    host_instance_id: str
    lease_id: str
    fencing_epoch: int
    placement_version: int
    container_port: int
    transport: str


@dataclass(frozen=True)
class TunnelStreamOpen:
    schema_version: int
    protocol: str
    stream_id: str
    host_id: str
    host_instance_id: str
    workspace_id: str
    lease_id: str
    fencing_epoch: int
    placement_version: int
    container_port: int
    plane: str
    initial_window_bytes: int


def parse_tunnel_stream_open(value: object) -> TunnelStreamOpen:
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
    def __init__(
        self,
        registry,
        command: TunnelStreamOpen,
        *,
        maximum_window_bytes: int,
        maximum_frame_bytes: int,
    ) -> None:
        self.command = command
        self.send_credit = command.initial_window_bytes
        self._registry = registry
        self._maximum_window = maximum_window_bytes
        self._maximum_frame = maximum_frame_bytes
        self._condition = asyncio.Condition()
        self._closed = False

    async def consume_send_credit(self, size: int) -> None:
        if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= self._maximum_frame:
            raise TunnelFlowControlError("tunnel frame size is invalid")
        async with self._condition:
            if self._closed:
                raise TunnelFlowControlError("tunnel stream is closed")
            if size > self.send_credit:
                raise TunnelFlowControlError("tunnel send window is exhausted")
            self.send_credit -= size

    async def acquire_send_credit(self, size: int, *, timeout: float) -> None:
        if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= self._maximum_frame:
            raise TunnelFlowControlError("tunnel frame size is invalid")

        async def wait() -> None:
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
        async with self._condition:
            if self._closed:
                return
            self._closed = True
            self._condition.notify_all()
        await self._registry._close(self.command)


class TunnelStreamRegistry:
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
        return len(self._active)

    async def open(self, command: TunnelStreamOpen) -> ManagedTunnelStream:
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
        # Control frames can form a short request/response burst.  In
        # particular, an Agent sends the start result immediately after it
        # receives the response to its volume-usage event.  A 64 KiB frame
        # limit therefore must not silently turn the control queue into a
        # single-frame queue.  Keep the queue bounded, but reserve four frame
        # slots by default (subject to the existing 16 MiB hard ceiling).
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
            # Runtime-event responses unblock an Agent that can be executing a
            # long-lived start/stop control command on the serial control
            # worker.  A bounded fast path lets a protocol-specific, fully
            # validated response wake that waiter without allowing general
            # control commands to bypass ordering or queue limits.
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
            # Keep the fail-closed disconnect, while exposing a bounded error
            # summary that cannot contain a control payload or secret value.
            logger.warning(
                "Workspace Runtime control frame rejected: %s: %s",
                type(error).__name__,
                " ".join(str(error).split())[:256],
            )
            transport = self._writer.transport
            if transport is not None:
                transport.abort()

    async def _close_streams(self) -> None:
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
        if command.stream_id in self._close_notified:
            return
        self._close_notified.add(command.stream_id)
        if self._on_close is not None:
            await self._on_close(command)

    async def _finish_remote_close(
        self, stream_id: str, stream: ManagedTunnelStream
    ) -> None:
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
        stream = self._streams.get(stream_id)
        if stream is None:
            raise TunnelProtocolError("frame references an unknown tunnel stream")
        return stream

    @staticmethod
    def _encode_stream_payload(stream_id: str, payload: bytes) -> bytes:
        identifier = stream_id.encode("ascii")
        if len(identifier) > 128:
            raise TunnelProtocolError("stream id is too long")
        return bytes((len(identifier),)) + identifier + payload

    @staticmethod
    def _decode_stream_payload(payload: bytes) -> tuple[str, bytes]:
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
    command: TunnelStreamOpen
    queue: asyncio.Queue[bytes]
    pending_bytes: int = 0
    task: asyncio.Task | None = None
