"""Gateway 的准入、速率、带宽与待写字节配额。

三层配额互相独立又彼此约束：连接数（工作区/用户/宿主）、新建速率（令牌窗口）、
带宽（分层令牌桶）与待写字节（公平排队）。所有策略在构造期即校验层级关系，运行期
只做有界计数，不阻塞事件循环。
"""
from __future__ import annotations

import asyncio
import math
import re
import time
import uuid
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass


class AdmissionRejected(RuntimeError):
    """连接准入被拒绝时抛出的错误，附带稳定错误码与建议重试秒数。"""

    def __init__(self, code: str, *, retry_after: int) -> None:
        """以错误码与建议重试间隔构造异常。

        Args:
            code: 稳定的拒绝原因码。
            retry_after: 建议的重试等待秒数。
        """
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


class PayloadLimitExceeded(ValueError):
    """载荷尺寸超过配置上限时抛出的错误。"""

    pass


class PendingQueueFull(RuntimeError):
    """工作区待写排队已满时抛出的错误。"""

    def __init__(self, *, retry_after: int) -> None:
        """以建议重试间隔构造异常。

        Args:
            retry_after: 建议的重试等待秒数。
        """
        super().__init__("workspace pending-byte queue is full")
        self.retry_after = retry_after


def _positive_integer(value: object, *, field: str, maximum: int) -> int:
    """校验取值是落在 1 到 maximum 之间的真整数。

    Args:
        value: 待校验取值。
        field: 用于错误消息的字段名。
        maximum: 允许的最大值。

    Returns:
        原样返回的整数。

    Raises:
        ValueError: 取值是 bool、非整数或越界。
    """
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < 1
        or value > maximum
    ):
        raise ValueError(f"{field} is outside the allowed range")
    return value


@dataclass(frozen=True)
class PlaneLimitPolicy:
    """单个平面（data 或 control）的配额策略。

    构造期即校验层级关系：工作区与用户的连接数不得超过宿主，HTTP 请求预算必须按
    工作区 ≤ 用户 ≤ 宿主 有序，待写配额与突发配额也必须互相覆盖。
    """

    # 单工作区并发连接上限。
    workspace_connections: int
    # 单用户并发连接上限。
    user_connections: int
    # 单宿主并发连接上限。
    host_connections: int
    # 新建速率窗口内允许的准入次数。
    new_connections: int
    # 新建速率窗口长度（秒）。
    new_connection_window_seconds: int
    # 被拒后建议的重试等待秒数。
    connection_retry_seconds: int
    # 单连接可占用的待写字节上限。
    connection_pending_bytes: int
    # 单工作区可占用的待写字节上限。
    workspace_pending_bytes: int
    # 单工作区允许的排队等待者上限。
    workspace_waiters: int
    # 入向速率上限（字节/秒）。
    ingress_bytes_per_second: int
    # 出向速率上限（字节/秒）。
    egress_bytes_per_second: int
    # 令牌桶突发容量（字节）。
    bandwidth_burst_bytes: int
    # 宿主级 HTTP 请求速率预算；None 表示沿用 new_connections。
    http_requests: int | None = None
    # 工作区级 HTTP 请求速率预算；None 表示沿用用户级预算。
    workspace_http_requests: int | None = None
    # 用户级 HTTP 请求速率预算；None 表示沿用宿主级预算。
    user_http_requests: int | None = None

    def __post_init__(self) -> None:
        """校验全部配额的区间与层级关系。

        Raises:
            ValueError: 任一配额越界，或 HTTP 预算、连接数、待写配额与突发配额的
                层级关系不成立。
        """
        for field, value in (
            ("workspace_connections", self.workspace_connections),
            ("user_connections", self.user_connections),
            ("host_connections", self.host_connections),
            ("new_connections", self.new_connections),
            (
                "new_connection_window_seconds",
                self.new_connection_window_seconds,
            ),
            ("connection_retry_seconds", self.connection_retry_seconds),
            ("workspace_waiters", self.workspace_waiters),
        ):
            _positive_integer(value, field=field, maximum=1_000_000)
        for field, value in (
            ("http_requests", self.http_requests),
            ("workspace_http_requests", self.workspace_http_requests),
            ("user_http_requests", self.user_http_requests),
        ):
            if value is not None:
                _positive_integer(value, field=field, maximum=1_000_000)
        http_budget = self.http_requests or self.new_connections
        user_http_budget = self.user_http_requests or http_budget
        workspace_http_budget = self.workspace_http_requests or user_http_budget
        if not workspace_http_budget <= user_http_budget <= http_budget:
            raise ValueError("HTTP request limits must be ordered by workspace, user and host")
        _positive_integer(
            self.ingress_bytes_per_second,
            field="ingress_bytes_per_second",
            maximum=16 * 1024**3,
        )
        _positive_integer(
            self.egress_bytes_per_second,
            field="egress_bytes_per_second",
            maximum=16 * 1024**3,
        )
        _positive_integer(
            self.bandwidth_burst_bytes,
            field="bandwidth_burst_bytes",
            maximum=1024**3,
        )
        _positive_integer(
            self.connection_pending_bytes,
            field="connection_pending_bytes",
            maximum=1024**3,
        )
        _positive_integer(
            self.workspace_pending_bytes,
            field="workspace_pending_bytes",
            maximum=16 * 1024**3,
        )
        if self.user_connections > self.host_connections:
            raise ValueError("user_connections cannot exceed host_connections")
        if self.workspace_connections > self.host_connections:
            raise ValueError("workspace_connections cannot exceed host_connections")
        if self.connection_pending_bytes > self.workspace_pending_bytes:
            raise ValueError(
                "workspace_pending_bytes must cover at least one connection reservation"
            )
        if self.bandwidth_burst_bytes > self.workspace_pending_bytes:
            raise ValueError("bandwidth_burst_bytes cannot exceed workspace_pending_bytes")


@dataclass(frozen=True)
class GatewayLimitPolicy:
    """Gateway 全局配额策略：两个平面的配额加各类载荷尺寸上限。"""

    # data 平面（业务流量）的配额。
    data: PlaneLimitPolicy
    # control 平面（控制隧道）的配额。
    control: PlaneLimitPolicy
    # 单个 HTTP 请求体的字节上限。
    http_request_bytes: int
    # 单个 HTTP 响应头的字节上限。
    http_response_header_bytes: int
    # 单个 WebSocket 帧的字节上限。
    websocket_frame_bytes: int
    # 单个流式分块的字节上限。
    stream_chunk_bytes: int

    def __post_init__(self) -> None:
        """校验两个平面策略的类型，以及各载荷尺寸上限与配额的关系。

        Raises:
            ValueError: 平面策略类型不符、尺寸上限越界，或流式分块超过某个平面的
                待写配额或突发配额。
        """
        if not isinstance(self.data, PlaneLimitPolicy) or not isinstance(
            self.control, PlaneLimitPolicy
        ):
            raise ValueError("data and control policies must be PlaneLimitPolicy values")
        _positive_integer(
            self.http_request_bytes, field="http_request_bytes", maximum=16 * 1024**3
        )
        _positive_integer(
            self.http_response_header_bytes,
            field="http_response_header_bytes",
            maximum=16 * 1024**2,
        )
        _positive_integer(
            self.websocket_frame_bytes,
            field="websocket_frame_bytes",
            maximum=256 * 1024**2,
        )
        _positive_integer(
            self.stream_chunk_bytes, field="stream_chunk_bytes", maximum=16 * 1024**2
        )
        if self.stream_chunk_bytes > min(
            self.data.connection_pending_bytes,
            self.control.connection_pending_bytes,
        ):
            raise ValueError("stream_chunk_bytes exceeds a connection pending-byte limit")
        if self.stream_chunk_bytes > min(
            self.data.bandwidth_burst_bytes,
            self.control.bandwidth_burst_bytes,
        ):
            raise ValueError("stream_chunk_bytes exceeds a bandwidth burst limit")

    def plane(self, name: str) -> PlaneLimitPolicy:
        """按名字取对应平面的配额策略。

        Args:
            name: 平面名，只允许 data 或 control。

        Returns:
            对应的配额策略。

        Raises:
            ValueError: 平面名不受支持。
        """
        if name == "data":
            return self.data
        if name == "control":
            return self.control
        raise ValueError("plane must be data or control")

    def check_http_request_size(self, size: int) -> None:
        """校验 HTTP 请求体尺寸。

        Args:
            size: 请求体字节数。

        Raises:
            PayloadLimitExceeded: 尺寸非法、为负或超限。
        """
        self._check_payload(size, maximum=self.http_request_bytes, label="HTTP request")

    def check_websocket_frame_size(self, size: int) -> None:
        """校验 WebSocket 帧尺寸。

        Args:
            size: 帧字节数。

        Raises:
            PayloadLimitExceeded: 尺寸非法、为负或超限。
        """
        self._check_payload(size, maximum=self.websocket_frame_bytes, label="WebSocket frame")

    def check_stream_chunk_size(self, size: int) -> None:
        """校验流式分块尺寸。

        Args:
            size: 分块字节数。

        Raises:
            PayloadLimitExceeded: 尺寸非法、为负或超限。
        """
        self._check_payload(size, maximum=self.stream_chunk_bytes, label="stream chunk")

    @staticmethod
    def _check_payload(size: int, *, maximum: int, label: str) -> None:
        """通用的载荷尺寸校验。

        Args:
            size: 待校验的字节数。
            maximum: 允许的上限。
            label: 用于错误消息的载荷名称。

        Raises:
            PayloadLimitExceeded: 尺寸是 bool、非整数、为负或超限。
        """
        if isinstance(size, bool) or not isinstance(size, int):
            raise PayloadLimitExceeded(f"{label} size is invalid")
        if size < 0:
            raise PayloadLimitExceeded(f"{label} size cannot be negative")
        if size > maximum:
            raise PayloadLimitExceeded(f"{label} exceeds the configured limit")


# 流 ID 的形态约束。
_STREAM_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


def _canonical_uuid(value: object, *, field: str) -> str:
    """校验取值是规范书写的 UUID 字符串。

    Args:
        value: 待校验取值。
        field: 用于错误消息的字段名。

    Returns:
        原样返回的 UUID 字符串。

    Raises:
        ValueError: 取值不是字符串、无法解析，或不是规范写法。
    """
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a UUID")
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError) as exc:
        raise ValueError(f"{field} must be a UUID") from exc
    if str(parsed) != value:
        raise ValueError(f"{field} must use canonical UUID form")
    return value


@dataclass(frozen=True)
class ConnectionIdentity:
    """一次准入所依据的连接身份四元组。"""

    workspace_id: str
    user_id: int
    host_id: str
    # 流 ID，用于把工作区内的排队按流轮流调度。
    stream_id: str

    def __post_init__(self) -> None:
        """校验身份各字段的形态。

        Raises:
            ValueError: 工作区或宿主 ID 不是规范 UUID、用户 ID 越界，或流 ID 形态非法。
        """
        _canonical_uuid(self.workspace_id, field="workspace_id")
        _canonical_uuid(self.host_id, field="host_id")
        _positive_integer(self.user_id, field="user_id", maximum=2**63 - 1)
        if not isinstance(self.stream_id, str) or not _STREAM_ID.fullmatch(
            self.stream_id
        ):
            raise ValueError("stream_id is invalid")


@dataclass(frozen=True)
class AdmissionSnapshot:
    """连接准入的当前快照，用于指标与诊断。"""

    # 当前活跃连接总数。
    active_connections: int
    # 按平面拆分的活跃连接数。
    by_plane: dict[str, int]
    # 当前仍在跟踪速率的键数量。
    tracked_rate_keys: int


class ConnectionLease:
    """一次已获批的连接准入租约，支持异步上下文管理器用法。"""

    def __init__(
        self,
        controller: GatewayAdmissionController,
        identity: ConnectionIdentity,
        plane: str,
    ) -> None:
        """记录所属控制器、连接身份与平面。

        Args:
            controller: 准入控制器。
            identity: 连接身份。
            plane: 平面名。
        """
        self._controller = controller
        self._identity = identity
        self._plane = plane
        self._released = False

    async def release(self) -> None:
        """释放租约；重复调用不再重复归还计数。"""
        if self._released:
            return
        self._released = True
        await self._controller._release(self._identity, self._plane)

    async def __aenter__(self) -> ConnectionLease:
        """进入异步上下文，直接返回自身。"""
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        """退出异步上下文时释放租约。"""
        await self.release()


class GatewayAdmissionController:
    """连接准入控制器：并发计数、新建速率窗口与租约归还。"""

    def __init__(
        self,
        policy: GatewayLimitPolicy,
        *,
        clock: Callable[[], float],
    ) -> None:
        """记录配额策略与时钟，并初始化各维度计数器。

        Args:
            policy: 全局配额策略。
            clock: 单调时钟回调，返回浮点秒。
        """
        self._policy = policy
        self._clock = clock
        self._lock = asyncio.Lock()
        self._workspace: defaultdict[tuple[str, str], int] = defaultdict(int)
        self._user: defaultdict[tuple[str, int], int] = defaultdict(int)
        self._host: defaultdict[tuple[str, str], int] = defaultdict(int)
        self._plane: defaultdict[str, int] = defaultdict(int)
        self._rate: defaultdict[tuple[str, str, str], deque[float]] = defaultdict(deque)
        self._last_rate_prune = float(clock())

    async def acquire(
        self, identity: ConnectionIdentity, *, plane: str, http_request: bool = False
    ) -> ConnectionLease:
        """申请一次连接准入；任一维度超限即拒绝并给出重试建议。

        普通 HTTP 请求与 WebSocket/控制重连使用各自独立的速率预算，而并发计数仍是
        共享的。

        Args:
            identity: 连接身份。
            plane: 平面名。
            http_request: 是否按普通 HTTP 请求计量速率。

        Returns:
            已获批的连接租约。

        Raises:
            AdmissionRejected: 工作区、用户或宿主并发超限，或新建速率窗口已满。
        """
        limits = self._policy.plane(plane)
        async with self._lock:
            workspace_key = (plane, identity.workspace_id)
            user_key = (plane, identity.user_id)
            host_key = (plane, identity.host_id)
            if self._workspace[workspace_key] >= limits.workspace_connections:
                raise AdmissionRejected(
                    "workspace_connection_limit",
                    retry_after=limits.connection_retry_seconds,
                )
            if self._user[user_key] >= limits.user_connections:
                raise AdmissionRejected(
                    "user_connection_limit",
                    retry_after=limits.connection_retry_seconds,
                )
            if self._host[host_key] >= limits.host_connections:
                raise AdmissionRejected(
                    "host_connection_limit",
                    retry_after=limits.connection_retry_seconds,
                )

            now = float(self._clock())
            self._prune_rate_keys(now)
            # 普通 HTTP 请求与 WebSocket/控制重连各有独立的速率预算，
            # 但并发准入仍然共享同一组计数器。
            http_budget = http_request and plane == "data"
            if http_budget:
                host_budget = limits.http_requests or limits.new_connections
                user_budget = limits.user_http_requests or host_budget
                workspace_budget = limits.workspace_http_requests or user_budget
                buckets = (
                    ((plane, identity.workspace_id, "http-workspace"), workspace_budget),
                    ((plane, str(identity.user_id), "http-user"), user_budget),
                    ((*host_key, "http"), host_budget),
                )
            else:
                buckets = (((*host_key, "connection"), limits.new_connections),)
            threshold = now - limits.new_connection_window_seconds
            histories = []
            for key, budget in buckets:
                history = self._rate[key]
                while history and history[0] <= threshold:
                    history.popleft()
                if len(history) >= budget:
                    retry_after = max(
                        1,
                        math.ceil(limits.new_connection_window_seconds - (now - history[0])),
                    )
                    raise AdmissionRejected(
                        "http_request_rate_limit" if http_budget else "new_connection_rate_limit",
                        retry_after=retry_after,
                    )
                histories.append(history)
            for history in histories:
                history.append(now)
            self._workspace[workspace_key] += 1
            self._user[user_key] += 1
            self._host[host_key] += 1
            self._plane[plane] += 1
        return ConnectionLease(self, identity, plane)

    def _prune_rate_keys(self, now: float) -> None:
        """至少每 60 秒清理一次已过窗的速率历史，删空即移除该键。

        Args:
            now: 当前单调时钟读数。
        """
        if now - self._last_rate_prune < 60:
            return
        for key, history in tuple(self._rate.items()):
            limits = self._policy.plane(key[0])
            threshold = now - limits.new_connection_window_seconds
            while history and history[0] <= threshold:
                history.popleft()
            if not history:
                del self._rate[key]
        self._last_rate_prune = now

    async def _release(self, identity: ConnectionIdentity, plane: str) -> None:
        """归还各维度并发计数，计数归零即删除该键。

        Args:
            identity: 连接身份。
            plane: 平面名。

        Raises:
            RuntimeError: 任一计数器出现下溢，说明租约被错误重复释放。
        """
        async with self._lock:
            for counters, key in (
                (self._workspace, (plane, identity.workspace_id)),
                (self._user, (plane, identity.user_id)),
                (self._host, (plane, identity.host_id)),
                (self._plane, plane),
            ):
                if counters[key] <= 0:
                    raise RuntimeError("connection admission counter underflow")
                counters[key] -= 1
                if counters[key] == 0:
                    del counters[key]

    def snapshot(self) -> AdmissionSnapshot:
        """返回连接准入的当前快照。

        Returns:
            含活跃连接总数、按平面拆分与速率键数量的快照。
        """
        return AdmissionSnapshot(
            active_connections=sum(self._plane.values()),
            by_plane=dict(sorted(self._plane.items())),
            tracked_rate_keys=len(self._rate),
        )


@dataclass(frozen=True)
class PendingByteSnapshot:
    """待写字节的当前快照，用于指标与诊断。"""

    # 当前待写字节总数。
    pending_bytes: int
    # 历史峰值待写字节数。
    peak_pending_bytes: int
    # 当前排队等待的预约数。
    waiting_reservations: int
    # 按平面拆分的待写字节数。
    by_plane: dict[str, int]


@dataclass(frozen=True)
class BandwidthSnapshot:
    """带宽的当前快照，用于指标与诊断。"""

    # 累计入向字节数。
    ingress_bytes: int
    # 累计出向字节数。
    egress_bytes: int
    # 累计因限速而等待的秒数。
    throttled_seconds: float
    # 按平面拆分的字节数。
    by_plane: dict[str, int]
    # 当前仍在跟踪的令牌桶数量。
    tracked_buckets: int


@dataclass
class _TokenBucket:
    """单个令牌桶的可变状态。"""

    tokens: float
    updated_at: float


class HierarchicalBandwidthLimiter:
    """分层令牌桶限速器：工作区、用户与宿主三层同时受限。"""

    def __init__(
        self,
        policy: GatewayLimitPolicy,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """记录配额策略、时钟与休眠回调。

        Args:
            policy: 全局配额策略。
            clock: 单调时钟回调。
            sleeper: 异步休眠回调，便于测试注入。
        """
        self._policy = policy
        self._clock = clock
        self._sleeper = sleeper
        self._lock = asyncio.Lock()
        self._buckets: dict[tuple[str, str, str, object], _TokenBucket] = {}
        self._ingress_bytes = 0
        self._egress_bytes = 0
        self._throttled_seconds = 0.0
        self._by_plane: defaultdict[str, int] = defaultdict(int)
        self._last_bucket_prune = float(clock())

    async def acquire(
        self,
        identity: ConnectionIdentity,
        size: int,
        *,
        plane: str,
        direction: str,
    ) -> None:
        """为一个数据块预留带宽；三层令牌桶任一不足时按需等待后重试。

        Args:
            identity: 连接身份。
            size: 本次要预留的字节数。
            plane: 平面名。
            direction: 方向，只允许 ingress 或 egress。

        Raises:
            ValueError: 方向不受支持。
            PayloadLimitExceeded: 尺寸非法、为负，或超过突发容量。
        """
        limits = self._policy.plane(plane)
        if direction == "ingress":
            rate = limits.ingress_bytes_per_second
        elif direction == "egress":
            rate = limits.egress_bytes_per_second
        else:
            raise ValueError("direction must be ingress or egress")
        if isinstance(size, bool) or not isinstance(size, int) or size < 1:
            raise PayloadLimitExceeded("bandwidth reservation size is invalid")
        if size > limits.bandwidth_burst_bytes:
            raise PayloadLimitExceeded("bandwidth chunk exceeds the configured burst")

        keys = (
            (plane, direction, "workspace", identity.workspace_id),
            (plane, direction, "user", identity.user_id),
            (plane, direction, "host", identity.host_id),
        )
        while True:
            delay = 0.0
            async with self._lock:
                now = float(self._clock())
                self._prune_buckets(now)
                buckets = [
                    self._refill_bucket(
                        key,
                        now=now,
                        rate=rate,
                        burst=limits.bandwidth_burst_bytes,
                    )
                    for key in keys
                ]
                if all(bucket.tokens >= size for bucket in buckets):
                    for bucket in buckets:
                        bucket.tokens -= size
                    if direction == "ingress":
                        self._ingress_bytes += size
                    else:
                        self._egress_bytes += size
                    self._by_plane[plane] += size
                    return
                delay = max(
                    max(0.0, size - bucket.tokens) / rate for bucket in buckets
                )
            await self._sleeper(delay)
            async with self._lock:
                self._throttled_seconds += delay

    def _prune_buckets(self, now: float) -> None:
        """至少每 60 秒清理一次已能自然补满的令牌桶。

        Args:
            now: 当前单调时钟读数。
        """
        if now - self._last_bucket_prune < 60:
            return
        for key, bucket in tuple(self._buckets.items()):
            limits = self._policy.plane(key[0])
            direction = key[1]
            rate = (
                limits.ingress_bytes_per_second
                if direction == "ingress"
                else limits.egress_bytes_per_second
            )
            full_refill_seconds = limits.bandwidth_burst_bytes / rate
            if now - bucket.updated_at >= max(60.0, full_refill_seconds):
                del self._buckets[key]
        self._last_bucket_prune = now

    def _refill_bucket(
        self,
        key: tuple[str, str, str, object],
        *,
        now: float,
        rate: int,
        burst: int,
    ) -> _TokenBucket:
        """取回该键的令牌桶并按经过时间补币，缺失时以满桶新建。

        Args:
            key: 桶的唯一键 (平面, 方向, 层级, 身份)。
            now: 当前单调时钟读数。
            rate: 每秒补充速率。
            burst: 桶容量上限。

        Returns:
            已补币的令牌桶。
        """
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = _TokenBucket(tokens=float(burst), updated_at=now)
            self._buckets[key] = bucket
            return bucket
        elapsed = max(0.0, now - bucket.updated_at)
        bucket.tokens = min(float(burst), bucket.tokens + elapsed * rate)
        bucket.updated_at = max(bucket.updated_at, now)
        return bucket

    def snapshot(self) -> BandwidthSnapshot:
        """返回带宽的当前快照。

        Returns:
            含累计收发字节、限速等待秒数、按平面拆分与桶数量的快照。
        """
        return BandwidthSnapshot(
            ingress_bytes=self._ingress_bytes,
            egress_bytes=self._egress_bytes,
            throttled_seconds=self._throttled_seconds,
            by_plane=dict(sorted(self._by_plane.items())),
            tracked_buckets=len(self._buckets),
        )


@dataclass
class _Waiter:
    """一个待写排队等待者。"""

    identity: ConnectionIdentity
    size: int
    # 预约完成后在此 Future 上回传结果。
    future: asyncio.Future[PendingByteReservation]


class PendingByteReservation:
    """一份已获批的待写字节预约，支持异步上下文管理器用法。"""

    def __init__(
        self,
        limiter: FairPendingByteLimiter,
        identity: ConnectionIdentity,
        size: int,
        plane: str,
    ) -> None:
        """记录所属限流器、连接身份、字节数与平面。

        Args:
            limiter: 待写字节限流器。
            identity: 连接身份。
            size: 预约的字节数。
            plane: 平面名。
        """
        self._limiter = limiter
        self._identity = identity
        self._size = size
        self._plane = plane
        self._released = False

    async def release(self) -> None:
        """归还预约；重复调用不再重复归还计数。"""
        if self._released:
            return
        self._released = True
        await self._limiter._release(self._identity, self._size, self._plane)

    async def __aenter__(self) -> PendingByteReservation:
        """进入异步上下文，直接返回自身。"""
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        """退出异步上下文时归还预约。"""
        await self.release()


class FairPendingByteLimiter:
    """公平待写字节限流器：工作区内按流轮流放行，避免单流独占。"""

    def __init__(self, policy: GatewayLimitPolicy) -> None:
        """记录配额策略并初始化计数、等待队列与轮转序。

        Args:
            policy: 全局配额策略。
        """
        self._policy = policy
        self._lock = asyncio.Lock()
        self._connection: defaultdict[tuple[str, str, str], int] = defaultdict(int)
        self._workspace: defaultdict[tuple[str, str], int] = defaultdict(int)
        self._plane: defaultdict[str, int] = defaultdict(int)
        self._waiters: defaultdict[
            tuple[str, str, str], deque[_Waiter]
        ] = defaultdict(deque)
        self._stream_order: defaultdict[tuple[str, str], deque[str]] = defaultdict(
            deque
        )
        self._waiting_count: defaultdict[tuple[str, str], int] = defaultdict(int)
        self._peak_pending_bytes = 0

    async def acquire(
        self,
        identity: ConnectionIdentity,
        size: int,
        *,
        plane: str,
    ) -> PendingByteReservation:
        """申请一份待写字节预约；能立刻分配就直接分配，否则进入公平排队。

        Args:
            identity: 连接身份。
            size: 需要预留的字节数。
            plane: 平面名。

        Returns:
            已获批的预约对象。

        Raises:
            PayloadLimitExceeded: 尺寸非法、为负，或超过单连接配额。
            PendingQueueFull: 工作区排队等待者已满。
        """
        limits = self._policy.plane(plane)
        if isinstance(size, bool) or not isinstance(size, int) or size < 1:
            raise PayloadLimitExceeded("pending byte reservation size is invalid")
        if size > limits.connection_pending_bytes:
            raise PayloadLimitExceeded(
                "pending byte reservation exceeds the connection limit"
            )
        workspace_key = (plane, identity.workspace_id)
        connection_key = (plane, identity.workspace_id, identity.stream_id)
        loop = asyncio.get_running_loop()
        waiter: _Waiter | None = None
        async with self._lock:
            if not self._stream_order.get(workspace_key) and self._can_allocate(
                connection_key, workspace_key, size, limits
            ):
                return self._allocate(identity, size, plane)
            if self._waiting_count[workspace_key] >= limits.workspace_waiters:
                raise PendingQueueFull(retry_after=limits.connection_retry_seconds)
            waiter = _Waiter(
                identity=identity,
                size=size,
                future=loop.create_future(),
            )
            queue = self._waiters[connection_key]
            if not queue:
                self._stream_order[workspace_key].append(identity.stream_id)
            queue.append(waiter)
            self._waiting_count[workspace_key] += 1
            self._drain(workspace_key, plane, limits)

        try:
            return await waiter.future
        except asyncio.CancelledError:
            allocated: PendingByteReservation | None = None
            async with self._lock:
                if waiter.future.done() and not waiter.future.cancelled():
                    allocated = waiter.future.result()
                else:
                    self._remove_waiter(workspace_key, connection_key, waiter)
                    self._drain(workspace_key, plane, limits)
            if allocated is not None:
                await asyncio.shield(allocated.release())
            raise

    def _can_allocate(
        self,
        connection_key: tuple[str, str, str],
        workspace_key: tuple[str, str],
        size: int,
        limits: PlaneLimitPolicy,
    ) -> bool:
        """判断单连接与工作区两级配额是否都还放得下这次预约。

        Args:
            connection_key: 连接维度的计数键。
            workspace_key: 工作区维度的计数键。
            size: 待分配的字节数。
            limits: 该平面的配额策略。

        Returns:
            两级配额都充足时返回 True。
        """
        return (
            self._connection[connection_key] + size
            <= limits.connection_pending_bytes
            and self._workspace[workspace_key] + size
            <= limits.workspace_pending_bytes
        )

    def _allocate(
        self,
        identity: ConnectionIdentity,
        size: int,
        plane: str,
    ) -> PendingByteReservation:
        """累加三级计数并返回一份新预约，同时刷新峰值。

        Args:
            identity: 连接身份。
            size: 预约的字节数。
            plane: 平面名。

        Returns:
            已计入配额的预约对象。
        """
        connection_key = (plane, identity.workspace_id, identity.stream_id)
        workspace_key = (plane, identity.workspace_id)
        self._connection[connection_key] += size
        self._workspace[workspace_key] += size
        self._plane[plane] += size
        self._peak_pending_bytes = max(
            self._peak_pending_bytes,
            sum(self._plane.values()),
        )
        return PendingByteReservation(self, identity, size, plane)

    def _drain(
        self,
        workspace_key: tuple[str, str],
        plane: str,
        limits: PlaneLimitPolicy,
    ) -> None:
        """按流轮转顺序放行等待者，直到本轮无人可再放行。

        每轮把每条流的队首尝试一次；放行后若该流仍有等待者则排到队尾，实现工作区内
        的按流公平。已取消的等待者在此顺带清出。

        Args:
            workspace_key: 工作区维度的计数键。
            plane: 平面名。
            limits: 该平面的配额策略。
        """
        order = self._stream_order[workspace_key]
        while order:
            progressed = False
            for _ in range(len(order)):
                stream_id = order.popleft()
                connection_key = (plane, workspace_key[1], stream_id)
                queue = self._waiters[connection_key]
                while queue and queue[0].future.cancelled():
                    queue.popleft()
                    self._waiting_count[workspace_key] -= 1
                if not queue:
                    self._waiters.pop(connection_key, None)
                    continue
                waiter = queue[0]
                if self._can_allocate(
                    connection_key, workspace_key, waiter.size, limits
                ):
                    queue.popleft()
                    self._waiting_count[workspace_key] -= 1
                    reservation = self._allocate(waiter.identity, waiter.size, plane)
                    waiter.future.set_result(reservation)
                    if queue:
                        order.append(stream_id)
                    else:
                        self._waiters.pop(connection_key, None)
                    progressed = True
                    break
                order.append(stream_id)
            if not progressed:
                break
        if not order:
            self._stream_order.pop(workspace_key, None)
        if self._waiting_count[workspace_key] == 0:
            self._waiting_count.pop(workspace_key, None)

    def _remove_waiter(
        self,
        workspace_key: tuple[str, str],
        connection_key: tuple[str, str, str],
        waiter: _Waiter,
    ) -> None:
        """把一个等待者从队列与轮转序中摘出。

        Args:
            workspace_key: 工作区维度的计数键。
            connection_key: 连接维度的计数键。
            waiter: 待摘除的等待者。
        """
        queue = self._waiters.get(connection_key)
        if queue is None:
            return
        try:
            queue.remove(waiter)
        except ValueError:
            return
        self._waiting_count[workspace_key] -= 1
        if not queue:
            self._waiters.pop(connection_key, None)
            order = self._stream_order.get(workspace_key)
            if order is not None:
                try:
                    order.remove(waiter.identity.stream_id)
                except ValueError:
                    pass

    async def _release(
        self,
        identity: ConnectionIdentity,
        size: int,
        plane: str,
    ) -> None:
        """归还预约占用的三级配额，并立刻尝试放行新的等待者。

        Args:
            identity: 连接身份。
            size: 预约的字节数。
            plane: 平面名。

        Raises:
            RuntimeError: 任一计数器出现下溢，说明预约被错误重复归还。
        """
        limits = self._policy.plane(plane)
        connection_key = (plane, identity.workspace_id, identity.stream_id)
        workspace_key = (plane, identity.workspace_id)
        async with self._lock:
            if (
                self._connection[connection_key] < size
                or self._workspace[workspace_key] < size
                or self._plane[plane] < size
            ):
                raise RuntimeError("pending-byte counter underflow")
            self._connection[connection_key] -= size
            self._workspace[workspace_key] -= size
            self._plane[plane] -= size
            for counters, key in (
                (self._connection, connection_key),
                (self._workspace, workspace_key),
                (self._plane, plane),
            ):
                if counters[key] == 0:
                    del counters[key]
            self._drain(workspace_key, plane, limits)

    def snapshot(self) -> PendingByteSnapshot:
        """返回待写字节的当前快照。

        Returns:
            含当前与峰值待写字节、排队等待数、按平面拆分的快照。
        """
        return PendingByteSnapshot(
            pending_bytes=sum(self._plane.values()),
            peak_pending_bytes=self._peak_pending_bytes,
            waiting_reservations=sum(self._waiting_count.values()),
            by_plane=dict(sorted(self._plane.items())),
        )
