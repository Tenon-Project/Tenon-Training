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
    def __init__(self, code: str, *, retry_after: int) -> None:
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


class PayloadLimitExceeded(ValueError):
    pass


class PendingQueueFull(RuntimeError):
    def __init__(self, *, retry_after: int) -> None:
        super().__init__("workspace pending-byte queue is full")
        self.retry_after = retry_after


def _positive_integer(value: object, *, field: str, maximum: int) -> int:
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
    workspace_connections: int
    user_connections: int
    host_connections: int
    new_connections: int
    new_connection_window_seconds: int
    connection_retry_seconds: int
    connection_pending_bytes: int
    workspace_pending_bytes: int
    workspace_waiters: int
    ingress_bytes_per_second: int
    egress_bytes_per_second: int
    bandwidth_burst_bytes: int
    http_requests: int | None = None
    workspace_http_requests: int | None = None
    user_http_requests: int | None = None

    def __post_init__(self) -> None:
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
    data: PlaneLimitPolicy
    control: PlaneLimitPolicy
    http_request_bytes: int
    http_response_header_bytes: int
    websocket_frame_bytes: int
    stream_chunk_bytes: int

    def __post_init__(self) -> None:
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
        if name == "data":
            return self.data
        if name == "control":
            return self.control
        raise ValueError("plane must be data or control")

    def check_http_request_size(self, size: int) -> None:
        self._check_payload(size, maximum=self.http_request_bytes, label="HTTP request")

    def check_websocket_frame_size(self, size: int) -> None:
        self._check_payload(size, maximum=self.websocket_frame_bytes, label="WebSocket frame")

    def check_stream_chunk_size(self, size: int) -> None:
        self._check_payload(size, maximum=self.stream_chunk_bytes, label="stream chunk")

    @staticmethod
    def _check_payload(size: int, *, maximum: int, label: str) -> None:
        if isinstance(size, bool) or not isinstance(size, int):
            raise PayloadLimitExceeded(f"{label} size is invalid")
        if size < 0:
            raise PayloadLimitExceeded(f"{label} size cannot be negative")
        if size > maximum:
            raise PayloadLimitExceeded(f"{label} exceeds the configured limit")


_STREAM_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


def _canonical_uuid(value: object, *, field: str) -> str:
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
    workspace_id: str
    user_id: int
    host_id: str
    stream_id: str

    def __post_init__(self) -> None:
        _canonical_uuid(self.workspace_id, field="workspace_id")
        _canonical_uuid(self.host_id, field="host_id")
        _positive_integer(self.user_id, field="user_id", maximum=2**63 - 1)
        if not isinstance(self.stream_id, str) or not _STREAM_ID.fullmatch(
            self.stream_id
        ):
            raise ValueError("stream_id is invalid")


@dataclass(frozen=True)
class AdmissionSnapshot:
    active_connections: int
    by_plane: dict[str, int]
    tracked_rate_keys: int


class ConnectionLease:
    def __init__(
        self,
        controller: GatewayAdmissionController,
        identity: ConnectionIdentity,
        plane: str,
    ) -> None:
        self._controller = controller
        self._identity = identity
        self._plane = plane
        self._released = False

    async def release(self) -> None:
        if self._released:
            return
        self._released = True
        await self._controller._release(self._identity, self._plane)

    async def __aenter__(self) -> ConnectionLease:
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        await self.release()


class GatewayAdmissionController:
    def __init__(
        self,
        policy: GatewayLimitPolicy,
        *,
        clock: Callable[[], float],
    ) -> None:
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
            # Ordinary HTTP requests and WebSocket/control reconnects have
            # independent rate budgets, while concurrent admissions remain shared.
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
        return AdmissionSnapshot(
            active_connections=sum(self._plane.values()),
            by_plane=dict(sorted(self._plane.items())),
            tracked_rate_keys=len(self._rate),
        )


@dataclass(frozen=True)
class PendingByteSnapshot:
    pending_bytes: int
    peak_pending_bytes: int
    waiting_reservations: int
    by_plane: dict[str, int]


@dataclass(frozen=True)
class BandwidthSnapshot:
    ingress_bytes: int
    egress_bytes: int
    throttled_seconds: float
    by_plane: dict[str, int]
    tracked_buckets: int


@dataclass
class _TokenBucket:
    tokens: float
    updated_at: float


class HierarchicalBandwidthLimiter:
    def __init__(
        self,
        policy: GatewayLimitPolicy,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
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
        return BandwidthSnapshot(
            ingress_bytes=self._ingress_bytes,
            egress_bytes=self._egress_bytes,
            throttled_seconds=self._throttled_seconds,
            by_plane=dict(sorted(self._by_plane.items())),
            tracked_buckets=len(self._buckets),
        )


@dataclass
class _Waiter:
    identity: ConnectionIdentity
    size: int
    future: asyncio.Future[PendingByteReservation]


class PendingByteReservation:
    def __init__(
        self,
        limiter: FairPendingByteLimiter,
        identity: ConnectionIdentity,
        size: int,
        plane: str,
    ) -> None:
        self._limiter = limiter
        self._identity = identity
        self._size = size
        self._plane = plane
        self._released = False

    async def release(self) -> None:
        if self._released:
            return
        self._released = True
        await self._limiter._release(self._identity, self._size, self._plane)

    async def __aenter__(self) -> PendingByteReservation:
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        await self.release()


class FairPendingByteLimiter:
    def __init__(self, policy: GatewayLimitPolicy) -> None:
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
        return PendingByteSnapshot(
            pending_bytes=sum(self._plane.values()),
            peak_pending_bytes=self._peak_pending_bytes,
            waiting_reservations=sum(self._waiting_count.values()),
            by_plane=dict(sorted(self._plane.items())),
        )
