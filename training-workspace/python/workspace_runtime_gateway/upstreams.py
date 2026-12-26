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
    pass


class RuntimeStopSaveBlocked(TunnelUpstreamUnavailable):
    pass


class RuntimeStartFailed(TunnelUpstreamUnavailable):
    """Agent rejected a start after returning bounded rollback observations."""

    pass


def _stop_control_timeout_seconds(command) -> float:
    """Budget both IDE save and container graceful-stop phases.

    A user-requested stop first permits the Runtime IPC save handshake for up
    to ``grace_seconds`` and then asks Docker to stop the Runtime with the
    same grace.  The Gateway must not time out at the first phase boundary
    while the Agent is still performing the second legitimate phase.
    """

    grace_seconds = command.grace_seconds
    if isinstance(grace_seconds, bool) or not isinstance(grace_seconds, int):
        raise TypeError("runtime stop grace period is invalid")
    return float(max(30, grace_seconds * 2 + 15))


class GatewayTunnelBindingRegistry:
    def __init__(
        self, *, host_id: str, host_instance_id: str, transport: str = "reverse_tunnel"
    ) -> None:
        if transport not in {"direct", "reverse_tunnel"}:
            raise ValueError("Host tunnel transport is invalid")
        self.host_id = host_id
        self.host_instance_id = host_instance_id
        self.transport = transport
        self._bindings: dict[str, RuntimeRouteBinding] = {}

    def register(self, binding: RuntimeRouteBinding) -> None:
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
        current = self._bindings.get(workspace_id)
        if current is None:
            return
        if fencing_epoch < current.fencing_epoch:
            raise TunnelUpstreamUnavailable("Runtime binding removal is stale")
        self._bindings.pop(workspace_id, None)

    def route_binding(self, workspace_id: str) -> RuntimeRouteBinding | None:
        return self._bindings.get(workspace_id)

    def snapshot(self) -> tuple[RuntimeRouteBinding, ...]:
        return tuple(
            sorted(self._bindings.values(), key=lambda item: item.workspace_id)
        )

    def resolve(self, route: GatewayRoute) -> RuntimeRouteBinding:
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
    def __init__(self, *, maximum_pending_bytes: int) -> None:
        self._writers: dict[str, asyncio.StreamWriter] = {}
        self._maximum_pending = maximum_pending_bytes

    def attach(self, stream_id: str, writer: asyncio.StreamWriter) -> None:
        if stream_id in self._writers:
            raise TunnelProtocolError("Gateway tunnel stream is already attached")
        writer.transport.set_write_buffer_limits(high=self._maximum_pending)
        self._writers[stream_id] = writer

    async def on_data(self, command: TunnelStreamOpen, payload: bytes) -> None:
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
        writer = self._writers.pop(command.stream_id, None)
        if writer is None:
            return
        writer.close()
        await writer.wait_closed()

    def detach(self, stream_id: str) -> None:
        self._writers.pop(stream_id, None)

    async def close(self) -> None:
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
    operation: str
    command: object
    binding: RuntimeRouteBinding | None
    future: asyncio.Future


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

_AGENT_STARTUP_PHASES = frozenset(
    {"volume_mount", "volume_scan", "container", "extension"}
)
_AGENT_CACHE_KINDS = frozenset({"image", "volume", "git_mirror"})
_REQUIRED_CACHE_KINDS = frozenset({"image", "volume"})
_AGENT_CACHE_RESULTS = frozenset({"hit", "miss", "unknown"})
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


_AGENT_ERROR_TYPES = frozenset(
    {"admission", "upstream", "timeout", "disconnected", "internal"}
)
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
        self._bindings.register(binding)

    def bindings_snapshot(self) -> tuple[RuntimeRouteBinding, ...]:
        return self._bindings.snapshot()

    async def prepare_image(self, request: RuntimeImagePrepareRequest) -> dict[str, object]:
        if (not self._image_preparation_supported or self._closed or request.host_id != self.host_id or request.host_instance_id != self.host_instance_id
                or request.request_id in self._pending_image_preparations or request.request_id in self._expired_image_preparations
                or len(self._pending_image_preparations) >= 16):
            raise TunnelUpstreamUnavailable("Host image preparation is unavailable")
        future = asyncio.get_running_loop().create_future()
        self._pending_image_preparations[request.request_id] = (request, future)
        try:
            # Agents return immediate cache status; the bounded pull itself runs
            # outside the control tunnel's sequential command handler.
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
        """向 Agent 推送 runtime_stop_notice 并等待结果。

        :param command: ``RuntimeStopNoticeCommand`` 实例。
        :param timeout_seconds: 等待 Agent 回应的秒数。
        :returns: 扩展端是否收到预警。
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
        self._abandoned_start_requests.discard(request_id)
        pending = self._pending_controls.pop(request_id, None)
        if pending is not None and not pending.future.done():
            pending.future.cancel()

    def _handle_volume_result(self, payload: dict[str, object]) -> None:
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
        """处理 Agent 回传的 runtime_stop_notice_result。"""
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
        # Keep the control-tunnel log actionable without logging event values:
        # a malformed UUID, stale fencing tuple, and a clock-window mismatch
        # require different operational remediation.  The individual messages
        # are still deliberately value-free because this is an authenticated
        # transport boundary and its logs must not become an identifier dump.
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
            # The Gateway-to-Panel boundary is host-generic. Translate the
            # plugin's internal workspace identity before crossing it.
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
                # Check JSON serializability and the tunnel frame bound before the
                # response is handed to the shared multiplexer.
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
        self._bindings.unregister(workspace_id, fencing_epoch=fencing_epoch)
        self._runtime_ids.pop(workspace_id, None)
        async with self._bridge_lock:
            bridge = self._bridges.pop(workspace_id, None)
        if bridge is not None:
            await self._close_bridge(bridge)

    async def _close_bridge(self, bridge: _LoopbackBridge) -> None:
        """先终止当前工作区客户端，再等待监听器与转发任务退出。"""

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
        """记录已被判超时的 PING token，允许其 PONG 迟到而不算协议错误。"""
        self._expired_ping_tokens.append(token)
        overflow = len(self._expired_ping_tokens) - self._EXPIRED_PING_LIMIT
        if overflow > 0:
            del self._expired_ping_tokens[:overflow]

    async def _handle_pong(self, token: bytes) -> None:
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
        """转发工作区客户端，并在取消时有界释放隧道流。"""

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
    def __init__(self) -> None:
        self._connections: dict[str, GatewayHostTunnelConnection] = {}
        self._reconnect_bindings: dict[
            tuple[str, str], tuple[RuntimeRouteBinding, ...]
        ] = {}
        self._lock = asyncio.Lock()

    async def attach(self, connection: GatewayHostTunnelConnection) -> None:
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
        async with self._lock:
            current = self._connections.get(host_id)
            if current is None:
                return
            if current.host_instance_id != host_instance_id:
                raise TunnelUpstreamUnavailable("Host tunnel instance differs")
            if expected_connection is not None and current is not expected_connection:
                # An old connection can finish after a newer authenticated
                # connection for the same Host has replaced it.  It must not
                # remove the newer tunnel or its reconnect snapshot.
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
            # A new Gateway process has no in-memory disconnect snapshot.  The
            # caller still reconciles these candidates against the persistent
            # route registry before registering them on the tunnel.
            return tuple(sorted(bindings, key=lambda item: item.workspace_id))
        expected_by_workspace = {item.workspace_id: item for item in expected}
        accepted = tuple(
            item
            for item in bindings
            if expected_by_workspace.get(item.workspace_id) == item
        )
        return tuple(sorted(accepted, key=lambda item: item.workspace_id))

    async def resolve(self, route: GatewayRoute) -> ResolvedUpstream:
        async with self._lock:
            connection = self._connections.get(route.host_id)
        if connection is None or connection.host_instance_id != route.host_instance_id:
            raise TunnelUpstreamUnavailable("Host tunnel is unavailable")
        return await connection.resolve(route)

    async def prepare_image(self, request: RuntimeImagePrepareRequest) -> dict[str, object]:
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
        async with self._lock:
            connection = self._connections.get(host_id)
        if connection is None or connection.host_instance_id != host_instance_id:
            raise TunnelUpstreamUnavailable("Host tunnel is unavailable")
        return await connection.stop_runtime(command)

    async def notify_stop_imminent(
        self, *, host_id: str, host_instance_id: str, command
    ) -> bool:
        """通过隧道向 Agent 推送 stop_notice 命令。

        :param host_id: 宿主 ID。
        :param host_instance_id: 宿主实例 ID。
        :param command: ``RuntimeStopNoticeCommand`` 实例。
        :returns: 扩展端是否收到预警。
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
        async with self._lock:
            connection = self._connections.get(host_id)
        if connection is None or connection.host_instance_id != host_instance_id:
            raise TunnelUpstreamUnavailable("Host tunnel is unavailable")
        return await connection.ensure_runtime_absent(command)

    async def close(self) -> None:
        async with self._lock:
            connections = tuple(self._connections.values())
            self._connections.clear()
            self._reconnect_bindings.clear()
        await asyncio.gather(
            *(connection.close() for connection in connections),
            return_exceptions=True,
        )
