"""校验网关到 Agent 反向隧道的上游解析、控制指令往返与启动结果处理。

覆盖：重连只接受完全匹配的缓存绑定、旧连接不能摘除新连接、冷重启把绑定
转交持久路由核对、真实 HTTP 经隧道桥到 Agent 运行时、过期路由绑定被拒、
停止超时覆盖保存与容器宽限期、卷操作与运行时缺席指令的帧往返，以及启动
结果按缓存推导启动模式、失败只影响对应待处理请求、伪造绑定字段被判协议错误。
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from pathlib import Path

import aiohttp
import pytest
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PrivateKey

from .test_control_tunnel import (
    HOST_ID,
    HOST_INSTANCE_ID,
    LEASE_ID,
    WORKSPACE_ID,
)
from workspace_runtime_gateway.tunnel import TunnelProtocolError
from .test_gateway_proxy import (
    exchange_cookie,
    proxy_policy,
    running_app,
    workspace_headers,
)


@pytest.mark.asyncio
async def test_gateway_reconnect_accepts_only_exact_cached_runtime_binding():
    """验证重连上报的绑定只有与缓存完全一致时才被接受，端口不同即拒绝。"""
    from workspace_runtime_gateway.tunnel import RuntimeRouteBinding
    from workspace_runtime_gateway.upstreams import GatewayTunnelUpstreamResolver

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

    class Connection:
        host_id = HOST_ID
        host_instance_id = HOST_INSTANCE_ID

        def bindings_snapshot(self):
            return (binding,)

        async def close(self):
            return None

    resolver = GatewayTunnelUpstreamResolver()
    await resolver.attach(Connection())
    await resolver.detach(HOST_ID, HOST_INSTANCE_ID)

    accepted = await resolver.reconcile_reconnect_bindings(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        bindings=(binding, replace(binding, container_port=3001)),
    )
    assert accepted == (binding,)
    await resolver.attach(Connection())
    assert await resolver.reconcile_reconnect_bindings(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        bindings=(replace(binding, container_port=3001),),
    ) == ()


@pytest.mark.asyncio
async def test_gateway_old_connection_cannot_detach_newer_connection():
    """验证携带旧连接对象的摘除请求不影响更新连接，只有当前连接才能被关闭。"""
    from workspace_runtime_gateway.upstreams import GatewayTunnelUpstreamResolver

    class Connection:
        host_id = HOST_ID
        host_instance_id = HOST_INSTANCE_ID

        def __init__(self):
            self.closed = False

        def bindings_snapshot(self):
            return ()

        async def close(self):
            self.closed = True

    resolver = GatewayTunnelUpstreamResolver()
    old = Connection()
    current = Connection()
    await resolver.attach(old)
    await resolver.attach(current)

    await resolver.detach(
        HOST_ID,
        HOST_INSTANCE_ID,
        expected_connection=old,
    )

    assert resolver._connections[HOST_ID] is current
    assert current.closed is False
    await resolver.detach(
        HOST_ID,
        HOST_INSTANCE_ID,
        expected_connection=current,
    )
    assert current.closed is True


@pytest.mark.asyncio
async def test_gateway_cold_restart_forwards_bindings_to_persistent_route_reconcile(
    tmp_path,
):
    """验证冷重启后候选绑定被转交持久路由核对，已发布的工作区路由重新生效。"""
    from workspace_runtime_gateway.routes import GatewayRouteRegistry
    from workspace_runtime_gateway.tunnel import RuntimeRouteBinding
    from workspace_runtime_gateway.upstreams import GatewayTunnelUpstreamResolver

    registry = GatewayRouteRegistry(tmp_path / "gateway.sqlite3")
    from .test_route_registry import publish_payload

    registry.publish(
        publish_payload(host_instance_id=HOST_INSTANCE_ID),
        now=1_752_355_200,
    )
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

    resolver = GatewayTunnelUpstreamResolver()
    candidates = await resolver.reconcile_reconnect_bindings(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        bindings=(binding,),
    )
    result = registry.reconcile_host_instance(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        bindings=tuple(
            {
                "workspace_id": item.workspace_id,
                "lease_id": item.lease_id,
                "fencing_epoch": item.fencing_epoch,
                "placement_version": item.placement_version,
            }
            for item in candidates
        ),
        now=1_752_355_201,
    )

    assert candidates == (binding,)
    assert [route.workspace_id for route in result.matched] == [WORKSPACE_ID]
    assert registry.current_route(WORKSPACE_ID) is not None


@pytest.mark.asyncio
async def test_gateway_tunnel_upstream_resolver_bridges_real_http_to_agent_runtime(
    tmp_path,
):
    """验证真实 HTTP 请求经隧道桥接到 Agent 运行时，并打通指标、事件与卷用量上报。"""
    from workspace_runtime_agent.control import LeaseLostPolicy, RuntimeLeaseWatchdog
    from workspace_runtime_agent.tunnel import (
        AgentControlMessageRouter,
        AgentRuntimeBinding,
        AgentRuntimeBindingRegistry,
        AgentRuntimeEventBinding,
        AgentTunnelEndpoint,
    )
    from workspace_runtime_agent.ipc import RuntimeIpcBinding, RuntimeIpcUnavailable
    from workspace_runtime_gateway.routes import GatewayRoute
    from workspace_runtime_gateway.metrics import GatewayMetrics
    from workspace_runtime_gateway.tunnel import RuntimeRouteBinding
    from workspace_runtime_gateway.upstreams import (
        GatewayHostTunnelConnection,
        GatewayTunnelUpstreamResolver,
        TunnelUpstreamUnavailable,
    )

    requests = []

    async def runtime_http(reader, writer):
        try:
            request = await reader.readuntil(b"\r\n\r\n")
            requests.append(request)
            body = b"runtime-ok"
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                + f"Content-Length: {len(body)}\r\n".encode()
                + b"Connection: close\r\n\r\n"
                + body
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    runtime_server = await asyncio.start_server(runtime_http, "127.0.0.1", 0)
    runtime_port = runtime_server.sockets[0].getsockname()[1]

    async def ignore(binding):
        return None

    watchdog = RuntimeLeaseWatchdog(
        policy=LeaseLostPolicy(30, 180, 180),
        clock=lambda: 1000,
        revoke_route=ignore,
        fence_runtime=ignore,
    )
    watchdog.register(
        workspace_id=WORKSPACE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
        placement_version=3,
        storage_mode="node_local",
        expires_at=1180,
    )
    bindings = AgentRuntimeBindingRegistry()
    bindings.register(
        AgentRuntimeBinding(
            workspace_id=WORKSPACE_ID,
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            lease_id=LEASE_ID,
            fencing_epoch=7,
            placement_version=3,
            container_port=runtime_port,
            state="running",
        )
    )
    endpoint = AgentTunnelEndpoint(
        bindings=bindings,
        control_router=AgentControlMessageRouter(
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            watchdog=watchdog,
            bindings=bindings,
            start_runtime=ignore,
            stop_runtime=ignore,
        ),
        maximum_streams_per_host=8,
        maximum_streams_per_workspace=4,
        maximum_frame_bytes=16 * 1024,
        maximum_window_bytes=64 * 1024,
        maximum_pending_bytes_per_stream=32 * 1024,
    )
    accepted_tasks = []

    async def accept_agent(reader, writer):
        task = asyncio.create_task(endpoint.serve(reader, writer))
        accepted_tasks.append(task)
        await task

    agent_server = await asyncio.start_server(accept_agent, "127.0.0.1", 0)
    gateway_reader, gateway_writer = await asyncio.open_connection(
        "127.0.0.1", agent_server.sockets[0].getsockname()[1]
    )
    binding = RuntimeRouteBinding(
        workspace_id=WORKSPACE_ID,
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
        placement_version=3,
        container_port=runtime_port,
        transport="reverse_tunnel",
    )
    runtime_events = []

    async def runtime_event_handler(event):
        runtime_events.append(event)
        return {"accepted": True}

    metrics = GatewayMetrics()
    connection = GatewayHostTunnelConnection(
        reader=gateway_reader,
        writer=gateway_writer,
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        maximum_streams_per_host=8,
        maximum_streams_per_workspace=4,
        maximum_frame_bytes=16 * 1024,
        maximum_window_bytes=64 * 1024,
        maximum_pending_bytes_per_stream=32 * 1024,
        runtime_event_handler=runtime_event_handler,
        metrics=metrics,
        keepalive_interval_seconds=0.01,
        keepalive_timeout_seconds=0.5,
    )
    connection.register_binding(binding)
    connection_task = asyncio.create_task(connection.serve())
    resolver = GatewayTunnelUpstreamResolver()
    await resolver.attach(connection)
    route = GatewayRoute(
        route_id="123e4567-e89b-12d3-a456-426614174010",
        workspace_id=WORKSPACE_ID,
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
        placement_id="123e4567-e89b-12d3-a456-426614174005",
        placement_version=3,
        route_version=5,
        spec_sha256="a" * 64,
        endpoint_ref=f"runtime-endpoint://{HOST_ID}/{WORKSPACE_ID}",
        transport="reverse_tunnel",
        state="active",
        published_at=1000,
        revoked_at=None,
        revoke_reason=None,
        superseded_by_route_id=None,
    )
    try:
        for _ in range(100):
            rendered = metrics.render()
            if 'workspace_gateway_tunnel_rtt_seconds_count' in rendered:
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("Gateway did not observe tunnel keepalive RTT")
        assert f'host="{HOST_ID}"' in rendered
        assert 'result="success"' in rendered
        event_result = await endpoint.send_runtime_event(
            RuntimeIpcBinding(
                workspace_id=WORKSPACE_ID,
                lease_id=LEASE_ID,
                fencing_epoch=7,
                placement_version=3,
                uid=1000,
                gid=1000,
                host_directory=Path("/run/workspace-runtime-agent/ipc/test/7"),
                host_socket=Path(
                    "/run/workspace-runtime-agent/ipc/test/7/control.sock"
                ),
            ),
            "activity",
            {"kind": "focus", "occurred_at": "2026-07-13T00:00:00Z"},
            "123e4567-e89b-42d3-a456-426614174099",
            int(time.time() * 1000) + 5000,
        )
        assert event_result == {"accepted": True}
        assert runtime_events == [
            {
                "resource_id": WORKSPACE_ID,
                "lease_id": LEASE_ID,
                "fencing_epoch": 7,
                "placement_version": 3,
                "event_type": "activity",
                "nonce": "123e4567-e89b-42d3-a456-426614174099",
                "deadline": runtime_events[0]["deadline"],
                "payload": {
                    "kind": "focus",
                    "occurred_at": "2026-07-13T00:00:00Z",
                },
            }
        ]

        bindings.unregister(WORKSPACE_ID, fencing_epoch=7)
        connection._bindings.unregister(WORKSPACE_ID, fencing_epoch=7)
        accounting_binding = AgentRuntimeEventBinding(
            workspace_id=WORKSPACE_ID,
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            lease_id=LEASE_ID,
            fencing_epoch=7,
            placement_version=3,
        )
        from workspace_runtime_contracts import (
            parse_runtime_start_command,
        )
        from .test_agent_runtime import start_payload
        from workspace_runtime_agent.main import _AgentVolumeUsageReporter
        from workspace_runtime_agent.state import AgentStateStore

        state = AgentStateStore(tmp_path / "accounting-agent.sqlite3")
        start = parse_runtime_start_command(start_payload())
        state.begin_start(start, now=1_752_355_200)
        state.mark_starting(start, writer_epoch=7, now=1_752_355_200)
        reporter = _AgentVolumeUsageReporter(
            state_store=state,
            endpoint_provider=lambda: endpoint,
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            clock_milliseconds=lambda: int(time.time() * 1000),
            nonce_factory=lambda: "123e4567-e89b-42d3-a456-426614174098",
        )
        usage = {
            "logical_bytes_used": 1024,
            "physical_bytes_used": 4096,
            "inodes_used": 8,
            "generation": 2,
            "measured_at": int(time.time()),
        }
        await reporter(WORKSPACE_ID, 7, usage)
        assert (
            int(time.time() * 1000) + 10_000
            <= runtime_events[-1]["deadline"]
            <= int(time.time() * 1000) + 15_000
        )
        assert runtime_events[-1] == {
            "resource_id": WORKSPACE_ID,
            "lease_id": LEASE_ID,
            "fencing_epoch": 7,
            "placement_version": 3,
            "event_type": "volume_usage",
            "nonce": "123e4567-e89b-42d3-a456-426614174098",
            "deadline": runtime_events[-1]["deadline"],
            "payload": {
                "logical_bytes_used": 1024,
                "physical_bytes_used": 4096,
                "inodes_used": 8,
                "generation": 2,
                "measured_at": runtime_events[-1]["payload"]["measured_at"],
            },
            "host_id": HOST_ID,
            "host_instance_id": HOST_INSTANCE_ID,
        }
        retry_reporter = _AgentVolumeUsageReporter(
            state_store=state,
            endpoint_provider=lambda: endpoint,
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            clock_milliseconds=lambda: int(time.time() * 1000),
            nonce_factory=lambda: "123e4567-e89b-42d3-a456-426614174096",
        )
        await retry_reporter(WORKSPACE_ID, 7, usage)
        rendered_metrics = connection._metrics.render()
        assert "workspace_runtime_volume_scans_total" in rendered_metrics
        assert (
            f'workspace_runtime_volume_scans_total{{host="{HOST_ID}",'
            'result="success",error_type="none"} 1'
            in rendered_metrics
        )
        assert (
            f'workspace_runtime_volume_scanned_bytes_total{{host="{HOST_ID}",'
            'kind="logical"} 1024'
            in rendered_metrics
        )
        assert 'kind="logical"' in rendered_metrics
        assert "workspace_id" not in rendered_metrics
        with pytest.raises(RuntimeIpcUnavailable, match="stale"):
            await endpoint.send_runtime_event(
                accounting_binding,
                "activity",
                {"kind": "focus", "occurred_at": "2026-07-13T00:00:00Z"},
                "123e4567-e89b-42d3-a456-426614174097",
                int(time.time() * 1000) + 5000,
            )
        bindings.register(
            AgentRuntimeBinding(
                workspace_id=WORKSPACE_ID,
                host_id=HOST_ID,
                host_instance_id=HOST_INSTANCE_ID,
                lease_id=LEASE_ID,
                fencing_epoch=7,
                placement_version=3,
                container_port=runtime_port,
                state="running",
            )
        )
        connection.register_binding(binding)

        upstream = await resolver.resolve(route)
        assert upstream.origin.startswith("http://127.0.0.1:")
        async with aiohttp.ClientSession() as client:
            async with client.get(f"{upstream.origin}/") as response:
                assert response.status == 200
                assert await response.text() == "runtime-ok"
        assert requests and requests[0].startswith(b"GET / HTTP/1.1")

        from workspace_runtime_gateway.app import create_gateway_app
        from workspace_runtime_gateway.routes import GatewayRouteRegistry
        from workspace_runtime_gateway.security import GatewayTicketVerifier

        database = tmp_path / "gateway.sqlite3"
        GatewayRouteRegistry(database).publish(
            {
                "schema_version": 1,
                "route_id": route.route_id,
                "resource_id": route.workspace_id,
                "host_id": route.host_id,
                "host_instance_id": route.host_instance_id,
                "lease_id": route.lease_id,
                "fencing_epoch": route.fencing_epoch,
                "placement_id": route.placement_id,
                "placement_version": route.placement_version,
                "route_version": route.route_version,
                "spec_sha256": route.spec_sha256,
                "endpoint_ref": route.endpoint_ref,
                "transport": route.transport,
                "idempotency_key": "tunnel-proxy-route-0001",
            },
            now=1_752_355_200,
        )
        signing_key = MLDSA87PrivateKey.generate()
        app = create_gateway_app(
            database=database,
            ticket_verifier=GatewayTicketVerifier(
                public_keys={"proxy-key": signing_key.public_key()},
                audience="resource-gateway",
                max_ttl_seconds=60,
            ),
            upstream_resolver=resolver,
            limit_policy=proxy_policy(request_bytes=1024),
            public_origin="https://panel.example.com",
            session_ttl_seconds=7200,
            clock=lambda: 1_752_355_200,
        )
        async with running_app(app) as gateway_url, aiohttp.ClientSession() as client:
            cookie = await exchange_cookie(client, gateway_url, signing_key)
            response = await client.get(
                f"{gateway_url}/",
                headers=workspace_headers(cookie),
            )
            assert response.status == 200
            assert await response.text() == "runtime-ok"

        await resolver.detach(HOST_ID, HOST_INSTANCE_ID)
        with pytest.raises(TunnelUpstreamUnavailable):
            await resolver.resolve(route)
    finally:
        await resolver.close()
        await connection.close()
        assert gateway_writer.is_closing(), "Host close left the tunnel socket open"
        if not connection_task.done():
            connection_task.cancel()
        for task in (connection_task, *accepted_tasks):
            if not task.done():
                task.cancel()
        # ``wait_for`` 会把内部任务的 CancelledError 重新包装成 TimeoutError，
        # 使清理阶段报出与真实原因无关的失败。先 gather 再按超时约束类别判断。
        gathered = asyncio.gather(
            connection_task, *accepted_tasks, return_exceptions=True,
        )
        try:
            await asyncio.wait_for(asyncio.shield(gathered), timeout=5)
        except asyncio.TimeoutError:  # pragma: no cover - 仅在任务真卡住时触发
            gathered.cancel()
        agent_server.close()
        runtime_server.close()
        await agent_server.wait_closed()
        await runtime_server.wait_closed()


@pytest.mark.asyncio
async def test_gateway_tunnel_resolver_rejects_stale_route_binding():
    """验证路由的 fencing epoch 与已注册绑定不一致时拒绝解析，直连传输按自身策略匹配。"""
    from workspace_runtime_gateway.routes import GatewayRoute
    from workspace_runtime_gateway.tunnel import RuntimeRouteBinding
    from workspace_runtime_gateway.upstreams import (
        GatewayTunnelBindingRegistry,
        TunnelUpstreamUnavailable,
    )

    registry = GatewayTunnelBindingRegistry(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
    )
    binding = RuntimeRouteBinding(
        workspace_id=WORKSPACE_ID,
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=8,
        placement_version=4,
        container_port=3000,
        transport="reverse_tunnel",
    )
    registry.register(binding)
    stale_route = GatewayRoute(
        route_id="123e4567-e89b-12d3-a456-426614174010",
        workspace_id=WORKSPACE_ID,
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
        placement_id="123e4567-e89b-12d3-a456-426614174005",
        placement_version=3,
        route_version=5,
        spec_sha256="a" * 64,
        endpoint_ref=f"runtime-endpoint://{HOST_ID}/{WORKSPACE_ID}",
        transport="reverse_tunnel",
        state="active",
        published_at=1000,
        revoked_at=None,
        revoke_reason=None,
        superseded_by_route_id=None,
    )
    with pytest.raises(TunnelUpstreamUnavailable):
        registry.resolve(stale_route)

    direct_registry = GatewayTunnelBindingRegistry(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        transport="direct",
    )
    direct_binding = RuntimeRouteBinding(
        workspace_id=WORKSPACE_ID,
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
        placement_version=3,
        container_port=3000,
        transport="direct",
    )
    direct_registry.register(direct_binding)
    direct_route = replace(stale_route, fencing_epoch=7, transport="direct")
    assert direct_registry.resolve(direct_route) == direct_binding


@pytest.mark.parametrize(
    ("grace_seconds", "expected_timeout"),
    ((0, 30.0), (1, 30.0), (30, 75.0), (300, 615.0)),
)
def test_gateway_stop_timeout_covers_save_and_container_grace_periods(
    grace_seconds, expected_timeout
):
    """验证停止控制超时按宽限期线性放大，足以覆盖保存与容器优雅停止窗口。"""
    from workspace_runtime_contracts import parse_runtime_stop_command
    from workspace_runtime_gateway.upstreams import _stop_control_timeout_seconds

    command = parse_runtime_stop_command(
        {
            "request_id": "123e4567-e89b-12d3-a456-426614174030",
            "idempotency_key": f"runtime-stop-timeout-{grace_seconds}",
            "lease_id": LEASE_ID,
            "workspace_id": WORKSPACE_ID,
            "placement_version": 3,
            "fencing_epoch": 7,
            "grace_seconds": grace_seconds,
            "reason": "user_requested",
        }
    )

    assert _stop_control_timeout_seconds(command) == expected_timeout


@pytest.mark.asyncio
async def test_gateway_retries_signed_stop_after_route_binding_was_already_removed():
    """验证路由绑定已被移除后，签名停止指令仍能下发并清空待处理记录。"""
    from workspace_runtime_contracts import (
        parse_runtime_stop_command,
    )
    from workspace_runtime_gateway.metrics import GatewayMetrics
    from workspace_runtime_gateway.upstreams import GatewayHostTunnelConnection

    command = parse_runtime_stop_command(
        {
            "request_id": "123e4567-e89b-12d3-a456-426614174031",
            "idempotency_key": "runtime-stop-retry-0001",
            "lease_id": LEASE_ID,
            "workspace_id": WORKSPACE_ID,
            "placement_version": 3,
            "fencing_epoch": 7,
            "grace_seconds": 30,
            "reason": "user_requested",
        }
    )
    connection = object.__new__(GatewayHostTunnelConnection)
    connection.host_id = HOST_ID
    connection._closed = False
    connection._pending_controls = {}
    connection._monotonic = lambda: 1.0
    connection._metrics = GatewayMetrics()
    connection._bindings = type(
        "Bindings",
        (),
        {"route_binding": lambda self, workspace_id: None},
    )()
    sent = []

    class Sender:
        async def send_runtime_stop(self, value):
            sent.append(value)
            connection._pending_controls[value.request_id].future.set_result(None)

    connection._control_sender = Sender()

    await connection.stop_runtime(command)

    assert sent == [command]
    assert connection._pending_controls == {}


@pytest.mark.asyncio
async def test_gateway_stop_notice_round_trips_result_and_rejects_stale_binding():
    """stop_notice 经隧道发送并解析 Agent 回传的 notified 结果。

    同时验证绑定 epoch 与请求不一致时以 binding differs 拒绝，不会派发指令。
    """
    from workspace_runtime_contracts import (
        parse_runtime_stop_notice_command,
    )
    from workspace_runtime_gateway.metrics import GatewayMetrics
    from workspace_runtime_gateway.tunnel import RuntimeRouteBinding
    from workspace_runtime_gateway.upstreams import (
        GatewayHostTunnelConnection,
        TunnelUpstreamUnavailable,
    )

    command = parse_runtime_stop_notice_command(
        {
            "request_id": "123e4567-e89b-12d3-a456-426614174030",
            "idempotency_key": "runtime-stop-notice-connection-0001",
            "lease_id": LEASE_ID,
            "workspace_id": WORKSPACE_ID,
            "placement_version": 3,
            "fencing_epoch": 7,
            "countdown_seconds": 120,
            "reason": "max_runtime",
            "cancellable": False,
        }
    )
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

    class Bindings:
        def route_binding(self, workspace_id):
            return binding if workspace_id == WORKSPACE_ID else None

    connection = object.__new__(GatewayHostTunnelConnection)
    connection.host_id = HOST_ID
    connection.host_instance_id = HOST_INSTANCE_ID
    connection._closed = False
    connection._pending_controls = {}
    connection._monotonic = lambda: 1.0
    connection._metrics = GatewayMetrics()
    connection._bindings = Bindings()
    sent = []

    class Sender:
        async def send_runtime_stop_notice(self, value):
            sent.append(value)
            connection._pending_controls[value.request_id].future.set_result(True)

    connection._control_sender = Sender()

    assert await connection.notify_stop_imminent(command) is True
    assert sent == [command]
    assert connection._pending_controls == {}

    stale_binding = RuntimeRouteBinding(
        workspace_id=WORKSPACE_ID,
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=8,
        placement_version=3,
        container_port=3000,
        transport="reverse_tunnel",
    )
    stale_connection = object.__new__(GatewayHostTunnelConnection)
    stale_connection.host_id = HOST_ID
    stale_connection.host_instance_id = HOST_INSTANCE_ID
    stale_connection._closed = False
    stale_connection._pending_controls = {}
    stale_connection._monotonic = lambda: 1.0
    stale_connection._metrics = GatewayMetrics()
    stale_connection._bindings = type(
        "Bindings",
        (),
        {"route_binding": lambda self, workspace_id: stale_binding},
    )()

    class RaisingSender:
        async def send_runtime_stop_notice(self, value):
            raise AssertionError("stale binding must not dispatch")

    stale_connection._control_sender = RaisingSender()
    with pytest.raises(TunnelUpstreamUnavailable, match="binding differs"):
        await stale_connection.notify_stop_imminent(command)


@pytest.mark.asyncio
async def test_gateway_routes_volume_operation_over_host_control_tunnel():
    """验证卷操作指令经主机控制隧道下发，并把 Agent 回传结果原样返回。"""
    from workspace_runtime_contracts import (
        parse_runtime_volume_command,
    )
    from .test_gateway_management import volume_command
    from workspace_runtime_gateway.metrics import GatewayMetrics
    from workspace_runtime_gateway.upstreams import GatewayHostTunnelConnection

    command = parse_runtime_volume_command(
        volume_command("migrate"),
        operation="migrate",
    )
    connection = object.__new__(GatewayHostTunnelConnection)
    connection.host_id = HOST_ID
    connection.host_instance_id = HOST_INSTANCE_ID
    connection._closed = False
    connection._pending_controls = {}
    connection._monotonic = lambda: 1.0
    connection._metrics = GatewayMetrics()
    sent = []

    class Sender:
        async def send_volume_operation(self, operation, value):
            sent.append((operation, value))
            connection._pending_controls[value.request_id].future.set_result({
                "workspace_id": value.workspace_id,
                "recovery_ref": value.recovery_ref,
                "volume_ref": value.volume_ref,
                "target_config_schema_version": value.target_config_schema_version,
                "target_volume_schema_version": value.target_volume_schema_version,
                "healthcheck_passed": True,
            })

    connection._control_sender = Sender()

    result = await connection.volume_operation("migrate", command)

    assert result["healthcheck_passed"] is True
    assert sent == [("migrate", command)]
    assert connection._pending_controls == {}


@pytest.mark.asyncio
async def test_volume_operation_round_trips_gateway_and_agent_control_frames():
    """验证卷迁移、恢复点删除与卷删除三类操作在网关与 Agent 之间帧往返一致。"""
    from workspace_runtime_contracts import (
        parse_runtime_volume_command,
    )
    from .test_gateway_management import volume_command
    from workspace_runtime_agent.control import LeaseLostPolicy, RuntimeLeaseWatchdog
    from workspace_runtime_agent.tunnel import (
        AgentControlMessageRouter,
        AgentRuntimeBindingRegistry,
        AgentTunnelEndpoint,
    )
    from workspace_runtime_gateway.upstreams import (
        GatewayHostTunnelConnection,
        GatewayTunnelUpstreamResolver,
    )

    async def ignore(_value):
        return None

    async def migrate(command):
        return {
            "workspace_id": command.workspace_id,
            "recovery_ref": command.recovery_ref,
            "volume_ref": command.volume_ref,
            "target_config_schema_version": command.target_config_schema_version,
            "target_volume_schema_version": command.target_volume_schema_version,
            "healthcheck_passed": True,
        }

    async def delete(command):
        return {
            "workspace_id": command.workspace_id,
            "recovery_ref": command.recovery_ref,
            "volume_ref": command.volume_ref,
            "deleted": True,
        }

    async def delete_volume(command):
        return {
            "workspace_id": command.workspace_id,
            "volume_ref": command.volume_ref,
            "deleted": True,
        }

    bindings = AgentRuntimeBindingRegistry()
    watchdog = RuntimeLeaseWatchdog(
        policy=LeaseLostPolicy(30, 180, 180),
        clock=lambda: 1000,
        revoke_route=ignore,
        fence_runtime=ignore,
    )
    endpoint = AgentTunnelEndpoint(
        bindings=bindings,
        control_router=AgentControlMessageRouter(
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            watchdog=watchdog,
            bindings=bindings,
            start_runtime=ignore,
            stop_runtime=ignore,
            create_recovery_point=ignore,
            migrate_volume=migrate,
            restore_recovery_point=ignore,
            delete_recovery_point=delete,
            delete_volume=delete_volume,
        ),
        maximum_streams_per_host=8,
        maximum_streams_per_workspace=4,
        maximum_frame_bytes=16 * 1024,
        maximum_window_bytes=64 * 1024,
        maximum_pending_bytes_per_stream=32 * 1024,
    )
    endpoint_tasks = []

    async def accept_agent(reader, writer):
        task = asyncio.create_task(endpoint.serve(reader, writer))
        endpoint_tasks.append(task)
        await task

    agent_server = await asyncio.start_server(accept_agent, "127.0.0.1", 0)
    reader, writer = await asyncio.open_connection(
        "127.0.0.1",
        agent_server.sockets[0].getsockname()[1],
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
    connection_task = asyncio.create_task(connection.serve())
    resolver = GatewayTunnelUpstreamResolver()
    await resolver.attach(connection)
    command = parse_runtime_volume_command(
        volume_command("migrate"),
        operation="migrate",
    )
    try:
        result = await resolver.volume_operation(
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            operation="migrate",
            command=command,
        )
        assert result["healthcheck_passed"] is True
        assert result["workspace_id"] == command.workspace_id
        delete_command = parse_runtime_volume_command(
            volume_command("recovery.delete"),
            operation="recovery.delete",
        )
        deleted = await resolver.volume_operation(
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            operation="recovery.delete",
            command=delete_command,
        )
        assert deleted["deleted"] is True
        assert deleted["recovery_ref"] == delete_command.recovery_ref
        volume_delete_command = parse_runtime_volume_command(
            volume_command("delete"),
            operation="delete",
        )
        volume_deleted = await resolver.volume_operation(
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            operation="delete",
            command=volume_delete_command,
        )
        assert volume_deleted == {
            "workspace_id": volume_delete_command.workspace_id,
            "volume_ref": volume_delete_command.volume_ref,
            "deleted": True,
        }
    finally:
        await resolver.close()
        await connection.close()
        if not connection_task.done():
            connection_task.cancel()
        await asyncio.gather(
            connection_task,
            *endpoint_tasks,
            return_exceptions=True,
        )
        agent_server.close()
        await agent_server.wait_closed()


@pytest.mark.asyncio
async def test_runtime_absence_round_trips_gateway_and_agent_control_frames():
    """验证确保运行时缺席的指令帧往返正确，且两侧绑定都被清理。"""
    from workspace_runtime_contracts import (
        parse_runtime_ensure_absent_command,
    )
    from workspace_runtime_agent.control import LeaseLostPolicy, RuntimeLeaseWatchdog
    from workspace_runtime_agent.tunnel import (
        AgentControlMessageRouter,
        AgentRuntimeBinding,
        AgentRuntimeBindingRegistry,
        AgentTunnelEndpoint,
    )
    from workspace_runtime_gateway.tunnel import RuntimeRouteBinding
    from workspace_runtime_gateway.upstreams import (
        GatewayHostTunnelConnection,
        GatewayTunnelUpstreamResolver,
    )

    async def ignore(_value):
        return None

    calls = []

    async def ensure_absent(command):
        calls.append(command)
        return {
            "workspace_id": command.workspace_id,
            "maximum_fencing_epoch": command.maximum_fencing_epoch,
            "absent": True,
        }

    bindings = AgentRuntimeBindingRegistry()
    bindings.register(
        AgentRuntimeBinding(
            workspace_id=WORKSPACE_ID,
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            lease_id=LEASE_ID,
            fencing_epoch=7,
            placement_version=3,
            container_port=3000,
            state="running",
            local_port=3000,
        )
    )
    watchdog = RuntimeLeaseWatchdog(
        policy=LeaseLostPolicy(30, 180, 180),
        clock=lambda: 1000,
        revoke_route=ignore,
        fence_runtime=ignore,
    )
    watchdog.register(
        workspace_id=WORKSPACE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
        placement_version=3,
        storage_mode="node_local",
        expires_at=1180,
    )
    endpoint = AgentTunnelEndpoint(
        bindings=bindings,
        control_router=AgentControlMessageRouter(
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            watchdog=watchdog,
            bindings=bindings,
            start_runtime=ignore,
            stop_runtime=ignore,
            ensure_runtime_absent=ensure_absent,
        ),
        maximum_streams_per_host=8,
        maximum_streams_per_workspace=4,
        maximum_frame_bytes=16 * 1024,
        maximum_window_bytes=64 * 1024,
        maximum_pending_bytes_per_stream=32 * 1024,
    )
    endpoint_tasks = []

    async def accept_agent(reader, writer):
        task = asyncio.create_task(endpoint.serve(reader, writer))
        endpoint_tasks.append(task)
        await task

    agent_server = await asyncio.start_server(accept_agent, "127.0.0.1", 0)
    reader, writer = await asyncio.open_connection(
        "127.0.0.1",
        agent_server.sockets[0].getsockname()[1],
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
    connection.register_binding(
        RuntimeRouteBinding(
            workspace_id=WORKSPACE_ID,
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            lease_id=LEASE_ID,
            fencing_epoch=7,
            placement_version=3,
            container_port=3000,
            transport="reverse_tunnel",
        )
    )
    connection_task = asyncio.create_task(connection.serve())
    resolver = GatewayTunnelUpstreamResolver()
    await resolver.attach(connection)
    command = parse_runtime_ensure_absent_command(
        {
            "schema_version": 1,
            "request_id": "123e4567-e89b-12d3-a456-426614174071",
            "workspace_id": WORKSPACE_ID,
            "lease_id": LEASE_ID,
            "maximum_fencing_epoch": 7,
            "placement_version": 3,
            "reason": "lease_expired",
        }
    )
    try:
        result = await resolver.ensure_runtime_absent(
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            command=command,
        )
        assert result == {
            "workspace_id": WORKSPACE_ID,
            "maximum_fencing_epoch": 7,
            "absent": True,
        }
        assert calls == [command]
        assert connection.bindings_snapshot() == ()
        assert bindings.route(WORKSPACE_ID) is None
    finally:
        await resolver.close()
        await connection.close()
        if not connection_task.done():
            connection_task.cancel()
        await asyncio.gather(
            connection_task,
            *endpoint_tasks,
            return_exceptions=True,
        )
        agent_server.close()
        await agent_server.wait_closed()
def test_runtime_start_timeout_covers_agent_health_check_window():
    """验证运行时启动超时上限大于 Agent 健康检查窗口，避免过早放弃。"""
    from workspace_runtime_gateway.upstreams import GatewayHostTunnelConnection

    assert GatewayHostTunnelConnection.RUNTIME_START_TIMEOUT_SECONDS > 60


@pytest.mark.asyncio
async def test_gateway_stop_result_fast_path_only_accepts_matching_pending_stop(monkeypatch):
    """验证控制结果快路径只处理操作与请求号都匹配的待处理停止，其余交回慢路径。"""
    from types import SimpleNamespace

    from workspace_runtime_gateway.upstreams import GatewayHostTunnelConnection

    connection = object.__new__(GatewayHostTunnelConnection)
    stop_request_id = "b5d392e3-c3e6-43c4-a4a0-123456789abc"
    connection._pending_controls = {
        stop_request_id: SimpleNamespace(operation="stop"),
    }
    received: list[bytes] = []

    async def handle(data: bytes) -> None:
        received.append(data)

    monkeypatch.setattr(connection, "_handle_control_result", handle)
    matching = json.dumps(
        {
            "type": "runtime_result",
            "operation": "stop",
            "request_id": stop_request_id,
        }
    ).encode()
    assert await connection._handle_control_fast_path(matching) is True
    assert received == [matching]

    assert await connection._handle_control_fast_path(
        json.dumps(
            {
                "type": "runtime_result",
                "operation": "start",
                "request_id": stop_request_id,
            }
        ).encode()
    ) is False
    assert await connection._handle_control_fast_path(
        json.dumps(
            {
                "type": "runtime_result",
                "operation": "stop",
                "request_id": "24b81e48-8fca-4b7c-8be5-123456789abc",
            }
        ).encode()
    ) is False


@pytest.mark.asyncio
async def test_runtime_start_timeout_keeps_late_result_bounded_for_reconciliation():
    """验证启动超时后保留有界的迟到结果通道，迟到结果仍能被用于路由核对。"""
    from workspace_runtime_contracts import (
        parse_runtime_start_command,
    )
    from .test_agent_runtime import start_payload
    from workspace_runtime_gateway.metrics import GatewayMetrics
    from workspace_runtime_gateway.upstreams import (
        GatewayHostTunnelConnection,
        GatewayTunnelBindingRegistry,
    )

    command = parse_runtime_start_command(start_payload())

    class Sender:
        """记录启动下发入参的假控制发送端，断言不透传密钥值。"""

        async def send_runtime_start(self, _command, *, secret_values):
            assert secret_values == {}

    connection = object.__new__(GatewayHostTunnelConnection)
    connection.host_id = command.lease.host_id
    connection.host_instance_id = HOST_INSTANCE_ID
    connection._closed = False
    connection._pending_controls = {}
    connection._abandoned_start_requests = set()
    connection._control_sender = Sender()
    connection._monotonic = time.monotonic
    connection._metrics = GatewayMetrics()
    connection._bindings = GatewayTunnelBindingRegistry(
        host_id=command.lease.host_id,
        host_instance_id=HOST_INSTANCE_ID,
        transport="reverse_tunnel",
    )
    connection._runtime_ids = {}

    with pytest.raises(asyncio.TimeoutError):
        await connection.start_runtime(
            command,
            secret_values={},
            timeout_seconds=0.001,
        )

    assert command.request_id in connection._pending_controls
    assert command.request_id in connection._abandoned_start_requests
    assert not connection._pending_controls[command.request_id].future.cancelled()

    await connection._handle_control_result(
        json.dumps(
            {
                "schema_version": 1,
                "type": "runtime_result",
                "operation": "start",
                "host_id": command.lease.host_id,
                "host_instance_id": HOST_INSTANCE_ID,
                "request_id": command.request_id,
                "workspace_id": command.spec.workspace_id,
                "lease_id": command.lease.lease_id,
                "fencing_epoch": command.lease.fencing_epoch,
                "placement_version": command.lease.placement_version,
                "runtime_id": command.lease.runtime_id,
                "container_port": command.spec.container_port,
                "state": "running",
                "forced_with_unsaved_risk": False,
                "error_code": None,
                "reused": False,
                "observability": {
                    "startup_phases": [
                        {"phase": "volume_mount", "duration_seconds": 0.25},
                        {"phase": "volume_scan", "duration_seconds": 0.1},
                        {"phase": "container", "duration_seconds": 1.25},
                        {"phase": "extension", "duration_seconds": 0.5},
                    ],
                    "cache": [
                        {"cache_kind": "image", "result": "hit"},
                        {"cache_kind": "volume", "result": "miss"},
                    ],
                    "failure": None,
                    "rollback": None,
                },
            }
        ).encode()
    )

    assert command.request_id not in connection._pending_controls
    assert command.request_id not in connection._abandoned_start_requests
    assert connection._bindings.route_binding(command.spec.workspace_id) is not None


@pytest.mark.asyncio
async def test_gateway_start_result_returns_cache_derived_mode_and_records_phases():
    """验证启动结果按缓存命中情况推导启动模式，并把各阶段耗时记入指标。"""
    from types import SimpleNamespace

    from workspace_runtime_contracts import (
        parse_runtime_start_command,
    )
    from .test_agent_runtime import start_payload
    from workspace_runtime_gateway.metrics import GatewayMetrics
    from workspace_runtime_gateway.upstreams import (
        GatewayHostTunnelConnection,
        GatewayTunnelBindingRegistry,
    )

    command = parse_runtime_start_command(start_payload())
    connection = object.__new__(GatewayHostTunnelConnection)
    connection.host_id = command.lease.host_id
    connection.host_instance_id = HOST_INSTANCE_ID
    connection._bindings = GatewayTunnelBindingRegistry(
        host_id=command.lease.host_id,
        host_instance_id=HOST_INSTANCE_ID,
        transport="reverse_tunnel",
    )
    connection._runtime_ids = {}
    connection._metrics = GatewayMetrics()
    connection._abandoned_start_requests = set()
    pending = asyncio.get_running_loop().create_future()
    connection._pending_controls = {
        command.request_id: SimpleNamespace(
            operation="start",
            command=command,
            future=pending,
        )
    }

    await connection._handle_control_result(
        json.dumps(
            {
                "schema_version": 1,
                "type": "runtime_result",
                "operation": "start",
                "host_id": command.lease.host_id,
                "host_instance_id": HOST_INSTANCE_ID,
                "request_id": command.request_id,
                "workspace_id": command.spec.workspace_id,
                "lease_id": command.lease.lease_id,
                "fencing_epoch": command.lease.fencing_epoch,
                "placement_version": command.lease.placement_version,
                "runtime_id": command.lease.runtime_id,
                "container_port": command.spec.container_port,
                "state": "running",
                "forced_with_unsaved_risk": False,
                "error_code": None,
                "reused": False,
                    "observability": {
                        "startup_phases": [
                            {"phase": "volume_mount", "duration_seconds": 0.25},
                            {"phase": "volume_scan", "duration_seconds": 0.1},
                            {"phase": "container", "duration_seconds": 1.25},
                            {"phase": "extension", "duration_seconds": 0.5},
                    ],
                    "cache": [
                        {"cache_kind": "image", "result": "hit"},
                            {"cache_kind": "volume", "result": "miss"},
                        ],
                        "failure": None,
                        "rollback": None,
                    },
            }
        ).encode()
    )

    assert await pending == {"startup_mode": "new_cached"}
    assert connection._bindings.route_binding(WORKSPACE_ID) is not None
    rendered = connection._metrics.render()
    assert 'phase="container",result="success",error_type="none",mode="new_cached"' in rendered


@pytest.mark.asyncio
async def test_gateway_start_result_accepts_image_miss_pull_bytes_for_r48_progress():
    """R48：镜像 miss 时 cache observation 携带 downloaded_bytes / total_bytes。

    网关必须接受这些可选字段并把 startup_mode 解析为 new_uncached；命中时
    附带字节字段必须被拒绝。
    """
    from types import SimpleNamespace

    from workspace_runtime_contracts import (
        parse_runtime_start_command,
    )
    from .test_agent_runtime import start_payload
    from workspace_runtime_gateway.metrics import GatewayMetrics
    from workspace_runtime_gateway.upstreams import (
        GatewayHostTunnelConnection,
        GatewayTunnelBindingRegistry,
    )

    command = parse_runtime_start_command(start_payload())
    connection = object.__new__(GatewayHostTunnelConnection)
    connection.host_id = command.lease.host_id
    connection.host_instance_id = HOST_INSTANCE_ID
    connection._bindings = GatewayTunnelBindingRegistry(
        host_id=command.lease.host_id,
        host_instance_id=HOST_INSTANCE_ID,
        transport="reverse_tunnel",
    )
    connection._runtime_ids = {}
    connection._metrics = GatewayMetrics()
    connection._abandoned_start_requests = set()
    pending = asyncio.get_running_loop().create_future()
    connection._pending_controls = {
        command.request_id: SimpleNamespace(
            operation="start",
            command=command,
            future=pending,
        )
    }

    await connection._handle_control_result(
        json.dumps(
            {
                "schema_version": 1,
                "type": "runtime_result",
                "operation": "start",
                "host_id": command.lease.host_id,
                "host_instance_id": HOST_INSTANCE_ID,
                "request_id": command.request_id,
                "workspace_id": command.spec.workspace_id,
                "lease_id": command.lease.lease_id,
                "fencing_epoch": command.lease.fencing_epoch,
                "placement_version": command.lease.placement_version,
                "runtime_id": command.lease.runtime_id,
                "container_port": command.spec.container_port,
                "state": "running",
                "forced_with_unsaved_risk": False,
                "error_code": None,
                "reused": False,
                "observability": {
                    "startup_phases": [
                        {"phase": "volume_mount", "duration_seconds": 0.25},
                        {"phase": "volume_scan", "duration_seconds": 0.1},
                        {"phase": "container", "duration_seconds": 12.5},
                        {"phase": "extension", "duration_seconds": 0.5},
                    ],
                    "cache": [
                        {
                            "cache_kind": "image",
                            "result": "miss",
                            "downloaded_bytes": 482_684_928,
                            "total_bytes": 482_684_928,
                        },
                        {"cache_kind": "volume", "result": "miss"},
                    ],
                    "failure": None,
                    "rollback": None,
                },
            }
        ).encode()
    )

    assert await pending == {"startup_mode": "new_uncached"}


@pytest.mark.asyncio
async def test_gateway_start_result_rejects_image_hit_with_pull_bytes():
    """R48：hit 时携带 downloaded_bytes / total_bytes 必须被拒绝。"""
    from types import SimpleNamespace

    from workspace_runtime_contracts import (
        parse_runtime_start_command,
    )
    from .test_agent_runtime import start_payload
    from workspace_runtime_gateway.metrics import GatewayMetrics
    from workspace_runtime_gateway.upstreams import (
        GatewayHostTunnelConnection,
        GatewayTunnelBindingRegistry,
    )

    command = parse_runtime_start_command(start_payload())
    connection = object.__new__(GatewayHostTunnelConnection)
    connection.host_id = command.lease.host_id
    connection.host_instance_id = HOST_INSTANCE_ID
    connection._bindings = GatewayTunnelBindingRegistry(
        host_id=command.lease.host_id,
        host_instance_id=HOST_INSTANCE_ID,
        transport="reverse_tunnel",
    )
    connection._runtime_ids = {}
    connection._metrics = GatewayMetrics()
    connection._abandoned_start_requests = set()
    pending = asyncio.get_running_loop().create_future()
    pending.set_exception(RuntimeError("unused"))
    connection._pending_controls = {
        command.request_id: SimpleNamespace(
            operation="start",
            command=command,
            future=pending,
        )
    }

    with pytest.raises(TunnelProtocolError, match="Runtime cache observation bytes are invalid"):
        await connection._handle_control_result(
            json.dumps(
                {
                    "schema_version": 1,
                    "type": "runtime_result",
                    "operation": "start",
                    "host_id": command.lease.host_id,
                    "host_instance_id": HOST_INSTANCE_ID,
                    "request_id": command.request_id,
                    "workspace_id": command.spec.workspace_id,
                    "lease_id": command.lease.lease_id,
                    "fencing_epoch": command.lease.fencing_epoch,
                    "placement_version": command.lease.placement_version,
                    "runtime_id": command.lease.runtime_id,
                    "container_port": command.spec.container_port,
                    "state": "running",
                    "forced_with_unsaved_risk": False,
                    "error_code": None,
                    "reused": False,
                    "observability": {
                        "startup_phases": [
                            {"phase": "volume_mount", "duration_seconds": 0.25},
                            {"phase": "volume_scan", "duration_seconds": 0.1},
                            {"phase": "container", "duration_seconds": 1.25},
                            {"phase": "extension", "duration_seconds": 0.5},
                        ],
                        "cache": [
                            {
                                "cache_kind": "image",
                                "result": "hit",
                                "downloaded_bytes": 100,
                            },
                            {"cache_kind": "volume", "result": "miss"},
                        ],
                        "failure": None,
                        "rollback": None,
                    },
                }
            ).encode()
        )


@pytest.mark.asyncio
async def test_gateway_start_failure_result_fails_only_its_pending_request():
    """验证启动失败结果只让对应待处理请求失败，并记录失败阶段与回滚指标。"""
    from types import SimpleNamespace

    from workspace_runtime_contracts import (
        parse_runtime_start_command,
    )
    from .test_agent_runtime import start_payload
    from workspace_runtime_gateway.metrics import GatewayMetrics
    from workspace_runtime_gateway.upstreams import (
        GatewayHostTunnelConnection,
        TunnelUpstreamUnavailable,
    )

    command = parse_runtime_start_command(start_payload())
    connection = object.__new__(GatewayHostTunnelConnection)
    connection.host_id = command.lease.host_id
    connection.host_instance_id = HOST_INSTANCE_ID
    connection._metrics = GatewayMetrics()
    connection._abandoned_start_requests = set()
    pending = asyncio.get_running_loop().create_future()
    connection._pending_controls = {
        command.request_id: SimpleNamespace(
            operation="start",
            command=command,
            future=pending,
        )
    }

    await connection._handle_control_result(json.dumps({
        "schema_version": 1,
        "type": "runtime_result",
        "operation": "start",
        "host_id": command.lease.host_id,
        "host_instance_id": HOST_INSTANCE_ID,
        "request_id": command.request_id,
        "workspace_id": command.spec.workspace_id,
        "lease_id": command.lease.lease_id,
        "fencing_epoch": command.lease.fencing_epoch,
        "placement_version": command.lease.placement_version,
        "runtime_id": command.lease.runtime_id,
        "container_port": command.spec.container_port,
        "state": "failed",
        "forced_with_unsaved_risk": False,
        "error_code": "runtime_start_failed",
        "reused": False,
        "observability": {
            "startup_phases": [
                {"phase": "volume_mount", "duration_seconds": 0.25},
            ],
            "cache": [{"cache_kind": "volume", "result": "miss"}],
            "failure": {
                "phase": "volume_scan",
                "duration_seconds": 0.5,
                "error_type": "upstream",
            },
            "rollback": {"result": "success", "error_type": "none"},
        },
    }).encode())

    with pytest.raises(TunnelUpstreamUnavailable, match="Runtime start failed"):
        await pending
    rendered = connection._metrics.render()
    assert (
        'phase="volume_scan",result="error",error_type="upstream",mode="unknown"'
        in rendered
    )
    assert (
        'workspace_runtime_startup_rollbacks_total{host="'
        f'{command.lease.host_id}",scope="agent",result="success",'
        'error_type="none"} 1'
        in rendered
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("runtime_id", "different-runtime"),
        ("container_port", 3001),
        ("fencing_epoch", 6),
        ("placement_version", 4),
        ("lease_id", "123e4567-e89b-12d3-a456-426614174097"),
        ("host_instance_id", "123e4567-e89b-12d3-a456-426614174097"),
    ),
)
async def test_gateway_save_blocked_result_rejects_spoofed_binding(field, value):
    """验证启动结果中伪造的运行时标识、端口、epoch、版本、租约或主机实例均被判协议错误。"""
    from workspace_runtime_contracts import parse_runtime_stop_command
    from workspace_runtime_agent.tunnel import _encode_runtime_result
    from workspace_runtime_gateway.tunnel import RuntimeRouteBinding
    from workspace_runtime_gateway.upstreams import (
        GatewayHostTunnelConnection, GatewayTunnelBindingRegistry,
    )

    command = parse_runtime_stop_command({
        "request_id": "123e4567-e89b-12d3-a456-426614174030",
        "idempotency_key": "runtime-stop-save-blocked-0001",
        "lease_id": LEASE_ID,
        "workspace_id": WORKSPACE_ID,
        "placement_version": 3,
        "fencing_epoch": 7,
        "grace_seconds": 30,
        "reason": "user_requested",
    })
    connection = object.__new__(GatewayHostTunnelConnection)
    connection.host_id = HOST_ID
    connection.host_instance_id = HOST_INSTANCE_ID
    connection._closed = False
    connection._pending_controls = {}
    connection._runtime_ids = {WORKSPACE_ID: "runtime-0007"}
    connection._bindings = GatewayTunnelBindingRegistry(
        host_id=HOST_ID, host_instance_id=HOST_INSTANCE_ID,
    )
    binding = RuntimeRouteBinding(
        workspace_id=WORKSPACE_ID, host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID, lease_id=LEASE_ID,
        fencing_epoch=7, placement_version=3, container_port=3000,
        transport="reverse_tunnel",
    )
    connection._bindings.register(binding)
    pending = connection._new_pending("stop", command, binding=binding)
    payload = json.loads(_encode_runtime_result(
        operation="stop", host_id=HOST_ID, host_instance_id=HOST_INSTANCE_ID,
        request_id=command.request_id, workspace_id=WORKSPACE_ID,
        lease_id=LEASE_ID, fencing_epoch=7, placement_version=3,
        runtime_id="runtime-0007", container_port=3000,
        state="failed", error_code="runtime_stop_save_blocked",
    ))
    payload[field] = value
    with pytest.raises(TunnelProtocolError):
        await connection._handle_control_result(json.dumps(payload).encode())
    assert not pending.future.done()
    assert connection._bindings.route_binding(WORKSPACE_ID) == binding
