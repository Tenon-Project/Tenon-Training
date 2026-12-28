from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from contextlib import asynccontextmanager
from http.cookies import SimpleCookie

import aiohttp
import pytest
from aiohttp import WSMsgType, web
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PrivateKey


NOW = 1_752_355_200
WORKSPACE_ID = "123e4567-e89b-12d3-a456-426614174001"
PROJECT_ID = "123e4567-e89b-12d3-a456-426614174002"
HOST_ID = "123e4567-e89b-12d3-a456-426614174004"
HOST_INSTANCE_ID = "123e4567-e89b-12d3-a456-426614174008"
PLACEMENT_ID = "123e4567-e89b-12d3-a456-426614174005"
LEASE_ID = "123e4567-e89b-12d3-a456-426614174006"


@asynccontextmanager
async def running_app(app: web.Application):
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    sockets = site._server.sockets
    port = sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        await runner.cleanup()


def proxy_policy(*, workspace_connections: int = 4, request_bytes: int = 64):
    from workspace_runtime_gateway.limits import GatewayLimitPolicy, PlaneLimitPolicy

    data = PlaneLimitPolicy(
        workspace_connections=workspace_connections,
        user_connections=workspace_connections,
        host_connections=max(8, workspace_connections),
        new_connections=32,
        new_connection_window_seconds=10,
        connection_retry_seconds=2,
        connection_pending_bytes=8,
        workspace_pending_bytes=max(16, 8 * workspace_connections),
        workspace_waiters=8,
        ingress_bytes_per_second=1024 * 1024,
        egress_bytes_per_second=1024 * 1024,
        bandwidth_burst_bytes=8,
    )
    control = PlaneLimitPolicy(
        workspace_connections=4,
        user_connections=4,
        host_connections=8,
        new_connections=32,
        new_connection_window_seconds=10,
        connection_retry_seconds=1,
        connection_pending_bytes=8,
        workspace_pending_bytes=32,
        workspace_waiters=8,
        ingress_bytes_per_second=1024 * 1024,
        egress_bytes_per_second=1024 * 1024,
        bandwidth_burst_bytes=8,
    )
    return GatewayLimitPolicy(
        data=data,
        control=control,
        http_request_bytes=request_bytes,
        http_response_header_bytes=4096,
        websocket_frame_bytes=8,
        stream_chunk_bytes=4,
    )


def publish_route(database) -> None:
    from workspace_runtime_gateway.routes import GatewayRouteRegistry

    GatewayRouteRegistry(database).publish(
        {
            "schema_version": 1,
            "route_id": "123e4567-e89b-12d3-a456-426614174010",
            "resource_id": WORKSPACE_ID,
            "host_id": HOST_ID,
            "host_instance_id": HOST_INSTANCE_ID,
            "lease_id": LEASE_ID,
            "fencing_epoch": 7,
            "placement_id": PLACEMENT_ID,
            "placement_version": 3,
            "route_version": 5,
            "spec_sha256": "a" * 64,
            "endpoint_ref": f"runtime-endpoint://{HOST_ID}/{WORKSPACE_ID}",
            "transport": "direct",
            "idempotency_key": "proxy-route-publish-0001",
        },
        now=NOW,
    )


def ticket_claims() -> dict[str, object]:
    return {
        "schema_version": 1,
        "aud": "resource-gateway",
        "iat": NOW,
        "nbf": NOW - 1,
        "exp": NOW + 59,
        "ticket_id": str(uuid.uuid4()),
        "nonce": f"nonce_{uuid.uuid4().hex}",
        "resource_id": WORKSPACE_ID,
        "user_id": 42,
        "lease_id": LEASE_ID,
        "fencing_epoch": 7,
        "placement_version": 3,
        "route_version": 5,
        "scopes": ["ide.connect"],
    }


def workspace_headers(cookie: str | None = None, **extra: str) -> dict[str, str]:
    from workspace_runtime_gateway.public_endpoint import WorkspacePublicEndpoint

    headers = {
        "Host": WorkspacePublicEndpoint("https://panel.example.com").host_for(
            WORKSPACE_ID
        )
    }
    if cookie is not None:
        headers["Cookie"] = cookie
    headers.update(extra)
    return headers


@pytest.mark.parametrize(
    ("origin", "expected_origin"),
    [
        ("https://127.0.0.1", "https://127.0.0.1"),
        ("https://[::1]", "https://[::1]"),
        ("http://localhost", "http://localhost"),
    ],
)
def test_gateway_base_path_endpoint_accepts_non_subdomain_origins(
    origin, expected_origin
):
    from workspace_runtime_gateway.public_endpoint import WorkspacePublicEndpoint

    endpoint = WorkspacePublicEndpoint(
        origin,
        url_style="base_path",
        base_path="/panel/plugins/training",
    )

    assert endpoint.origin == expected_origin
    assert endpoint.host_for(WORKSPACE_ID) == expected_origin.split("://", 1)[1]


class StaticResolver:
    def __init__(self, origin: str) -> None:
        self.origin = origin
        self.routes = []

    async def resolve(self, route):
        from workspace_runtime_gateway.proxy import ResolvedUpstream

        self.routes.append(route)
        return ResolvedUpstream(origin=self.origin)


def gateway_fixture(
    database,
    *,
    signing_key,
    resolver,
    policy=None,
    traffic_event_handler=None,
    public_origin="https://panel.example.com",
    workspace_origin=None,
    workspace_url_style="subdomain",
    workspace_base_path="/panel/plugins/training",
    panel_workspace_path="/plugins/training-workspace",
):
    from workspace_runtime_gateway.app import create_gateway_app
    from workspace_runtime_gateway.security import GatewayTicketVerifier

    publish_route(database)
    verifier = GatewayTicketVerifier(
        public_keys={"proxy-key": signing_key.public_key()},
        audience="resource-gateway",
        max_ttl_seconds=60,
    )
    return create_gateway_app(
        database=database,
        ticket_verifier=verifier,
        upstream_resolver=resolver,
        limit_policy=policy or proxy_policy(),
        public_origin=public_origin,
        session_ttl_seconds=7200,
        workspace_origin=workspace_origin,
        workspace_url_style=workspace_url_style,
        workspace_base_path=workspace_base_path,
        panel_workspace_path=panel_workspace_path,
        clock=lambda: NOW,
        traffic_event_handler=traffic_event_handler,
    )


async def exchange_cookie(
    client: aiohttp.ClientSession,
    gateway_url: str,
    signing_key: MLDSA87PrivateKey,
    *,
    public_origin: str = "https://panel.example.com",
    workspace_origin: str | None = None,
    workspace_url_style: str = "subdomain",
    workspace_base_path: str = "/panel/plugins/training",
    claims: dict[str, object] | None = None,
) -> str:
    from src.apps.core.runtime_control.gateway_tickets import GatewayTicketIssuer
    from workspace_runtime_gateway.public_endpoint import WorkspacePublicEndpoint

    ticket = GatewayTicketIssuer("proxy-key", signing_key).issue(
        ticket_claims() if claims is None else claims
    )
    endpoint = WorkspacePublicEndpoint(
        workspace_origin or public_origin,
        url_style=workspace_url_style,
        base_path=workspace_base_path,
    )
    project_id = claims.get("route_namespace") if claims is not None else None
    session_path = endpoint.session_path_for(
        WORKSPACE_ID,
        project_id=project_id if isinstance(project_id, str) else None,
    )
    response = await client.post(
        f"{gateway_url}{session_path}",
        json={"ticket": ticket},
        headers={
            "Host": endpoint.host_for(WORKSPACE_ID),
            "Origin": public_origin,
        },
        allow_redirects=False,
    )
    assert response.status == 303
    assert response.headers["Location"] == endpoint.ide_redirect_path_for(
        WORKSPACE_ID,
        project_id=project_id if isinstance(project_id, str) else None,
    )
    raw_cookie = response.headers["Set-Cookie"]
    response.release()
    cookie = SimpleCookie()
    cookie.load(raw_cookie)
    morsel = cookie["sm_workspace_session"]
    assert morsel["httponly"] is True
    assert bool(morsel["secure"]) is public_origin.startswith("https://")
    assert morsel["samesite"] == "Lax"
    assert morsel["path"] == endpoint.cookie_path_for(
        WORKSPACE_ID,
        project_id=project_id if isinstance(project_id, str) else None,
    )
    assert not morsel["domain"]
    return f"sm_workspace_session={morsel.value}"


def revoke_route(database, *, reason: str) -> None:
    from workspace_runtime_gateway.routes import GatewayRouteRegistry

    route = GatewayRouteRegistry(database).route_history(WORKSPACE_ID)[-1]
    GatewayRouteRegistry(database).revoke(
        {
            "schema_version": 1,
            "resource_id": WORKSPACE_ID,
            "lease_id": route.lease_id,
            "fencing_epoch": route.fencing_epoch,
            "placement_version": route.placement_version,
            "route_version": route.route_version,
            "reason": reason,
            "idempotency_key": f"proxy-lifecycle-{reason}-0001",
        },
        now=NOW + 1,
    )


@pytest.mark.asyncio
async def test_gateway_allows_http_only_for_loopback_public_origin(tmp_path):
    """本地验收可使用回环 HTTP；远程公开入口始终要求 HTTPS。"""
    signing_key = MLDSA87PrivateKey.generate()
    local_origin = "http://localhost"
    app = gateway_fixture(
        tmp_path / "local-gateway.sqlite3",
        signing_key=signing_key,
        resolver=StaticResolver("http://127.0.0.1:9000"),
        public_origin=local_origin,
    )
    async with running_app(app) as gateway_url, aiohttp.ClientSession() as client:
        assert await exchange_cookie(
            client,
            gateway_url,
            signing_key,
            public_origin=local_origin,
        )


@pytest.mark.asyncio
async def test_gateway_path_style_binds_project_and_strips_code_server_prefix(tmp_path):
    from src.apps.core.runtime_control.gateway_tickets import GatewayTicketIssuer
    from workspace_runtime_gateway.public_endpoint import WorkspacePublicEndpoint

    signing_key = MLDSA87PrivateKey.generate()
    database = tmp_path / "path-gateway.sqlite3"
    resolver = StaticResolver("http://127.0.0.1:9000")
    app = gateway_fixture(
        database,
        signing_key=signing_key,
        resolver=resolver,
        public_origin="http://localhost",
        workspace_origin="http://localhost",
        workspace_url_style="base_path",
        workspace_base_path="/panel/plugins/training",
    )
    endpoint = WorkspacePublicEndpoint(
        "http://localhost",
        url_style="base_path",
        base_path="/panel/plugins/training",
    )
    claims = ticket_claims()
    claims["route_namespace"] = PROJECT_ID
    ticket = GatewayTicketIssuer("proxy-key", signing_key).issue(claims)
    path = (
        f"/panel/plugins/training/{PROJECT_ID}/workspaces/"
        f"{WORKSPACE_ID}/code-server/_session"
    )
    upstream_app = web.Application()

    async def upstream_request(request):
        return web.Response(text=request.path)

    upstream_app.router.add_get(
        "/{tail:.*}", upstream_request
    )

    async with running_app(upstream_app) as upstream_url:
        resolver.origin = upstream_url
        async with running_app(app) as gateway_url, aiohttp.ClientSession() as client:
            response = await client.post(
                f"{gateway_url}{path}",
                json={"ticket": ticket},
                headers={"Host": "localhost", "Origin": "http://localhost"},
                allow_redirects=False,
            )
            assert response.status == 303
            assert response.headers["Location"] == f'{path.removesuffix("/_session")}/'
            raw_cookie = response.headers["Set-Cookie"]
            response.release()
            cookie = SimpleCookie()
            cookie.load(raw_cookie)
            assert cookie["sm_workspace_session"]["path"] == path.removesuffix("/_session")

            cookie_header = f"sm_workspace_session={cookie['sm_workspace_session'].value}"
            upstream = await client.get(
                f"{gateway_url}{path.removesuffix('/_session')}/health",
                headers={"Host": "localhost", "Cookie": cookie_header},
            )
            assert upstream.status == 200
            assert await upstream.text() == "/health"

            mismatched = await client.get(
                f"{gateway_url}{path.removesuffix(f'{PROJECT_ID}/workspaces/{WORKSPACE_ID}/code-server/_session')}"
                f"{str(uuid.uuid4())}/workspaces/{WORKSPACE_ID}/code-server/health",
                headers={"Host": "localhost", "Cookie": cookie_header},
            )
            assert mismatched.status == 403

    with pytest.raises(ValueError, match="loopback HTTP"):
        gateway_fixture(
            tmp_path / "remote-gateway.sqlite3",
            signing_key=signing_key,
            resolver=StaticResolver("http://127.0.0.1:9000"),
            public_origin="http://panel.example.com",
        )
    with pytest.raises(ValueError, match="public_origin"):
        gateway_fixture(
            tmp_path / "random-port-gateway.sqlite3",
            signing_key=signing_key,
            resolver=StaticResolver("http://127.0.0.1:9000"),
            public_origin="https://panel.example.com:8443",
        )


@pytest.mark.asyncio
async def test_lifecycle_endpoint_only_hands_off_an_authorized_intentional_stop(tmp_path):
    from workspace_runtime_gateway.public_endpoint import WorkspacePublicEndpoint

    signing_key = MLDSA87PrivateKey.generate()
    database = tmp_path / "lifecycle-gateway.sqlite3"
    workspace_origin = "https://workspace.example.com"
    workspace_base_path = "/ide/workspaces"
    panel_workspace_path = "/console/training"
    app = gateway_fixture(
        database,
        signing_key=signing_key,
        resolver=StaticResolver("http://127.0.0.1:9000"),
        workspace_origin=workspace_origin,
        workspace_url_style="base_path",
        workspace_base_path=workspace_base_path,
        panel_workspace_path=panel_workspace_path,
    )
    endpoint = WorkspacePublicEndpoint(
        workspace_origin,
        url_style="base_path",
        base_path=workspace_base_path,
    )
    lifecycle_path = (
        f"{endpoint.ide_path_for(WORKSPACE_ID, project_id=PROJECT_ID)}"
        "/_tenon/lifecycle"
    )
    headers = {"Host": "workspace.example.com"}
    claims = ticket_claims()
    claims["route_namespace"] = PROJECT_ID

    async with running_app(app) as gateway_url, aiohttp.ClientSession() as client:
        missing_session = await client.get(f"{gateway_url}{lifecycle_path}", headers=headers)
        assert missing_session.status == 401
        assert missing_session.headers["Cache-Control"] == "no-store, private"
        assert missing_session.headers["Vary"] == "Cookie"

        invalid_session = await client.get(
            f"{gateway_url}{lifecycle_path}",
            headers={**headers, "Cookie": "sm_workspace_session=not-a-session"},
        )
        assert invalid_session.status == 401
        assert invalid_session.headers["Cache-Control"] == "no-store, private"

        method_not_allowed = await client.post(
            f"{gateway_url}{lifecycle_path}", headers=headers
        )
        assert method_not_allowed.status == 405
        assert method_not_allowed.headers["Cache-Control"] == "no-store, private"

        cookie = await exchange_cookie(
            client,
            gateway_url,
            signing_key,
            workspace_origin=workspace_origin,
            workspace_url_style="base_path",
            workspace_base_path=workspace_base_path,
            claims=claims,
        )
        active = await client.get(
            f"{gateway_url}{lifecycle_path}",
            headers={**headers, "Cookie": cookie},
        )
        assert active.status == 200
        assert active.headers["Cache-Control"] == "no-store, private"
        assert active.headers["Vary"] == "Cookie"
        assert await active.json() == {"state": "recovering"}

        other_workspace = "123e4567-e89b-12d3-a456-426614174099"
        unauthorized = await client.get(
            (
                f"{gateway_url}{endpoint.ide_path_for(other_workspace, project_id=PROJECT_ID)}"
                "/_tenon/lifecycle"
            ),
            headers={**headers, "Cookie": cookie},
        )
        assert unauthorized.status == 403
        assert unauthorized.headers["Cache-Control"] == "no-store, private"

        other_project = "123e4567-e89b-12d3-a456-426614174098"
        project_mismatch = await client.get(
            (
                f"{gateway_url}{endpoint.ide_path_for(WORKSPACE_ID, project_id=other_project)}"
                "/_tenon/lifecycle"
            ),
            headers={**headers, "Cookie": cookie},
        )
        assert project_mismatch.status == 403
        assert project_mismatch.headers["Cache-Control"] == "no-store, private"

        revoke_route(database, reason="agent_disconnected")
        transient = await client.get(
            f"{gateway_url}{lifecycle_path}",
            headers={**headers, "Cookie": cookie},
        )
        assert transient.status == 200
        assert transient.headers["Cache-Control"] == "no-store, private"
        assert await transient.json() == {"state": "recovering"}


@pytest.mark.asyncio
async def test_lifecycle_endpoint_returns_configured_panel_handoff_for_stopped_workspace(tmp_path):
    from workspace_runtime_gateway.public_endpoint import WorkspacePublicEndpoint

    signing_key = MLDSA87PrivateKey.generate()
    database = tmp_path / "lifecycle-ended-gateway.sqlite3"
    panel_origin = "https://panel.example.com"
    panel_workspace_path = "/console/training"
    app = gateway_fixture(
        database,
        signing_key=signing_key,
        resolver=StaticResolver("http://127.0.0.1:9000"),
        public_origin=panel_origin,
        workspace_origin="https://workspace.example.com",
        workspace_url_style="base_path",
        workspace_base_path="/ide/workspaces",
        panel_workspace_path=panel_workspace_path,
    )
    endpoint = WorkspacePublicEndpoint(
        "https://workspace.example.com",
        url_style="base_path",
        base_path="/ide/workspaces",
    )
    claims = ticket_claims()
    claims["route_namespace"] = PROJECT_ID
    lifecycle_path = (
        f"{endpoint.ide_path_for(WORKSPACE_ID, project_id=PROJECT_ID)}"
        "/_tenon/lifecycle"
    )

    async with running_app(app) as gateway_url, aiohttp.ClientSession() as client:
        cookie = await exchange_cookie(
            client,
            gateway_url,
            signing_key,
            workspace_origin="https://workspace.example.com",
            workspace_url_style="base_path",
            workspace_base_path="/ide/workspaces",
            claims=claims,
        )
        revoke_route(database, reason="lease_revoked")
        response = await client.get(
            f"{gateway_url}{lifecycle_path}",
            headers={"Host": "workspace.example.com", "Cookie": cookie},
        )
        result = await response.json()

    assert response.status == 410
    assert response.headers["Cache-Control"] == "no-store, private"
    assert response.headers["Vary"] == "Cookie"
    assert result == {
        "state": "ended",
        "panel_url": (
            f"{panel_origin}{panel_workspace_path}/projects/{PROJECT_ID}/workspaces"
        ),
    }


@pytest.mark.parametrize(("old_revoke_reason", "old_status"), [
    ("lease_expired", 200), ("agent_disconnected", 200), ("lease_revoked", 410),
])
@pytest.mark.asyncio
async def test_lifecycle_endpoint_preserves_exact_session_result_after_replacement(
    tmp_path, old_revoke_reason, old_status,
):
    from workspace_runtime_gateway.public_endpoint import WorkspacePublicEndpoint
    from workspace_runtime_gateway.routes import GatewayRouteRegistry

    signing_key = MLDSA87PrivateKey.generate()
    database = tmp_path / "lifecycle-recovery-gateway.sqlite3"
    workspace_origin = "https://workspace.example.com"
    app = gateway_fixture(
        database,
        signing_key=signing_key,
        resolver=StaticResolver("http://127.0.0.1:9000"),
        workspace_origin=workspace_origin,
        workspace_url_style="base_path",
        workspace_base_path="/ide/workspaces",
    )
    endpoint = WorkspacePublicEndpoint(
        workspace_origin, url_style="base_path", base_path="/ide/workspaces"
    )
    claims = ticket_claims()
    claims["route_namespace"] = PROJECT_ID
    lifecycle_path = (
        f"{endpoint.ide_path_for(WORKSPACE_ID, project_id=PROJECT_ID)}"
        "/_tenon/lifecycle"
    )

    async with running_app(app) as gateway_url, aiohttp.ClientSession() as client:
        cookie = await exchange_cookie(
            client,
            gateway_url,
            signing_key,
            workspace_origin=workspace_origin,
            workspace_url_style="base_path",
            workspace_base_path="/ide/workspaces",
            claims=claims,
        )
        revoke_route(database, reason=old_revoke_reason)
        expected_state = "ended" if old_status == 410 else "recovering"
        old_response = await client.get(
            f"{gateway_url}{lifecycle_path}",
            headers={"Host": "workspace.example.com", "Cookie": cookie},
        )
        assert old_response.status == old_status
        assert (await old_response.json())["state"] == expected_state

        replacement = {
            "schema_version": 1,
            "route_id": "123e4567-e89b-12d3-a456-426614174021",
            "resource_id": WORKSPACE_ID,
            "host_id": HOST_ID,
            "host_instance_id": HOST_INSTANCE_ID,
            "lease_id": "123e4567-e89b-12d3-a456-426614174022",
            "fencing_epoch": 8,
            "placement_id": PLACEMENT_ID,
            "placement_version": 4,
            "route_version": 6,
            "spec_sha256": "b" * 64,
            "endpoint_ref": f"runtime-endpoint://{HOST_ID}/{WORKSPACE_ID}",
            "transport": "direct",
            "idempotency_key": "proxy-route-replacement-0001",
        }
        GatewayRouteRegistry(database).publish(replacement, now=NOW + 2)
        new_claims = {**ticket_claims(), "route_namespace": PROJECT_ID,
                      **{key: replacement[key] for key in (
                          "lease_id", "fencing_epoch", "placement_version", "route_version",
                      )}}
        new_cookie = await exchange_cookie(
            client, gateway_url, signing_key, workspace_origin=workspace_origin,
            workspace_url_style="base_path", workspace_base_path="/ide/workspaces",
            claims=new_claims,
        )
        assert new_cookie != cookie
        # A new active route does not change the result for the old token.
        for current_cookie, status, state in ((cookie, old_status, expected_state),
                                              (new_cookie, 200, "recovering")):
            response = await client.get(
                f"{gateway_url}{lifecycle_path}",
                headers={"Host": "workspace.example.com", "Cookie": current_cookie},
            )
            assert response.status == status
            assert (await response.json())["state"] == state
        GatewayRouteRegistry(database).revoke(
            {
                "schema_version": 1,
                "resource_id": WORKSPACE_ID,
                "lease_id": replacement["lease_id"],
                "fencing_epoch": replacement["fencing_epoch"],
                "placement_version": replacement["placement_version"],
                "route_version": replacement["route_version"],
                "reason": "lease_revoked",
                "idempotency_key": "proxy-route-replacement-revoke-0001",
            },
            now=NOW + 3,
        )
        replaced = await client.get(
            f"{gateway_url}{lifecycle_path}",
            headers={"Host": "workspace.example.com", "Cookie": cookie},
        )
        assert replaced.status == old_status
        assert (await replaced.json())["state"] == expected_state
        ended = await client.get(
            f"{gateway_url}{lifecycle_path}",
            headers={"Host": "workspace.example.com", "Cookie": new_cookie},
        )
        assert ended.status == 410
        assert (await ended.json())["state"] == "ended"


@pytest.mark.asyncio
async def test_lifecycle_terminal_page_is_session_bound_static_document(tmp_path):
    from workspace_runtime_gateway.public_endpoint import WorkspacePublicEndpoint

    signing_key = MLDSA87PrivateKey.generate()
    database = tmp_path / "lifecycle-terminal-gateway.sqlite3"
    workspace_origin = "https://workspace.example.com"
    app = gateway_fixture(
        database,
        signing_key=signing_key,
        resolver=StaticResolver("http://127.0.0.1:9000"),
        workspace_origin=workspace_origin,
        workspace_url_style="base_path",
        workspace_base_path="/ide/workspaces",
    )
    endpoint = WorkspacePublicEndpoint(
        workspace_origin, url_style="base_path", base_path="/ide/workspaces"
    )
    claims = ticket_claims()
    claims["route_namespace"] = PROJECT_ID
    terminal_path = (
        f"{endpoint.ide_path_for(WORKSPACE_ID, project_id=PROJECT_ID)}"
        "/_tenon/ended?theme=light"
    )
    async with running_app(app) as gateway_url, aiohttp.ClientSession() as client:
        cookie = await exchange_cookie(
            client,
            gateway_url,
            signing_key,
            workspace_origin=workspace_origin,
            workspace_url_style="base_path",
            workspace_base_path="/ide/workspaces",
            claims=claims,
        )
        active = await client.get(
            f"{gateway_url}{terminal_path}",
            headers={"Host": "workspace.example.com", "Cookie": cookie},
        )
        assert active.status == 200
        assert active.headers["Cache-Control"] == "no-store, private"
        assert await active.json() == {"state": "recovering"}

        revoke_route(database, reason="lease_revoked")
        ended = await client.get(
            f"{gateway_url}{terminal_path}",
            headers={"Host": "workspace.example.com", "Cookie": cookie},
        )
        document = await ended.text()
    assert ended.status == 200
    assert ended.headers["Cache-Control"] == "no-store, private"
    assert ended.headers["Vary"] == "Cookie"
    assert "default-src 'none'" in ended.headers["Content-Security-Policy"]
    assert "工作区已关闭" in document
    assert "请返回面板查看状态" not in document
    assert "持久化配置已保留" not in document
    assert "terminal-page--light" in document
    assert f"/projects/{PROJECT_ID}/workspaces" in document


@pytest.mark.asyncio
async def test_lifecycle_endpoints_make_unexpected_control_failures_private_and_uncacheable(
    tmp_path, monkeypatch
):
    from workspace_runtime_gateway.app import GATEWAY_PROXY_KEY
    from workspace_runtime_gateway.public_endpoint import WorkspacePublicEndpoint

    signing_key = MLDSA87PrivateKey.generate()
    database = tmp_path / "lifecycle-internal-error-gateway.sqlite3"
    workspace_origin = "https://workspace.example.com"
    app = gateway_fixture(
        database,
        signing_key=signing_key,
        resolver=StaticResolver("http://127.0.0.1:9000"),
        workspace_origin=workspace_origin,
        workspace_url_style="base_path",
        workspace_base_path="/ide/workspaces",
    )
    endpoint = WorkspacePublicEndpoint(
        workspace_origin, url_style="base_path", base_path="/ide/workspaces"
    )
    claims = ticket_claims()
    claims["route_namespace"] = PROJECT_ID
    lifecycle_path = (
        f"{endpoint.ide_path_for(WORKSPACE_ID, project_id=PROJECT_ID)}"
        "/_tenon/lifecycle"
    )
    terminal_path = lifecycle_path.replace("/_tenon/lifecycle", "/_tenon/ended")

    async with running_app(app) as gateway_url, aiohttp.ClientSession() as client:
        cookie = await exchange_cookie(
            client,
            gateway_url,
            signing_key,
            workspace_origin=workspace_origin,
            workspace_url_style="base_path",
            workspace_base_path="/ide/workspaces",
            claims=claims,
        )

        async def unavailable_control(*_args, **_kwargs):
            raise RuntimeError("control storage must not leak")

        monkeypatch.setattr(app[GATEWAY_PROXY_KEY], "_run_control", unavailable_control)
        headers = {"Host": "workspace.example.com", "Cookie": cookie}
        lifecycle = await client.get(f"{gateway_url}{lifecycle_path}", headers=headers)
        terminal = await client.get(f"{gateway_url}{terminal_path}", headers=headers)
        lifecycle_payload = await lifecycle.json()
        terminal_payload = await terminal.json()

    for response, payload in ((lifecycle, lifecycle_payload), (terminal, terminal_payload)):
        assert response.status == 500
        assert response.headers["Cache-Control"] == "no-store, private"
        assert response.headers["Vary"] == "Cookie"
        assert payload == {
            "error": {
                "code": "lifecycle_internal_error",
                "message": "Workspace lifecycle status is temporarily unavailable",
            }
        }


@pytest.mark.parametrize(
    "configured_path",
    (
        "/%2e%2e/admin",
        "/%2E%2E/admin",
        "/plugins%2fadmin",
        "/plugins%5cadmin",
        "/plugins%252fadmin",
        "/plugins\\admin",
        "/plugins/./admin",
        "/plugins//admin",
        "/",
    ),
)
def test_gateway_rejects_noncanonical_panel_workspace_path(configured_path):
    from workspace_runtime_gateway.proxy import _panel_workspace_path

    with pytest.raises(ValueError, match="panel_workspace_path"):
        _panel_workspace_path(configured_path)


def test_gateway_accepts_canonical_panel_workspace_path_with_optional_trailing_slash():
    from workspace_runtime_gateway.proxy import _panel_workspace_path

    assert _panel_workspace_path("/plugins/training-workspace/") == "/plugins/training-workspace"


@pytest.mark.parametrize(
    ("hostname", "accepted"),
    (
        ("workspace-0123456789ab.localhost", True),
        ("localhost.", True),
        ("localhost.evil.test", False),
        ("workspace-0123456789ab.localhost.evil.test", False),
    ),
)
def test_gateway_loopback_hostname_recognizes_only_localhost_domain(hostname, accepted):
    from workspace_runtime_gateway.proxy import _is_loopback_hostname

    assert _is_loopback_hostname(hostname) is accepted


@pytest.mark.asyncio
async def test_gateway_strips_external_ide_prefix_before_proxying_to_code_server_root(
    tmp_path,
):
    observed_paths: list[str] = []

    async def root(request: web.Request) -> web.Response:
        observed_paths.append(request.path_qs)
        return web.Response(text="code-server-root")

    upstream = web.Application()
    upstream.router.add_get("/", root)
    signing_key = MLDSA87PrivateKey.generate()
    async with running_app(upstream) as upstream_url:
        app = gateway_fixture(
            tmp_path / "gateway.sqlite3",
            signing_key=signing_key,
            resolver=StaticResolver(upstream_url),
        )
        async with running_app(app) as gateway_url, aiohttp.ClientSession() as client:
            cookie = await exchange_cookie(client, gateway_url, signing_key)
            response = await client.get(
                f"{gateway_url}/?folder=project",
                headers=workspace_headers(cookie),
            )

    assert response.status == 200
    assert await response.text() == "code-server-root"
    assert observed_paths == ["/?folder=project"]


@pytest.mark.asyncio
async def test_session_exchange_is_post_only_strict_origin_and_one_time(tmp_path):
    from src.apps.core.runtime_control.gateway_tickets import GatewayTicketIssuer

    upstream = web.Application()
    async def ok(_: web.Request) -> web.Response:
        return web.Response(text="ok")

    upstream.router.add_get("/", ok)
    signing_key = MLDSA87PrivateKey.generate()
    async with running_app(upstream) as upstream_url:
        app = gateway_fixture(
            tmp_path / "gateway.sqlite3",
            signing_key=signing_key,
            resolver=StaticResolver(upstream_url),
        )
        async with running_app(app) as gateway_url, aiohttp.ClientSession() as client:
            endpoint = f"{gateway_url}/_session"
            assert (await client.get(endpoint, headers=workspace_headers())).status == 405
            bad_origin = await client.post(
                endpoint,
                json={"ticket": "invalid"},
                headers={
                    **workspace_headers(),
                    "Origin": "https://evil.test",
                },
            )
            assert bad_origin.status == 403
            malformed = await client.post(
                endpoint,
                json={"ticket": "invalid", "target": "http://evil.test"},
                headers={
                    "Host": workspace_headers()["Host"],
                    "Origin": "https://panel.example.com",
                },
            )
            assert malformed.status == 400

            ticket = GatewayTicketIssuer("proxy-key", signing_key).issue(ticket_claims())
            headers = {
                "Host": workspace_headers()["Host"],
                "Origin": "https://panel.example.com",
            }
            first = await client.post(
                endpoint, json={"ticket": ticket}, headers=headers, allow_redirects=False
            )
            assert first.status == 303
            assert ticket not in first.headers["Location"]
            replay = await client.post(endpoint, json={"ticket": ticket}, headers=headers)
            assert replay.status == 409
            assert (await replay.json())["error"]["code"] == "ticket_replayed"


@pytest.mark.asyncio
async def test_http_proxy_streams_body_strips_identity_headers_and_ignores_target_injection(
    tmp_path,
):
    received: dict[str, object] = {}

    async def echo(request: web.Request) -> web.Response:
        chunks = []
        async for chunk in request.content.iter_chunked(3):
            chunks.append(bytes(chunk))
        received.update(
            {
                "body": b"".join(chunks),
                "headers": dict(request.headers),
                "query": request.query_string,
            }
        )
        return web.Response(
            body=b"response-stream-body",
            headers={
                "X-Upstream": "yes",
                "Connection": "X-Remove",
                "X-Remove": "secret",
                "X-Accel-Redirect": "/internal-secret",
            },
        )

    upstream = web.Application()
    upstream.router.add_post("/echo", echo)
    signing_key = MLDSA87PrivateKey.generate()
    async with running_app(upstream) as upstream_url:
        resolver = StaticResolver(upstream_url)
        app = gateway_fixture(
            tmp_path / "gateway.sqlite3",
            signing_key=signing_key,
            resolver=resolver,
        )
        async with running_app(app) as gateway_url, aiohttp.ClientSession() as client:
            cookie = await exchange_cookie(client, gateway_url, signing_key)
            response = await client.post(
                f"{gateway_url}/echo?target=http://evil.test",
                data=b"request-stream-body",
                headers={
                    **workspace_headers(cookie + "; code_server=value"),
                    "Authorization": "Bearer panel-secret",
                    "X-User-ID": "999",
                    "X-Workspace-ID": "attacker",
                    "X-Forwarded-For": "203.0.113.99",
                    "X-Forwarded-Evil": "must-not-forward",
                },
            )
            assert response.status == 200
            assert await response.read() == b"response-stream-body"
            assert response.headers["X-Upstream"] == "yes"
            assert "X-Remove" not in response.headers
            assert "X-Accel-Redirect" not in response.headers
            from workspace_runtime_gateway.app import GATEWAY_METRICS_KEY

            prometheus = app[GATEWAY_METRICS_KEY].render()
            assert (
                f'workspace_gateway_bytes_total{{host="{HOST_ID}",protocol="http",direction="ingress"}} '
                f'{len(b"request-stream-body")}'
            ) in prometheus
            assert (
                f'workspace_gateway_bytes_total{{host="{HOST_ID}",protocol="http",direction="egress"}} '
                f'{len(b"response-stream-body")}'
            ) in prometheus
            assert f'workspace_gateway_active_connections{{host="{HOST_ID}",protocol="http"}}' not in prometheus

    assert received["body"] == b"request-stream-body"
    headers = received["headers"]
    assert "Authorization" not in headers
    assert "X-User-ID" not in headers
    assert "X-Workspace-ID" not in headers
    assert "X-Forwarded-Evil" not in headers
    assert headers["X-Forwarded-Host"] == workspace_headers()["Host"]
    assert headers["X-Forwarded-Proto"] == "https"
    assert "sm_workspace_session" not in headers.get("Cookie", "")
    assert "code_server=value" in headers["Cookie"]
    assert received["query"] == "target=http://evil.test"
    assert len(resolver.routes) == 1
    assert resolver.routes[0].workspace_id == WORKSPACE_ID


@pytest.mark.asyncio
async def test_http_proxy_rewrites_internal_absolute_redirect_to_public_origin(tmp_path):
    async def redirect(request: web.Request) -> web.Response:
        return web.Response(
            status=302,
            headers={
                "Location": (
                    f"http://{request.host}/login?next=%2F"
                )
            },
        )

    upstream = web.Application()
    upstream.router.add_get("/redirect", redirect)
    signing_key = MLDSA87PrivateKey.generate()
    async with running_app(upstream) as upstream_url:
        app = gateway_fixture(
            tmp_path / "gateway.sqlite3",
            signing_key=signing_key,
            resolver=StaticResolver(upstream_url),
        )
        async with running_app(app) as gateway_url, aiohttp.ClientSession() as client:
            cookie = await exchange_cookie(client, gateway_url, signing_key)
            response = await client.get(
                f"{gateway_url}/redirect",
                headers=workspace_headers(cookie),
                allow_redirects=False,
            )
            assert response.status == 302
            assert response.headers["Location"] == (
                "https://ws-123e4567e89b12d3a456426614174001.panel.example.com/login?next=%2F"
            )


@pytest.mark.asyncio
async def test_proxy_returns_structured_401_413_429_and_503(tmp_path):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow(_: web.Request) -> web.Response:
        entered.set()
        await release.wait()
        return web.Response(text="done")

    upstream = web.Application()
    upstream.router.add_route("*", "/slow", slow)
    signing_key = MLDSA87PrivateKey.generate()
    database = tmp_path / "gateway.sqlite3"
    async with running_app(upstream) as upstream_url:
        app = gateway_fixture(
            database,
            signing_key=signing_key,
            resolver=StaticResolver(upstream_url),
            policy=proxy_policy(workspace_connections=1, request_bytes=8),
        )
        async with running_app(app) as gateway_url, aiohttp.ClientSession() as client:
            url = f"{gateway_url}/slow"
            invalid_host = await client.get(url)
            assert invalid_host.status == 403
            unauthorized = await client.get(url, headers=workspace_headers())
            assert unauthorized.status == 401
            assert (await unauthorized.json())["error"]["code"] == "session_required"

            cookie = await exchange_cookie(client, gateway_url, signing_key)
            oversized = await client.post(
                url,
                data=b"123456789",
                headers=workspace_headers(cookie),
            )
            assert oversized.status == 413
            encoded = await client.post(
                url,
                data=b"plain",
                headers=workspace_headers(cookie, **{"Content-Encoding": "gzip"}),
            )
            assert encoded.status == 415
            traced = await client.request(
                "TRACE", url, headers=workspace_headers(cookie)
            )
            assert traced.status == 405

            first_task = asyncio.create_task(
                client.get(url, headers=workspace_headers(cookie))
            )
            await asyncio.wait_for(entered.wait(), timeout=1)
            second_cookie = await exchange_cookie(client, gateway_url, signing_key)
            assert second_cookie.startswith("sm_workspace_session=")
            overloaded = await client.get(url, headers=workspace_headers(cookie))
            assert overloaded.status == 429
            assert overloaded.headers["Retry-After"] == "2"
            assert (await overloaded.json())["error"]["code"] == "workspace_connection_limit"
            from workspace_runtime_gateway.app import GATEWAY_METRICS_KEY

            prometheus = app[GATEWAY_METRICS_KEY].render()
            assert (
                f'workspace_gateway_responses_total{{host="{HOST_ID}",protocol="http",result="http_429",error_type="admission"}} 1'
            ) in prometheus
            release.set()
            assert (await first_task).status == 200

    unavailable_app = gateway_fixture(
        tmp_path / "unavailable.sqlite3",
        signing_key=signing_key,
        resolver=StaticResolver("http://127.0.0.1:1"),
    )
    async with running_app(unavailable_app) as gateway_url, aiohttp.ClientSession() as client:
        cookie = await exchange_cookie(client, gateway_url, signing_key)
        unavailable = await client.get(
            f"{gateway_url}/",
            headers=workspace_headers(cookie),
        )
        assert unavailable.status == 503
        assert unavailable.headers["Retry-After"] == "2"
        assert (await unavailable.json())["error"]["code"] == "upstream_unavailable"


@pytest.mark.asyncio
async def test_websocket_proxy_relays_text_binary_and_closes_oversized_frame(tmp_path):
    upstream_headers: dict[str, str] = {}

    async def echo(request: web.Request) -> web.WebSocketResponse:
        upstream_headers.update(request.headers)
        socket = web.WebSocketResponse(max_msg_size=64)
        await socket.prepare(request)
        async for message in socket:
            if message.type == WSMsgType.TEXT:
                await socket.send_str(message.data)
            elif message.type == WSMsgType.BINARY:
                await socket.send_bytes(message.data)
        return socket

    upstream = web.Application()
    upstream.router.add_get("/ws", echo)
    signing_key = MLDSA87PrivateKey.generate()
    async with running_app(upstream) as upstream_url:
        app = gateway_fixture(
            tmp_path / "gateway.sqlite3",
            signing_key=signing_key,
            resolver=StaticResolver(upstream_url),
        )
        async with running_app(app) as gateway_url, aiohttp.ClientSession() as client:
            cookie = await exchange_cookie(client, gateway_url, signing_key)
            with pytest.raises(aiohttp.WSServerHandshakeError) as rejected:
                await client.ws_connect(
                    f"{gateway_url}/ws",
                    headers=workspace_headers(cookie, Origin="https://evil.test"),
                )
            assert rejected.value.status == 403
            socket = await client.ws_connect(
                f"{gateway_url}/ws",
                headers=workspace_headers(
                    cookie,
                    Origin="https://ws-123e4567e89b12d3a456426614174001.panel.example.com",
                    Authorization="Bearer must-not-forward",
                ),
                max_msg_size=64,
            )
            await socket.send_str("hello")
            assert (await socket.receive()).data == "hello"
            await socket.send_bytes(b"binary")
            assert (await socket.receive()).data == b"binary"
            await socket.send_bytes(b"123456789")
            message = await socket.receive(timeout=1)
            assert message.type in {WSMsgType.CLOSE, WSMsgType.CLOSED}
            assert socket.close_code == 1009
            await socket.close()
            from workspace_runtime_gateway.app import GATEWAY_METRICS_KEY

            prometheus = app[GATEWAY_METRICS_KEY].render()
            assert (
                f'workspace_gateway_websocket_closes_total{{host="{HOST_ID}",close_code="1009",result="limited"}} 1'
            ) in prometheus

    assert "Authorization" not in upstream_headers
    assert "sm_workspace_session" not in upstream_headers.get("Cookie", "")


@pytest.mark.asyncio
async def test_large_streamed_response_completes_with_tiny_pending_budget(tmp_path):
    async def stream(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse()
        await response.prepare(request)
        for _ in range(16):
            await response.write(b"abcd")
        await response.write_eof()
        return response

    upstream = web.Application()
    upstream.router.add_get("/stream", stream)
    signing_key = MLDSA87PrivateKey.generate()
    async with running_app(upstream) as upstream_url:
        app = gateway_fixture(
            tmp_path / "gateway.sqlite3",
            signing_key=signing_key,
            resolver=StaticResolver(upstream_url),
        )
        async with running_app(app) as gateway_url, aiohttp.ClientSession() as client:
            cookie = await exchange_cookie(client, gateway_url, signing_key)
            response = await client.get(
                f"{gateway_url}/stream",
                headers=workspace_headers(cookie),
            )
            chunks = []
            async for chunk in response.content.iter_chunked(3):
                chunks.append(bytes(chunk))
                await asyncio.sleep(0)
            assert b"".join(chunks) == b"abcd" * 16
            from workspace_runtime_gateway.app import GATEWAY_PROXY_KEY

            metrics = app[GATEWAY_PROXY_KEY].snapshot()
            assert metrics.pending_bytes == 0
            assert metrics.active_connections == 0
            assert metrics.peak_pending_bytes <= 8
            assert metrics.egress_bytes == 64


@pytest.mark.asyncio
async def test_chunked_upload_over_limit_returns_413_without_unbounded_read(tmp_path):
    upstream_calls = 0

    async def consume(request: web.Request) -> web.Response:
        nonlocal upstream_calls
        upstream_calls += 1
        await request.read()
        return web.Response(text="unexpected")

    upstream = web.Application()
    upstream.router.add_post("/upload", consume)
    signing_key = MLDSA87PrivateKey.generate()
    async with running_app(upstream) as upstream_url:
        app = gateway_fixture(
            tmp_path / "gateway.sqlite3",
            signing_key=signing_key,
            resolver=StaticResolver(upstream_url),
            policy=proxy_policy(request_bytes=8),
        )
        async with running_app(app) as gateway_url, aiohttp.ClientSession() as client:
            cookie = await exchange_cookie(client, gateway_url, signing_key)

            async def body():
                yield b"1234"
                yield b"5678"
                yield b"9"

            response = await client.post(
                f"{gateway_url}/upload",
                data=body(),
                headers=workspace_headers(cookie),
            )
            assert response.status == 413
            assert (await response.json())["error"]["code"] == "request_too_large"
    assert upstream_calls == 1


@pytest.mark.asyncio
async def test_sqlite_session_lookup_does_not_block_gateway_event_loop(tmp_path):
    from workspace_runtime_gateway.app import GATEWAY_PROXY_KEY

    async def ok(_: web.Request) -> web.Response:
        return web.Response(text="ok")

    upstream = web.Application()
    upstream.router.add_get("/", ok)
    signing_key = MLDSA87PrivateKey.generate()
    async with running_app(upstream) as upstream_url:
        app = gateway_fixture(
            tmp_path / "gateway.sqlite3",
            signing_key=signing_key,
            resolver=StaticResolver(upstream_url),
        )
        async with running_app(app) as gateway_url, aiohttp.ClientSession() as client:
            cookie = await exchange_cookie(client, gateway_url, signing_key)
            proxy = app[GATEWAY_PROXY_KEY]
            original = proxy._store.resolve_session
            release_lookup = threading.Event()

            def delayed_lookup(*args, **kwargs):
                release_lookup.wait(timeout=0.25)
                return original(*args, **kwargs)

            proxy._store.resolve_session = delayed_lookup
            started = time.monotonic()
            request_task = asyncio.create_task(
                client.get(
                    f"{gateway_url}/",
                    headers=workspace_headers(cookie),
                )
            )
            await asyncio.sleep(0.02)
            elapsed = time.monotonic() - started
            release_lookup.set()
            response = await asyncio.wait_for(request_task, timeout=1)
            assert response.status == 200
            assert elapsed < 0.1


@pytest.mark.asyncio
async def test_aborted_slow_download_releases_upstream_connection_and_budgets(tmp_path):
    from workspace_runtime_gateway.app import GATEWAY_PROXY_KEY

    upstream_closed = asyncio.Event()

    async def endless(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse()
        await response.prepare(request)
        try:
            for _ in range(1000):
                await response.write(b"abcd")
                await asyncio.sleep(0.001)
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            upstream_closed.set()
        return response

    upstream = web.Application()
    upstream.router.add_get("/endless", endless)
    signing_key = MLDSA87PrivateKey.generate()
    async with running_app(upstream) as upstream_url:
        app = gateway_fixture(
            tmp_path / "gateway.sqlite3",
            signing_key=signing_key,
            resolver=StaticResolver(upstream_url),
        )
        async with running_app(app) as gateway_url, aiohttp.ClientSession() as client:
            cookie = await exchange_cookie(client, gateway_url, signing_key)
            response = await client.get(
                f"{gateway_url}/endless",
                headers=workspace_headers(cookie),
            )
            assert await response.content.readexactly(4) == b"abcd"
            response.close()
            await asyncio.wait_for(upstream_closed.wait(), timeout=1)
            for _ in range(50):
                metrics = app[GATEWAY_PROXY_KEY].snapshot()
                if metrics.active_connections == 0 and metrics.pending_bytes == 0:
                    break
                await asyncio.sleep(0.01)
            assert metrics.active_connections == 0
            assert metrics.pending_bytes == 0


def test_gateway_http_websocket_proxy_is_declared_in_security_matrix():
    from scripts.generate_security_matrix import security_matrix

    entry = next(
        item
        for item in security_matrix()
        if item["id"] == "runtime_control.gateway_http_websocket_proxy"
    )
    coverage = " ".join(entry["must_cover"])
    assert "ticket never enters URL" in coverage
    assert "Host and Origin" in coverage
    assert "server-owned route" in coverage
    assert "event loop" in coverage
