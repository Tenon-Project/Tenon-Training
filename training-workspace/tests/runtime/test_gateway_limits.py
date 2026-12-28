"""网关资源限制测试：连接准入维度、待决字节预算、带宽桶与键裁剪。"""
from __future__ import annotations

import asyncio
import dataclasses
import uuid

import pytest


WORKSPACE_ID = "123e4567-e89b-12d3-a456-426614174001"
OTHER_WORKSPACE_ID = "123e4567-e89b-12d3-a456-426614174002"
HOST_ID = "123e4567-e89b-12d3-a456-426614174004"


class MutableClock:
    """可手动推进的假时钟，用于确定性验证窗口与限流行为。"""

    def __init__(self, value: float = 100.0) -> None:
        """以给定秒数初始化当前时间。

        Args:
            value: 初始时间戳（秒）。
        """
        self.value = value

    def __call__(self) -> float:
        """返回当前假时间。"""
        return self.value


def limit_policy():
    """构造一份数值极小的网关限制策略，便于触发各类限额。"""
    from workspace_runtime_gateway.limits import GatewayLimitPolicy, PlaneLimitPolicy

    return GatewayLimitPolicy(
        data=PlaneLimitPolicy(
            workspace_connections=2,
            user_connections=2,
            host_connections=3,
            new_connections=2,
            new_connection_window_seconds=10,
            connection_retry_seconds=3,
            connection_pending_bytes=8,
            workspace_pending_bytes=12,
            workspace_waiters=4,
            ingress_bytes_per_second=8,
            egress_bytes_per_second=4,
            bandwidth_burst_bytes=8,
        ),
        control=PlaneLimitPolicy(
            workspace_connections=1,
            user_connections=1,
            host_connections=2,
            new_connections=4,
            new_connection_window_seconds=10,
            connection_retry_seconds=1,
            connection_pending_bytes=4,
            workspace_pending_bytes=8,
            workspace_waiters=2,
            ingress_bytes_per_second=4,
            egress_bytes_per_second=4,
            bandwidth_burst_bytes=4,
        ),
        http_request_bytes=16,
        http_response_header_bytes=1024,
        websocket_frame_bytes=8,
        stream_chunk_bytes=4,
    )


def identity(
    *,
    stream_id: str,
    user_id: int = 42,
    workspace_id: str = WORKSPACE_ID,
    host_id: str = HOST_ID,
):
    """构造一个连接身份标识。

    Args:
        stream_id: 流标识。
        user_id: 最终用户标识。
        workspace_id: 工作区标识。
        host_id: 宿主标识。

    Returns:
        ConnectionIdentity 实例。
    """
    from workspace_runtime_gateway.limits import ConnectionIdentity

    return ConnectionIdentity(
        workspace_id=workspace_id,
        user_id=user_id,
        host_id=host_id,
        stream_id=stream_id,
    )


def test_limit_policy_rejects_invalid_relationships():
    """验证限制策略拒绝不自洽的组合（工作区待决字节小于单连接、块大于突发）。"""
    from workspace_runtime_gateway.limits import GatewayLimitPolicy, PlaneLimitPolicy

    with pytest.raises(ValueError, match="workspace_pending_bytes"):
        PlaneLimitPolicy(
            workspace_connections=2,
            user_connections=1,
            host_connections=3,
            new_connections=2,
            new_connection_window_seconds=10,
            connection_retry_seconds=1,
            connection_pending_bytes=16,
            workspace_pending_bytes=8,
            workspace_waiters=2,
            ingress_bytes_per_second=8,
            egress_bytes_per_second=8,
            bandwidth_burst_bytes=8,
        )
    with pytest.raises(ValueError, match="stream_chunk_bytes"):
        GatewayLimitPolicy(
            data=limit_policy().data,
            control=limit_policy().control,
            http_request_bytes=16,
            http_response_header_bytes=1024,
            websocket_frame_bytes=8,
            stream_chunk_bytes=32,
        )


@pytest.mark.asyncio
async def test_connection_admission_enforces_workspace_user_host_and_releases():
    """验证连接准入按工作区上限拒绝并给出重试提示，释放后可幂等回收。"""
    from workspace_runtime_gateway.limits import AdmissionRejected, GatewayAdmissionController

    clock = MutableClock()
    controller = GatewayAdmissionController(limit_policy(), clock=clock)
    first = await controller.acquire(identity(stream_id="stream-a"), plane="data")
    second = await controller.acquire(identity(stream_id="stream-b"), plane="data")

    with pytest.raises(AdmissionRejected) as rejected:
        await controller.acquire(identity(stream_id="stream-c"), plane="data")
    assert rejected.value.code == "workspace_connection_limit"
    assert rejected.value.retry_after == 3

    await first.release()
    clock.value += 10.1
    replacement = await controller.acquire(identity(stream_id="stream-c"), plane="data")
    await replacement.release()
    await replacement.release()
    await second.release()
    assert controller.snapshot().active_connections == 0


@pytest.mark.asyncio
async def test_connection_rate_window_is_per_plane_and_expires_deterministically():
    """验证新建连接速率窗口按平面独立计数，并随时间推移确定性过期。"""
    from workspace_runtime_gateway.limits import AdmissionRejected, GatewayAdmissionController

    clock = MutableClock()
    controller = GatewayAdmissionController(limit_policy(), clock=clock)
    first = await controller.acquire(identity(stream_id="stream-a"), plane="data")
    second = await controller.acquire(
        identity(stream_id="stream-b", workspace_id=OTHER_WORKSPACE_ID), plane="data"
    )
    await first.release()
    await second.release()

    with pytest.raises(AdmissionRejected) as rejected:
        await controller.acquire(identity(stream_id="stream-c"), plane="data")
    assert rejected.value.code == "new_connection_rate_limit"
    assert rejected.value.retry_after == 10

    control = await controller.acquire(identity(stream_id="control-a"), plane="control")
    await control.release()
    clock.value += 10.1
    admitted = await controller.acquire(identity(stream_id="stream-d"), plane="data")
    await admitted.release()


@pytest.mark.asyncio
async def test_data_saturation_does_not_consume_reserved_control_capacity():
    """验证数据面打满时控制面的预留容量仍可用，快照按平面分别计数。"""
    from workspace_runtime_gateway.limits import AdmissionRejected, GatewayAdmissionController

    controller = GatewayAdmissionController(limit_policy(), clock=MutableClock())
    data_a = await controller.acquire(identity(stream_id="data-a"), plane="data")
    data_b = await controller.acquire(identity(stream_id="data-b"), plane="data")
    control = await controller.acquire(identity(stream_id="control-a"), plane="control")

    with pytest.raises(AdmissionRejected):
        await controller.acquire(identity(stream_id="control-b"), plane="control")
    snapshot = controller.snapshot()
    assert snapshot.by_plane == {"control": 1, "data": 2}

    await control.release()
    await data_a.release()
    await data_b.release()


@pytest.mark.asyncio
async def test_user_and_host_connection_limits_are_independent_dimensions():
    """验证用户维度与宿主维度是互相独立的连接限额，各自触发对应错误码。"""
    from workspace_runtime_gateway.limits import (
        AdmissionRejected,
        GatewayAdmissionController,
        GatewayLimitPolicy,
    )

    clock = MutableClock()
    controller = GatewayAdmissionController(limit_policy(), clock=clock)
    first = await controller.acquire(identity(stream_id="user-a"), plane="data")
    second = await controller.acquire(
        identity(stream_id="user-b", workspace_id=OTHER_WORKSPACE_ID), plane="data"
    )
    with pytest.raises(AdmissionRejected) as user_rejected:
        await controller.acquire(
            identity(stream_id="user-c", workspace_id=str(uuid.uuid4())), plane="data"
        )
    assert user_rejected.value.code == "user_connection_limit"
    await first.release()
    await second.release()

    policy = limit_policy()
    host_policy = GatewayLimitPolicy(
        data=dataclasses.replace(
            policy.data,
            workspace_connections=1,
            user_connections=1,
            host_connections=2,
            new_connections=10,
        ),
        control=policy.control,
        http_request_bytes=policy.http_request_bytes,
        http_response_header_bytes=policy.http_response_header_bytes,
        websocket_frame_bytes=policy.websocket_frame_bytes,
        stream_chunk_bytes=policy.stream_chunk_bytes,
    )
    controller = GatewayAdmissionController(host_policy, clock=clock)
    host_a = await controller.acquire(identity(stream_id="host-a"), plane="data")
    host_b = await controller.acquire(
        identity(
            stream_id="host-b", user_id=43, workspace_id=OTHER_WORKSPACE_ID
        ),
        plane="data",
    )
    with pytest.raises(AdmissionRejected) as host_rejected:
        await controller.acquire(
            identity(
                stream_id="host-c", user_id=44, workspace_id=str(uuid.uuid4())
            ),
            plane="data",
        )
    assert host_rejected.value.code == "host_connection_limit"
    await host_a.release()
    await host_b.release()


def test_request_frame_and_chunk_sizes_are_checked_before_buffering():
    """验证 HTTP 请求、WebSocket 帧与流块大小在缓冲前即校验，负值同样拒绝。"""
    from workspace_runtime_gateway.limits import PayloadLimitExceeded

    policy = limit_policy()
    policy.check_http_request_size(16)
    policy.check_websocket_frame_size(8)
    policy.check_stream_chunk_size(4)

    with pytest.raises(PayloadLimitExceeded, match="HTTP request"):
        policy.check_http_request_size(17)
    with pytest.raises(PayloadLimitExceeded, match="WebSocket frame"):
        policy.check_websocket_frame_size(9)
    with pytest.raises(PayloadLimitExceeded, match="stream chunk"):
        policy.check_stream_chunk_size(5)
    with pytest.raises(PayloadLimitExceeded, match="negative"):
        policy.check_http_request_size(-1)


@pytest.mark.asyncio
async def test_pending_byte_budget_blocks_then_releases_without_leak():
    """验证待决字节预算耗尽时排队等待，释放后交接且重复释放不产生计数泄漏。"""
    from workspace_runtime_gateway.limits import FairPendingByteLimiter

    limiter = FairPendingByteLimiter(limit_policy())
    owner = await limiter.acquire(identity(stream_id="stream-a"), 8, plane="data")
    waiting = asyncio.create_task(
        limiter.acquire(identity(stream_id="stream-b"), 8, plane="data")
    )
    await asyncio.sleep(0)
    assert not waiting.done()
    assert limiter.snapshot().pending_bytes == 8
    assert limiter.snapshot().waiting_reservations == 1

    await owner.release()
    acquired = await asyncio.wait_for(waiting, timeout=1)
    assert limiter.snapshot().pending_bytes == 8
    await acquired.release()
    await acquired.release()
    assert limiter.snapshot().pending_bytes == 0
    assert limiter.snapshot().waiting_reservations == 0


@pytest.mark.asyncio
async def test_pending_queue_is_bounded_and_cancellation_cleans_waiter():
    """验证等待队列有上限，被取消的等待者从队列中清理干净。"""
    from workspace_runtime_gateway.limits import FairPendingByteLimiter, PendingQueueFull

    limiter = FairPendingByteLimiter(limit_policy())
    owner = await limiter.acquire(identity(stream_id="owner"), 8, plane="data")
    waiters = [
        asyncio.create_task(
            limiter.acquire(identity(stream_id=f"stream-{index}"), 8, plane="data")
        )
        for index in range(4)
    ]
    await asyncio.sleep(0)
    with pytest.raises(PendingQueueFull) as rejected:
        await limiter.acquire(identity(stream_id="overflow"), 8, plane="data")
    assert rejected.value.retry_after == 3

    waiters[1].cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiters[1]
    assert limiter.snapshot().waiting_reservations == 3

    for waiter in waiters:
        if not waiter.done():
            waiter.cancel()
    await asyncio.gather(*waiters, return_exceptions=True)
    await owner.release()
    assert limiter.snapshot().pending_bytes == 0
    assert limiter.snapshot().waiting_reservations == 0


@pytest.mark.asyncio
async def test_pending_waiters_rotate_fairly_across_streams():
    """验证多个等待者按流轮转获得预算，同一流不会连续独占。"""
    from workspace_runtime_gateway.limits import FairPendingByteLimiter

    limiter = FairPendingByteLimiter(limit_policy())
    owner = await limiter.acquire(identity(stream_id="owner"), 8, plane="data")
    order: list[str] = []

    async def reserve(stream_id: str) -> None:
        """申请一份待决预算，记录放行顺序后立刻释放。"""
        reservation = await limiter.acquire(identity(stream_id=stream_id), 8, plane="data")
        order.append(stream_id)
        await asyncio.sleep(0)
        await reservation.release()

    tasks = [
        asyncio.create_task(reserve("stream-a")),
        asyncio.create_task(reserve("stream-a")),
        asyncio.create_task(reserve("stream-b")),
    ]
    await asyncio.sleep(0)
    await owner.release()
    await asyncio.wait_for(asyncio.gather(*tasks), timeout=1)

    assert order == ["stream-a", "stream-b", "stream-a"]
    assert limiter.snapshot().pending_bytes == 0


@pytest.mark.asyncio
async def test_pending_control_budget_is_independent_from_data_budget():
    """验证控制面与数据面的待决字节预算相互独立，快照按平面分列。"""
    from workspace_runtime_gateway.limits import FairPendingByteLimiter

    limiter = FairPendingByteLimiter(limit_policy())
    data = await limiter.acquire(identity(stream_id="data"), 8, plane="data")
    control = await limiter.acquire(identity(stream_id="control"), 4, plane="control")

    snapshot = limiter.snapshot()
    assert snapshot.by_plane == {"control": 4, "data": 8}
    await control.release()
    await data.release()


@pytest.mark.asyncio
async def test_pending_connection_and_workspace_keys_are_isolated():
    """验证待决预算按连接与工作区分别计账，同一流的跨工作区申请互不阻塞。"""
    from workspace_runtime_gateway.limits import FairPendingByteLimiter

    limiter = FairPendingByteLimiter(limit_policy())
    first = await limiter.acquire(identity(stream_id="same-stream"), 8, plane="data")
    same_connection = asyncio.create_task(
        limiter.acquire(identity(stream_id="same-stream"), 1, plane="data")
    )
    other_workspace = await limiter.acquire(
        identity(stream_id="same-stream", workspace_id=OTHER_WORKSPACE_ID),
        8,
        plane="data",
    )
    await asyncio.sleep(0)
    assert not same_connection.done()
    assert limiter.snapshot().pending_bytes == 16

    await first.release()
    admitted = await asyncio.wait_for(same_connection, timeout=1)
    await admitted.release()
    await other_workspace.release()
    assert limiter.snapshot().pending_bytes == 0


def test_gateway_resource_limits_are_declared_in_security_matrix():
    """验证安全矩阵已声明网关资源限制的多维度、控制面预留与公平性覆盖。"""
    from scripts.generate_security_matrix import security_matrix

    entry = next(
        item
        for item in security_matrix()
        if item["id"] == "runtime_control.gateway_resource_limits"
    )
    coverage = " ".join(entry["must_cover"])
    assert "resource, user and host" in coverage
    assert "control capacity" in coverage
    assert "fair" in coverage
    assert "ingress and egress BPS" in coverage


@pytest.mark.asyncio
async def test_hierarchical_bandwidth_limiter_applies_host_bps_and_burst():
    """验证层级带宽限制器按宿主 BPS 计算需要的休眠时长并累计节流时间。"""
    from workspace_runtime_gateway.limits import HierarchicalBandwidthLimiter

    clock = MutableClock()
    sleeps: list[float] = []

    async def advance(delay: float) -> None:
        """记录休眠时长并推进假时钟。"""
        sleeps.append(delay)
        clock.value += delay
        await asyncio.sleep(0)

    limiter = HierarchicalBandwidthLimiter(
        limit_policy(), clock=clock, sleeper=advance
    )
    await limiter.acquire(identity(stream_id="stream-a"), 8, plane="data", direction="ingress")
    await limiter.acquire(
        identity(stream_id="stream-b", user_id=43, workspace_id=OTHER_WORKSPACE_ID),
        4,
        plane="data",
        direction="ingress",
    )

    assert sleeps == [pytest.approx(0.5)]
    snapshot = limiter.snapshot()
    assert snapshot.ingress_bytes == 12
    assert snapshot.egress_bytes == 0
    assert snapshot.throttled_seconds == pytest.approx(0.5)


@pytest.mark.asyncio
async def test_bandwidth_directions_and_control_plane_have_separate_buckets():
    """验证入站、出站与控制面各自使用独立的带宽桶，互不触发节流。"""
    from workspace_runtime_gateway.limits import HierarchicalBandwidthLimiter

    clock = MutableClock()
    sleeps: list[float] = []

    async def advance(delay: float) -> None:
        """推进假时钟以模拟休眠。"""
        sleeps.append(delay)
        clock.value += delay

    limiter = HierarchicalBandwidthLimiter(
        limit_policy(), clock=clock, sleeper=advance
    )
    item = identity(stream_id="stream-a")
    await limiter.acquire(item, 8, plane="data", direction="ingress")
    await limiter.acquire(item, 4, plane="data", direction="egress")
    await limiter.acquire(item, 4, plane="control", direction="ingress")

    assert sleeps == []
    snapshot = limiter.snapshot()
    assert snapshot.by_plane == {"control": 4, "data": 12}


@pytest.mark.asyncio
async def test_bandwidth_chunk_cannot_exceed_burst():
    """验证单次块超过突发上限时直接拒绝而不进入排队。"""
    from workspace_runtime_gateway.limits import (
        HierarchicalBandwidthLimiter,
        PayloadLimitExceeded,
    )

    limiter = HierarchicalBandwidthLimiter(
        limit_policy(), clock=MutableClock(), sleeper=asyncio.sleep
    )
    with pytest.raises(PayloadLimitExceeded, match="burst"):
        await limiter.acquire(
            identity(stream_id="stream-a"),
            9,
            plane="data",
            direction="ingress",
        )


@pytest.mark.asyncio
async def test_idle_admission_rate_keys_are_pruned_after_window():
    """验证窗口过期后空闲的准入速率键被裁剪，避免无界增长。"""
    from workspace_runtime_gateway.limits import GatewayAdmissionController

    clock = MutableClock()
    controller = GatewayAdmissionController(limit_policy(), clock=clock)
    for index in range(5):
        lease = await controller.acquire(
            identity(
                stream_id=f"old-{index}",
                user_id=100 + index,
                workspace_id=str(uuid.uuid4()),
                host_id=str(uuid.uuid4()),
            ),
            plane="data",
        )
        await lease.release()
    assert controller.snapshot().tracked_rate_keys == 5

    clock.value += 61
    current = await controller.acquire(
        identity(
            stream_id="current",
            user_id=999,
            workspace_id=str(uuid.uuid4()),
            host_id=str(uuid.uuid4()),
        ),
        plane="data",
    )
    assert controller.snapshot().tracked_rate_keys == 1
    await current.release()


@pytest.mark.asyncio
async def test_fully_refilled_bandwidth_buckets_are_pruned():
    """验证已回满的带宽桶被裁剪，只保留活跃身份的桶。"""
    from workspace_runtime_gateway.limits import HierarchicalBandwidthLimiter

    clock = MutableClock()

    async def advance(delay: float) -> None:
        """推进假时钟以模拟时间流逝。"""
        clock.value += delay

    limiter = HierarchicalBandwidthLimiter(
        limit_policy(), clock=clock, sleeper=advance
    )
    for index in range(5):
        await limiter.acquire(
            identity(
                stream_id=f"old-{index}",
                user_id=100 + index,
                workspace_id=str(uuid.uuid4()),
                host_id=str(uuid.uuid4()),
            ),
            1,
            plane="data",
            direction="ingress",
        )
    assert limiter.snapshot().tracked_buckets == 15

    clock.value += 61
    await limiter.acquire(
        identity(
            stream_id="current",
            user_id=999,
            workspace_id=str(uuid.uuid4()),
            host_id=str(uuid.uuid4()),
        ),
        1,
        plane="data",
        direction="ingress",
    )
    assert limiter.snapshot().tracked_buckets == 3


@pytest.mark.asyncio
async def test_http_requests_have_bounded_independent_rate_but_share_concurrency():
    """验证 HTTP 请求有独立的速率上限，但仍与工作区并发额度共享计数。"""
    from dataclasses import replace
    from workspace_runtime_gateway.limits import AdmissionRejected, GatewayAdmissionController

    clock = MutableClock()
    policy = limit_policy()
    controller = GatewayAdmissionController(replace(policy, data=replace(policy.data, http_requests=5)), clock=clock)
    for i in range(5):
        request = await controller.acquire(identity(stream_id=f"http-{i}"), plane="data", http_request=True)
        await request.release()
    with pytest.raises(AdmissionRejected) as rejected:
        await controller.acquire(identity(stream_id="http-overflow", workspace_id=OTHER_WORKSPACE_ID), plane="data", http_request=True)
    assert rejected.value.code == "http_request_rate_limit"
    assert rejected.value.retry_after == 10

    ws1 = await controller.acquire(identity(stream_id="ws-1"), plane="data")
    ws2 = await controller.acquire(identity(stream_id="ws-2"), plane="data")
    clock.value += 10.1
    with pytest.raises(AdmissionRejected) as rejected:
        await controller.acquire(identity(stream_id="http-concurrent"), plane="data", http_request=True)
    assert rejected.value.code == "workspace_connection_limit"
    await ws1.release()
    await ws2.release()
    for i in range(2):
        ws = await controller.acquire(identity(stream_id=f"new-ws-{i}"), plane="data")
        await ws.release()
    with pytest.raises(AdmissionRejected) as rejected:
        await controller.acquire(identity(stream_id="new-ws-overflow"), plane="data")
    assert rejected.value.code == "new_connection_rate_limit"
    request = await controller.acquire(identity(stream_id="http-new-window"), plane="data", http_request=True)
    await request.release()
    assert controller.snapshot().active_connections == 0



@pytest.mark.asyncio
async def test_http_request_limits_isolate_workspaces_and_users():
    """验证 HTTP 请求限额按全局、工作区与用户三层分别隔离计数。"""
    from dataclasses import replace
    from workspace_runtime_gateway.limits import AdmissionRejected, GatewayAdmissionController

    policy = limit_policy()
    controller = GatewayAdmissionController(
        replace(policy, data=replace(policy.data, http_requests=6, user_http_requests=4, workspace_http_requests=2)),
        clock=MutableClock(),
    )
    async def request(workspace_id=WORKSPACE_ID, user_id=42):
        """以指定工作区与用户身份申请并立即释放一次 HTTP 请求额度。"""
        lease = await controller.acquire(identity(stream_id="http", workspace_id=workspace_id, user_id=user_id),
                                         plane="data", http_request=True)
        await lease.release()

    await request()
    await request()
    with pytest.raises(AdmissionRejected):
        await request()
    await request(OTHER_WORKSPACE_ID)
    await request(OTHER_WORKSPACE_ID)
    third_workspace = "123e4567-e89b-12d3-a456-426614174019"
    with pytest.raises(AdmissionRejected):
        await request(third_workspace)
    await request(third_workspace, 43)
    await request(third_workspace, 43)
    with pytest.raises(AdmissionRejected):
        await request("123e4567-e89b-12d3-a456-426614174020", 44)
    assert controller.snapshot().active_connections == 0
