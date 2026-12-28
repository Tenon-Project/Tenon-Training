"""Gateway 上行适配层：把宿主的持久反向隧道复用为工作区数据面与控制面。

数据面按路由把工作区流量转发到宿主机本地回环桥接监听器，再由隧道多路复用
送达宿主上的 Runtime 容器端口；控制面下发 runtime 启停、租约续期、卷操作与
镜像预热等命令，并对 Agent 回传结果做身份与绑定一致性校验。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import secrets
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field

from .proxy import ResolvedUpstream
from .control import GatewayTunnelControlSender
from .image_preparation import RuntimeImagePrepareRequest
from .metrics import GatewayMetrics
from .panel_events import PanelRuntimeEventRejected
from .routes import GatewayRoute
from .tunnel import (
    RuntimeRouteBinding,
    TunnelMultiplexer,
    TunnelProtocolError,
    TunnelStreamOpen,
    TunnelStreamRegistry,
)


logger = logging.getLogger(__name__)
_LOCAL_BRIDGE_CLOSE_TIMEOUT_SECONDS = 2.0


class TunnelUpstreamUnavailable(RuntimeError):
    """宿主上行不可用：隧道缺失、绑定过期或命令被宿主侧拒绝。"""

    pass


class RuntimeStopSaveBlocked(TunnelUpstreamUnavailable):
    """工作区仍有未保存文档，Agent 拒绝了本次停止。"""

    pass


class RuntimeStartFailed(TunnelUpstreamUnavailable):
    """Agent 在回传有界回滚观测后拒绝了启动。"""

    pass


def _stop_control_timeout_seconds(command) -> float:
    """为 IDE 保存与容器优雅停止两个阶段共同预留控制预算。

    用户主动触发的停止会先允许 Runtime IPC 保存握手最多 ``grace_seconds``，
    再以同样的宽限期要求 Docker 停止 Runtime。Gateway 不得在 Agent 仍在执行
    第二个合法阶段时，于第一个阶段的边界处超时。
    """

    grace_seconds = command.grace_seconds
    if isinstance(grace_seconds, bool) or not isinstance(grace_seconds, int):
        raise TypeError("runtime stop grace period is invalid")
    return float(max(30, grace_seconds * 2 + 15))


class GatewayTunnelBindingRegistry:
    """维护单宿主的工作区路由绑定，并拒绝过期或身份不符的绑定。"""

    def __init__(
        self, *, host_id: str, host_instance_id: str, transport: str = "reverse_tunnel"
    ) -> None:
        """登记宿主身份与传输方式，并建立空的绑定表。

        Args:
            host_id: 宿主 ID。
            host_instance_id: 宿主实例 ID，用于区分同一宿主的重启。
            transport: 传输方式，仅接受 direct 或 reverse_tunnel。

        Raises:
            ValueError: 传输方式不在允许集合内。
        """
        if transport not in {"direct", "reverse_tunnel"}:
            raise ValueError("Host tunnel transport is invalid")
        self.host_id = host_id
        self.host_instance_id = host_instance_id
        self.transport = transport
        self._bindings: dict[str, RuntimeRouteBinding] = {}

    def register(self, binding: RuntimeRouteBinding) -> None:
        """登记工作区绑定；已存在的绑定只允许 fence 前进或 placement 不退。

        Args:
            binding: 待登记的路由绑定。

        Raises:
            TunnelUpstreamUnavailable: 绑定身份与本宿主不符，或绑定已过期。
        """
        if (
            binding.host_id != self.host_id
            or binding.host_instance_id != self.host_instance_id
            or binding.transport != self.transport
        ):
            raise TunnelUpstreamUnavailable("Runtime binding Host identity differs")
        current = self._bindings.get(binding.workspace_id)
        if current is not None and current != binding:
            if (
                binding.fencing_epoch <= current.fencing_epoch
                or binding.placement_version < current.placement_version
            ):
                raise TunnelUpstreamUnavailable("Runtime binding is stale")
        self._bindings[binding.workspace_id] = binding

    def unregister(self, workspace_id: str, *, fencing_epoch: int) -> None:
        """按 fence 移除工作区绑定；过期移除静默忽略。

        Args:
            workspace_id: 工作区 ID。
            fencing_epoch: 发起移除时的 fence 序号。

        Raises:
            TunnelUpstreamUnavailable: 移除所用的 fence 落后于当前绑定。
        """
        current = self._bindings.get(workspace_id)
        if current is None:
            return
        if fencing_epoch < current.fencing_epoch:
            raise TunnelUpstreamUnavailable("Runtime binding removal is stale")
        self._bindings.pop(workspace_id, None)

    def route_binding(self, workspace_id: str) -> RuntimeRouteBinding | None:
        """返回工作区当前绑定，未登记时返回 None。

        Args:
            workspace_id: 工作区 ID。

        Returns:
            当前路由绑定，或 None。
        """
        return self._bindings.get(workspace_id)

    def snapshot(self) -> tuple[RuntimeRouteBinding, ...]:
        """按工作区 ID 排序返回全部绑定的只读快照。

        Returns:
            绑定元组。
        """
        return tuple(
            sorted(self._bindings.values(), key=lambda item: item.workspace_id)
        )

    def resolve(self, route: GatewayRoute) -> RuntimeRouteBinding:
        """校验路由与绑定一致后返回绑定，供数据面转发使用。

        Args:
            route: 待解析的网关路由。

        Returns:
            与路由匹配的路由绑定。

        Raises:
            TunnelUpstreamUnavailable: 绑定缺失、路由非 active、传输方式不符，
                或租约 / fence / placement 已过期。
        """
        binding = self._bindings.get(route.workspace_id)
        if binding is None:
            raise TunnelUpstreamUnavailable("Runtime binding is unavailable")
        if route.state != "active" or route.transport != self.transport:
            raise TunnelUpstreamUnavailable("Gateway route transport is unavailable")
        if (
            route.host_id != binding.host_id
            or route.host_instance_id != binding.host_instance_id
            or route.lease_id != binding.lease_id
            or route.fencing_epoch != binding.fencing_epoch
            or route.placement_version != binding.placement_version
        ):
            raise TunnelUpstreamUnavailable("Gateway route binding is stale")
        return binding


class _GatewayTunnelDispatcher:
    """把隧道下行数据写入本地客户端连接，并施加待写字节上限。"""

    def __init__(self, *, maximum_pending_bytes: int) -> None:
        """建立空的流到 writer 映射，并记录单流待写上限。

        Args:
            maximum_pending_bytes: 单条隧道流允许积压的待写字节数。
        """
        self._writers: dict[str, asyncio.StreamWriter] = {}
        self._maximum_pending = maximum_pending_bytes

    def attach(self, stream_id: str, writer: asyncio.StreamWriter) -> None:
        """把本地客户端 writer 绑定到隧道流，并设置写缓冲上限。

        Args:
            stream_id: 隧道流 ID。
            writer: 本地客户端连接。

        Raises:
            TunnelProtocolError: 该流已绑定其他 writer。
        """
        if stream_id in self._writers:
            raise TunnelProtocolError("Gateway tunnel stream is already attached")
        writer.transport.set_write_buffer_limits(high=self._maximum_pending)
        self._writers[stream_id] = writer

    async def on_data(self, command: TunnelStreamOpen, payload: bytes) -> None:
        """把一段隧道数据写入对应的本地客户端。

        Args:
            command: 触发本次写入的流打开命令。
            payload: 下行数据分片。

        Raises:
            TunnelProtocolError: 流没有本地客户端，或写入将超出待写上限。
        """
        writer = self._writers.get(command.stream_id)
        if writer is None:
            raise TunnelProtocolError("Gateway tunnel stream has no local client")
        if (
            writer.transport.get_write_buffer_size() + len(payload)
            > self._maximum_pending
        ):
            raise TunnelProtocolError("Gateway local client pending bytes exceeded")
        writer.write(payload)
        await writer.drain()

    async def on_close(self, command: TunnelStreamOpen) -> None:
        """关闭并摘除该流的本地客户端连接；未绑定时静默返回。

        Args:
            command: 携带流 ID 的关闭命令。
        """
        writer = self._writers.pop(command.stream_id, None)
        if writer is None:
            return
        writer.close()
        await writer.wait_closed()

    def detach(self, stream_id: str) -> None:
        """摘除该流的本地客户端绑定，不关闭连接。

        Args:
            stream_id: 隧道流 ID。
        """
        self._writers.pop(stream_id, None)

    async def close(self) -> None:
        """关闭全部本地客户端连接并等待其退出，忽略单个连接的错误。"""
        writers = tuple(self._writers.values())
        self._writers.clear()
        for writer in writers:
            writer.close()
        await asyncio.gather(
            *(writer.wait_closed() for writer in writers),
            return_exceptions=True,
        )


@dataclass
class _LoopbackBridge:
    """保存单个工作区的监听器及其活动客户端。"""

    binding: RuntimeRouteBinding
    server: asyncio.AbstractServer
    upstream: ResolvedUpstream
    clients: set[asyncio.StreamWriter] = field(default_factory=set)
    tasks: set[asyncio.Task[None]] = field(default_factory=set)
    closed: bool = False


@dataclass(frozen=True)
class _PendingRuntimeControl:
    """在途的 runtime 控制请求：操作名、原始命令、绑定快照与结果 future。"""

    operation: str
    command: object
    binding: RuntimeRouteBinding | None
    future: asyncio.Future


# Agent 回传的 runtime_result 允许的字段全集；多一个或少一个都判协议错误。
_RUNTIME_RESULT_FIELDS = frozenset(
    {
        "schema_version",
        "type",
        "operation",
        "host_id",
        "host_instance_id",
        "request_id",
        "workspace_id",
        "lease_id",
        "fencing_epoch",
        "placement_version",
        "runtime_id",
        "container_port",
        "state",
        "forced_with_unsaved_risk",
        "error_code",
        "reused",
        "observability",
    }
)

# Agent 允许上报的启动阶段白名单；观测值中的阶段必须来自这里且不得重复。
_AGENT_STARTUP_PHASES = frozenset(
    {"volume_mount", "volume_scan", "container", "extension"}
)
# Agent 允许上报的缓存种类白名单。
_AGENT_CACHE_KINDS = frozenset({"image", "volume", "git_mirror"})
# 判定启动模式前必须出现的缓存种类：镜像与卷。
_REQUIRED_CACHE_KINDS = frozenset({"image", "volume"})
# 缓存命中结果白名单。
_AGENT_CACHE_RESULTS = frozenset({"hit", "miss", "unknown"})
# miss 时允许附带的拉取进度字段，仅用于展示下载进度。
_AGENT_CACHE_OPTIONAL_BYTES_FIELDS = frozenset({"downloaded_bytes", "total_bytes"})


def _validate_agent_cache_item(item: object) -> tuple[str, str]:
    """校验 agent 上报的 cache observation，返回 (cache_kind, result)。

    允许 miss 时附带 downloaded_bytes / total_bytes 用于 R48 镜像拉取进度展示；
    hit 时不允许附带字节字段。字段集合必须为 {"cache_kind", "result"} 或
    上述两字段的超集。
    """
    if not isinstance(item, Mapping):
        raise TunnelProtocolError("Runtime cache observation is invalid")
    keys = set(item)
    required = {"cache_kind", "result"}
    if not required.issubset(keys) or not keys.issubset(required | _AGENT_CACHE_OPTIONAL_BYTES_FIELDS):
        raise TunnelProtocolError("Runtime cache observation is invalid")
    cache_kind = item["cache_kind"]
    result = item["result"]
    if cache_kind not in _AGENT_CACHE_KINDS or result not in _AGENT_CACHE_RESULTS:
        raise TunnelProtocolError("Runtime cache observation is invalid")
    downloaded_bytes = item.get("downloaded_bytes")
    total_bytes = item.get("total_bytes")
    for value in (downloaded_bytes, total_bytes):
        if value is not None and (
            isinstance(value, bool)
            or not isinstance(value, int)
            or value < 0
        ):
            raise TunnelProtocolError("Runtime cache observation bytes are invalid")
    if result == "hit" and (downloaded_bytes is not None or total_bytes is not None):
        # 命中缓存不应附带下载进度。
        raise TunnelProtocolError("Runtime cache observation bytes are invalid")
    return cache_kind, result


# 启动失败的错误类型白名单，与指标标签口径一致。
_AGENT_ERROR_TYPES = frozenset(
    {"admission", "upstream", "timeout", "disconnected", "internal"}
)
# 启动模式白名单，由卷与镜像的命中组合推导。
_STARTUP_MODES = frozenset(
    {
        "new_cached",
        "new_uncached",
        "hot_restore",
        "restore_uncached",
        "idempotent",
        "unknown",
    }
)

# Agent 主动上报的 runtime_event 字段全集。
_RUNTIME_EVENT_FIELDS = frozenset(
    {
        "schema_version",
        "type",
        "host_id",
        "host_instance_id",
        "workspace_id",
        "lease_id",
        "fencing_epoch",
        "placement_version",
        "event_type",
        "nonce",
        "deadline",
        "payload",
    }
)

# Agent 回传的卷操作结果字段全集。
_VOLUME_RESULT_FIELDS = frozenset(
    {
        "schema_version",
        "type",
        "operation",
        "host_id",
        "host_instance_id",
        "request_id",
        "workspace_id",
        "ok",
        "result",
        "error_code",
    }
)

# Agent 回传的「确认 Runtime 不存在」结果字段全集。
_RUNTIME_ABSENCE_RESULT_FIELDS = frozenset(
    {
        "schema_version",
        "type",
        "host_id",
        "host_instance_id",
        "request_id",
        "workspace_id",
        "maximum_fencing_epoch",
        "absent",
        "error_code",
    }
)
# Agent 回传的停止预警结果字段全集。
_RUNTIME_STOP_NOTICE_RESULT_FIELDS = frozenset(
    {
        "schema_version",
        "type",
        "host_id",
        "host_instance_id",
        "request_id",
        "workspace_id",
        "lease_id",
        "fencing_epoch",
        "placement_version",
        "countdown_seconds",
        "reason",
        "cancellable",
        "notified",
        "error_code",
    }
)


class GatewayHostTunnelConnection:
    """单条宿主反向隧道的完整生命周期：数据面桥接、控制面命令与心跳探活。"""

    RUNTIME_START_TIMEOUT_SECONDS = 110
    # 连续多少轮心跳无响应才判定链路失效。单轮超时可能只是事件循环繁忙。
    _KEEPALIVE_MAX_MISSED = 3
    # 容忍迟到 PONG 的 token 窗口深度（有界，防止内存增长）。
    _EXPIRED_PING_LIMIT = 32

    def __init__(
        self,
        *,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        host_id: str,
        host_instance_id: str,
        maximum_streams_per_host: int,
        maximum_streams_per_workspace: int,
        maximum_frame_bytes: int,
        maximum_window_bytes: int,
        maximum_pending_bytes_per_stream: int,
        transport: str = "reverse_tunnel",
        runtime_event_handler=None,
        clock_milliseconds=None,
        metrics: GatewayMetrics | None = None,
        keepalive_interval_seconds: float = 30,
        keepalive_timeout_seconds: float = 10,
        monotonic_clock=None,
        image_preparation_supported: bool = False,
    ) -> None:
        """在给定读写流上装配隧道多路复用器、绑定表与本地桥接容器。

        Args:
            reader: 隧道入站读取流。
            writer: 隧道出站写入流。
            host_id: 宿主 ID。
            host_instance_id: 宿主实例 ID。
            maximum_streams_per_host: 单宿主并发流上限。
            maximum_streams_per_workspace: 单工作区并发流上限。
            maximum_frame_bytes: 单帧最大字节数。
            maximum_window_bytes: 单流窗口上限。
            maximum_pending_bytes_per_stream: 单流待写字节上限。
            transport: 传输方式，direct 或 reverse_tunnel。
            runtime_event_handler: Agent 主动事件的业务处理器。
            clock_milliseconds: 毫秒时钟，用于校验事件 deadline。
            metrics: 指标记录器，缺省时新建。
            keepalive_interval_seconds: 心跳间隔。
            keepalive_timeout_seconds: 单轮心跳等待上限。
            monotonic_clock: 单调时钟，用于度量耗时。
            image_preparation_supported: 该宿主是否支持镜像预热。

        Raises:
            ValueError: 心跳间隔或心跳超时不在允许区间内。
        """
        if (
            isinstance(keepalive_interval_seconds, bool)
            or not isinstance(keepalive_interval_seconds, (int, float))
            or not 0 < keepalive_interval_seconds <= 300
        ):
            raise ValueError("tunnel keepalive interval is invalid")
        if (
            isinstance(keepalive_timeout_seconds, bool)
            or not isinstance(keepalive_timeout_seconds, (int, float))
            or not 0 < keepalive_timeout_seconds <= 60
        ):
            raise ValueError("tunnel keepalive timeout is invalid")
        self.host_id = host_id
        self.host_instance_id = host_instance_id
        self._image_preparation_supported = image_preparation_supported
        self._bindings = GatewayTunnelBindingRegistry(
            host_id=host_id,
            host_instance_id=host_instance_id,
            transport=transport,
        )
        self._dispatcher = _GatewayTunnelDispatcher(
            maximum_pending_bytes=maximum_pending_bytes_per_stream
        )
        registry = TunnelStreamRegistry(
            route_resolver=self._bindings.route_binding,
            maximum_streams_per_host=maximum_streams_per_host,
            maximum_streams_per_workspace=maximum_streams_per_workspace,
            maximum_control_streams_per_host=max(1, min(8, maximum_streams_per_host)),
            maximum_window_bytes=maximum_window_bytes,
            maximum_frame_bytes=maximum_frame_bytes,
        )
        self._multiplexer = TunnelMultiplexer(
            reader=reader,
            writer=writer,
            registry=registry,
            on_data=self._dispatcher.on_data,
            on_close=self._dispatcher.on_close,
            on_control=self._handle_control_result,
            on_control_fast_path=self._handle_control_fast_path,
            on_pong=self._handle_pong,
            maximum_frame_bytes=maximum_frame_bytes,
            maximum_pending_bytes_per_stream=maximum_pending_bytes_per_stream,
        )
        self._frame_bytes = maximum_frame_bytes
        self._initial_window_bytes = min(maximum_window_bytes, 64 * 1024)
        self._bridges: dict[str, _LoopbackBridge] = {}
        self._bridge_lock = asyncio.Lock()
        self._control_sender = GatewayTunnelControlSender(
            multiplexer=self._multiplexer,
            host_id=host_id,
            host_instance_id=host_instance_id,
        )
        self._pending_controls: dict[str, _PendingRuntimeControl] = {}
        self._pending_image_preparations: dict[str, tuple[RuntimeImagePrepareRequest, asyncio.Future]] = {}
        self._expired_image_preparations: dict[str, RuntimeImagePrepareRequest] = {}
        self._abandoned_start_requests: set[str] = set()
        self._runtime_ids: dict[str, str] = {}
        self._runtime_event_handler = runtime_event_handler
        self._clock_milliseconds = clock_milliseconds or (
            lambda: int(time.time() * 1000)
        )
        self._metrics = metrics or GatewayMetrics()
        self._keepalive_interval = float(keepalive_interval_seconds)
        self._keepalive_timeout = float(keepalive_timeout_seconds)
        self._monotonic = monotonic_clock or time.monotonic
        self._pending_pings: dict[bytes, tuple[float, asyncio.Future]] = {}
        # 已判超时、但 PONG 可能仍在路上的 token；迟到响应不得升级为协议错误。
        self._expired_ping_tokens: list[bytes] = []
        # 单次 PING 超时只说明这一轮调度延迟，不足以判死链路：事件循环繁忙、
        # GC 停顿或短暂的网络抖动都会触发它。连续多轮无响应才关闭隧道。
        self._keepalive_missed = 0
        self._keepalive_task: asyncio.Task | None = None
        self._closed = False
        self._close_task: asyncio.Task[None] | None = None

    def register_binding(self, binding: RuntimeRouteBinding) -> None:
        """向绑定表登记工作区路由绑定。

        Args:
            binding: 待登记的路由绑定。

        Raises:
            TunnelUpstreamUnavailable: 绑定身份不符或已过期。
        """
        self._bindings.register(binding)

    def bindings_snapshot(self) -> tuple[RuntimeRouteBinding, ...]:
        """返回当前全部路由绑定的只读快照。

        Returns:
            按工作区 ID 排序的绑定元组。
        """
        return self._bindings.snapshot()

    async def prepare_image(self, request: RuntimeImagePrepareRequest) -> dict[str, object]:
        """请求宿主预热镜像：立即取回缓存状态，拉取过程在控制队列之外进行。

        Args:
            request: 镜像预热请求。

        Returns:
            Agent 回传的缓存状态字典。

        Raises:
            TunnelUpstreamUnavailable: 宿主不支持预热、隧道已关闭、身份不符、
                请求重复、在途请求已满，或等待结果超时。
            asyncio.TimeoutError: 下发或等待结果超时。
        """
        if (not self._image_preparation_supported or self._closed or request.host_id != self.host_id or request.host_instance_id != self.host_instance_id
                or request.request_id in self._pending_image_preparations or request.request_id in self._expired_image_preparations
                or len(self._pending_image_preparations) >= 16):
            raise TunnelUpstreamUnavailable("Host image preparation is unavailable")
        future = asyncio.get_running_loop().create_future()
        self._pending_image_preparations[request.request_id] = (request, future)
        try:
            # Agent 立即返回缓存状态；真正的有界拉取在控制隧道的串行命令处理
            # 之外进行，避免长时间占住控制面。
            await asyncio.wait_for(self._control_sender.send_image_prepare(request), timeout=5)
            return await asyncio.wait_for(asyncio.shield(future), timeout=10)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            self._expired_image_preparations[request.request_id] = request
            while len(self._expired_image_preparations) > 128:
                self._expired_image_preparations.pop(next(iter(self._expired_image_preparations)))
            future.cancel()
            raise
        finally:
            self._pending_image_preparations.pop(request.request_id, None)

    def _handle_image_prepare_result(self, payload: dict[str, object]) -> None:
        """处理 Agent 回传的镜像预热结果，唤醒对应的在途 future。

        Args:
            payload: 已解析的结果载荷。

        Raises:
            TunnelProtocolError: 请求 ID 非法，或找不到匹配的在途 / 已过期请求。
        """
        request_id = payload.get("request_id")
        if type(request_id) is not str:
            raise TunnelProtocolError("Host image preparation response ID invalid")
        pending = self._pending_image_preparations.get(request_id)
        expired = self._expired_image_preparations.get(request_id)
        if pending is None and expired is None:
            raise TunnelProtocolError("Host image preparation response has no matching request")
        command = pending[0] if pending is not None else expired
        try:
            result = command.parse_result(payload)
        except ValueError as error:
            raise TunnelProtocolError("Host image preparation response differs") from error
        if expired is not None:
            self._expired_image_preparations.pop(request_id, None)
        if pending is not None and not pending[1].done():
            pending[1].set_result(result)

    async def start_runtime(
        self,
        command,
        *,
        secret_values: Mapping[str, bytes] | None = None,
        timeout_seconds: float = RUNTIME_START_TIMEOUT_SECONDS,
    ) -> dict[str, str]:
        """下发 runtime 启动命令并等待结果；超时后放弃等待但保留在途请求。

        超时或调用方取消时把请求记入 abandoned 集合，Agent 稍后回传的结果仍
        会被校验并用于收尾，避免重复启动。

        Args:
            command: 启动命令。
            secret_values: 按引用注入的敏感值映射。
            timeout_seconds: 等待 Agent 回应的秒数。

        Returns:
            含 ``startup_mode`` 的结果字典。

        Raises:
            TunnelUpstreamUnavailable: 宿主身份不符或隧道已关闭。
            asyncio.TimeoutError: 等待结果超时。
        """
        if command.lease.host_id != self.host_id:
            raise TunnelUpstreamUnavailable("Runtime start Host identity differs")
        pending = self._new_pending("start", command)
        started_at = float(self._monotonic())
        abandoned = False
        try:
            await self._control_sender.send_runtime_start(
                command,
                secret_values=secret_values,
            )
            result = await asyncio.wait_for(
                asyncio.shield(pending.future),
                timeout=timeout_seconds,
            )
        except asyncio.TimeoutError as error:
            abandoned = True
            self._abandoned_start_requests.add(command.request_id)
            self._observe_control_failure(started_at, error)
            raise
        except asyncio.CancelledError:
            abandoned = True
            self._abandoned_start_requests.add(command.request_id)
            raise
        except Exception as error:
            self._observe_control_failure(started_at, error)
            raise
        else:
            self._observe_control_success(started_at)
            return result
        finally:
            if not abandoned:
                self._pending_controls.pop(command.request_id, None)

    async def stop_runtime(self, command, *, timeout_seconds: float | None = None) -> bool:
        """下发 runtime 停止命令并等待结果。

        Args:
            command: 停止命令。
            timeout_seconds: 显式等待上限；缺省时按宽限期推导。

        Returns:
            是否以「带未保存风险强停」方式完成。

        Raises:
            TunnelUpstreamUnavailable: 绑定不一致、停止失败，或存在未保存文档。
            ValueError: 推导出的超时非正数。
        """
        binding = self._bindings.route_binding(command.workspace_id)
        if binding is not None and (
            command.lease_id != binding.lease_id
            or command.fencing_epoch != binding.fencing_epoch
            or command.placement_version != binding.placement_version
        ):
            raise TunnelUpstreamUnavailable("Runtime stop binding differs")
        pending = self._new_pending("stop", command, binding=binding)
        started_at = float(self._monotonic())
        effective_timeout = (
            _stop_control_timeout_seconds(command)
            if timeout_seconds is None
            else float(timeout_seconds)
        )
        if effective_timeout <= 0:
            raise ValueError("runtime stop timeout is invalid")
        try:
            await self._control_sender.send_runtime_stop(command)
            result = await asyncio.wait_for(pending.future, timeout=effective_timeout)
        except Exception as error:
            self._observe_control_failure(started_at, error)
            raise
        else:
            self._observe_control_success(started_at)
            return result
        finally:
            self._pending_controls.pop(command.request_id, None)

    async def notify_stop_imminent(
        self, command, *, timeout_seconds: float = 15
    ) -> bool:
        """向 Agent 推送停止预警并等待其确认接收。

        Args:
            command: 停止预警命令。
            timeout_seconds: 等待 Agent 回应的秒数。

        Returns:
            扩展端是否收到预警。

        Raises:
            TunnelUpstreamUnavailable: 绑定不一致，或 Agent 回应失败。
        """
        binding = self._bindings.route_binding(command.workspace_id)
        if binding is not None and (
            command.lease_id != binding.lease_id
            or command.fencing_epoch != binding.fencing_epoch
            or command.placement_version != binding.placement_version
        ):
            raise TunnelUpstreamUnavailable("Runtime stop notice binding differs")
        pending = self._new_pending("stop_notice", command, binding=binding)
        started_at = float(self._monotonic())
        try:
            await self._control_sender.send_runtime_stop_notice(command)
            result = await asyncio.wait_for(pending.future, timeout=timeout_seconds)
        except Exception as error:
            self._observe_control_failure(started_at, error)
            raise
        else:
            self._observe_control_success(started_at)
            return result
        finally:
            self._pending_controls.pop(command.request_id, None)

    async def renew_runtime(self, binding, *, expires_at: float) -> None:
        """下发租约续期命令，延长工作区绑定的有效期。

        Args:
            binding: 待续期的路由绑定。
            expires_at: 新的到期时间戳（秒）。

        Raises:
            TunnelUpstreamUnavailable: 宿主身份不符，或隧道已关闭。
        """
        if binding.host_id != self.host_id:
            raise TunnelUpstreamUnavailable("Runtime renewal Host identity differs")
        started_at = float(self._monotonic())
        try:
            await self._control_sender.send_lease_renewal(binding, expires_at)
        except Exception as error:
            self._observe_control_failure(started_at, error)
            raise
        else:
            self._observe_control_success(started_at)

    async def volume_operation(
        self,
        operation: str,
        command,
        *,
        timeout_seconds: float = 120,
    ) -> dict[str, object]:
        """下发卷操作命令（恢复创建 / 迁移 / 恢复 / 删除 / 删除）并等待结果。

        Args:
            operation: 卷操作名，仅接受受支持的五种。
            command: 与操作匹配的命令对象。
            timeout_seconds: 等待 Agent 回应的秒数。

        Returns:
            Agent 回传的结果字典。

        Raises:
            TunnelUpstreamUnavailable: 操作名不受支持，或操作在宿主侧失败。
        """
        if operation not in {
            "recovery.create",
            "migrate",
            "recovery.restore",
            "recovery.delete",
            "delete",
        }:
            raise TunnelUpstreamUnavailable("Runtime volume operation is unsupported")
        pending = self._new_pending(f"volume:{operation}", command)
        started_at = float(self._monotonic())
        try:
            await self._control_sender.send_volume_operation(operation, command)
            result = await asyncio.wait_for(pending.future, timeout=timeout_seconds)
        except Exception as error:
            self._observe_control_failure(started_at, error)
            raise
        else:
            self._observe_control_success(started_at)
            return result
        finally:
            self._pending_controls.pop(command.request_id, None)

    async def ensure_runtime_absent(
        self,
        command,
        *,
        timeout_seconds: float = 30,
    ) -> dict[str, object]:
        """请求宿主确认工作区的 Runtime 已不存在，成功后清理绑定。

        Args:
            command: 缺席确认命令。
            timeout_seconds: 等待 Agent 回应的秒数。

        Returns:
            含 ``absent`` 与 fence 信息的确认结果。

        Raises:
            TunnelUpstreamUnavailable: 命令比隧道绑定更旧，或宿主无法确认缺席。
        """
        binding = self._bindings.route_binding(command.workspace_id)
        if binding is not None and (
            binding.fencing_epoch > command.maximum_fencing_epoch
            or binding.placement_version > command.placement_version
        ):
            raise TunnelUpstreamUnavailable(
                "Runtime absence command is older than the tunnel binding"
            )
        pending = self._new_pending("absence", command, binding=binding)
        started_at = float(self._monotonic())
        try:
            await self._control_sender.send_runtime_ensure_absent(command)
            result = await asyncio.wait_for(
                pending.future,
                timeout=timeout_seconds,
            )
        except Exception as error:
            self._observe_control_failure(started_at, error)
            raise
        else:
            self._observe_control_success(started_at)
            return result
        finally:
            self._pending_controls.pop(command.request_id, None)

    def _observe_control_success(self, started_at: float) -> None:
        """记录一次控制面调用的成功耗时。

        Args:
            started_at: 调用开始时的单调时钟读数。
        """
        self._metrics.observe_control_duration(
            host_id=self.host_id,
            result="success",
            error_type="none",
            seconds=max(0.0, float(self._monotonic()) - started_at),
        )

    def _observe_control_failure(
        self,
        started_at: float,
        error: Exception,
    ) -> None:
        """按异常类别归类并记录一次控制面调用的失败耗时。

        Args:
            started_at: 调用开始时的单调时钟读数。
            error: 触发失败的异常。
        """
        if isinstance(error, asyncio.TimeoutError):
            error_type = "timeout"
        elif isinstance(error, TunnelProtocolError):
            error_type = "protocol"
        elif isinstance(error, (ConnectionError, asyncio.IncompleteReadError)):
            error_type = "disconnected"
        elif isinstance(error, TunnelUpstreamUnavailable):
            error_type = "upstream"
        else:
            error_type = "internal"
        self._metrics.observe_control_duration(
            host_id=self.host_id,
            result="error",
            error_type=error_type,
            seconds=max(0.0, float(self._monotonic()) - started_at),
        )

    def _new_pending(
        self,
        operation: str,
        command,
        *,
        binding: RuntimeRouteBinding | None = None,
    ) -> _PendingRuntimeControl:
        """为控制命令登记在途请求并返回其结果容器。

        Args:
            operation: 操作标签，用于与回传结果匹配。
            command: 待下发的命令。
            binding: 命令关联的路由绑定快照，可为 None。

        Returns:
            新登记的在途控制请求。

        Raises:
            TunnelUpstreamUnavailable: 隧道已关闭，或该请求 ID 已在途。
        """
        if self._closed:
            raise TunnelUpstreamUnavailable("Host tunnel is closed")
        if command.request_id in self._pending_controls:
            raise TunnelUpstreamUnavailable(
                "Runtime control request is already pending"
            )
        pending = _PendingRuntimeControl(
            operation=operation,
            command=command,
            binding=binding,
            future=asyncio.get_running_loop().create_future(),
        )
        self._pending_controls[command.request_id] = pending
        return pending

    async def _handle_control_fast_path(self, data: bytes) -> bool:
        """让已匹配的 stop 结果不被慢速事件处理饿死。

        Agent 的 stop 命令会先终止 IDE 数据流；若 Gateway 控制队列此时正
        在处理慢速的 activity/volume 事件，普通结果会滞留到管理 RPC 超时。
        这里只识别已有 pending stop 的结果，其余控制帧仍进入串行队列并接受
        原有的完整字段与身份校验。
        """
        try:
            payload = json.loads(data)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return False
        if (
            not isinstance(payload, dict)
            or payload.get("type") != "runtime_result"
            or payload.get("operation") != "stop"
        ):
            return False
        request_id = payload.get("request_id")
        pending = (
            self._pending_controls.get(request_id)
            if isinstance(request_id, str)
            else None
        )
        if pending is None or pending.operation != "stop":
            return False
        await self._handle_control_result(data)
        return True

    async def _handle_control_result(self, data: bytes) -> None:
        """按结果类型分派 Agent 的控制面回传，并严格校验身份与绑定一致性。

        非 runtime_result 的类型（镜像预热、主动事件、卷操作、缺席确认、停止
        预警）走各自的处理器；runtime_result 必须字段全集匹配、宿主身份一致，
        且 workspace / lease / fence / placement / 端口全部与在途命令对齐。

        Args:
            data: 控制帧的原始字节。

        Raises:
            TunnelProtocolError: JSON 非法、字段或身份不符，或没有匹配的在途请求。
        """
        try:
            payload = json.loads(data)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise TunnelProtocolError(
                "Runtime control result is invalid JSON"
            ) from error
        if isinstance(payload, dict) and payload.get("type") == "image_prepare_result":
            self._handle_image_prepare_result(payload)
            return
        if isinstance(payload, dict) and payload.get("type") == "runtime_event":
            await self._handle_runtime_event(payload)
            return
        if isinstance(payload, dict) and payload.get("type") == "volume_result":
            self._handle_volume_result(payload)
            return
        if (
            isinstance(payload, dict)
            and payload.get("type") == "runtime_absence_result"
        ):
            await self._handle_runtime_absence_result(payload)
            return
        if (
            isinstance(payload, dict)
            and payload.get("type") == "runtime_stop_notice_result"
        ):
            await self._handle_runtime_stop_notice_result(payload)
            return
        if (
            not isinstance(payload, dict)
            or set(payload) != _RUNTIME_RESULT_FIELDS
            or payload["schema_version"] != 1
            or payload["type"] != "runtime_result"
            or payload["host_id"] != self.host_id
            or payload["host_instance_id"] != self.host_instance_id
        ):
            raise TunnelProtocolError("Runtime control result fields are invalid")
        request_id = payload["request_id"]
        pending = self._pending_controls.get(request_id)
        if pending is None:
            raise TunnelProtocolError("Runtime control result has no pending request")
        command = pending.command
        startup_mode: str | None = None
        if pending.operation == "start":
            if payload["error_code"] is not None:
                if (
                    payload["operation"] != "start"
                    or payload["workspace_id"] != command.spec.workspace_id
                    or payload["lease_id"] != command.lease.lease_id
                    or payload["fencing_epoch"] != command.lease.fencing_epoch
                    or payload["placement_version"] != command.lease.placement_version
                    or payload["runtime_id"] != command.lease.runtime_id
                    or payload["container_port"] != command.spec.container_port
                    or payload["state"] != "failed"
                    or payload["forced_with_unsaved_risk"] is not False
                    or not isinstance(payload["error_code"], str)
                    or not payload["error_code"]
                    or payload["reused"] is not False
                ):
                    raise TunnelProtocolError("Runtime start failure binding differs")
                self._observe_runtime_failure(payload["observability"])
                abandoned = request_id in self._abandoned_start_requests
                if not abandoned and not pending.future.done():
                    pending.future.set_exception(
                        RuntimeStartFailed("Runtime start failed")
                    )
                if abandoned:
                    self._finish_abandoned_start(request_id)
                return
            if (
                payload["operation"] != "start"
                or payload["workspace_id"] != command.spec.workspace_id
                or payload["lease_id"] != command.lease.lease_id
                or payload["fencing_epoch"] != command.lease.fencing_epoch
                or payload["placement_version"] != command.lease.placement_version
                or payload["runtime_id"] != command.lease.runtime_id
                or payload["container_port"] != command.spec.container_port
                or payload["state"] != "running"
                or payload["forced_with_unsaved_risk"] is not False
                or not isinstance(payload["reused"], bool)
            ):
                raise TunnelProtocolError("Runtime start result binding differs")
            startup_mode = self._observe_runtime_start(
                payload["observability"],
                reused=payload["reused"],
            )
            self._bindings.register(
                RuntimeRouteBinding(
                    workspace_id=command.spec.workspace_id,
                    host_id=self.host_id,
                    host_instance_id=self.host_instance_id,
                    lease_id=command.lease.lease_id,
                    fencing_epoch=command.lease.fencing_epoch,
                    placement_version=command.lease.placement_version,
                    container_port=command.spec.container_port,
                    transport=self._bindings.transport,
                )
            )
            self._runtime_ids[command.spec.workspace_id] = command.lease.runtime_id
        elif pending.operation == "stop":
            binding = pending.binding
            expected_runtime_id = self._runtime_ids.get(command.workspace_id)
            if payload["error_code"] is not None:
                if (
                    payload["operation"] != "stop"
                    or payload["workspace_id"] != command.workspace_id
                    or payload["lease_id"] != command.lease_id
                    or payload["fencing_epoch"] != command.fencing_epoch
                    or payload["placement_version"] != command.placement_version
                    or payload["state"] != "failed"
                    or payload["forced_with_unsaved_risk"] is not False
                    or not isinstance(payload["error_code"], str)
                    or not payload["error_code"]
                    or payload["reused"] is not False
                    or (
                        binding is not None
                        and payload["container_port"] != binding.container_port
                    )
                    or type(payload["container_port"]) is not int
                    or not 1 <= payload["container_port"] <= 65_535
                    or not isinstance(payload["runtime_id"], str)
                    or not payload["runtime_id"]
                    or (
                        expected_runtime_id is not None
                        and payload["runtime_id"] != expected_runtime_id
                    )
                    or payload["observability"]
                    != {
                        "startup_phases": [],
                        "cache": [],
                        "failure": None,
                        "rollback": None,
                    }
                ):
                    raise TunnelProtocolError("Runtime stop failure binding differs")
                if not pending.future.done():
                    if payload["error_code"] == "runtime_stop_save_blocked":
                        if (
                            binding is None
                            or self._bindings.route_binding(command.workspace_id) != binding
                            or command.reason not in {"user_requested", "idle_timeout"}
                        ):
                            raise TunnelProtocolError("Runtime stop refusal binding differs")
                        pending.future.set_exception(
                            RuntimeStopSaveBlocked("Workspace still has unsaved documents")
                        )
                    else:
                        pending.future.set_exception(
                            TunnelUpstreamUnavailable("Runtime stop failed")
                        )
                return
            if (
                payload["operation"] != "stop"
                or payload["workspace_id"] != command.workspace_id
                or payload["lease_id"] != command.lease_id
                or payload["fencing_epoch"] != command.fencing_epoch
                or payload["placement_version"] != command.placement_version
                or (
                    binding is not None
                    and payload["container_port"] != binding.container_port
                )
                or not isinstance(payload["container_port"], int)
                or not 1 <= payload["container_port"] <= 65_535
                or payload["state"] != "stopped"
                or not isinstance(payload["forced_with_unsaved_risk"], bool)
                or (
                    expected_runtime_id is not None
                    and payload["runtime_id"] != expected_runtime_id
                )
                or payload["observability"]
                != {
                    "startup_phases": [],
                    "cache": [],
                    "failure": None,
                    "rollback": None,
                }
                or not isinstance(payload["reused"], bool)
            ):
                raise TunnelProtocolError("Runtime stop result binding differs")
            logger.warning(
                "Workspace Runtime stop result phase=received workspace=%s request_id=%s",
                command.workspace_id,
                request_id,
            )
            await self._remove_binding(
                command.workspace_id,
                fencing_epoch=command.fencing_epoch,
            )
            logger.warning(
                "Workspace Runtime stop result phase=binding_removed workspace=%s request_id=%s",
                command.workspace_id,
                request_id,
            )
        else:
            raise TunnelProtocolError("Runtime control operation is unsupported")
        abandoned = request_id in self._abandoned_start_requests
        if abandoned:
            self._finish_abandoned_start(request_id)
        elif not pending.future.done():
            pending.future.set_result(
                bool(payload["forced_with_unsaved_risk"])
                if pending.operation == "stop"
                else {"startup_mode": startup_mode}
            )
            if pending.operation == "stop":
                logger.warning(
                    "Workspace Runtime stop result phase=caller_released workspace=%s request_id=%s",
                    command.workspace_id,
                    request_id,
                )

    def _observe_runtime_start(self, value: object, *, reused: bool) -> str:
        """校验启动成功的观测载荷，落盘阶段与缓存指标并推导启动模式。

        复用已有 Runtime 时要求固定的三阶段与 volume 命中；新建时要求四阶段、
        必备的镜像与卷缓存观测，并由 (卷, 镜像) 命中组合映射出启动模式。

        Args:
            value: Agent 上报的 observability 载荷。
            reused: 本次启动是否复用了已有 Runtime。

        Returns:
            启动模式标签。

        Raises:
            TunnelProtocolError: 观测字段缺失、集合越界、阶段重复或时长非法。
        """
        if not isinstance(reused, bool):
            raise TunnelProtocolError("Runtime reuse observation is invalid")
        if not isinstance(value, Mapping) or set(value) != {
            "startup_phases",
            "cache",
            "failure",
            "rollback",
        }:
            raise TunnelProtocolError("Runtime observability fields are invalid")
        if value["failure"] is not None or value["rollback"] is not None:
            raise TunnelProtocolError("Runtime success observability is invalid")
        startup_phases = value["startup_phases"]
        cache = value["cache"]
        if (
            not isinstance(startup_phases, list)
            or len(startup_phases) > len(_AGENT_STARTUP_PHASES)
            or not isinstance(cache, list)
            or len(cache) > len(_AGENT_CACHE_KINDS)
        ):
            raise TunnelProtocolError("Runtime observability collection is invalid")
        seen_phases: set[str] = set()
        normalized_phases: list[tuple[str, float]] = []
        for item in startup_phases:
            duration = item.get("duration_seconds") if isinstance(item, Mapping) else None
            if (
                not isinstance(item, Mapping)
                or set(item) != {"phase", "duration_seconds"}
                or item["phase"] not in _AGENT_STARTUP_PHASES
                or item["phase"] in seen_phases
                or isinstance(duration, bool)
                or not isinstance(duration, (int, float))
                or not math.isfinite(float(duration))
                or not 0 <= duration <= 3600
            ):
                raise TunnelProtocolError("Runtime startup observation is invalid")
            seen_phases.add(item["phase"])
            normalized_phases.append((item["phase"], float(duration)))
        seen_caches: set[str] = set()
        normalized_caches: list[tuple[str, str]] = []
        for item in cache:
            cache_kind, result = _validate_agent_cache_item(item)
            if cache_kind in seen_caches:
                raise TunnelProtocolError("Runtime cache observation is invalid")
            seen_caches.add(cache_kind)
            normalized_caches.append((cache_kind, result))
        cache_results = dict(normalized_caches)
        phase_order = [phase for phase, _ in normalized_phases]
        if reused:
            if phase_order != ["container", "volume_scan", "extension"] or (
                cache_results != {"volume": "hit"}
            ):
                raise TunnelProtocolError(
                    "Reused Runtime observability is incomplete"
                )
            startup_mode = "idempotent"
        else:
            if phase_order != [
                "volume_mount",
                "volume_scan",
                "container",
                "extension",
            ] or seen_caches < _REQUIRED_CACHE_KINDS or not seen_caches <= _AGENT_CACHE_KINDS:
                raise TunnelProtocolError(
                    "New Runtime observability is incomplete"
                )
            cache_pair = (cache_results["volume"], cache_results["image"])
            modes = {
                ("hit", "hit"): "hot_restore",
                ("hit", "miss"): "restore_uncached",
                ("miss", "hit"): "new_cached",
                ("miss", "miss"): "new_uncached",
            }
            startup_mode = modes.get(cache_pair)
            if startup_mode is None:
                raise TunnelProtocolError("Runtime cache observation is incomplete")
        for phase, duration in normalized_phases:
            self._metrics.observe_startup_phase(
                host_id=self.host_id,
                phase=phase,
                mode=startup_mode,
                result="success",
                error_type="none",
                seconds=duration,
            )
        for cache_kind, result in normalized_caches:
            self._metrics.cache_observed(
                host_id=self.host_id,
                cache_kind=cache_kind,
                result=result,
            )
        return startup_mode

    def _observe_runtime_failure(self, value: object) -> None:
        """校验启动失败的观测载荷，落盘失败阶段、回滚结果与缓存指标。

        Args:
            value: Agent 上报的 observability 载荷。

        Raises:
            TunnelProtocolError: 观测字段、失败阶段、错误类型或回滚结论非法。
        """
        if not isinstance(value, Mapping) or set(value) != {
            "startup_phases",
            "cache",
            "failure",
            "rollback",
        }:
            raise TunnelProtocolError("Runtime failure observability fields are invalid")
        startup_phases = value["startup_phases"]
        cache = value["cache"]
        failure = value["failure"]
        rollback = value["rollback"]
        if (
            not isinstance(startup_phases, list)
            or len(startup_phases) > len(_AGENT_STARTUP_PHASES)
            or not isinstance(cache, list)
            or len(cache) > len(_AGENT_CACHE_KINDS)
            or not isinstance(failure, Mapping)
            or set(failure) != {"phase", "duration_seconds", "error_type"}
            or (
                rollback is not None
                and (
                    not isinstance(rollback, Mapping)
                    or set(rollback) != {"result", "error_type"}
                )
            )
        ):
            raise TunnelProtocolError("Runtime failure observability is invalid")
        seen_phases: set[str] = set()
        normalized_phases: list[tuple[str, float]] = []
        for item in startup_phases:
            duration = item.get("duration_seconds") if isinstance(item, Mapping) else None
            if (
                not isinstance(item, Mapping)
                or set(item) != {"phase", "duration_seconds"}
                or item["phase"] not in _AGENT_STARTUP_PHASES
                or item["phase"] in seen_phases
                or isinstance(duration, bool)
                or not isinstance(duration, (int, float))
                or not math.isfinite(float(duration))
                or not 0 <= duration <= 3600
            ):
                raise TunnelProtocolError("Runtime startup observation is invalid")
            seen_phases.add(item["phase"])
            normalized_phases.append((item["phase"], float(duration)))
        seen_caches: set[str] = set()
        normalized_caches: list[tuple[str, str]] = []
        for item in cache:
            cache_kind, result = _validate_agent_cache_item(item)
            if cache_kind in seen_caches:
                raise TunnelProtocolError("Runtime cache observation is invalid")
            seen_caches.add(cache_kind)
            normalized_caches.append((cache_kind, result))
        failed_phase = failure["phase"]
        failure_duration = failure["duration_seconds"]
        failure_error_type = failure["error_type"]
        rollback_result = rollback["result"] if rollback is not None else None
        rollback_error_type = rollback["error_type"] if rollback is not None else None
        if (
            failed_phase not in _AGENT_STARTUP_PHASES | {None}
            or failed_phase in seen_phases
            or isinstance(failure_duration, bool)
            or not isinstance(failure_duration, (int, float))
            or not math.isfinite(float(failure_duration))
            or not 0 <= failure_duration <= 3600
            or failure_error_type not in _AGENT_ERROR_TYPES
            or rollback_result not in {"success", "error", None}
            or rollback_error_type not in _AGENT_ERROR_TYPES | {"none", None}
            or (rollback_result is None) != (rollback_error_type is None)
            or (rollback_result == "success" and rollback_error_type != "none")
            or (rollback_result == "error" and rollback_error_type == "none")
        ):
            raise TunnelProtocolError("Runtime failure outcome is invalid")
        cache_results = dict(normalized_caches)
        cache_pair = (cache_results.get("volume"), cache_results.get("image"))
        mode = {
            ("hit", "hit"): "hot_restore",
            ("hit", "miss"): "restore_uncached",
            ("miss", "hit"): "new_cached",
            ("miss", "miss"): "new_uncached",
        }.get(cache_pair, "unknown")
        for phase, duration in normalized_phases:
            self._metrics.observe_startup_phase(
                host_id=self.host_id,
                phase=phase,
                mode=mode,
                result="success",
                error_type="none",
                seconds=duration,
            )
        if failed_phase is not None:
            self._metrics.observe_startup_phase(
                host_id=self.host_id,
                phase=failed_phase,
                mode=mode,
                result="error",
                error_type=failure_error_type,
                seconds=float(failure_duration),
            )
        for cache_kind, result in normalized_caches:
            self._metrics.cache_observed(
                host_id=self.host_id,
                cache_kind=cache_kind,
                result=result,
            )
        if rollback_result is not None and rollback_error_type is not None:
            self._metrics.startup_rollback(
                host_id=self.host_id,
                scope="agent",
                result=rollback_result,
                error_type=rollback_error_type,
            )

    def _finish_abandoned_start(self, request_id: str) -> None:
        """收尾被放弃的启动请求：摘除在途标记并取消其 future。

        Args:
            request_id: 被放弃的启动请求 ID。
        """
        self._abandoned_start_requests.discard(request_id)
        pending = self._pending_controls.pop(request_id, None)
        if pending is not None and not pending.future.done():
            pending.future.cancel()

    def _handle_volume_result(self, payload: dict[str, object]) -> None:
        """处理 Agent 回传的卷操作结果，按成败唤醒对应 future。

        Args:
            payload: 已解析的卷操作结果载荷。

        Raises:
            TunnelProtocolError: 字段全集、宿主身份、操作名或工作区身份不符，
                或失败结果缺少错误码。
        """
        if (
            set(payload) != _VOLUME_RESULT_FIELDS
            or payload["schema_version"] != 1
            or payload["host_id"] != self.host_id
            or payload["host_instance_id"] != self.host_instance_id
            or payload["operation"]
            not in {
                "recovery.create",
                "migrate",
                "recovery.restore",
                "recovery.delete",
                "delete",
            }
            or not isinstance(payload["ok"], bool)
        ):
            raise TunnelProtocolError("Runtime volume result fields are invalid")
        request_id = payload["request_id"]
        pending = self._pending_controls.get(request_id)
        if pending is None or pending.operation != f"volume:{payload['operation']}":
            raise TunnelProtocolError(
                "Runtime volume result has no matching pending request"
            )
        if payload["workspace_id"] != pending.command.workspace_id:
            raise TunnelProtocolError("Runtime volume result identity differs")
        if payload["ok"] is not True:
            if not isinstance(payload["error_code"], str) or not payload["error_code"]:
                raise TunnelProtocolError("Runtime volume error code is invalid")
            if not pending.future.done():
                pending.future.set_exception(
                    TunnelUpstreamUnavailable("Runtime volume operation failed")
                )
            return
        if payload["error_code"] is not None or not isinstance(
            payload["result"], Mapping
        ):
            raise TunnelProtocolError("Runtime volume result payload is invalid")
        if not pending.future.done():
            pending.future.set_result(dict(payload["result"]))

    async def _handle_runtime_absence_result(
        self,
        payload: dict[str, object],
    ) -> None:
        """处理缺席确认结果：确认成功后按命令的 fence 上限移除绑定。

        Args:
            payload: 已解析的缺席确认结果载荷。

        Raises:
            TunnelProtocolError: 字段、身份或 fence 不符，失败结果缺少错误码，
                或成功结果里仍带错误码。
        """
        if (
            set(payload) != _RUNTIME_ABSENCE_RESULT_FIELDS
            or payload["schema_version"] != 1
            or payload["type"] != "runtime_absence_result"
            or payload["host_id"] != self.host_id
            or payload["host_instance_id"] != self.host_instance_id
            or not isinstance(payload["absent"], bool)
        ):
            raise TunnelProtocolError("Runtime absence result fields are invalid")
        pending = self._pending_controls.get(payload["request_id"])
        if pending is None or pending.operation != "absence":
            raise TunnelProtocolError(
                "Runtime absence result has no matching pending request"
            )
        command = pending.command
        if (
            payload["workspace_id"] != command.workspace_id
            or payload["maximum_fencing_epoch"] != command.maximum_fencing_epoch
        ):
            raise TunnelProtocolError("Runtime absence result identity differs")
        if payload["absent"] is not True:
            if not isinstance(payload["error_code"], str) or not payload["error_code"]:
                raise TunnelProtocolError("Runtime absence error code is invalid")
            if not pending.future.done():
                pending.future.set_exception(
                    TunnelUpstreamUnavailable("Runtime absence could not be confirmed")
                )
            return
        if payload["error_code"] is not None:
            raise TunnelProtocolError("Runtime absence success contains an error")
        await self._remove_binding(
            command.workspace_id,
            fencing_epoch=command.maximum_fencing_epoch,
        )
        result = {
            "workspace_id": command.workspace_id,
            "maximum_fencing_epoch": command.maximum_fencing_epoch,
            "absent": True,
        }
        if not pending.future.done():
            pending.future.set_result(result)

    async def _handle_runtime_stop_notice_result(
        self,
        payload: dict[str, object],
    ) -> None:
        """处理 Agent 回传的停止预警结果，校验身份后回填是否已送达。

        Args:
            payload: 已解析的停止预警结果载荷。

        Raises:
            TunnelProtocolError: 字段、身份或倒计时不一致，或未送达时缺少错误码、
                已送达时仍带错误码。
        """
        if (
            set(payload) != _RUNTIME_STOP_NOTICE_RESULT_FIELDS
            or payload["schema_version"] != 1
            or payload["type"] != "runtime_stop_notice_result"
            or payload["host_id"] != self.host_id
            or payload["host_instance_id"] != self.host_instance_id
            or not isinstance(payload["notified"], bool)
            or not isinstance(payload["cancellable"], bool)
            or not isinstance(payload["countdown_seconds"], int)
            or isinstance(payload["countdown_seconds"], bool)
        ):
            raise TunnelProtocolError("Runtime stop notice result fields are invalid")
        pending = self._pending_controls.get(payload["request_id"])
        if pending is None or pending.operation != "stop_notice":
            raise TunnelProtocolError(
                "Runtime stop notice result has no matching pending request"
            )
        command = pending.command
        if (
            payload["workspace_id"] != command.workspace_id
            or payload["lease_id"] != command.lease_id
            or payload["fencing_epoch"] != command.fencing_epoch
            or payload["placement_version"] != command.placement_version
            or payload["countdown_seconds"] != command.countdown_seconds
            or payload["reason"] != command.reason
            or payload["cancellable"] != command.cancellable
        ):
            raise TunnelProtocolError("Runtime stop notice result identity differs")
        notified = bool(payload["notified"])
        if not notified:
            if not isinstance(payload["error_code"], str) or not payload["error_code"]:
                raise TunnelProtocolError(
                    "Runtime stop notice failure error code is invalid"
                )
        else:
            if payload["error_code"] is not None:
                raise TunnelProtocolError(
                    "Runtime stop notice success contains an error"
                )
        if not pending.future.done():
            pending.future.set_result(notified)

    async def _handle_runtime_event(self, payload: dict[str, object]) -> None:
        """校验并投递 Agent 主动上报的 runtime 事件，随后回传处理结果。

        事件类型限 activity、action 与 volume_usage；除 volume_usage 外都要求
        与当前绑定完全一致。deadline 限定在 30 秒内，业务处理超时即回传超时错误码。

        Args:
            payload: 已解析的事件载荷。

        Raises:
            TunnelProtocolError: 字段、身份、绑定版本、deadline 或用量数据非法，
                或编码后的响应超出单帧上限。
        """
        if (
            set(payload) != _RUNTIME_EVENT_FIELDS
            or payload["schema_version"] != 1
            or payload["host_id"] != self.host_id
            or payload["host_instance_id"] != self.host_instance_id
            or payload["event_type"] not in {"activity", "action", "volume_usage"}
        ):
            raise TunnelProtocolError("Runtime event fields are invalid")
        try:
            workspace_id = str(uuid.UUID(payload["workspace_id"]))
            lease_id = str(uuid.UUID(payload["lease_id"]))
            nonce = str(uuid.UUID(payload["nonce"]))
        except (AttributeError, TypeError, ValueError) as error:
            raise TunnelProtocolError("Runtime event identity is invalid") from error
        binding = self._bindings.route_binding(workspace_id)
        deadline = payload["deadline"]
        fencing_epoch = payload["fencing_epoch"]
        placement_version = payload["placement_version"]
        now = self._clock_milliseconds()
        # 让控制隧道日志可用于排障，但不记录事件取值：UUID 畸形、fence 组合过期
        # 与时钟窗口不符需要三种不同的运维处置。这些消息仍刻意不含取值，因为这里
        # 是已认证的传输边界，日志不得变成标识符 dump。
        if (
            workspace_id != payload["workspace_id"]
            or lease_id != payload["lease_id"]
            or nonce != payload["nonce"]
        ):
            raise TunnelProtocolError("Runtime event identity is noncanonical")
        if (
            isinstance(fencing_epoch, bool)
            or not isinstance(fencing_epoch, int)
            or fencing_epoch < 1
            or isinstance(placement_version, bool)
            or not isinstance(placement_version, int)
            or placement_version < 1
        ):
            raise TunnelProtocolError("Runtime event binding version is invalid")
        if (
            isinstance(deadline, bool)
            or not isinstance(deadline, int)
            or not now <= deadline <= now + 30_000
        ):
            raise TunnelProtocolError("Runtime event deadline is stale")
        if payload["event_type"] != "volume_usage" and (
            binding is None
            or binding.lease_id != lease_id
            or binding.fencing_epoch != fencing_epoch
            or binding.placement_version != placement_version
        ):
            raise TunnelProtocolError("Runtime event binding is stale")
        if payload["event_type"] == "volume_usage":
            usage = payload["payload"]
            if not isinstance(usage, Mapping) or set(usage) != {
                "logical_bytes_used",
                "physical_bytes_used",
                "inodes_used",
                "generation",
                "measured_at",
            }:
                raise TunnelProtocolError("Runtime volume usage event is invalid")
            for field in (
                "logical_bytes_used",
                "physical_bytes_used",
                "inodes_used",
                "generation",
                "measured_at",
            ):
                item = usage[field]
                minimum = 0 if field.endswith("bytes_used") else 1
                if (
                    isinstance(item, bool)
                    or not isinstance(item, int)
                    or item < minimum
                ):
                    raise TunnelProtocolError("Runtime volume usage event is invalid")
            try:
                self._metrics.volume_usage_observed(
                    host_id=self.host_id,
                    workspace_id=workspace_id,
                    generation=usage["generation"],
                    logical_bytes=usage["logical_bytes_used"],
                    physical_bytes=usage["physical_bytes_used"],
                    inodes=usage["inodes_used"],
                    measured_at=usage["measured_at"],
                )
            except (TypeError, ValueError) as error:
                raise TunnelProtocolError(
                    "Runtime volume usage event is invalid"
                ) from error
        event = {
            # Gateway 到 Panel 的边界与宿主无关，跨边界前把工作区身份换成通用
            # 资源标识。
            "resource_id": workspace_id,
            "lease_id": lease_id,
            "fencing_epoch": fencing_epoch,
            "placement_version": placement_version,
            "event_type": payload["event_type"],
            "nonce": nonce,
            "deadline": deadline,
            "payload": payload["payload"],
        }
        if payload["event_type"] == "volume_usage":
            event["host_id"] = self.host_id
            event["host_instance_id"] = self.host_instance_id
        ok = False
        data = None
        error_code = "runtime_event_handler_unavailable"
        if self._runtime_event_handler is not None:
            try:
                data = await asyncio.wait_for(
                    self._runtime_event_handler(event),
                    timeout=max(0.001, (deadline - now) / 1000),
                )
                # 在把响应交给共享多路复用器之前，先确认 JSON 可序列化且未超出
                # 隧道帧上限。
                json.dumps(data, ensure_ascii=False)
                ok = True
                error_code = None
            except asyncio.TimeoutError:
                error_code = "runtime_event_timeout"
            except PanelRuntimeEventRejected as error:
                error_code = f"runtime_event_{error.error_code}"
            except Exception:
                error_code = "runtime_event_rejected"
        response = {
            "schema_version": 1,
            "type": "runtime_event_result",
            "host_id": self.host_id,
            "host_instance_id": self.host_instance_id,
            "workspace_id": workspace_id,
            "lease_id": lease_id,
            "fencing_epoch": fencing_epoch,
            "placement_version": placement_version,
            "event_type": payload["event_type"],
            "nonce": nonce,
            "ok": ok,
            "data": data if ok else None,
            "error_code": error_code,
        }
        encoded = json.dumps(
            response,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(encoded) > self._frame_bytes:
            raise TunnelProtocolError("Runtime event result exceeds frame limit")
        await self._multiplexer.send_control(encoded)

    async def _remove_binding(self, workspace_id: str, *, fencing_epoch: int) -> None:
        """移除工作区绑定与 runtime ID，并关闭其本地回环桥接。

        Args:
            workspace_id: 工作区 ID。
            fencing_epoch: 移除时的 fence 序号。
        """
        self._bindings.unregister(workspace_id, fencing_epoch=fencing_epoch)
        self._runtime_ids.pop(workspace_id, None)
        async with self._bridge_lock:
            bridge = self._bridges.pop(workspace_id, None)
        if bridge is not None:
            await self._close_bridge(bridge)

    async def _close_bridge(self, bridge: _LoopbackBridge) -> None:
        """先终止当前工作区的客户端连接，再等待监听器与转发任务退出。

        Args:
            bridge: 待关闭的回环桥接。
        """

        bridge.closed = True
        bridge.server.close()
        for writer in tuple(bridge.clients):
            writer.transport.abort()
        tasks = tuple(bridge.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await bridge.server.wait_closed()

    async def serve(self) -> None:
        """启动心跳任务并驱动隧道多路复用器，退出时清理心跳与待处理 PING。"""
        if self._keepalive_task is None:
            self._keepalive_task = asyncio.create_task(self._keepalive())
        try:
            await self._multiplexer.serve()
        finally:
            task = self._keepalive_task
            self._keepalive_task = None
            if task is not None and task is not asyncio.current_task():
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            pending = tuple(self._pending_pings.values())
            self._pending_pings.clear()
            for _started_at, future in pending:
                if not future.done():
                    future.cancel()

    async def _keepalive(self) -> None:
        """按固定间隔发送 PING 探活；连续多轮无响应才关闭隧道。

        单轮超时只累加计数并记入有界的过期 token 窗口，达到上限后主动关闭
        多路复用器以触发上层重连。
        """
        while not self._closed:
            await asyncio.sleep(self._keepalive_interval)
            if self._closed:
                return
            token = secrets.token_bytes(16)
            started_at = float(self._monotonic())
            future = asyncio.get_running_loop().create_future()
            self._pending_pings[token] = (started_at, future)
            try:
                await self._multiplexer.send_ping(token)
                await asyncio.wait_for(future, timeout=self._keepalive_timeout)
            except asyncio.TimeoutError:
                self._metrics.observe_tunnel_rtt(
                    host_id=self.host_id,
                    result="error",
                    error_type="timeout",
                    seconds=max(0.0, float(self._monotonic()) - started_at),
                )
                self._keepalive_missed += 1
                if self._keepalive_missed < self._KEEPALIVE_MAX_MISSED:
                    # 单轮无响应可能只是事件循环繁忙或瞬时抖动，继续探测。
                    # 该 token 的 PONG 仍可能在稍后到达；把它记入有界的
                    # “已过期”窗口，避免迟到响应被当成协议错误断开隧道。
                    self._remember_expired_ping(token)
                    continue
                await self._multiplexer.close()
                return
            except (ConnectionError, TunnelProtocolError):
                self._metrics.observe_tunnel_rtt(
                    host_id=self.host_id,
                    result="error",
                    error_type="protocol",
                    seconds=max(0.0, float(self._monotonic()) - started_at),
                )
                return
            else:
                self._keepalive_missed = 0
            finally:
                self._pending_pings.pop(token, None)

    def _remember_expired_ping(self, token: bytes) -> None:
        """记录已被判超时的 PING token，允许其 PONG 迟到而不算协议错误。

        Args:
            token: 已判超时的 PING token。
        """
        self._expired_ping_tokens.append(token)
        overflow = len(self._expired_ping_tokens) - self._EXPIRED_PING_LIMIT
        if overflow > 0:
            del self._expired_ping_tokens[:overflow]

    async def _handle_pong(self, token: bytes) -> None:
        """处理 PONG：记录 RTT 并唤醒对应的探活等待者。

        Args:
            token: PONG 携带的 token。

        Raises:
            TunnelProtocolError: token 既无在途 PING 也不在已过期窗口内。
        """
        pending = self._pending_pings.get(token)
        if pending is None:
            if token in self._expired_ping_tokens:
                # 该 PING 已按超时处理过，这一轮的 RTT 无法有意义地度量；
                # 丢弃即可，不得升级为协议错误。
                return
            raise TunnelProtocolError("tunnel PONG has no matching PING")
        started_at, future = pending
        self._metrics.observe_tunnel_rtt(
            host_id=self.host_id,
            result="success",
            error_type="none",
            seconds=max(0.0, float(self._monotonic()) - started_at),
        )
        if not future.done():
            future.set_result(None)

    async def resolve(self, route: GatewayRoute) -> ResolvedUpstream:
        """为路由准备本地回环上游；绑定变化时重建桥接监听器。

        同一绑定复用已有监听器，绑定变化则先关闭旧桥接再在 127.0.0.1 随机端口
        重新监听，返回该回环地址供反向代理转发。

        Args:
            route: 待解析的网关路由。

        Returns:
            指向本地回环监听器的上游地址。

        Raises:
            TunnelUpstreamUnavailable: 隧道已关闭，或路由与绑定不一致。
        """
        if self._closed:
            raise TunnelUpstreamUnavailable("Host tunnel is closed")
        async with self._bridge_lock:
            if self._closed:
                raise TunnelUpstreamUnavailable("Host tunnel is closed")
            binding = self._bindings.resolve(route)
            current = self._bridges.get(route.workspace_id)
            if current is not None and current.binding == binding:
                return current.upstream
            if current is not None:
                await self._close_bridge(current)
            server = await asyncio.start_server(
                lambda reader, writer: self._accept_local(bridge, reader, writer),
                "127.0.0.1",
                0,
                limit=self._frame_bytes * 2,
                start_serving=False,
            )
            port = server.sockets[0].getsockname()[1]
            upstream = ResolvedUpstream(origin=f"http://127.0.0.1:{port}")
            bridge = _LoopbackBridge(
                binding=binding,
                server=server,
                upstream=upstream,
            )
            self._bridges[route.workspace_id] = bridge
            await server.start_serving()
            return upstream

    async def _accept_local(
        self,
        bridge: _LoopbackBridge,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """转发单个本地客户端连接，并在取消或有界超时内释放隧道流资源。

        Args:
            bridge: 该连接所属的回环桥接。
            reader: 客户端读取流。
            writer: 客户端写入流。
        """

        if bridge.closed:
            writer.transport.abort()
            return
        task = asyncio.current_task()
        if task is None:
            writer.transport.abort()
            return
        bridge.clients.add(writer)
        bridge.tasks.add(task)
        binding = bridge.binding
        stream_id = f"stream-{secrets.token_hex(16)}"
        command = TunnelStreamOpen(
            schema_version=1,
            protocol="workspace-runtime-tunnel.v1",
            stream_id=stream_id,
            host_id=binding.host_id,
            host_instance_id=binding.host_instance_id,
            workspace_id=binding.workspace_id,
            lease_id=binding.lease_id,
            fencing_epoch=binding.fencing_epoch,
            placement_version=binding.placement_version,
            container_port=binding.container_port,
            plane="data",
            initial_window_bytes=self._initial_window_bytes,
        )
        self._dispatcher.attach(stream_id, writer)
        try:
            await self._multiplexer.open_stream(command)
            while payload := await reader.read(self._frame_bytes):
                await self._multiplexer.send_data(stream_id, payload)
        except (ConnectionError, asyncio.IncompleteReadError, TunnelProtocolError):
            pass
        finally:
            self._dispatcher.detach(stream_id)
            writer.close()
            try:
                await asyncio.wait_for(
                    writer.wait_closed(),
                    timeout=_LOCAL_BRIDGE_CLOSE_TIMEOUT_SECONDS,
                )
            except (asyncio.TimeoutError, ConnectionError):
                writer.transport.abort()
            finally:
                try:
                    await asyncio.wait_for(
                        self._multiplexer.close_stream(stream_id),
                        timeout=_LOCAL_BRIDGE_CLOSE_TIMEOUT_SECONDS,
                    )
                except (asyncio.TimeoutError, ConnectionError, TunnelProtocolError):
                    pass
                finally:
                    bridge.clients.discard(writer)
                    bridge.tasks.discard(task)

    async def close(self) -> None:
        """共享主机清理任务，调用者取消后仍可等待同一次资源回收。"""
        if self._close_task is None:
            self._closed = True
            self._close_task = asyncio.create_task(self._close_connection())
        current = asyncio.current_task()
        if current is self._close_task or current is self._keepalive_task:
            return
        await asyncio.shield(self._close_task)

    async def _close_connection(self) -> None:
        """回收心跳、控制请求、工作区桥接及主机传输。"""
        keepalive = self._keepalive_task
        if keepalive is not None and keepalive is not asyncio.current_task():
            if not keepalive.done():
                keepalive.cancel()
            await asyncio.gather(keepalive, return_exceptions=True)
        self._keepalive_task = None
        image_pending = tuple(self._pending_image_preparations.values())
        self._pending_image_preparations.clear()
        self._expired_image_preparations.clear()
        for _, future in image_pending:
            if not future.done():
                future.set_exception(TunnelUpstreamUnavailable("Host tunnel closed during image preparation"))
        pending = tuple(self._pending_controls.items())
        self._pending_controls.clear()
        abandoned = frozenset(self._abandoned_start_requests)
        self._abandoned_start_requests.clear()
        for request_id, item in pending:
            if not item.future.done():
                if request_id in abandoned:
                    item.future.cancel()
                else:
                    item.future.set_exception(
                        TunnelUpstreamUnavailable(
                            "Host tunnel closed during Runtime control"
                        )
                    )
        async with self._bridge_lock:
            bridges = tuple(self._bridges.values())
            self._bridges.clear()
        for bridge in bridges:
            bridge.closed = True
            bridge.server.close()
        await asyncio.gather(
            *(self._close_bridge(bridge) for bridge in bridges),
            return_exceptions=True,
        )
        await self._multiplexer.close()
        await self._dispatcher.close()


class GatewayTunnelUpstreamResolver:
    """按宿主 ID 路由上游请求，并在断连时保留可复用的绑定快照。"""

    def __init__(self) -> None:
        """建立空的连接表与重连绑定快照表，并初始化串行化锁。"""
        self._connections: dict[str, GatewayHostTunnelConnection] = {}
        self._reconnect_bindings: dict[
            tuple[str, str], tuple[RuntimeRouteBinding, ...]
        ] = {}
        self._lock = asyncio.Lock()

    async def attach(self, connection: GatewayHostTunnelConnection) -> None:
        """登记宿主隧道连接；同宿主已有其他连接时先关闭旧连接。

        Args:
            connection: 新建立的宿主隧道连接。
        """
        async with self._lock:
            current = self._connections.get(connection.host_id)
            if current is not None and current is not connection:
                await current.close()
            self._connections[connection.host_id] = connection

    async def detach(
        self,
        host_id: str,
        host_instance_id: str,
        *,
        expected_connection: GatewayHostTunnelConnection | None = None,
    ) -> None:
        """摘除宿主隧道连接并把其绑定快照留给重连复用。

        Args:
            host_id: 宿主 ID。
            host_instance_id: 宿主实例 ID。
            expected_connection: 期望被摘除的连接对象；不符时静默返回，避免旧连接
                摘掉更新隧道的快照。

        Raises:
            TunnelUpstreamUnavailable: 当前连接的宿主实例 ID 不一致。
        """
        async with self._lock:
            current = self._connections.get(host_id)
            if current is None:
                return
            if current.host_instance_id != host_instance_id:
                raise TunnelUpstreamUnavailable("Host tunnel instance differs")
            if expected_connection is not None and current is not expected_connection:
                # 同一宿主上更新的已认证连接可能已替换掉这条旧连接，而旧连接此时
                # 才收尾完成。它不得摘除新隧道及其重连快照。
                return
            self._connections.pop(host_id, None)
            self._reconnect_bindings[(host_id, host_instance_id)] = (
                current.bindings_snapshot()
            )
        await current.close()

    async def quarantine_host_instance(
        self,
        *,
        host_id: str,
        host_instance_id: str,
    ) -> None:
        """隔离指定宿主实例：摘除连接并丢弃其重连快照，使旧绑定不被复用。

        Args:
            host_id: 宿主 ID。
            host_instance_id: 宿主实例 ID。

        Raises:
            TunnelUpstreamUnavailable: 当前连接的宿主实例 ID 不一致。
        """
        async with self._lock:
            current = self._connections.get(host_id)
            if current is None:
                self._reconnect_bindings.pop((host_id, host_instance_id), None)
                return
            if current.host_instance_id != host_instance_id:
                raise TunnelUpstreamUnavailable("Host tunnel instance differs")
            self._connections.pop(host_id, None)
            self._reconnect_bindings.pop((host_id, host_instance_id), None)
        await current.close()

    async def reconcile_reconnect_bindings(
        self,
        *,
        host_id: str,
        host_instance_id: str,
        bindings: tuple[RuntimeRouteBinding, ...],
    ) -> tuple[RuntimeRouteBinding, ...]:
        """用断连时的绑定快照筛选调用方提交的候选绑定，只保留完全一致的项。

        Args:
            host_id: 宿主 ID。
            host_instance_id: 宿主实例 ID。
            bindings: 调用方从持久化路由注册表读出的候选绑定。

        Returns:
            通过校验、可按工作区 ID 排序返回的绑定元组。

        Raises:
            TypeError: 候选集合不是元组，或元素不是路由绑定。
        """
        if not isinstance(bindings, tuple) or any(
            not isinstance(item, RuntimeRouteBinding) for item in bindings
        ):
            raise TypeError("Runtime reconnect bindings are invalid")
        async with self._lock:
            expected = self._reconnect_bindings.pop(
                (host_id, host_instance_id),
                None,
            )
            if expected is None:
                current = self._connections.get(host_id)
                if current is not None and current.host_instance_id == host_instance_id:
                    expected = current.bindings_snapshot()
        if expected is None:
            # 新的 Gateway 进程没有内存中的断连快照。调用方仍会把这些候选与持久化
            # 路由注册表核对后再登记到隧道上。
            return tuple(sorted(bindings, key=lambda item: item.workspace_id))
        expected_by_workspace = {item.workspace_id: item for item in expected}
        accepted = tuple(
            item
            for item in bindings
            if expected_by_workspace.get(item.workspace_id) == item
        )
        return tuple(sorted(accepted, key=lambda item: item.workspace_id))

    async def resolve(self, route: GatewayRoute) -> ResolvedUpstream:
        """按路由找到宿主隧道并解析其上游地址。

        Args:
            route: 待解析的网关路由。

        Returns:
            指向该宿主工作区的上游地址。

        Raises:
            TunnelUpstreamUnavailable: 宿主隧道缺失或宿主实例 ID 不符。
        """
        async with self._lock:
            connection = self._connections.get(route.host_id)
        if connection is None or connection.host_instance_id != route.host_instance_id:
            raise TunnelUpstreamUnavailable("Host tunnel is unavailable")
        return await connection.resolve(route)

    async def prepare_image(self, request: RuntimeImagePrepareRequest) -> dict[str, object]:
        """把镜像预热请求转发到对应宿主的隧道连接。

        Args:
            request: 镜像预热请求。

        Returns:
            Agent 回传的缓存状态字典。

        Raises:
            TunnelUpstreamUnavailable: 宿主隧道缺失或宿主实例 ID 不符。
        """
        async with self._lock:
            connection = self._connections.get(request.host_id)
        if connection is None or connection.host_instance_id != request.host_instance_id:
            raise TunnelUpstreamUnavailable("Host image preparation tunnel unavailable")
        return await connection.prepare_image(request)

    async def start_runtime(
        self,
        *,
        host_id: str,
        host_instance_id: str,
        command,
        secret_values: Mapping[str, bytes] | None = None,
    ) -> dict[str, str]:
        """把 runtime 启动命令转发到对应宿主的隧道连接。

        Args:
            host_id: 宿主 ID。
            host_instance_id: 宿主实例 ID。
            command: 启动命令。
            secret_values: 按引用注入的敏感值映射。

        Returns:
            含 ``startup_mode`` 的结果字典。

        Raises:
            TunnelUpstreamUnavailable: 宿主隧道缺失或宿主实例 ID 不符。
        """
        async with self._lock:
            connection = self._connections.get(host_id)
        if connection is None or connection.host_instance_id != host_instance_id:
            raise TunnelUpstreamUnavailable("Host tunnel is unavailable")
        return await connection.start_runtime(
            command,
            secret_values=secret_values,
        )

    async def stop_runtime(
        self, *, host_id: str, host_instance_id: str, command
    ) -> None:
        """把 runtime 停止命令转发到对应宿主的隧道连接。

        Args:
            host_id: 宿主 ID。
            host_instance_id: 宿主实例 ID。
            command: 停止命令。

        Raises:
            TunnelUpstreamUnavailable: 宿主隧道缺失或宿主实例 ID 不符。
        """
        async with self._lock:
            connection = self._connections.get(host_id)
        if connection is None or connection.host_instance_id != host_instance_id:
            raise TunnelUpstreamUnavailable("Host tunnel is unavailable")
        return await connection.stop_runtime(command)

    async def notify_stop_imminent(
        self, *, host_id: str, host_instance_id: str, command
    ) -> bool:
        """把停止预警命令转发到对应宿主的隧道连接。

        Args:
            host_id: 宿主 ID。
            host_instance_id: 宿主实例 ID。
            command: 停止预警命令。

        Returns:
            扩展端是否收到预警。

        Raises:
            TunnelUpstreamUnavailable: 宿主隧道缺失或宿主实例 ID 不符。
        """
        async with self._lock:
            connection = self._connections.get(host_id)
        if connection is None or connection.host_instance_id != host_instance_id:
            raise TunnelUpstreamUnavailable("Host tunnel is unavailable")
        return await connection.notify_stop_imminent(command)

    async def renew_runtime(
        self,
        *,
        host_id: str,
        host_instance_id: str,
        binding,
        expires_at: float,
    ) -> None:
        """把租约续期命令转发到对应宿主的隧道连接。

        Args:
            host_id: 宿主 ID。
            host_instance_id: 宿主实例 ID。
            binding: 待续期的路由绑定。
            expires_at: 新的到期时间戳（秒）。

        Raises:
            TunnelUpstreamUnavailable: 宿主隧道缺失或宿主实例 ID 不符。
        """
        async with self._lock:
            connection = self._connections.get(host_id)
        if connection is None or connection.host_instance_id != host_instance_id:
            raise TunnelUpstreamUnavailable("Host tunnel is unavailable")
        await connection.renew_runtime(binding, expires_at=expires_at)

    async def volume_operation(
        self,
        *,
        host_id: str,
        host_instance_id: str,
        operation: str,
        command,
    ) -> dict[str, object]:
        """把卷操作命令转发到对应宿主的隧道连接。

        Args:
            host_id: 宿主 ID。
            host_instance_id: 宿主实例 ID。
            operation: 卷操作名。
            command: 与操作匹配的命令对象。

        Returns:
            Agent 回传的结果字典。

        Raises:
            TunnelUpstreamUnavailable: 宿主隧道缺失或宿主实例 ID 不符。
        """
        async with self._lock:
            connection = self._connections.get(host_id)
        if connection is None or connection.host_instance_id != host_instance_id:
            raise TunnelUpstreamUnavailable("Host tunnel is unavailable")
        return await connection.volume_operation(operation, command)

    async def ensure_runtime_absent(
        self,
        *,
        host_id: str,
        host_instance_id: str,
        command,
    ) -> dict[str, object]:
        """把缺席确认命令转发到对应宿主的隧道连接。

        Args:
            host_id: 宿主 ID。
            host_instance_id: 宿主实例 ID。
            command: 缺席确认命令。

        Returns:
            含 ``absent`` 与 fence 信息的确认结果。

        Raises:
            TunnelUpstreamUnavailable: 宿主隧道缺失或宿主实例 ID 不符。
        """
        async with self._lock:
            connection = self._connections.get(host_id)
        if connection is None or connection.host_instance_id != host_instance_id:
            raise TunnelUpstreamUnavailable("Host tunnel is unavailable")
        return await connection.ensure_runtime_absent(command)

    async def close(self) -> None:
        """关闭全部宿主隧道连接并清空重连快照，忽略单个连接的错误。"""
        async with self._lock:
            connections = tuple(self._connections.values())
            self._connections.clear()
            self._reconnect_bindings.clear()
        await asyncio.gather(
            *(connection.close() for connection in connections),
            return_exceptions=True,
        )
