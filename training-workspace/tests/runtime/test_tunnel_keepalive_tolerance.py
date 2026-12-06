"""Gateway 主机隧道的 keepalive 容错边界测试。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator
from dataclasses import dataclass

import pytest

from workspace_runtime_gateway.metrics import GatewayMetrics
from workspace_runtime_gateway.tunnel import TunnelFrameCodec
from workspace_runtime_gateway.upstreams import GatewayHostTunnelConnection

from .test_control_tunnel import HOST_ID, HOST_INSTANCE_ID


@dataclass
class _SilentPeer:
    """只读取帧、从不回 PONG 的对端，用于验证超时策略。"""

    connection: GatewayHostTunnelConnection
    pings: list[bytes]


@dataclass
class _DelayedPeer:
    """按给定延迟回 PONG 的对端，用于验证迟到响应不被当成协议错误。"""

    connection: GatewayHostTunnelConnection
    pings: list[bytes]


@asynccontextmanager
async def _delayed_peer(
    *, timeout_seconds: float, first_delay_seconds: float,
) -> AsyncIterator[_DelayedPeer]:
    """建立真实回环连接：首个 PING 延迟回应，之后立即回应。

    这正是"事件循环繁忙导致一次 PONG 晚到"的真实形态：该 PONG 会在
    keepalive 已经判定超时之后才到达。修复前它会命中
    ``tunnel PONG has no matching PING`` 并直接关闭整条隧道。
    """

    pings: list[bytes] = []
    server_tasks: set[asyncio.Task[None]] = set()
    first = True

    async def consume(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal first
        task = asyncio.current_task()
        assert task is not None
        server_tasks.add(task)
        codec = TunnelFrameCodec(maximum_payload_bytes=16 * 1024 + 512)
        try:
            while True:
                frame = await codec.read(reader)
                if frame.frame_type != TunnelFrameCodec.PING:
                    continue
                pings.append(frame.payload)
                delay = first_delay_seconds if first else 0.0
                first = False
                token = frame.payload

                async def reply(payload: bytes = token, wait: float = delay) -> None:
                    await asyncio.sleep(wait)
                    try:
                        await codec.write(writer, TunnelFrameCodec.PONG, payload)
                    except (ConnectionError, asyncio.IncompleteReadError):
                        pass

                asyncio.create_task(reply())
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(consume, "127.0.0.1", 0)
    reader, writer = await asyncio.open_connection(
        "127.0.0.1", server.sockets[0].getsockname()[1]
    )
    connection = GatewayHostTunnelConnection(
        reader=reader,
        writer=writer,
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        maximum_streams_per_host=8,
        maximum_streams_per_workspace=4,
        maximum_frame_bytes=16 * 1024,
        maximum_window_bytes=64 * 1024,
        maximum_pending_bytes_per_stream=32 * 1024,
        metrics=GatewayMetrics(),
        keepalive_interval_seconds=0.05,
        keepalive_timeout_seconds=timeout_seconds,
    )
    serve_task = asyncio.create_task(connection.serve())
    try:
        yield _DelayedPeer(connection, pings)
    finally:
        await asyncio.wait_for(connection.close(), timeout=5)
        await asyncio.gather(serve_task, return_exceptions=True)
        server.close()
        await asyncio.gather(*tuple(server_tasks), return_exceptions=True)
        await server.wait_closed()


@asynccontextmanager
async def _silent_peer(*, timeout_seconds: float) -> AsyncIterator[_SilentPeer]:
    """建立真实回环连接，但服务端不回应任何 PING。"""

    pings: list[bytes] = []
    server_tasks: set[asyncio.Task[None]] = set()

    async def consume(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        server_tasks.add(task)
        codec = TunnelFrameCodec(maximum_payload_bytes=16 * 1024 + 512)
        try:
            while True:
                frame = await codec.read(reader)
                if frame.frame_type == TunnelFrameCodec.PING:
                    pings.append(frame.payload)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(consume, "127.0.0.1", 0)
    reader, writer = await asyncio.open_connection(
        "127.0.0.1", server.sockets[0].getsockname()[1]
    )
    connection = GatewayHostTunnelConnection(
        reader=reader,
        writer=writer,
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        maximum_streams_per_host=8,
        maximum_streams_per_workspace=4,
        maximum_frame_bytes=16 * 1024,
        maximum_window_bytes=64 * 1024,
        maximum_pending_bytes_per_stream=32 * 1024,
        metrics=GatewayMetrics(),
        keepalive_interval_seconds=0.01,
        keepalive_timeout_seconds=timeout_seconds,
    )
    serve_task = asyncio.create_task(connection.serve())
    try:
        yield _SilentPeer(connection, pings)
    finally:
        await asyncio.wait_for(connection.close(), timeout=5)
        await asyncio.gather(serve_task, return_exceptions=True)
        server.close()
        await asyncio.gather(*tuple(server_tasks), return_exceptions=True)
        await server.wait_closed()


@pytest.mark.asyncio
async def test_single_keepalive_timeout_keeps_tunnel_open() -> None:
    """单轮 PING 超时只是调度延迟，不应关闭隧道。"""
    async with _silent_peer(timeout_seconds=0.02) as peer:
        # 等到至少一次超时发生，再多观察几轮。
        for _ in range(200):
            if len(peer.pings) >= 2:
                break
            await asyncio.sleep(0.01)
        assert not peer.connection._multiplexer._writer.is_closing()
        assert peer.connection._keepalive_missed >= 1


@pytest.mark.asyncio
async def test_repeated_keepalive_timeouts_close_tunnel() -> None:
    """连续多轮无响应才判定链路失效并关闭隧道。"""
    async with _silent_peer(timeout_seconds=0.01) as peer:
        for _ in range(400):
            if peer.connection._multiplexer._writer.is_closing():
                break
            await asyncio.sleep(0.01)
        assert peer.connection._multiplexer._writer.is_closing()
        assert len(peer.pings) >= GatewayHostTunnelConnection._KEEPALIVE_MAX_MISSED


@pytest.mark.asyncio
async def test_late_pong_after_timeout_does_not_close_tunnel() -> None:
    """迟到 PONG 必须在容错窗口内被接受，不能升级为协议错误。

    真实场景：事件循环繁忙让某一轮 PONG 晚于 keepalive 超时才到达。修复前
    ``_handle_pong`` 找不到 token 就抛 ``TunnelProtocolError``，``serve()``
    随即关闭整条隧道——"容忍抖动"反而在抖动时立刻断链。
    """
    interval = 0.05
    timeout = 0.02
    # 延迟略超一轮 timeout、但远小于"3 轮 × interval"的判死窗口（0.15s），
    # 给慢机留足余量，同时确保 PONG 确实在超时之后才到达。
    async with _delayed_peer(
        timeout_seconds=timeout, first_delay_seconds=0.04,
    ) as peer:
        # 足够跨越首轮超时与迟到 PONG，再观察若干轮。
        for _ in range(200):
            if len(peer.pings) >= 3:
                break
            await asyncio.sleep(0.01)

        assert not peer.connection._multiplexer._writer.is_closing(), (
            "迟到的 PONG 不应导致隧道被关闭"
        )
        # 迟到的 PONG 曾被记入过期窗口：说明确实走了"超时后再到达"的路径，
        # 而不是恰好赶在超时前。
        assert peer.connection._expired_ping_tokens, (
            "用例未真正触发迟到路径（PONG 未越过 timeout）"
        )
        # 收到 PONG 后计数应被清零（说明它真的被当成本轮成功响应）。
        assert peer.connection._keepalive_missed == 0

        serve_task = peer.connection._keepalive_task
        assert serve_task is None or not serve_task.done()


@pytest.mark.asyncio
async def test_expired_ping_tokens_are_bounded() -> None:
    """过期 token 窗口必须有界，避免长期运行下无界增长。"""
    from workspace_runtime_gateway.upstreams import GatewayHostTunnelConnection as Conn

    assert Conn._EXPIRED_PING_LIMIT > 0
    async with _silent_peer(timeout_seconds=0.005) as peer:
        for _ in range(600):
            if peer.connection._multiplexer._writer.is_closing():
                break
            await asyncio.sleep(0.005)
        assert len(peer.connection._expired_ping_tokens) <= Conn._EXPIRED_PING_LIMIT
