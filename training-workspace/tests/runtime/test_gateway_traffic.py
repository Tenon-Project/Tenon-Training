"""网关流量用量测试：租约绑定上报、outbox 重试持久化与代理侧计量准确性。"""
from __future__ import annotations

import asyncio
import uuid
from contextlib import AsyncExitStack

import aiohttp
import pytest
from aiohttp import web


WORKSPACE_ID = "123e4567-e89b-12d3-a456-426614174001"
LEASE_ID = "123e4567-e89b-12d3-a456-426614174006"


def usage_record(**overrides):
    """构造一条合法的流量用量记录。

    Args:
        **overrides: 需要覆盖默认字段的键值。

    Returns:
        WorkspaceTrafficRecord 实例。
    """
    from workspace_runtime_gateway.traffic import WorkspaceTrafficRecord

    values = {
        "usage_id": "123e4567-e89b-42d3-a456-426614174091",
        "workspace_id": WORKSPACE_ID,
        "lease_id": LEASE_ID,
        "fencing_epoch": 7,
        "placement_version": 3,
        "protocol": "http",
        "window_started_at_ms": 1_752_355_200_000,
        "window_ended_at_ms": 1_752_355_201_500,
        "ingress_bytes": 1024,
        "egress_bytes": 2048,
        "peak_connections": 2,
        "rate_limit_events": 1,
        "backpressure_milliseconds": 250,
        "abnormal_disconnects": 0,
        "http_429_count": 1,
        "http_503_count": 0,
        "websocket_close_1009_count": 0,
        "websocket_close_1013_count": 0,
        "aborted_uploads": 0,
    }
    values.update(overrides)
    return WorkspaceTrafficRecord(**values)


@pytest.mark.asyncio
async def test_gateway_traffic_outbox_delivers_strict_lease_bound_usage(tmp_path):
    """验证用量事件严格绑定租约字段、带截止时间，且不含用户与宿主标识。"""
    from workspace_runtime_gateway.traffic import GatewayTrafficReporter

    delivered = []

    async def deliver(event):
        """记录事件并返回受理结果。"""
        delivered.append(event)
        return {"accepted": True, "usage_id": event["nonce"]}

    reporter = GatewayTrafficReporter(
        database=tmp_path / "gateway.sqlite3",
        deliver=deliver,
        clock_milliseconds=lambda: 1_752_355_202_000,
    )
    await reporter.submit(usage_record())
    assert await reporter.flush_once() == 1

    assert len(delivered) == 1
    event = delivered[0]
    assert set(event) == {
        "resource_id",
        "lease_id",
        "fencing_epoch",
        "placement_version",
        "event_type",
        "nonce",
        "deadline",
        "payload",
    }
    assert event["event_type"] == "traffic_usage"
    assert event["resource_id"] == WORKSPACE_ID
    assert event["lease_id"] == LEASE_ID
    assert event["deadline"] == 1_752_355_232_000
    assert event["payload"]["ingress_bytes"] == 1024
    assert "user_id" not in event["payload"]
    assert "host_id" not in event["payload"]
    assert reporter.pending_count() == 0


@pytest.mark.asyncio
async def test_gateway_traffic_outbox_survives_failure_and_process_recreation(tmp_path):
    """验证投递失败后待处理条目留在库中，新进程可继续投递且不换 nonce。"""
    from workspace_runtime_gateway.traffic import (
        GatewayTrafficReporter,
        TrafficDeliveryError,
    )

    database = tmp_path / "gateway.sqlite3"

    async def fail(_event):
        """模拟面板不可用而抛出投递异常。"""
        raise RuntimeError("panel unavailable")

    first = GatewayTrafficReporter(
        database=database,
        deliver=fail,
        clock_milliseconds=lambda: 1_752_355_202_000,
    )
    await first.submit(usage_record())
    with pytest.raises(TrafficDeliveryError):
        await first.flush_once()
    assert first.pending_count() == 1

    delivered = []

    async def recover(event):
        """模拟恢复后的正常投递。"""
        delivered.append(event)
        return {"accepted": True, "usage_id": event["nonce"]}

    second = GatewayTrafficReporter(
        database=database,
        deliver=recover,
        clock_milliseconds=lambda: 1_752_355_264_000,
    )
    assert await second.flush_once() == 1
    assert second.pending_count() == 0
    assert delivered[0]["nonce"] == str(uuid.UUID(delivered[0]["nonce"]))


def test_gateway_traffic_record_rejects_unbounded_or_invalid_values():
    """验证未知协议、窗口倒置、字节数与计数越界等非法用量记录被拒绝。"""
    with pytest.raises(ValueError, match="protocol"):
        usage_record(protocol="repository-user-input")
    with pytest.raises(ValueError, match="window"):
        usage_record(window_ended_at_ms=1_752_355_199_999)
    with pytest.raises(ValueError, match="ingress"):
        usage_record(ingress_bytes=2**63)
    with pytest.raises(ValueError, match="peak"):
        usage_record(peak_connections=0)
    with pytest.raises(ValueError, match="peak"):
        usage_record(peak_connections=2**31)
    with pytest.raises(ValueError, match="http 429"):
        usage_record(http_429_count=2**31)


@pytest.mark.asyncio
async def test_gateway_proxy_persists_and_delivers_real_http_traffic(tmp_path):
    """验证代理转发真实 HTTP 请求后按窗口计出出入字节并投递用量事件。"""
    from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PrivateKey
    from .test_gateway_proxy import (
        HOST_ID,
        NOW,
        StaticResolver,
        exchange_cookie,
        gateway_fixture,
        running_app,
        workspace_headers,
    )

    delivered = []
    delivery = asyncio.Event()

    async def accept_traffic(event):
        """记录用量事件并唤醒等待方。"""
        delivered.append(event)
        delivery.set()
        return {"accepted": True, "usage_id": event["nonce"]}

    async def upstream_response(_request):
        """返回固定响应体以产生可预期的出站字节数。"""
        return web.Response(body=b"traffic-response")

    upstream = web.Application()
    upstream.router.add_get(
        "/traffic.txt",
        upstream_response,
    )
    signing_key = MLDSA87PrivateKey.generate()
    async with AsyncExitStack() as stack:
        upstream_url = await stack.enter_async_context(running_app(upstream))
        app = gateway_fixture(
            tmp_path / "gateway.sqlite3",
            signing_key=signing_key,
            resolver=StaticResolver(upstream_url),
            traffic_event_handler=accept_traffic,
        )
        gateway_url = await stack.enter_async_context(running_app(app))
        client = await stack.enter_async_context(aiohttp.ClientSession())
        cookie = await exchange_cookie(client, gateway_url, signing_key)
        response = await client.get(
            f"{gateway_url}/traffic.txt",
            headers=workspace_headers(cookie),
        )
        assert response.status == 200
        assert await response.read() == b"traffic-response"
        await asyncio.wait_for(delivery.wait(), timeout=2)

    assert len(delivered) == 1
    event = delivered[0]
    assert event["resource_id"] == WORKSPACE_ID
    assert event["lease_id"] == LEASE_ID
    assert event["fencing_epoch"] == 7
    assert event["placement_version"] == 3
    assert event["event_type"] == "traffic_usage"
    assert event["deadline"] == NOW * 1000 + 30_000
    assert event["payload"]["protocol"] == "http"
    assert event["payload"]["window_started_at_ms"] == NOW * 1000
    assert event["payload"]["window_ended_at_ms"] == NOW * 1000
    assert event["payload"]["ingress_bytes"] == 0
    assert event["payload"]["egress_bytes"] == len(b"traffic-response")
    assert event["payload"]["peak_connections"] == 1
    assert "host_id" not in event["payload"]
    assert "user_id" not in event["payload"]
    assert HOST_ID not in repr(event["payload"])


@pytest.mark.asyncio
async def test_gateway_proxy_accounts_for_workspace_admission_rejection(tmp_path):
    """验证并发上限触发的 429 被计入限流事件与峰值连接数。"""
    from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PrivateKey
    from .test_gateway_proxy import (
        StaticResolver,
        exchange_cookie,
        gateway_fixture,
        proxy_policy,
        running_app,
        workspace_headers,
    )

    entered = asyncio.Event()
    release = asyncio.Event()
    limited = asyncio.Event()
    delivered = []

    async def slow_upstream(_request):
        """占住连接直到被显式放行，用于制造并发竞争。"""
        entered.set()
        await release.wait()
        return web.Response(body=b"ok")

    async def accept_traffic(event):
        """记录用量事件，出现 429 计数时唤醒等待方。"""
        delivered.append(event)
        if event["payload"]["http_429_count"]:
            limited.set()
        return {"accepted": True, "usage_id": event["nonce"]}

    upstream = web.Application()
    upstream.router.add_get(
        "/slow",
        slow_upstream,
    )
    signing_key = MLDSA87PrivateKey.generate()
    async with AsyncExitStack() as stack:
        upstream_url = await stack.enter_async_context(running_app(upstream))
        app = gateway_fixture(
            tmp_path / "gateway.sqlite3",
            signing_key=signing_key,
            resolver=StaticResolver(upstream_url),
            policy=proxy_policy(workspace_connections=1),
            traffic_event_handler=accept_traffic,
        )
        gateway_url = await stack.enter_async_context(running_app(app))
        client = await stack.enter_async_context(aiohttp.ClientSession())
        cookie = await exchange_cookie(client, gateway_url, signing_key)
        first = asyncio.create_task(
            client.get(
                f"{gateway_url}/slow",
                headers=workspace_headers(cookie),
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=2)
        rejected = await client.get(
            f"{gateway_url}/slow",
            headers=workspace_headers(cookie),
        )
        assert rejected.status == 429
        await asyncio.wait_for(limited.wait(), timeout=2)
        release.set()
        accepted = await first
        assert accepted.status == 200
        await accepted.read()

    rate_limited = [
        event
        for event in delivered
        if event["payload"]["http_429_count"] == 1
    ]
    assert len(rate_limited) == 1
    payload = rate_limited[0]["payload"]
    assert payload["rate_limit_events"] == 1
    assert payload["peak_connections"] == 2
    assert payload["ingress_bytes"] == 0
    assert payload["egress_bytes"] == 0


@pytest.mark.asyncio
async def test_gateway_proxy_accounts_for_upstream_503_and_aborted_upload(tmp_path):
    """验证上游不可达导致的 503 与被中断的上传分别被计入异常断连指标。"""
    from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PrivateKey
    from .test_gateway_proxy import (
        StaticResolver,
        exchange_cookie,
        gateway_fixture,
        running_app,
        workspace_headers,
    )

    delivered = []
    failed = asyncio.Event()

    async def accept_traffic(event):
        """记录用量事件并唤醒等待方。"""
        delivered.append(event)
        failed.set()
        return {"accepted": True, "usage_id": event["nonce"]}

    signing_key = MLDSA87PrivateKey.generate()
    app = gateway_fixture(
        tmp_path / "gateway.sqlite3",
        signing_key=signing_key,
        resolver=StaticResolver("http://127.0.0.1:1"),
        traffic_event_handler=accept_traffic,
    )
    async with running_app(app) as gateway_url, aiohttp.ClientSession() as client:
        cookie = await exchange_cookie(client, gateway_url, signing_key)
        response = await client.post(
            f"{gateway_url}/upload",
            data=b"incomplete-upload",
            headers=workspace_headers(cookie),
        )
        assert response.status == 503
        await asyncio.wait_for(failed.wait(), timeout=2)

    assert len(delivered) == 1
    payload = delivered[0]["payload"]
    assert payload["http_503_count"] == 1
    assert payload["abnormal_disconnects"] == 1
    assert payload["aborted_uploads"] == 1


@pytest.mark.asyncio
async def test_gateway_static_http_burst_does_not_exhaust_websocket_admission(tmp_path):
    """验证静态 HTTP 突发打满 HTTP 配额后，WebSocket 准入额度仍独立可用。"""
    from dataclasses import replace
    from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PrivateKey
    from .test_gateway_proxy import (
        StaticResolver, exchange_cookie, gateway_fixture, proxy_policy,
        running_app, workspace_headers,
    )

    async def static(_request):
        """返回固定短响应，用于快速打满 HTTP 请求配额。"""
        return web.Response(body=b"ok")

    async def ws_echo(request):
        """建立 WebSocket 并读取到关闭为止，占住一条连接。"""
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for _ in socket:
            pass
        return socket

    upstream = web.Application()
    upstream.router.add_get("/ws", ws_echo)
    upstream.router.add_get("/asset", static)
    signing_key = MLDSA87PrivateKey.generate()
    async with AsyncExitStack() as stack:
        upstream_url = await stack.enter_async_context(running_app(upstream))
        base = proxy_policy()
        policy = replace(base, data=replace(base.data, new_connections=60, http_requests=65))
        gateway_url = await stack.enter_async_context(running_app(gateway_fixture(
            tmp_path / "gateway.sqlite3", signing_key=signing_key,
            resolver=StaticResolver(upstream_url), policy=policy,
        )))
        client = await stack.enter_async_context(aiohttp.ClientSession())
        cookie = await exchange_cookie(client, gateway_url, signing_key)
        for _ in range(65):
            async with client.get(f"{gateway_url}/asset", headers=workspace_headers(cookie)) as response:
                assert response.status == 200
                assert await response.read() == b"ok"
        async with client.get(f"{gateway_url}/asset", headers=workspace_headers(cookie)) as response:
            assert response.status == 429
            assert "http_request_rate_limit" in await response.text()
        headers = workspace_headers(cookie, Origin="https://ws-123e4567e89b12d3a456426614174001.panel.example.com")
        for _ in range(60):
            async with client.ws_connect(f"{gateway_url}/ws", headers=headers) as ws:
                assert not ws.closed
            await asyncio.sleep(0)
        with pytest.raises(aiohttp.WSServerHandshakeError) as rejected:
            await client.ws_connect(f"{gateway_url}/ws", headers=headers)
        assert rejected.value.status == 429
