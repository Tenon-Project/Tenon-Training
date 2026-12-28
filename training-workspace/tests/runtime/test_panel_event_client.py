"""校验网关向面板推送运行时事件与主机心跳的签名、路径与响应契约。

用本地 aiohttp 服务充当面板端，验证：事件与心跳都按固定内部路径发出并以
HMAC-SHA256 覆盖方法、路径、时间戳、nonce 与体摘要；非内部或含歧义的 URL
在构造期即被拒绝；响应结构非法与业务拒绝分别抛出可区分的错误类型。
"""

from __future__ import annotations

import hashlib
import hmac
import json

import pytest
from aiohttp import web


@pytest.mark.asyncio
async def test_gateway_panel_event_client_signs_bounded_fixed_path_request(
    free_tcp_port,
):
    """验证事件投递发往固定内部路径，签名覆盖方法、路径、时间戳、nonce 与体摘要。"""
    from workspace_runtime_gateway.panel_events import PanelRuntimeEventClient

    secret = b"p" * 48
    captured = []

    async def receive(request):
        body = await request.read()
        captured.append((request, body))
        digest = hashlib.sha256(body).hexdigest()
        canonical = (
            f"v1\nPOST\n/_internal/runtime/events\n"
            f"{request.headers['X-SM-Control-Timestamp']}\n"
            f"{request.headers['X-SM-Control-Nonce']}\n{digest}"
        ).encode("utf-8")
        assert request.headers["X-SM-Control-Signature"] == hmac.new(
            secret, canonical, hashlib.sha256
        ).hexdigest()
        return web.json_response({"ok": True, "data": {"accepted": True}})

    app = web.Application()
    app.router.add_post("/_internal/runtime/events", receive)
    runner = web.AppRunner(app)
    await runner.setup()
    port = free_tcp_port
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    event = {
        "workspace_id": "123e4567-e89b-12d3-a456-426614174001",
        "lease_id": "123e4567-e89b-12d3-a456-426614174006",
        "fencing_epoch": 7,
        "placement_version": 3,
        "event_type": "activity",
        "nonce": "123e4567-e89b-42d3-a456-426614174099",
        "deadline": 1_752_355_205_000,
        "payload": {"kind": "focus", "occurred_at": "2026-07-13T00:00:00Z"},
    }
    try:
        client = PanelRuntimeEventClient(
            url=f"http://127.0.0.1:{port}/_internal/runtime/events",
            secret=secret,
            clock=lambda: 1_752_355_200,
            nonce_factory=lambda: "panel-event-nonce-1234567890abcdef",
        )
        assert await client.deliver(event) == {"accepted": True}
        assert json.loads(captured[0][1]) == event
        assert captured[0][0].headers["Content-Type"] == "application/json"
    finally:
        await runner.cleanup()


@pytest.mark.parametrize(
    "url",
    [
        "https://panel.example.com/_internal/runtime/events",
        "http://user:pass@django:8000/_internal/runtime/events",
        "http://django:8000/api/plugins/sample-plugin/events",
        "http://django:8000/_internal/runtime/events?next=evil",
    ],
)
def test_gateway_panel_event_client_rejects_non_internal_or_ambiguous_url(url):
    """验证外部域名、内嵌凭据、插件路径与带查询串的目标地址在构造期即被拒绝。"""
    from workspace_runtime_gateway.panel_events import PanelRuntimeEventClient

    with pytest.raises(ValueError):
        PanelRuntimeEventClient(url=url, secret=b"x" * 48)


@pytest.mark.asyncio
async def test_gateway_panel_event_client_rejects_invalid_response(free_tcp_port):
    """验证缺少 ok 包裹结构的响应被判为非法并抛错。"""
    from workspace_runtime_gateway.panel_events import (
        PanelRuntimeEventClient,
        PanelRuntimeEventError,
    )

    async def receive(_request):
        return web.json_response({"accepted": True})

    app = web.Application()
    app.router.add_post("/_internal/runtime/events", receive)
    runner = web.AppRunner(app)
    await runner.setup()
    port = free_tcp_port
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    try:
        client = PanelRuntimeEventClient(
            url=f"http://127.0.0.1:{port}/_internal/runtime/events",
            secret=b"x" * 48,
        )
        with pytest.raises(PanelRuntimeEventError):
            await client.deliver({"event": "invalid-response"})
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_gateway_panel_event_client_exposes_only_bounded_rejection_code(
    free_tcp_port,
):
    """验证业务拒绝抛出专用异常类型，且只暴露有界的错误码。"""
    from workspace_runtime_gateway.panel_events import (
        PanelRuntimeEventClient,
        PanelRuntimeEventRejected,
    )

    async def receive(_request):
        return web.json_response(
            {"ok": False, "error_code": "binding_stale"},
            status=409,
        )

    app = web.Application()
    app.router.add_post("/_internal/runtime/events", receive)
    runner = web.AppRunner(app)
    await runner.setup()
    port = free_tcp_port
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    try:
        client = PanelRuntimeEventClient(
            url=f"http://127.0.0.1:{port}/_internal/runtime/events",
            secret=b"x" * 48,
        )
        with pytest.raises(PanelRuntimeEventRejected, match="binding_stale"):
            await client.deliver({"event": "rejected"})
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_gateway_panel_client_signs_fixed_runtime_host_heartbeat_path(
    free_tcp_port,
):
    """验证主机心跳发往独立的心跳路径，并以同一规范化串签名。"""
    from workspace_runtime_gateway.panel_events import PanelRuntimeEventClient

    secret = b"h" * 48
    captured = []

    async def receive(request):
        body = await request.read()
        captured.append(body)
        digest = hashlib.sha256(body).hexdigest()
        canonical = (
            "v1\nPOST\n/_internal/runtime/hosts/heartbeat\n"
            f"{request.headers['X-SM-Control-Timestamp']}\n"
            f"{request.headers['X-SM-Control-Nonce']}\n{digest}"
        ).encode()
        assert request.headers["X-SM-Control-Signature"] == hmac.new(
            secret, canonical, hashlib.sha256
        ).hexdigest()
        return web.json_response({"ok": True, "data": {"accepted": True}})

    app = web.Application()
    app.router.add_post(
        "/_internal/runtime/hosts/heartbeat", receive
    )
    runner = web.AppRunner(app)
    await runner.setup()
    port = free_tcp_port
    await web.TCPSite(runner, "127.0.0.1", port).start()
    payload = {
        "schema_version": 1,
        "host_id": "123e4567-e89b-12d3-a456-426614174050",
        "host_instance_id": "123e4567-e89b-12d3-a456-426614174051",
        "agent_version": "1.0.0",
        "agent_digest": "sha256:" + "a" * 64,
        "certificate_fingerprint_sha256": "b" * 64,
        "certificate_serial": "42",
        "observed_at": 1_752_355_200,
    }
    try:
        client = PanelRuntimeEventClient(
            url=f"http://127.0.0.1:{port}/_internal/runtime/events",
            secret=secret,
            clock=lambda: 1_752_355_200,
            nonce_factory=lambda: "panel-host-heartbeat-1234567890",
        )
        assert await client.heartbeat(payload) == {"accepted": True}
        assert json.loads(captured[0]) == payload
    finally:
        await runner.cleanup()
