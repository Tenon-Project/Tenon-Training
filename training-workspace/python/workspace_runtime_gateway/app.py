from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path

from aiohttp import web

from .limits import GatewayLimitPolicy
from .metrics import GatewayMetrics
from .proxy import GatewayProxy, UpstreamResolver
from .security import GatewayTicketVerifier
from .traffic import GatewayTrafficReporter


GATEWAY_PROXY_KEY = web.AppKey("gateway_proxy", GatewayProxy)
GATEWAY_METRICS_KEY = web.AppKey("gateway_metrics", GatewayMetrics)
GATEWAY_TRAFFIC_REPORTER_KEY = web.AppKey(
    "gateway_traffic_reporter", GatewayTrafficReporter
)


def create_gateway_app(
    *,
    database: str | Path,
    ticket_verifier: GatewayTicketVerifier,
    upstream_resolver: UpstreamResolver,
    limit_policy: GatewayLimitPolicy,
    public_origin: str,
    session_ttl_seconds: int,
    clock: Callable[[], int],
    workspace_origin: str | None = None,
    workspace_url_style: str = "subdomain",
    workspace_base_path: str = "/panel/plugins/training",
    panel_workspace_path: str = "/plugins/training-workspace",
    management_secret: bytes | None = None,
    trusted_host_store=None,
    traffic_event_handler: (
        Callable[[Mapping[str, object]], Awaitable[Mapping[str, object]]] | None
    ) = None,
) -> web.Application:
    metrics = GatewayMetrics()
    traffic_reporter = (
        GatewayTrafficReporter(
            database=database,
            deliver=traffic_event_handler,
            clock_milliseconds=lambda: int(clock()) * 1000,
        )
        if traffic_event_handler is not None
        else None
    )
    proxy = GatewayProxy(
        database=database,
        ticket_verifier=ticket_verifier,
        upstream_resolver=upstream_resolver,
        limit_policy=limit_policy,
        public_origin=public_origin,
        session_ttl_seconds=session_ttl_seconds,
        workspace_origin=workspace_origin,
        workspace_url_style=workspace_url_style,
        workspace_base_path=workspace_base_path,
        panel_workspace_path=panel_workspace_path,
        clock=clock,
        metrics=metrics,
        traffic_reporter=traffic_reporter,
    )
    # 管理面会携带一次性的 Secret 文件内容；代理数据面仍由 GatewayProxy
    # 自己执行流式限额，不能用 aiohttp 的全局 16 KiB 上限误伤合法启动请求。
    app = web.Application(client_max_size=96 * 1024)
    app[GATEWAY_PROXY_KEY] = proxy
    app[GATEWAY_METRICS_KEY] = metrics
    if traffic_reporter is not None:
        app[GATEWAY_TRAFFIC_REPORTER_KEY] = traffic_reporter

    async def lifecycle(_: web.Application):
        await proxy.start()
        if traffic_reporter is not None:
            await traffic_reporter.start()
        try:
            yield
        finally:
            await proxy.close()
            if traffic_reporter is not None:
                await traffic_reporter.close()

    async def health(_: web.Request) -> web.Response:
        return web.json_response({"status": "ok"})

    async def prometheus_metrics(_: web.Request) -> web.Response:
        return web.Response(
            body=metrics.render().encode("utf-8"),
            content_type="text/plain",
            charset="utf-8",
        )

    app.cleanup_ctx.append(lifecycle)
    app.router.add_get("/healthz", health)
    app.router.add_get("/metrics", prometheus_metrics)
    if management_secret is not None:
        from .management import GatewayManagementApi

        management = GatewayManagementApi(
            database=database,
            resolver=upstream_resolver,
            secret=management_secret,
            clock=clock,
            trusted_host_store=trusted_host_store,
            metrics=metrics,
        )
        app.router.add_post("/_internal/runtime/images/prepare", management.prepare_image)
        app.router.add_post("/_internal/runtime/start", management.start)
        app.router.add_post("/_internal/runtime/renew", management.renew)
        app.router.add_post("/_internal/runtime/stop", management.stop)
        app.router.add_post(
            "/_internal/runtime/stop-notice", management.stop_notice
        )
        app.router.add_post(
            "/_internal/runtime/hosts/quarantine",
            management.quarantine_host,
        )
        app.router.add_post(
            "/_internal/runtime/hosts/trust",
            management.trust_host,
        )
        app.router.add_post(
            "/_internal/runtime/hosts/revoke-certificate",
            management.revoke_host_certificate,
        )
        app.router.add_post(
            "/_internal/runtime/reconcile/absence",
            management.ensure_runtime_absent,
        )
        app.router.add_post(
            "/_internal/runtime/volume/recovery",
            management.create_recovery_point,
        )
        app.router.add_post(
            "/_internal/runtime/volume/migrate",
            management.migrate_volume,
        )
        app.router.add_post(
            "/_internal/runtime/volume/restore",
            management.restore_recovery_point,
        )
        app.router.add_post(
            "/_internal/runtime/volume/delete",
            management.delete_recovery_point,
        )
        app.router.add_post("/_internal/runtime/volume/purge", management.delete_volume)
    # Workspace identity is either the exact wildcard subdomain or the strict
    # /workspaces/<uuid>/ide/ base path.  Private management routes are above.
    app.router.add_route("*", "/{tail:.*}", proxy.dispatch)
    return app
