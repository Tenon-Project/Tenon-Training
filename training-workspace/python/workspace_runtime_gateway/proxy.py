"""工作区网关反向代理：会话交换、HTTP/WebSocket 转发、限流准入与流量观测。"""

from __future__ import annotations

import asyncio
import html
import json
import secrets
import time
import uuid
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Protocol
from urllib.parse import parse_qs, urlsplit

import aiohttp
from aiohttp import WSMsgType, web
from multidict import CIMultiDict
from yarl import URL

from .limits import (
    AdmissionRejected,
    ConnectionIdentity,
    FairPendingByteLimiter,
    GatewayAdmissionController,
    GatewayLimitPolicy,
    HierarchicalBandwidthLimiter,
    PayloadLimitExceeded,
    PendingQueueFull,
)
from .metrics import GatewayMetrics
from .public_endpoint import WorkspacePublicEndpoint, _is_loopback_hostname
from .routes import GatewayRoute, GatewayRouteRegistry
from .security import GatewayTicketVerifier, TicketValidationError
from .store import (
    GatewaySessionStore,
    SessionRejectedError,
    TicketReplayError,
)
from .traffic import GatewayTrafficReporter, WorkspaceTrafficRecord


SESSION_COOKIE_NAME = "sm_workspace_session"
WS_CLOSE_FRAME_TOO_LARGE = 1009
WS_CLOSE_TRY_AGAIN_LATER = 1013
SESSION_EXCHANGE_MAX_BYTES = 24 * 1024
_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)


_SENSITIVE_REQUEST_HEADERS = frozenset(
    {
        "authorization",
        "forwarded",
        "proxy-authorization",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-port",
        "x-forwarded-proto",
        "x-real-ip",
        "x-user-id",
        "x-workspace-id",
        "x-runtime-host",
        "x-upstream",
    }
)
_WS_HANDSHAKE_HEADERS = frozenset(
    {
        "sec-websocket-accept",
        "sec-websocket-extensions",
        "sec-websocket-key",
        "sec-websocket-protocol",
        "sec-websocket-version",
    }
)
_SENSITIVE_RESPONSE_HEADERS = frozenset(
    {
        "x-accel-buffering",
        "x-accel-expires",
        "x-accel-limit-rate",
        "x-accel-redirect",
        "x-sendfile",
    }
)
_ALLOWED_HTTP_METHODS = frozenset(
    {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
)


class UpstreamResolver(Protocol):
    """上游解析协议：把服务端路由解析为内部 HTTP 源站。"""

    async def resolve(self, route: GatewayRoute) -> ResolvedUpstream:
        """把服务端拥有的路由解析为内部 HTTP 源站。"""
        ...


@dataclass(frozen=True)
class ResolvedUpstream:
    """解析后的上游：仅允许无凭据、无路径的 HTTP/HTTPS 源站。"""

    origin: str

    def __post_init__(self) -> None:
        """校验源站为合法 HTTP origin（scheme/主机/端口，拒绝凭据与路径）。

        Raises:
            ValueError: origin 类型非法或不符合源站约束。
        """
        if not isinstance(self.origin, str):
            raise ValueError("upstream origin must be a string")
        parsed = urlsplit(self.origin)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            raise ValueError("upstream origin must be an HTTP origin without credentials or path")
        try:
            parsed.port
        except ValueError as exc:
            raise ValueError("upstream origin port is invalid") from exc


@dataclass(frozen=True)
class GatewayProxySnapshot:
    """网关代理瞬时快照：活跃连接、待写字节、累计流量与背压时长。"""

    active_connections: int
    pending_bytes: int
    peak_pending_bytes: int
    ingress_bytes: int
    egress_bytes: int
    throttled_seconds: float


@dataclass
class _TrafficObservation:
    """单连接流量观测窗口：累计字节、限流事件、背压与异常断连计数。"""

    workspace_id: str
    lease_id: str
    fencing_epoch: int
    placement_version: int
    protocol: str
    window_started_at_ms: int
    peak_connections: int
    ingress_bytes: int = 0
    egress_bytes: int = 0
    rate_limit_events: int = 0
    backpressure_milliseconds: float = 0.0
    abnormal_disconnects: int = 0
    http_429_count: int = 0
    http_503_count: int = 0
    websocket_close_1009_count: int = 0
    websocket_close_1013_count: int = 0
    aborted_uploads: int = 0

    def add_bytes(self, *, direction: str, size: int) -> None:
        """按方向累计字节数。

        Raises:
            ValueError: 方向不是 ingress/egress。
        """
        if direction == "ingress":
            self.ingress_bytes += size
        elif direction == "egress":
            self.egress_bytes += size
        else:
            raise ValueError("traffic direction is invalid")

    def add_backpressure(self, seconds: float) -> None:
        """累计背压等待时长（毫秒，负值忽略）。"""
        self.backpressure_milliseconds += max(0.0, seconds) * 1000

    def take_record(self, *, ended_at_ms: int) -> WorkspaceTrafficRecord:
        """结算当前窗口为流量记录并清零计数，窗口结束时间单调不减。"""
        ended_at_ms = max(self.window_started_at_ms, ended_at_ms)
        record = WorkspaceTrafficRecord(
            usage_id=str(uuid.uuid4()),
            workspace_id=self.workspace_id,
            lease_id=self.lease_id,
            fencing_epoch=self.fencing_epoch,
            placement_version=self.placement_version,
            protocol=self.protocol,
            window_started_at_ms=self.window_started_at_ms,
            window_ended_at_ms=ended_at_ms,
            ingress_bytes=self.ingress_bytes,
            egress_bytes=self.egress_bytes,
            peak_connections=max(1, self.peak_connections),
            rate_limit_events=self.rate_limit_events,
            backpressure_milliseconds=int(self.backpressure_milliseconds),
            abnormal_disconnects=self.abnormal_disconnects,
            http_429_count=self.http_429_count,
            http_503_count=self.http_503_count,
            websocket_close_1009_count=self.websocket_close_1009_count,
            websocket_close_1013_count=self.websocket_close_1013_count,
            aborted_uploads=self.aborted_uploads,
        )
        self.window_started_at_ms = ended_at_ms
        self.ingress_bytes = 0
        self.egress_bytes = 0
        self.rate_limit_events = 0
        self.backpressure_milliseconds = 0.0
        self.abnormal_disconnects = 0
        self.http_429_count = 0
        self.http_503_count = 0
        self.websocket_close_1009_count = 0
        self.websocket_close_1013_count = 0
        self.aborted_uploads = 0
        return record


class _ObservedPendingReservation:
    """带指标观测的待写预留：释放时幂等归还预留并回写 pending 指标。"""

    def __init__(
        self,
        reservation,
        *,
        metrics: GatewayMetrics,
        host_id: str,
        protocol: str,
        size: int,
    ) -> None:
        """记录预留、指标上下文与大小，初始未释放。"""
        self._reservation = reservation
        self._metrics = metrics
        self._host_id = host_id
        self._protocol = protocol
        self._size = size
        self._released = False

    async def release(self) -> None:
        """幂等释放底层预留，并把 pending 字节指标扣回。"""
        if self._released:
            return
        self._released = True
        try:
            await self._reservation.release()
        finally:
            self._metrics.pending_changed(
                host_id=self._host_id,
                protocol=self._protocol,
                pending_bytes_delta=-self._size,
                queue_depth_delta=0,
            )


def _json_error(
    status: int,
    code: str,
    message: str,
    *,
    retry_after: int | None = None,
) -> web.Response:
    """构造统一 JSON 错误响应，可选携带 Retry-After 头。"""
    headers = {}
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return web.json_response(
        {"error": {"code": code, "message": message}},
        status=status,
        headers=headers,
    )


_LIFECYCLE_CACHE_HEADERS = {
    "Cache-Control": "no-store, private",
    "Vary": "Cookie",
}


def _lifecycle_error(status: int, code: str, message: str) -> web.Response:
    """返回会话绑定的生命周期错误响应，禁止中间缓存。"""
    response = _json_error(status, code, message)
    response.headers.update(_LIFECYCLE_CACHE_HEADERS)
    return response


def _exception_contains(error: BaseException, expected: type[BaseException]) -> bool:
    """沿 __cause__/__context__ 链（防环）查找是否包含指定异常类型。"""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        if isinstance(current, expected):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def _connection_tokens(headers: Mapping[str, str]) -> set[str]:
    """解析 Connection 头为小写 token 集合（用于逐跳头屏蔽）。"""
    raw = headers.get("Connection", "")
    return {item.strip().lower() for item in raw.split(",") if item.strip()}


def _forward_request_headers(
    request: web.Request,
    *,
    public_origin: str,
    websocket: bool,
) -> CIMultiDict[str]:
    """构造转发到上游的请求头：剥离逐跳、敏感与内部头，重写 Cookie 与 X-Forwarded-*。"""
    blocked = set(_HOP_BY_HOP)
    blocked.update(_SENSITIVE_REQUEST_HEADERS)
    blocked.update(_connection_tokens(request.headers))
    if websocket:
        blocked.update(_WS_HANDSHAKE_HEADERS)
    result: CIMultiDict[str] = CIMultiDict()
    for name, value in request.headers.items():
        lower = name.lower()
        if (
            lower in blocked
            or lower in {"host", "cookie", "origin", "x-original-url", "x-rewrite-url"}
            or lower.startswith("x-forwarded-")
            or lower.startswith("x-user-")
            or lower.startswith("x-workspace-")
            or lower.startswith("x-runtime-")
        ):
            continue
        result.add(name, value)

    raw_cookie = request.headers.get("Cookie", "")
    if raw_cookie:
        parsed_cookie = SimpleCookie()
        try:
            parsed_cookie.load(raw_cookie)
        except Exception:
            parsed_cookie = SimpleCookie()
        forwarded = [
            f"{name}={morsel.value}"
            for name, morsel in parsed_cookie.items()
            if name != SESSION_COOKIE_NAME
        ]
        if forwarded:
            result["Cookie"] = "; ".join(forwarded)

    parsed_origin = urlsplit(public_origin)
    result["X-Forwarded-Host"] = parsed_origin.netloc
    result["X-Forwarded-Proto"] = parsed_origin.scheme
    result["X-Forwarded-For"] = request.remote or ""
    if websocket:
        result["Origin"] = public_origin
    return result


def _rewrite_location(
    value: str,
    *,
    upstream_origin: str,
    public_origin: str,
) -> str:
    """把指向上游的 Location 头重写为公共 origin（相对路径或同源绝对地址）。"""
    location = urlsplit(value)
    upstream = urlsplit(upstream_origin)
    if not location.scheme and not location.netloc:
        if not location.path.startswith("/"):
            return value
        suffix = location.path or "/"
    elif (
        location.scheme.lower() != upstream.scheme.lower()
        or location.hostname != upstream.hostname
        or location.port != upstream.port
    ):
        return value
    else:
        suffix = location.path or "/"
    if location.query:
        suffix += f"?{location.query}"
    if location.fragment:
        suffix += f"#{location.fragment}"
    return f"{public_origin}{suffix}"


def _panel_workspace_path(value: str) -> str:
    """校验生命周期交接使用的 Panel 路由根为安全的绝对路径并规范化。

    Raises:
        ValueError: 路径不是安全的绝对路径或为源站根。
    """
    if not isinstance(value, str) or not value:
        raise ValueError("panel_workspace_path must be an absolute path")
    parsed = urlsplit(value)
    if (
        parsed.scheme
        or parsed.netloc
        or parsed.query
        or parsed.fragment
        or not parsed.path.startswith("/")
        or "//" in parsed.path
        or "%" in value
        or "\\" in value
        or any(ord(character) < 0x20 or ord(character) == 0x7F for character in value)
    ):
        raise ValueError("panel_workspace_path must be an absolute path")
    segments = parsed.path.split("/")[1:]
    if (
        any(not segment for segment in segments[:-1])
        or any(segment in {".", ".."} for segment in segments)
        or any(
            len(segment) > 128
            or not segment[0].isalnum()
            or any(
                not character.isascii()
                or not (character.isalnum() or character in "._-")
                for character in segment
            )
            for segment in segments
            if segment
        )
    ):
        raise ValueError("panel_workspace_path must be an absolute path")
    normalized = parsed.path.rstrip("/")
    if not normalized:
        raise ValueError("panel_workspace_path must not be the origin root")
    return normalized


def _forward_response_headers(
    headers: Mapping[str, str],
    *,
    upstream_origin: str,
    public_origin: str,
) -> CIMultiDict[str]:
    """构造转发给客户端的响应头：剥离逐跳与敏感头，并重写 Location。"""
    blocked = set(_HOP_BY_HOP)
    blocked.update(_connection_tokens(headers))
    blocked.update(_WS_HANDSHAKE_HEADERS)
    result: CIMultiDict[str] = CIMultiDict()
    for name, value in headers.items():
        if name.lower() not in blocked and name.lower() not in _SENSITIVE_RESPONSE_HEADERS:
            if name.lower() == "location":
                value = _rewrite_location(
                    value,
                    upstream_origin=upstream_origin,
                    public_origin=public_origin,
                )
            result.add(name, value)
    return result


class GatewayProxy:
    """工作区网关代理核心：会话校验、准入限流、HTTP/WS 转发与生命周期页面。"""

    def __init__(
        self,
        *,
        database: str | Path,
        ticket_verifier: GatewayTicketVerifier,
        upstream_resolver: UpstreamResolver,
        limit_policy: GatewayLimitPolicy,
        public_origin: str,
        session_ttl_seconds: int,
        workspace_origin: str | None = None,
        workspace_url_style: str = "subdomain",
        workspace_base_path: str = "/workspaces",
        panel_workspace_path: str = "/plugins/training-workspace",
        clock: Callable[[], int] = lambda: int(time.time()),
        metrics: GatewayMetrics | None = None,
        traffic_reporter: GatewayTrafficReporter | None = None,
    ) -> None:
        """校验公共 origin 与会话 TTL，初始化会话存储、路由、限流器与执行器。

        Raises:
            ValueError: 公共 origin 非法、端口不受允许或会话 TTL 超范围。
        """
        parsed_origin = urlsplit(public_origin)
        is_local_http = (
            parsed_origin.scheme == "http"
            and bool(parsed_origin.hostname)
            and _is_loopback_hostname(parsed_origin.hostname)
        )
        if (
            parsed_origin.scheme not in {"https", "http"}
            or (parsed_origin.scheme == "http" and not is_local_http)
            or not parsed_origin.hostname
            or (parsed_origin.port not in {None, 80, 443, 18443}
                and not (parsed_origin.scheme == "https" and parsed_origin.port
                         and workspace_url_style == "base_path" and workspace_origin == public_origin))
            or parsed_origin.username is not None
            or parsed_origin.password is not None
            or parsed_origin.path not in {"", "/"}
            or parsed_origin.query
            or parsed_origin.fragment
        ):
            raise ValueError(
                "public_origin must be an HTTPS origin or a loopback HTTP origin"
            )
        if (
            isinstance(session_ttl_seconds, bool)
            or not isinstance(session_ttl_seconds, int)
            or not 60 <= session_ttl_seconds <= 86_400
        ):
            raise ValueError("session_ttl_seconds is outside the allowed range")
        self._store = GatewaySessionStore(database)
        self._routes = GatewayRouteRegistry(database)
        self._ticket_verifier = ticket_verifier
        self._resolver = upstream_resolver
        self._policy = limit_policy
        self._panel_origin = public_origin.rstrip("/")
        self._panel_workspace_path = _panel_workspace_path(panel_workspace_path)
        self._workspace_endpoint = WorkspacePublicEndpoint(
            workspace_origin or self._panel_origin,
            url_style=workspace_url_style,
            base_path=workspace_base_path,
        )
        self._secure_session_cookie = self._workspace_endpoint.origin.startswith("https://")
        self._session_ttl_seconds = session_ttl_seconds
        self._clock = clock
        self._metrics = metrics or GatewayMetrics()
        self._traffic_reporter = traffic_reporter
        self._active_workspaces: defaultdict[str, int] = defaultdict(int)
        self._admission = GatewayAdmissionController(
            limit_policy, clock=lambda: float(clock())
        )
        self._pending = FairPendingByteLimiter(limit_policy)
        self._bandwidth = HierarchicalBandwidthLimiter(limit_policy)
        self._client: aiohttp.ClientSession | None = None
        self._control_executor = ThreadPoolExecutor(
            max_workers=4,
            thread_name_prefix="workspace-gateway-control",
        )
        self._executor_closed = False

    def _workspace_id_from_request(self, request: web.Request) -> str:
        """从请求 Host 与路径推导工作区 ID。"""
        return self._workspace_endpoint.workspace_id_for_request(
            request.headers.get("Host", ""), request.path
        )

    def _project_id_from_request(self, request: web.Request) -> str | None:
        """从请求推导项目 ID；子域名风格返回 None。"""
        if self._workspace_endpoint.style == "subdomain":
            return None
        return self._workspace_endpoint.project_id_for_request(
            request.headers.get("Host", ""), request.path
        )

    def _request_origin(self, workspace_id: str) -> str:
        """返回工作区对外 origin。"""
        return self._workspace_endpoint.origin_for(workspace_id)

    async def dispatch(self, request: web.Request) -> web.StreamResponse:
        """安全路由子域名与基础路径两种风格的会话交换与生命周期端点。"""
        try:
            workspace_id = self._workspace_id_from_request(request)
            project_id = self._project_id_from_request(request)
            if self._workspace_endpoint.is_session_path(
                request.path, workspace_id, project_id=project_id
            ):
                return await self.exchange_session(request)
            upstream_path = self._workspace_endpoint.upstream_path(
                request.path, workspace_id, project_id=project_id
            )
            if upstream_path == "/_tenon/lifecycle":
                return await self.lifecycle_status(request, workspace_id, project_id)
            if upstream_path == "/_tenon/ended":
                return await self.lifecycle_terminal_page(
                    request, workspace_id, project_id
                )
        except ValueError:
            # Let the normal data-plane handler return the uniform invalid-host
            # response rather than leaking path parsing details.
            pass
        return await self.proxy(request)

    async def lifecycle_status(
        self,
        request: web.Request,
        workspace_id: str,
        project_id: str | None,
    ) -> web.Response:
        """返回不可缓存的生命周期响应；控制存储失败时降级为 500。"""
        try:
            return await self._lifecycle_status(request, workspace_id, project_id)
        except Exception:
            return _lifecycle_error(
                500,
                "lifecycle_internal_error",
                "Workspace lifecycle status is temporarily unavailable",
            )

    async def _lifecycle_status(
        self,
        request: web.Request,
        workspace_id: str,
        project_id: str | None,
    ) -> web.Response:
        """为浏览器交接返回权威生命周期结果。

        该端点刻意绑定会话，只区分有意的路由撤销与临时的上游/隧道故障，
        绝不把临时断连变成终态 IDE 页面。
        """
        if request.method != "GET":
            return _lifecycle_error(405, "method_not_allowed", "GET is required")
        session_token = request.cookies.get(SESSION_COOKIE_NAME, "")
        if not session_token:
            return _lifecycle_error(401, "session_required", "Workspace session is required")
        try:
            session = await self._run_control(
                self._store.resolve_lifecycle_session,
                session_token,
                now=int(self._clock()),
            )
        except SessionRejectedError:
            return _lifecycle_error(401, "session_invalid", "Workspace session is invalid")
        if session.workspace_id != workspace_id or "ide.connect" not in session.scopes:
            return _lifecycle_error(403, "session_scope_denied", "Workspace session is not allowed")
        if project_id is not None and session.route_namespace != project_id:
            return _lifecycle_error(403, "session_project_mismatch", "Workspace session is not allowed")
        history = await self._run_control(self._routes.route_history, workspace_id)
        # Evaluate only the exact route that issued this authenticated browser
        # session. A new lease cannot erase a confirmed stop of the previous
        # route; it also cannot turn an old transient failure into a stop.
        matching = next((route for route in reversed(history)
                         if route.lease_id == session.lease_id
                         and route.fencing_epoch == session.fencing_epoch
                         and route.placement_version == session.placement_version
                         and route.route_version == session.route_version), None)
        if matching is None or matching.state != "revoked":
            return web.json_response({"state": "recovering"}, headers=_LIFECYCLE_CACHE_HEADERS)
        if matching.revoke_reason not in {"lease_revoked", "admin_forced", "security_update"}:
            return web.json_response({"state": "recovering"}, headers=_LIFECYCLE_CACHE_HEADERS)
        namespace = session.route_namespace
        if not isinstance(namespace, str):
            return _lifecycle_error(403, "session_project_mismatch", "Workspace session is not allowed")
        try:
            project = str(uuid.UUID(namespace))
        except ValueError:
            return _lifecycle_error(403, "session_project_mismatch", "Workspace session is not allowed")
        return web.json_response(
            {
                "state": "ended",
                "panel_url": self._panel_workspace_url(project),
            },
            status=410,
            headers=_LIFECYCLE_CACHE_HEADERS,
        )

    async def lifecycle_terminal_page(
        self,
        request: web.Request,
        workspace_id: str,
        project_id: str | None,
    ) -> web.Response:
        """返回不可缓存的终态文档或生命周期失败响应。"""
        try:
            return await self._lifecycle_terminal_page(request, workspace_id, project_id)
        except Exception:
            return _lifecycle_error(
                500,
                "lifecycle_internal_error",
                "Workspace lifecycle status is temporarily unavailable",
            )

    async def _lifecycle_terminal_page(
        self,
        request: web.Request,
        workspace_id: str,
        project_id: str | None,
    ) -> web.Response:
        """用静态终态页面替换已停止的 code-server 工作台。

        确认停止后把用户留在工作台会让 VS Code 的重连实现继续存活。
        该页面由同一会话绑定的生命周期决策提供，绝不会为临时断连
        或其他工作区的路由暴露终态。
        """
        lifecycle = await self.lifecycle_status(request, workspace_id, project_id)
        if lifecycle.status != 410:
            return lifecycle
        try:
            payload = json.loads(lifecycle.body.decode("utf-8"))
            panel_url = payload["panel_url"]
        except (AttributeError, KeyError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
            return _lifecycle_error(500, "lifecycle_response_invalid", "Lifecycle response is invalid")
        if not isinstance(panel_url, str):
            return _lifecycle_error(500, "lifecycle_response_invalid", "Lifecycle response is invalid")
        theme = request.query.get("theme", "")
        theme_class = " terminal-page--light" if theme == "light" else ""
        safe_panel_url = html.escape(panel_url, quote=True)
        document = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>工作区已关闭</title><style>
:root {{ color-scheme: dark; }} body {{ margin: 0; min-height: 100vh; display: grid; place-items: center; background: #1e1e1e; color: #f1f1f1; font-family: -apple-system, BlinkMacSystemFont, \"Segoe UI\", sans-serif; }}
.terminal-page--light {{ color-scheme: light; background: #f5f7fa; color: #1f2937; }} main {{ width: min(480px, calc(100vw - 48px)); padding: 32px; border: 1px solid #454545; border-radius: 10px; background: #252526; box-shadow: 0 16px 48px #0008; }} .terminal-page--light main {{ border-color: #d1d5db; background: #fff; box-shadow: 0 16px 48px #64748b44; }}
h1 {{ margin: 0 0 12px; font-size: 22px; }} p {{ margin: 8px 0; line-height: 1.6; color: inherit; }} a {{ display: inline-block; margin-top: 20px; border-radius: 4px; padding: 9px 16px; color: #fff; background: #0e639c; text-decoration: none; }}
</style></head><body class="terminal-page{theme_class}"><main role="alertdialog" aria-labelledby="workspace-ended-title"><h1 id="workspace-ended-title">工作区已关闭</h1><a href="{safe_panel_url}">返回面板</a></main></body></html>"""
        return web.Response(
            text=document,
            content_type="text/html",
            charset="utf-8",
            headers={
                **_LIFECYCLE_CACHE_HEADERS,
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
                "X-Content-Type-Options": "nosniff",
            },
        )

    def _panel_workspace_url(self, project_id: str) -> str:
        """由规范项目 ID 构造配置的同一源 Panel 工作区 URL。"""
        return (
            f"{self._panel_origin}{self._panel_workspace_path}/"
            f"projects/{project_id}/workspaces"
        )

    async def start(self) -> None:
        """启动代理：创建 aiohttp 客户端会话（幂等）。"""
        if self._client is not None:
            return
        self._client = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(
                total=None,
                connect=10,
                sock_connect=10,
                sock_read=None,
            ),
            auto_decompress=False,
        )

    async def close(self) -> None:
        """关闭代理：释放客户端会话并关停控制执行器。"""
        client = self._client
        self._client = None
        if client is not None and not client.closed:
            await client.close()
        if not self._executor_closed:
            self._executor_closed = True
            await asyncio.to_thread(
                self._control_executor.shutdown,
                wait=True,
                cancel_futures=True,
            )

    def snapshot(self) -> GatewayProxySnapshot:
        """汇总准入、待写与带宽限流状态为代理快照。"""
        bandwidth = self._bandwidth.snapshot()
        pending = self._pending.snapshot()
        return GatewayProxySnapshot(
            active_connections=self._admission.snapshot().active_connections,
            pending_bytes=pending.pending_bytes,
            peak_pending_bytes=pending.peak_pending_bytes,
            ingress_bytes=bandwidth.ingress_bytes,
            egress_bytes=bandwidth.egress_bytes,
            throttled_seconds=bandwidth.throttled_seconds,
        )

    async def exchange_session(self, request: web.Request) -> web.Response:
        """用一次性票据交换工作区会话 Cookie 并 303 跳转到 IDE 入口。

        校验 Origin、内容类型、票据归属与防重放；被拒时返回统一 JSON 错误。
        """
        if request.method != "POST":
            return _json_error(405, "method_not_allowed", "POST is required")
        try:
            workspace_id = self._workspace_id_from_request(request)
            project_id = self._project_id_from_request(request)
        except ValueError:
            return _json_error(403, "invalid_host", "Request host is not allowed")
        if request.headers.get("Origin", "") != self._panel_origin:
            return _json_error(403, "invalid_origin", "Request origin is not allowed")
        if request.content_type not in {
            "application/json",
            "application/x-www-form-urlencoded",
        }:
            return _json_error(
                415,
                "unsupported_media_type",
                "JSON or form ticket body is required",
            )
        if request.content_length is not None and request.content_length > SESSION_EXCHANGE_MAX_BYTES:
            return _json_error(413, "ticket_request_too_large", "Ticket request is too large")
        try:
            raw_body = await request.read()
            if len(raw_body) > SESSION_EXCHANGE_MAX_BYTES:
                return _json_error(413, "ticket_request_too_large", "Ticket request is too large")
            if request.content_type == "application/json":
                payload = json.loads(raw_body)
            else:
                decoded = raw_body.decode("utf-8")
                fields = parse_qs(decoded, keep_blank_values=True, strict_parsing=True)
                payload = {key: values[0] for key, values in fields.items() if len(values) == 1}
        except (
            asyncio.IncompleteReadError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            ValueError,
        ):
            return _json_error(400, "invalid_ticket_request", "Ticket request is invalid")
        if (
            not isinstance(payload, dict)
            or set(payload) != {"ticket"}
            or not isinstance(payload["ticket"], str)
        ):
            return _json_error(400, "invalid_ticket_request", "Ticket request is invalid")
        ticket = payload["ticket"]
        now = int(self._clock())
        try:
            claims = self._ticket_verifier.verify(ticket, now=now)
            if claims.workspace_id != workspace_id:
                return _json_error(403, "ticket_workspace_mismatch", "Ticket is not valid here")
            if project_id is not None and claims.route_namespace != project_id:
                return _json_error(403, "ticket_project_mismatch", "Ticket is not valid here")
            route = await self._run_control(self._routes.current_route, workspace_id)
            if route is None:
                raise SessionRejectedError("workspace active route is unavailable")
            control_identity = ConnectionIdentity(
                workspace_id=workspace_id,
                user_id=claims.user_id,
                host_id=route.host_id,
                stream_id=f"session-{secrets.token_hex(16)}",
            )
            try:
                control_admission = await self._admission.acquire(
                    control_identity, plane="control"
                )
            except AdmissionRejected as exc:
                return _json_error(
                    429,
                    exc.code,
                    "Workspace session exchange is rate limited",
                    retry_after=exc.retry_after,
                )
            try:
                issued = await self._run_control(
                    self._store.exchange_ticket,
                    ticket,
                    verifier=self._ticket_verifier,
                    now=now,
                    session_ttl_seconds=self._session_ttl_seconds,
                )
            finally:
                await control_admission.release()
        except TicketReplayError:
            return _json_error(409, "ticket_replayed", "Ticket was already consumed")
        except TicketValidationError:
            return _json_error(401, "ticket_invalid", "Ticket is invalid or expired")
        except SessionRejectedError:
            return _json_error(
                503,
                "workspace_unavailable",
                "Workspace route is unavailable",
                retry_after=2,
            )
        response = web.Response(
            status=303,
            headers={
                "Location": self._workspace_endpoint.ide_redirect_path_for(
                    workspace_id, project_id=project_id
                )
            },
        )
        response.set_cookie(
            SESSION_COOKIE_NAME,
            issued.token,
            max_age=self._session_ttl_seconds,
            httponly=True,
            secure=self._secure_session_cookie,
            samesite="Lax",
            path=self._workspace_endpoint.cookie_path_for(
                workspace_id, project_id=project_id
            ),
        )
        return response

    async def proxy(self, request: web.Request) -> web.StreamResponse:
        """数据面主入口：校验会话与路由一致性、准入限流后转发 HTTP/WebSocket。"""
        try:
            workspace_id = self._workspace_id_from_request(request)
            project_id = self._project_id_from_request(request)
        except ValueError:
            return _json_error(403, "invalid_host", "Request host is not allowed")
        websocket = web.WebSocketResponse().can_prepare(request).ok
        origin = request.headers.get("Origin", "")
        workspace_origin = self._request_origin(workspace_id)
        if (websocket and origin != workspace_origin) or (
            origin and origin != workspace_origin
        ):
            return _json_error(403, "invalid_origin", "Request origin is not allowed")
        session_token = request.cookies.get(SESSION_COOKIE_NAME, "")
        if not session_token:
            return _json_error(401, "session_required", "Workspace session is required")
        now = int(self._clock())
        try:
            session, route = await self._run_control(
                self._resolve_session_route,
                session_token,
                now=now,
                workspace_id=workspace_id,
            )
        except SessionRejectedError as exc:
            message = str(exc)
            if "route" in message or "stale" in message:
                self._metrics.response_status(
                    host_id="unassigned",
                    protocol="websocket" if websocket else "http",
                    status=503,
                    error_type="upstream",
                )
                return _json_error(
                    503,
                    "workspace_unavailable",
                    "Workspace route is unavailable",
                    retry_after=2,
                )
            return _json_error(401, "session_invalid", "Workspace session is invalid")
        if session.workspace_id != workspace_id or "ide.connect" not in session.scopes:
            return _json_error(403, "session_scope_denied", "Workspace session is not allowed")
        if project_id is not None and session.route_namespace != project_id:
            return _json_error(403, "session_project_mismatch", "Workspace session is not allowed")
        if route is None:
            self._metrics.response_status(
                host_id="unassigned",
                protocol="websocket" if websocket else "http",
                status=503,
                error_type="upstream",
            )
            return _json_error(
                503,
                "workspace_unavailable",
                "Workspace route is unavailable",
                retry_after=2,
            )
        if (
            session.lease_id != route.lease_id
            or session.fencing_epoch != route.fencing_epoch
            or session.placement_version != route.placement_version
            or session.route_version != route.route_version
        ):
            self._metrics.response_status(
                host_id=route.host_id,
                protocol="websocket" if websocket else "http",
                status=503,
                error_type="upstream",
            )
            return _json_error(
                503,
                "workspace_unavailable",
                "Workspace route changed during session validation",
                retry_after=2,
            )
        identity = ConnectionIdentity(
            workspace_id=workspace_id,
            user_id=session.user_id,
            host_id=route.host_id,
            stream_id=f"stream-{secrets.token_hex(16)}",
        )
        try:
            admission = await self._admission.acquire(identity, plane="data", http_request=not websocket)
        except AdmissionRejected as exc:
            protocol = "websocket" if websocket else "http"
            self._metrics.connection_rejected(
                host_id=route.host_id,
                protocol=protocol,
                error_type="admission",
            )
            self._metrics.response_status(
                host_id=route.host_id,
                protocol=protocol,
                status=429,
                error_type="admission",
            )
            traffic = self._new_traffic_observation(
                route,
                protocol=protocol,
                peak_connections=self._active_workspaces[workspace_id] + 1,
            )
            if traffic is not None:
                traffic.rate_limit_events = 1
                traffic.http_429_count = 1
                await self._submit_traffic(traffic)
            return _json_error(
                429,
                exc.code,
                ("Workspace HTTP request rate exceeded" if exc.code == "http_request_rate_limit"
                 else "Workspace connection limit exceeded"),
                retry_after=exc.retry_after,
            )
        protocol = "websocket" if websocket else "http"
        self._active_workspaces[workspace_id] += 1
        traffic = self._new_traffic_observation(
            route,
            protocol=protocol,
            peak_connections=self._active_workspaces[workspace_id],
        )
        traffic_task = (
            asyncio.create_task(self._flush_traffic_periodically(traffic))
            if traffic is not None
            else None
        )
        started_at = time.monotonic()
        connection_result = "success"
        connection_error = "none"
        self._metrics.connection_started(host_id=route.host_id, protocol=protocol)
        try:
            endpoint = await self._resolver.resolve(route)
            if not isinstance(endpoint, ResolvedUpstream):
                raise ValueError("upstream resolver returned an invalid endpoint")
            if websocket:
                response = await self._proxy_websocket(
                    request, endpoint, identity, traffic
                )
            else:
                response = await self._proxy_http(request, endpoint, identity, traffic)
            if response.status >= 500:
                connection_result = "error"
                connection_error = "upstream"
            if response.status == 503 and traffic is not None:
                traffic.http_503_count += 1
            return response
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError, ValueError):
            connection_result = "error"
            connection_error = "upstream"
            self._metrics.response_status(
                host_id=route.host_id,
                protocol=protocol,
                status=503,
                error_type="upstream",
            )
            if request.can_read_body and request.method in {"POST", "PUT", "PATCH"}:
                self._metrics.aborted_upload(
                    host_id=route.host_id,
                    error_type="upstream",
                )
                if traffic is not None:
                    traffic.aborted_uploads += 1
            if traffic is not None:
                traffic.abnormal_disconnects += 1
                traffic.http_503_count += 1
            return _json_error(
                503,
                "upstream_unavailable",
                "Workspace upstream is unavailable",
                retry_after=2,
            )
        finally:
            if traffic_task is not None:
                traffic_task.cancel()
                await asyncio.gather(traffic_task, return_exceptions=True)
            if traffic is not None:
                await self._submit_traffic(traffic)
            self._metrics.connection_finished(
                host_id=route.host_id,
                protocol=protocol,
                result=connection_result,
                error_type=connection_error,
                duration_seconds=max(0.0, time.monotonic() - started_at),
            )
            await admission.release()
            self._active_workspaces[workspace_id] -= 1
            if self._active_workspaces[workspace_id] == 0:
                del self._active_workspaces[workspace_id]

    def _new_traffic_observation(
        self,
        route: GatewayRoute,
        *,
        protocol: str,
        peak_connections: int,
    ) -> _TrafficObservation | None:
        """为当前路由创建流量观测窗口；未配置上报器时返回 None。"""
        if self._traffic_reporter is None:
            return None
        return _TrafficObservation(
            workspace_id=route.workspace_id,
            lease_id=route.lease_id,
            fencing_epoch=route.fencing_epoch,
            placement_version=route.placement_version,
            protocol=protocol,
            window_started_at_ms=int(self._clock()) * 1000,
            peak_connections=max(1, peak_connections),
        )

    async def _submit_traffic(self, traffic: _TrafficObservation) -> None:
        """结算观测窗口并提交流量记录；失败时仅记录指标不抛出。"""
        reporter = self._traffic_reporter
        if reporter is None:
            return
        try:
            await reporter.submit(
                traffic.take_record(ended_at_ms=int(self._clock()) * 1000)
            )
        except Exception:
            self._metrics.traffic_report_failed(
                host_id="unassigned",
                error_type="internal",
            )

    async def _flush_traffic_periodically(
        self,
        traffic: _TrafficObservation,
    ) -> None:
        """每 60 秒周期性结算一次流量观测窗口（连接结束前持续运行）。"""
        while True:
            await asyncio.sleep(60)
            await self._submit_traffic(traffic)

    async def _run_control(self, function, *args, **kwargs):
        """在控制执行器线程池中运行同步控制面函数（阻塞 IO 隔离）。

        Raises:
            RuntimeError: 执行器已关闭。
        """
        if self._executor_closed:
            raise RuntimeError("Gateway control executor is closed")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._control_executor,
            partial(function, *args, **kwargs),
        )

    def _resolve_session_route(self, token: str, *, now: int, workspace_id: str):
        """同步解析会话与当前路由（供控制执行器调用）。"""
        session = self._store.resolve_session(token, now=now)
        route = self._routes.current_route(workspace_id)
        return session, route

    def _client_session(self) -> aiohttp.ClientSession:
        """返回已启动的 aiohttp 客户端会话。

        Raises:
            RuntimeError: 代理未启动或会话已关闭。
        """
        if self._client is None or self._client.closed:
            raise RuntimeError("Gateway proxy is not started")
        return self._client

    def _upstream_url(self, endpoint: ResolvedUpstream, request: web.Request) -> URL:
        """由上游源站、剥前缀后的路径与原始查询串构造上游请求 URL。"""
        origin = URL(endpoint.origin)
        upstream_path = self._workspace_endpoint.upstream_path(
            request.path,
            self._workspace_id_from_request(request),
            project_id=self._project_id_from_request(request),
        )
        return origin.with_path(upstream_path).with_query(request.rel_url.query)

    async def _request_body(
        self,
        request: web.Request,
        identity: ConnectionIdentity,
        traffic: _TrafficObservation | None,
    ) -> AsyncIterator[bytes]:
        """流式读取请求体：逐块校验大小并施加带宽与待写预留。"""
        total = 0
        async for chunk in request.content.iter_chunked(self._policy.stream_chunk_bytes):
            total += len(chunk)
            self._policy.check_stream_chunk_size(len(chunk))
            self._policy.check_http_request_size(total)
            await self._acquire_bandwidth(
                identity,
                len(chunk),
                protocol="http",
                direction="ingress",
                traffic=traffic,
            )
            reservation = await self._acquire_pending(
                identity,
                len(chunk),
                protocol="http",
                traffic=traffic,
            )
            try:
                yield bytes(chunk)
            finally:
                await reservation.release()

    async def _proxy_http(
        self,
        request: web.Request,
        endpoint: ResolvedUpstream,
        identity: ConnectionIdentity,
        traffic: _TrafficObservation | None,
    ) -> web.StreamResponse:
        """HTTP 数据面转发：方法/编码/大小校验、请求与响应头净化、流式回写。"""
        if request.method not in _ALLOWED_HTTP_METHODS:
            return _json_error(405, "method_not_allowed", "HTTP method is not allowed")
        content_encoding = request.headers.get("Content-Encoding", "").strip().lower()
        if content_encoding not in {"", "identity"}:
            return _json_error(
                415,
                "content_encoding_not_allowed",
                "Encoded request bodies are not allowed",
            )
        if request.content_length is not None:
            try:
                self._policy.check_http_request_size(request.content_length)
            except PayloadLimitExceeded:
                return _json_error(413, "request_too_large", "HTTP request is too large")
        headers = _forward_request_headers(
            request,
            public_origin=self._workspace_endpoint.origin_for(identity.workspace_id),
            websocket=False,
        )
        body = (
            self._request_body(request, identity, traffic)
            if request.can_read_body
            else None
        )
        try:
            upstream = await self._client_session().request(
                request.method,
                self._upstream_url(endpoint, request),
                headers=headers,
                data=body,
                allow_redirects=False,
            )
        except Exception as exc:
            if _exception_contains(exc, PayloadLimitExceeded):
                return _json_error(413, "request_too_large", "HTTP request is too large")
            raise
        try:
            response_headers = _forward_response_headers(
                upstream.headers,
                upstream_origin=endpoint.origin,
                public_origin=self._workspace_endpoint.origin_for(identity.workspace_id),
            )
            header_bytes = sum(
                len(name.encode("latin-1")) + len(value.encode("latin-1")) + 4
                for name, value in response_headers.items()
            )
            if header_bytes > self._policy.http_response_header_bytes:
                return _json_error(
                    502,
                    "upstream_headers_too_large",
                    "Workspace upstream response is invalid",
                )
            downstream = web.StreamResponse(
                status=upstream.status,
                reason=upstream.reason,
                headers=response_headers,
            )
            await downstream.prepare(request)
            async for chunk in upstream.content.iter_chunked(
                self._policy.stream_chunk_bytes
            ):
                self._policy.check_stream_chunk_size(len(chunk))
                await self._acquire_bandwidth(
                    identity,
                    len(chunk),
                    protocol="http",
                    direction="egress",
                    traffic=traffic,
                )
                reservation = await self._acquire_pending(
                    identity,
                    len(chunk),
                    protocol="http",
                    traffic=traffic,
                )
                try:
                    await downstream.write(chunk)
                finally:
                    await reservation.release()
            await downstream.write_eof()
            return downstream
        finally:
            upstream.close()

    async def _proxy_websocket(
        self,
        request: web.Request,
        endpoint: ResolvedUpstream,
        identity: ConnectionIdentity,
        traffic: _TrafficObservation | None,
    ) -> web.WebSocketResponse:
        """WebSocket 数据面转发：双向桥接、帧大小/待写限流与关闭码观测。"""
        requested_protocols = tuple(
            value.strip()
            for value in request.headers.get("Sec-WebSocket-Protocol", "").split(",")
            if value.strip()
        )
        headers = _forward_request_headers(
            request,
            public_origin=self._workspace_endpoint.origin_for(identity.workspace_id),
            websocket=True,
        )
        upstream = await self._client_session().ws_connect(
            self._upstream_url(endpoint, request),
            headers=headers,
            protocols=requested_protocols,
            max_msg_size=self._policy.websocket_frame_bytes,
            autoping=True,
            autoclose=True,
            compress=0,
        )
        selected_protocols = (upstream.protocol,) if upstream.protocol else ()
        downstream = web.WebSocketResponse(
            protocols=selected_protocols,
            max_msg_size=self._policy.websocket_frame_bytes,
            autoping=True,
            autoclose=True,
            compress=False,
        )
        await downstream.prepare(request)
        close_reported = False

        def report_close(close_code: str, result: str) -> None:
            """幂等上报连接关闭指标与流量计数（每个连接只报一次）。"""
            nonlocal close_reported
            if close_reported:
                return
            self._metrics.websocket_closed(
                host_id=identity.host_id,
                close_code=close_code,
                result=result,
            )
            if traffic is not None:
                if close_code == str(WS_CLOSE_FRAME_TOO_LARGE):
                    traffic.websocket_close_1009_count += 1
                elif close_code == str(WS_CLOSE_TRY_AGAIN_LATER):
                    traffic.websocket_close_1013_count += 1
                elif close_code == "1006":
                    traffic.abnormal_disconnects += 1
            close_reported = True

        async def client_to_upstream() -> None:
            """把客户端消息逐条转发到上游；帧超限时以 1009 关闭。"""
            nonlocal close_reported
            async for message in downstream:
                if message.type == WSMsgType.TEXT:
                    await self._send_ws(
                        upstream.send_str,
                        message.data,
                        identity,
                        direction="ingress",
                        traffic=traffic,
                    )
                elif message.type == WSMsgType.BINARY:
                    await self._send_ws(
                        upstream.send_bytes,
                        bytes(message.data),
                        identity,
                        direction="ingress",
                        traffic=traffic,
                    )
                elif message.type == WSMsgType.ERROR:
                    await downstream.close(code=WS_CLOSE_FRAME_TOO_LARGE)
                    report_close(str(WS_CLOSE_FRAME_TOO_LARGE), "limited")
                    break

        async def upstream_to_client() -> None:
            """把上游消息逐条转发到客户端；帧超限时以 1009 关闭。"""
            nonlocal close_reported
            async for message in upstream:
                if message.type == WSMsgType.TEXT:
                    await self._send_ws(
                        downstream.send_str,
                        message.data,
                        identity,
                        direction="egress",
                        traffic=traffic,
                    )
                elif message.type == WSMsgType.BINARY:
                    await self._send_ws(
                        downstream.send_bytes,
                        bytes(message.data),
                        identity,
                        direction="egress",
                        traffic=traffic,
                    )
                elif message.type == WSMsgType.ERROR:
                    await downstream.close(code=WS_CLOSE_FRAME_TOO_LARGE)
                    report_close(str(WS_CLOSE_FRAME_TOO_LARGE), "limited")
                    break

        tasks = {
            asyncio.create_task(client_to_upstream()),
            asyncio.create_task(upstream_to_client()),
        }
        try:
            done, pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                task.result()
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        except PayloadLimitExceeded:
            await downstream.close(code=WS_CLOSE_FRAME_TOO_LARGE)
            report_close(str(WS_CLOSE_FRAME_TOO_LARGE), "limited")
        except PendingQueueFull:
            await downstream.close(code=WS_CLOSE_TRY_AGAIN_LATER)
            report_close(str(WS_CLOSE_TRY_AGAIN_LATER), "limited")
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if not upstream.closed:
                await upstream.close()
            if not downstream.closed:
                await downstream.close()
            if not close_reported:
                raw_code = downstream.close_code
                close_code = str(raw_code) if raw_code in {1000, 1001, 1006} else "normal"
                report_close(close_code, "closed")
        return downstream

    async def _send_ws(
        self,
        sender: Callable[[str | bytes], Awaitable[object]],
        value: str | bytes,
        identity: ConnectionIdentity,
        *,
        direction: str,
        traffic: _TrafficObservation | None,
    ) -> None:
        """发送一帧 WebSocket 消息：校验帧大小、获取带宽与待写预留后发送。"""
        size = len(value.encode("utf-8")) if isinstance(value, str) else len(value)
        self._policy.check_websocket_frame_size(size)
        await self._acquire_bandwidth(
            identity,
            size,
            protocol="websocket",
            direction=direction,
            traffic=traffic,
        )
        reservation = await self._acquire_pending(
            identity,
            size,
            protocol="websocket",
            traffic=traffic,
        )
        try:
            await sender(value)
        finally:
            await reservation.release()

    async def _acquire_bandwidth(
        self,
        identity: ConnectionIdentity,
        size: int,
        *,
        protocol: str,
        direction: str,
        traffic: _TrafficObservation | None,
    ) -> None:
        """按方向获取带宽配额并记录传输指标与背压耗时。"""
        started_at = time.monotonic()
        await self._bandwidth.acquire(
            identity,
            size,
            plane="data",
            direction=direction,
        )
        elapsed = max(0.0, time.monotonic() - started_at)
        self._metrics.bytes_transferred(
            host_id=identity.host_id,
            protocol=protocol,
            direction=direction,
            size=size,
        )
        if traffic is not None:
            traffic.add_bytes(direction=direction, size=size)
        if elapsed > 0:
            self._metrics.observe_backpressure(
                host_id=identity.host_id,
                protocol=protocol,
                seconds=elapsed,
            )
            if traffic is not None:
                traffic.add_backpressure(elapsed)

    async def _acquire_pending(
        self,
        identity: ConnectionIdentity,
        size: int,
        *,
        protocol: str,
        traffic: _TrafficObservation | None,
    ) -> _ObservedPendingReservation:
        """获取待写队列预留（带指标观测与背压记录），返回可释放的预留对象。"""
        self._metrics.pending_changed(
            host_id=identity.host_id,
            protocol=protocol,
            pending_bytes_delta=0,
            queue_depth_delta=1,
        )
        started_at = time.monotonic()
        try:
            reservation = await self._pending.acquire(
                identity,
                size,
                plane="data",
            )
        finally:
            self._metrics.pending_changed(
                host_id=identity.host_id,
                protocol=protocol,
                pending_bytes_delta=0,
                queue_depth_delta=-1,
            )
        elapsed = max(0.0, time.monotonic() - started_at)
        if elapsed > 0:
            self._metrics.observe_backpressure(
                host_id=identity.host_id,
                protocol=protocol,
                seconds=elapsed,
            )
            if traffic is not None:
                traffic.add_backpressure(elapsed)
        self._metrics.pending_changed(
            host_id=identity.host_id,
            protocol=protocol,
            pending_bytes_delta=size,
            queue_depth_delta=0,
        )
        return _ObservedPendingReservation(
            reservation,
            metrics=self._metrics,
            host_id=identity.host_id,
            protocol=protocol,
            size=size,
        )
