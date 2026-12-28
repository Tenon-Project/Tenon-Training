"""工作区 IDE（code-server）的对外访问端点计算。

按子域名或基础路径两种 URL 风格，把插件配置与可信反向代理注入的头合成为
一致的对外 origin、主机与路径前缀，并与插件设置做交叉核对以防配置漂移。
"""
from __future__ import annotations

import ipaddress
import re
import uuid
from collections.abc import Mapping
from urllib.parse import urlsplit

from .external_url import is_https_or_loopback_http


# 可信反向代理注入的校验标记头，值为 "1" 表示该批头已由代理核实。
TRUSTED_INGRESS_VERIFIED_HEADER = "X-Sm-Trusted-Ingress-Verified"


# 插件设置键：对外 origin、URL 风格与基础路径。
WORKSPACE_PUBLIC_ORIGIN_SETTING_KEY = "workspace_public_origin"
WORKSPACE_PUBLIC_URL_STYLE_SETTING_KEY = "workspace_public_url_style"
WORKSPACE_PUBLIC_BASE_PATH_SETTING_KEY = "workspace_public_base_path"

# 支持的两种 URL 风格：子域名与基础路径。
WORKSPACE_PUBLIC_URL_STYLE_SUBDOMAIN = "subdomain"
WORKSPACE_PUBLIC_URL_STYLE_BASE_PATH = "base_path"
WORKSPACE_PUBLIC_URL_STYLE_VALUES = frozenset(
    {
        WORKSPACE_PUBLIC_URL_STYLE_SUBDOMAIN,
        WORKSPACE_PUBLIC_URL_STYLE_BASE_PATH,
    }
)
WORKSPACE_PUBLIC_URL_STYLE_PATTERN = (
    f"{WORKSPACE_PUBLIC_URL_STYLE_SUBDOMAIN}|"
    f"{WORKSPACE_PUBLIC_URL_STYLE_BASE_PATH}"
)
# 默认值与路由片段、可信代理注入的配置头名称。
DEFAULT_WORKSPACE_PUBLIC_ORIGIN = "https://workspaces.example.test"
DEFAULT_WORKSPACE_PUBLIC_BASE_PATH = "/panel/plugins/training"
WORKSPACE_HOST_PREFIX = "ws-"
WORKSPACE_ROUTE_WORKSPACES_SEGMENT = "workspaces"
WORKSPACE_ROUTE_CODE_SERVER_SEGMENT = "code-server"
WORKSPACE_INGRESS_ORIGIN_HEADER = "X-Runtime-Ingress-Workspace-Origin"
WORKSPACE_INGRESS_URL_STYLE_HEADER = "X-Runtime-Ingress-Workspace-Url-Style"
WORKSPACE_INGRESS_BASE_PATH_HEADER = "X-Runtime-Ingress-Workspace-Base-Path"

_HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def _canonical_workspace_id(value: str) -> str:
    """校验工作区标识是规范小写 UUID 形式。

    Args:
        value: 待校验的工作区标识。

    Returns:
        规范形式的 UUID 字符串。

    Raises:
        ValueError: 值不是 UUID 或未采用规范形式时抛出。
    """
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError) as error:
        raise ValueError("workspace_id must be a UUID") from error
    normalized = str(parsed)
    if normalized != value:
        raise ValueError("workspace_id must use canonical UUID form")
    return normalized


def _canonical_project_id(value: str) -> str:
    """校验项目标识是规范小写 UUID 形式。

    Args:
        value: 待校验的项目标识。

    Returns:
        规范形式的 UUID 字符串。

    Raises:
        ValueError: 值不是 UUID 或未采用规范形式时抛出。
    """
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError) as error:
        raise ValueError("project_id must be a UUID") from error
    normalized = str(parsed)
    if normalized != value:
        raise ValueError("project_id must use canonical UUID form")
    return normalized


def _normalized_host(value: str) -> str:
    """去掉结尾点并转小写，得到规范主机名。"""
    host = value.rstrip(".").lower()
    if not host:
        raise ValueError("workspace public host is invalid")
    return host


def _subdomain_base_host(value: str) -> str:
    """校验并返回可承载工作区子域名的基址主机名。

    Args:
        value: 待校验的主机名。

    Returns:
        规范化的基址主机名。

    Raises:
        ValueError: 主机名过长、是 IP 字面量或某级标签不合法时抛出。
    """
    host = _normalized_host(value)
    if len(host) > 253:
        raise ValueError("workspace public host is invalid")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("workspace public host must support subdomains")
    labels = host.split(".")
    if not all(_HOST_LABEL.fullmatch(label) for label in labels):
        raise ValueError("workspace public host is invalid")
    return host


class WorkspaceIdePublicEndpoint:
    """已校验的工作区 IDE 对外端点，按配置风格派生 origin、主机与路径。"""

    def __init__(
        self,
        public_origin: str,
        *,
        url_style: str = WORKSPACE_PUBLIC_URL_STYLE_SUBDOMAIN,
        base_path: str = DEFAULT_WORKSPACE_PUBLIC_BASE_PATH,
    ) -> None:
        """校验并固化对外 origin、URL 风格与基础路径。

        Args:
            public_origin: 对外访问基址，必须是 HTTPS 源或回环 HTTP 源。
            url_style: URL 风格，取 subdomain 或 base_path。
            base_path: 基础路径风格下的路由前缀，须以 / 开头且不含穿越片段。

        Raises:
            ValueError: URL 风格、origin、主机、端口或基础路径不合法时抛出。
        """
        if url_style not in WORKSPACE_PUBLIC_URL_STYLE_VALUES:
            raise ValueError("workspace public URL style is invalid")
        parsed = urlsplit(public_origin)
        if (
            not is_https_or_loopback_http(parsed)
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "workspace public origin must be an HTTPS origin or a loopback HTTP origin"
            )
        if parsed.hostname is None:
            raise ValueError("workspace public origin host is invalid")
        try:
            port = parsed.port
        except ValueError as error:
            raise ValueError("workspace public origin port is invalid") from error
        host = _normalized_host(parsed.hostname)
        subdomain_base_host = (
            _subdomain_base_host(parsed.hostname)
            if url_style == WORKSPACE_PUBLIC_URL_STYLE_SUBDOMAIN
            else ""
        )
        path = str(base_path or "").strip()
        if not path.startswith("/") or path == "/" or path.endswith("/"):
            raise ValueError("workspace public base path is invalid")
        path_parts = path.lstrip("/").split("/")
        if "//" in path or any(part in {"", ".", ".."} for part in path_parts):
            raise ValueError("workspace public base path is invalid")
        if not re.fullmatch(r"/[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)*", path):
            raise ValueError("workspace public base path is invalid")

        self.public_origin = public_origin
        self.url_style = url_style
        self.base_path = base_path
        self._scheme = parsed.scheme
        self._host = host
        self._subdomain_base_host = subdomain_base_host
        self._port = port
        netloc_host = f"[{host}]" if ":" in host else host
        self._netloc = netloc_host if port is None else f"{netloc_host}:{port}"
        self._origin = f"{parsed.scheme}://{self._netloc}"
        self._base_path = path

    @property
    def origin(self) -> str:
        """返回对外访问的 origin（含协议、主机与显式端口）。"""
        return self._origin

    def origin_for(self, workspace_id: str) -> str:
        """返回某工作区的对外 origin。

        子域名风格下返回该工作区专属主机，基础路径风格下返回共享 origin。

        Args:
            workspace_id: 工作区标识。

        Returns:
            对应的对外 origin 字符串。

        Raises:
            ValueError: 工作区标识不是规范 UUID 时抛出。
        """
        if self.url_style == WORKSPACE_PUBLIC_URL_STYLE_BASE_PATH:
            _canonical_workspace_id(workspace_id)
            return self._origin
        return f"{self._scheme}://{self.host_for(workspace_id)}"

    def host_for(self, workspace_id: str) -> str:
        """返回某工作区对应的主机名（含显式端口）。

        Args:
            workspace_id: 工作区标识。

        Returns:
            子域名风格返回 ws-<去横线 UUID>.<基址主机>，否则返回共享主机。

        Raises:
            ValueError: 工作区标识不是规范 UUID 时抛出。
        """
        workspace = _canonical_workspace_id(workspace_id)
        if self.url_style == WORKSPACE_PUBLIC_URL_STYLE_BASE_PATH:
            return self._netloc
        host = (
            f"{WORKSPACE_HOST_PREFIX}{workspace.replace('-', '')}."
            f"{self._subdomain_base_host}"
        )
        return host if self._port is None else f"{host}:{self._port}"

    def _path_prefix(self, *, project_id: str, workspace_id: str) -> str:
        """拼出基础路径风格下的 IDE 路由前缀。"""
        project = _canonical_project_id(project_id)
        workspace = _canonical_workspace_id(workspace_id)
        return (
            f"{self._base_path}/{project}/{WORKSPACE_ROUTE_WORKSPACES_SEGMENT}/"
            f"{workspace}/{WORKSPACE_ROUTE_CODE_SERVER_SEGMENT}"
        )

    def ide_url_for(self, workspace_id: str, *, project_id: str | None = None) -> str:
        """返回某工作区 IDE 的完整访问 URL。

        Args:
            workspace_id: 工作区标识。
            project_id: 项目标识；基础路径风格下必填。

        Returns:
            IDE 入口 URL。

        Raises:
            ValueError: 标识不是规范 UUID 时抛出。
        """
        workspace = _canonical_workspace_id(workspace_id)
        if self.url_style == WORKSPACE_PUBLIC_URL_STYLE_SUBDOMAIN:
            return f"{self.origin_for(workspace)}/"
        return f"{self._origin}{self._path_prefix(project_id=project_id, workspace_id=workspace)}"

    def session_exchange_url_for(
        self, workspace_id: str, *, project_id: str | None = None
    ) -> str:
        """返回某工作区 IDE 的会话交换端点 URL。

        Args:
            workspace_id: 工作区标识。
            project_id: 项目标识；基础路径风格下必填。

        Returns:
            以 /_session 结尾的会话交换 URL。

        Raises:
            ValueError: 标识不是规范 UUID 时抛出。
        """
        workspace = _canonical_workspace_id(workspace_id)
        if self.url_style == WORKSPACE_PUBLIC_URL_STYLE_SUBDOMAIN:
            return f"{self.origin_for(workspace)}/_session"
        return (
            f"{self._origin}{self._path_prefix(project_id=project_id, workspace_id=workspace)}"
            "/_session"
        )


def workspace_ide_public_endpoint(
    plugin,
    *,
    ingress_headers: Mapping[str, str] | None = None,
    require_trusted_ingress: bool = False,
) -> WorkspaceIdePublicEndpoint:
    """从插件设置构造端点，并在提供代理头时做一致性核对。

    Args:
        plugin: 插件宿主对象，提供设置读取能力。
        ingress_headers: 可信反向代理注入的配置头；为 None 表示未提供。
        require_trusted_ingress: 为 True 时强制要求代理已核实标记头，
            且缺失或不完整的配置一律拒绝。

    Returns:
        校验后的工作区 IDE 对外端点对象。

    Raises:
        ValueError: 缺少必需的代理配置头、代理未标记已核实、头集合不完整，
            或代理配置与插件设置不一致时抛出。
    """
    public_origin = str(
        plugin.get_setting(
            WORKSPACE_PUBLIC_ORIGIN_SETTING_KEY,
            DEFAULT_WORKSPACE_PUBLIC_ORIGIN,
        )
        or DEFAULT_WORKSPACE_PUBLIC_ORIGIN
    )
    url_style = str(
        plugin.get_setting(
            WORKSPACE_PUBLIC_URL_STYLE_SETTING_KEY,
            WORKSPACE_PUBLIC_URL_STYLE_SUBDOMAIN,
        )
        or WORKSPACE_PUBLIC_URL_STYLE_SUBDOMAIN
    )
    base_path = str(
        plugin.get_setting(
            WORKSPACE_PUBLIC_BASE_PATH_SETTING_KEY,
            DEFAULT_WORKSPACE_PUBLIC_BASE_PATH,
        )
        or DEFAULT_WORKSPACE_PUBLIC_BASE_PATH
    )
    endpoint = WorkspaceIdePublicEndpoint(
        public_origin,
        url_style=url_style,
        base_path=base_path,
    )
    if ingress_headers is None:
        if require_trusted_ingress:
            raise ValueError("workspace ingress configuration headers are missing")
        return endpoint
    if require_trusted_ingress and (
        ingress_headers.get(TRUSTED_INGRESS_VERIFIED_HEADER, "") != "1"
    ):
        raise ValueError("workspace ingress is not verified by the trusted proxy")
    ingress_values = (
        str(ingress_headers.get(WORKSPACE_INGRESS_ORIGIN_HEADER, "")).strip(),
        str(ingress_headers.get(WORKSPACE_INGRESS_URL_STYLE_HEADER, "")).strip(),
        str(ingress_headers.get(WORKSPACE_INGRESS_BASE_PATH_HEADER, "")).strip(),
    )
    if not any(ingress_values):
        if require_trusted_ingress:
            raise ValueError("workspace ingress configuration headers are missing")
        return endpoint
    if not all(ingress_values):
        raise ValueError("workspace ingress configuration headers are incomplete")
    ingress_endpoint = WorkspaceIdePublicEndpoint(
        ingress_values[0],
        url_style=ingress_values[1],
        base_path=ingress_values[2],
    )
    if (
        endpoint.origin != ingress_endpoint.origin
        or endpoint.url_style != ingress_endpoint.url_style
        or endpoint.base_path != ingress_endpoint.base_path
    ):
        raise ValueError(
            "workspace public endpoint must match the trusted ingress configuration"
        )
    return endpoint


__all__ = [
    "DEFAULT_WORKSPACE_PUBLIC_BASE_PATH",
    "DEFAULT_WORKSPACE_PUBLIC_ORIGIN",
    "WORKSPACE_PUBLIC_BASE_PATH_SETTING_KEY",
    "WORKSPACE_PUBLIC_ORIGIN_SETTING_KEY",
    "WORKSPACE_PUBLIC_URL_STYLE_BASE_PATH",
    "WORKSPACE_PUBLIC_URL_STYLE_PATTERN",
    "WORKSPACE_PUBLIC_URL_STYLE_SETTING_KEY",
    "WORKSPACE_PUBLIC_URL_STYLE_SUBDOMAIN",
    "WORKSPACE_INGRESS_BASE_PATH_HEADER",
    "WORKSPACE_INGRESS_ORIGIN_HEADER",
    "WORKSPACE_INGRESS_URL_STYLE_HEADER",
    "TRUSTED_INGRESS_VERIFIED_HEADER",
    "WORKSPACE_ROUTE_CODE_SERVER_SEGMENT",
    "WORKSPACE_ROUTE_WORKSPACES_SEGMENT",
    "WorkspaceIdePublicEndpoint",
    "workspace_ide_public_endpoint",
]
