"""校验网关隧道桥接回收的安全边界：不阻塞、不误伤、可重入且资源真正释放。

用真实回环连接驱动 ``GatewayHostTunnelConnection``，覆盖：关闭调用者被取消
后可重试至对端断开、被取消的心跳清理在重入关闭下仍完成多路复用器回收、
活跃 TCP 客户端与窗口背压都不阻塞关闭，以及单会话回收保留同主机其他工作区。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from urllib.parse import urlsplit

import pytest

from workspace_runtime_gateway.routes import GatewayRoute
from workspace_runtime_gateway.tunnel import RuntimeRouteBinding, TunnelFrameCodec
from workspace_runtime_gateway.upstreams import (
    GatewayHostTunnelConnection,
    TunnelUpstreamUnavailable,
)

from .test_control_tunnel import HOST_ID, HOST_INSTANCE_ID, LEASE_ID, WORKSPACE_ID


def test_bridge_cleanup_security_matrix_is_registered() -> None:
    """安全矩阵生成器收集插件自己的桥接回收边界。"""

    from scripts.generate_security_matrix import security_matrix

    entry = next(
        item for item in security_matrix()
        if item["id"] == "training_workspace.tunnel_bridge_cleanup"
    )
    assert entry["area"] == "training_workspace"
    assert entry["required_permissions"] == ["runtime.connect"]
    coverage = " ".join(entry["must_cover"])
    for boundary in (
        "活跃TCP客户端不会阻塞监听器关闭",
        "旧fencing移除拒绝且保持当前连接",
        "慢OPEN不阻断同Host控制消息及保活",
        "端口检查受Host并发预算和超时限制且超时归还配额",
        "入口双向EOF传递且客户端半关闭后保留上游响应",
    ):
        assert boundary in coverage


def _route(binding: RuntimeRouteBinding) -> GatewayRoute:
    """创建与实际绑定一致的活动路由。"""

    return GatewayRoute(
        route_id="123e4567-e89b-12d3-a456-426614174010",
        workspace_id=binding.workspace_id,
        host_id=binding.host_id,
        host_instance_id=binding.host_instance_id,
        lease_id=binding.lease_id,
        fencing_epoch=binding.fencing_epoch,
        placement_id="123e4567-e89b-12d3-a456-426614174005",
        placement_version=binding.placement_version,
        route_version=5,
        spec_sha256="a" * 64,
        endpoint_ref=f"runtime-endpoint://{HOST_ID}/{binding.workspace_id}",
        transport="reverse_tunnel",
        state="active",
        published_at=1000,
        revoked_at=None,
        revoke_reason=None,
        superseded_by_route_id=None,
    )


@dataclass
class _TunnelPeer:
    """记录真实隧道套接字收到的数据帧。"""

    connection: GatewayHostTunnelConnection
    data: list[bytes]
    changed: asyncio.Condition
    disconnected: asyncio.Event

    async def received(self, payload: bytes) -> None:
        """等待指定载荷实际经过多路复用器。"""

        async with self.changed:
            await asyncio.wait_for(
                self.changed.wait_for(
                    lambda: any(frame.endswith(payload) for frame in self.data)
                ),
                timeout=3,
            )


@asynccontextmanager
async def _tunnel_peer() -> AsyncIterator[_TunnelPeer]:
    """使用真实回环连接运行 Gateway 及接收端。"""

    data: list[bytes] = []
    changed = asyncio.Condition()
    disconnected = asyncio.Event()
    peers: set[asyncio.StreamWriter] = set()
    tasks: set[asyncio.Task[None]] = set()

    async def consume(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """持续读取真实协议帧，直到 Gateway 断开。"""

        task = asyncio.current_task()
        assert task is not None
        peers.add(writer)
        tasks.add(task)
        codec = TunnelFrameCodec(maximum_payload_bytes=16 * 1024 + 512)
        try:
            while True:
                frame = await codec.read(reader)
                if frame.frame_type == TunnelFrameCodec.DATA:
                    async with changed:
                        data.append(frame.payload)
                        changed.notify_all()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            await writer.wait_closed()
            peers.discard(writer)
            tasks.discard(task)
            disconnected.set()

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
    )
    try:
        yield _TunnelPeer(connection, data, changed, disconnected)
    finally:
        await asyncio.wait_for(connection.close(), timeout=5)
        server.close()
        for peer in tuple(peers):
            peer.transport.abort()
        await asyncio.gather(*tuple(tasks), return_exceptions=True)
        await server.wait_closed()


@pytest.mark.asyncio
async def test_cancelled_host_close_caller_can_retry_until_peer_disconnects() -> None:
    """关闭调用者中断后，同一主机连接仍能完成回收并向对端发送EOF。"""

    async with _tunnel_peer() as peer:
        connection = peer.connection
        started = asyncio.Event()
        cancelled = asyncio.Event()
        release = asyncio.Event()

        async def keepalive() -> None:
            """在心跳取消的清理阶段提供可重复的中断点。"""
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
                await release.wait()

        connection._keepalive_task = asyncio.create_task(keepalive())
        await asyncio.wait_for(started.wait(), timeout=3)
        closing = asyncio.create_task(connection.close())
        try:
            await asyncio.wait_for(cancelled.wait(), timeout=3)
            closing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await closing
            release.set()
            await asyncio.wait_for(connection.close(), timeout=5)
            await asyncio.wait_for(peer.disconnected.wait(), timeout=3)
        finally:
            release.set()
            await asyncio.gather(closing, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('reenter', (False, True))
async def test_connection_close_finishes_cancelled_keepalive_mux_cleanup(reenter: bool) -> None:
    """心跳关闭被取消后，重入关闭仍等待实际 TCP 与控制任务回收。"""

    async with _tunnel_peer() as peer:
        connection = peer.connection
        control_started = asyncio.Event()
        control_cancelled = asyncio.Event()
        release_control = asyncio.Event()

        async def control_worker() -> None:
            """把控制消费者的取消清理停在确定的交接点。"""

            control_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                control_cancelled.set()
                await release_control.wait()
                if reenter:
                    await connection._multiplexer.close()

        worker = asyncio.create_task(control_worker())
        connection._multiplexer._control_worker = worker
        await asyncio.wait_for(control_started.wait(), timeout=3)
        connection._keepalive_task = asyncio.create_task(connection._multiplexer.close())
        await asyncio.wait_for(control_cancelled.wait(), timeout=3)
        closing = asyncio.create_task(connection.close())
        try:
            await asyncio.sleep(0)
            release_control.set()
            await asyncio.wait_for(closing, timeout=5)
            await asyncio.wait_for(peer.disconnected.wait(), timeout=3)
            assert worker.done()
            assert connection._multiplexer._writer.is_closing()
            assert connection._multiplexer._close_task is not None
            assert connection._multiplexer._close_task.done()
            await connection._multiplexer.close()
        finally:
            release_control.set()
            if not closing.done():
                closing.cancel()
            await asyncio.gather(closing, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ("close", "remove", "replace", "stale_remove", "backpressure"))
async def test_active_bridge_cleanup_preserves_other_workspace(
    operation: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """活跃客户端不得阻塞关闭，单会话回收不得中断其他工作区。"""

    async with _tunnel_peer() as peer:
        connection = peer.connection
        binding = RuntimeRouteBinding(
            workspace_id=WORKSPACE_ID,
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            lease_id=LEASE_ID,
            fencing_epoch=7,
            placement_version=3,
            container_port=3000,
            transport="reverse_tunnel",
        )
        sibling = replace(binding, workspace_id="123e4567-e89b-12d3-a456-426614174099")
        clients: list[asyncio.StreamWriter] = []
        readers: list[asyncio.StreamReader] = []
        for item in (binding, sibling):
            connection.register_binding(item)
            upstream = await connection.resolve(_route(item))
            target = urlsplit(upstream.origin)
            reader, writer = await asyncio.open_connection(target.hostname, target.port)
            readers.append(reader)
            clients.append(writer)
            payload = item.workspace_id.encode()
            writer.write(payload)
            await writer.drain()
            await peer.received(payload)
        old_bridge = connection._bridges[WORKSPACE_ID]
        try:
            if operation == "backpressure":
                blocked = next(
                    stream for stream in connection._multiplexer._streams.values()
                    if stream.command.workspace_id == WORKSPACE_ID
                )
                original_acquire = blocked.acquire_send_credit
                waiting_for_credit = asyncio.Event()

                async def observe_credit_wait(size: int, *, timeout: float) -> None:
                    """只观察真实窗口等待，不修改窗口或原转发行为。"""

                    if size > blocked.send_credit:
                        waiting_for_credit.set()
                    await original_acquire(size, timeout=timeout)

                monkeypatch.setattr(blocked, "acquire_send_credit", observe_credit_wait)
                clients[0].write(b"x" * (128 * 1024))
                await clients[0].drain()
                await asyncio.wait_for(waiting_for_credit.wait(), timeout=3)
                assert not blocked._closed
            if operation == "close":
                await asyncio.wait_for(connection.close(), timeout=5)
            elif operation in {"remove", "backpressure"}:
                await asyncio.wait_for(
                    connection._remove_binding(WORKSPACE_ID, fencing_epoch=7), timeout=5
                )
            elif operation == "replace":
                newer = replace(binding, fencing_epoch=8, placement_version=4)
                connection.register_binding(newer)
                upstream = await asyncio.wait_for(connection.resolve(_route(newer)), timeout=5)
                target = urlsplit(upstream.origin)
                _, replacement = await asyncio.open_connection(target.hostname, target.port)
                clients.append(replacement)
                replacement.write(b"replacement-live")
                await replacement.drain()
                await peer.received(b"replacement-live")
            else:
                with pytest.raises(TunnelUpstreamUnavailable):
                    await connection._remove_binding(WORKSPACE_ID, fencing_epoch=6)
                clients[0].write(b"original-still-live")
                await clients[0].drain()
                await peer.received(b"original-still-live")

            if operation != "stale_remove":
                try:
                    assert await asyncio.wait_for(readers[0].read(1), timeout=3) == b""
                except ConnectionResetError:
                    assert operation == "backpressure"
                assert not old_bridge.server.is_serving()
                assert old_bridge.clients == set()
                assert old_bridge.tasks == set()
            if operation == "close":
                assert await asyncio.wait_for(readers[1].read(1), timeout=3) == b""
                assert connection._bridges == {}
                assert connection._dispatcher._writers == {}
                assert connection._multiplexer._streams == {}
            else:
                clients[1].write(b"sibling-still-live")
                await clients[1].drain()
                await peer.received(b"sibling-still-live")
                assert len(connection._bridges[sibling.workspace_id].clients) == 1
                if operation in {"remove", "backpressure"}:
                    assert len(connection._multiplexer._streams) == 1
        finally:
            for client in clients:
                client.close()
            await asyncio.gather(
                *(client.wait_closed() for client in clients), return_exceptions=True
            )
