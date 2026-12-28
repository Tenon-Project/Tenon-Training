"""Gateway 的 aiohttp 应用装配：注册代理、指标、流量上报与管理面路由。

应用启动时构造一次代理与指标对象放入 AppKey，代理与流量上报器的生命周期由
cleanup_ctx 托管；只有显式提供管理 Secret 时才挂载 `/_internal/runtime/*`
管理路由，其余请求全部落到代理的 catch-all 分发。
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path

from aiohttp import web

from .limits import GatewayLimitPolicy
from .metrics import GatewayMetrics
from .proxy import GatewayProxy, UpstreamResolver
from .security import GatewayTicketVerifier
from .traffic import GatewayTrafficReporter


# 应用在 AppKey 上暴露的共享对象键，供各处理器取用同一实例。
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
    """装配 Gateway 应用：构造代理与指标，按配置挂载管理路由与 catch-all 分发。

    Args:
        database: 主库连接串，代理与管理面共用。
        ticket_verifier: 票据校验器，用于验证会话票据。
        upstream_resolver: 上游解析器，决定请求转发到哪个宿主与工作区。
        limit_policy: 限额策略，约束并发、速率与带宽。
        public_origin: 面板对外基址。
        session_ttl_seconds: 会话有效期秒数。
        clock: 返回当前 Unix 秒的时钟函数。
        workspace_origin: 工作区独立域名；子域名模式下必填。
        workspace_url_style: 工作区 URL 风格，subdomain 或 path。
        workspace_base_path: 路径模式下的工作区基路径。
        panel_workspace_path: 面板侧工作区路径前缀。
        management_secret: 管理面共享密钥；为 None 时不挂载任何管理路由。
        trusted_host_store: 受信宿主存储，供管理面校验宿主身份；缺省为 None。
        traffic_event_handler: 流量事件投递回调；为 None 时不启用流量上报器。

    Returns:
        已注册全部路由与生命周期钩子的 aiohttp 应用。
    """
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
        """托管代理与流量上报器的启动与关闭。

        Args:
            _: 被托管的应用实例，未使用。

        Yields:
            无；yield 之前的启动逻辑与之后的清理逻辑由 aiohttp 驱动。
        """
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
        """健康检查探针，不做鉴权。

        Args:
            _: 当前请求，未使用。

        Returns:
            固定返回 status 为 ok 的 JSON 响应。
        """
        return web.json_response({"status": "ok"})

    async def prometheus_metrics(_: web.Request) -> web.Response:
        """以 Prometheus 文本格式暴露指标。

        Args:
            _: 当前请求，未使用。

        Returns:
            文本类型的指标正文响应。
        """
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
    # 工作区身份只允许两种形态：精确的通配子域名，或严格的
    # /workspaces/<uuid>/ide/ 基路径；私有管理路由已在上方注册。
    app.router.add_route("*", "/{tail:.*}", proxy.dispatch)
    return app
