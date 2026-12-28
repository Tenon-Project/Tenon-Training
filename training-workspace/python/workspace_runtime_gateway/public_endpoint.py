"""从面板基址严格派生 Workspace 对外数据面地址：子域名或项目基路径两种风格。

派生逻辑同时用于生成地址与反向校验入站请求，确保 Gateway 只会承认由本对象按同一
规则算出的 host 与 path，避免通过伪造 Host、改写路径段借用他人 Workspace。
"""
from __future__ import annotations

import ipaddress
import re
import uuid
from dataclasses import dataclass
from urllib.parse import urlsplit


# 单个域名标签的合法词形，以及工作区子域名的固定前缀。
_HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_WORKSPACE_HOST_PREFIX = "ws-"
# 支持的 URL 风格与基路径默认值。
_URL_STYLES = frozenset({"subdomain", "base_path"})
_DEFAULT_BASE_PATH = "/panel/plugins/training"
# 基路径风格下工作区路由的固定段名，Gateway 依此定位项目与工作区标识。
_WORKSPACE_ROUTE_SEGMENT = "workspaces"
_CODE_SERVER_ROUTE_SEGMENT = "code-server"


def _is_loopback_hostname(hostname: str) -> bool:
    """判断主机名是否指向回环地址，用于放行本机 HTTP 明文入口。

    Args:
        hostname: 待判断的主机名或 IP 字面量。

    Returns:
        是回环地址时返回 True。
    """
    normalized = hostname.rstrip(".").lower()
    if normalized in {"localhost", "localhost.localdomain"} or normalized.endswith(
        ".localhost"
    ):
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def _canonical_uuid(value: str, *, field: str) -> str:
    """校验 UUID 是规范写法并返回归一化结果。

    Args:
        value: 待校验的 UUID 字符串。
        field: 用于错误消息的字段名。

    Returns:
        规范写法的 UUID 字符串。

    Raises:
        ValueError: 无法解析为 UUID，或书写不是规范形式。
    """
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError) as error:
        raise ValueError(f"{field} must be a UUID") from error
    normalized = str(parsed)
    if normalized != value:
        raise ValueError(f"{field} must use canonical UUID form")
    return normalized


def _canonical_workspace_id(value: str) -> str:
    """校验工作区 ID 是规范 UUID。

    Args:
        value: 待校验的工作区 ID。

    Returns:
        规范写法的工作区 ID。

    Raises:
        ValueError: 取值不是规范 UUID。
    """
    return _canonical_uuid(value, field="workspace_id")


def _canonical_project_id(value: str) -> str:
    """校验项目 ID 是规范 UUID。

    Args:
        value: 待校验的项目 ID。

    Returns:
        规范写法的项目 ID。

    Raises:
        ValueError: 取值不是规范 UUID。
    """
    return _canonical_uuid(value, field="project_id")


def _normalized_hostname(value: str) -> str:
    """归一化主机名为小写并去掉末尾根点，同时限制总长度。

    Args:
        value: 原始主机名。

    Returns:
        归一化后的主机名。

    Raises:
        ValueError: 主机名为空或超过 253 字符。
    """
    normalized = value.rstrip(".").lower()
    if not normalized or len(normalized) > 253:
        raise ValueError("workspace public hostname is invalid")
    return normalized


def _hostname(value: str) -> str:
    """校验主机名可承载子域名，即不是 IP 字面量且每个标签词形合法。

    Args:
        value: 原始主机名。

    Returns:
        归一化后的主机名。

    Raises:
        ValueError: 取值是 IP 字面量、标签词形非法或长度越界。
    """
    normalized = _normalized_hostname(value)
    try:
        ipaddress.ip_address(normalized)
    except ValueError:
        pass
    else:
        raise ValueError("workspace public hostname must support subdomains")
    labels = normalized.split(".")
    if not all(_HOST_LABEL.fullmatch(label) for label in labels):
        raise ValueError("workspace public hostname is invalid")
    return normalized


def _validated_base_path(value: object) -> str:
    """校验基路径是安全的多段路径，拒绝穿越段、重复斜杠与超长取值。

    Args:
        value: 原始基路径，允许为 None。

    Returns:
        去除首尾空白后的基路径。

    Raises:
        ValueError: 路径不以斜杠开头、为空段、含点号穿越段、词形非法或超过 240 字符。
    """
    path = str(value or "").strip()
    if (
        not path.startswith("/")
        or path == "/"
        or path.endswith("/")
        or "//" in path
        or any(part in {"", ".", ".."} for part in path.lstrip("/").split("/"))
        or not re.fullmatch(r"/[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)*", path)
        or len(path) > 240
    ):
        raise ValueError("workspace base path is invalid")
    return path


@dataclass(frozen=True)
class WorkspacePublicEndpoint:
    """严格派生 Workspace 的子域名或项目路径数据面地址。

    路径风格的项目段只是插件拥有的路由命名空间；Gateway 会把它与一次性
    Ticket 中的通用 ``route_namespace`` 绑定，不能靠修改 URL 借用另一项目的
    Workspace。
    """

    # 面板对外基址，须是 HTTPS 源或回环 HTTP 源。
    base_origin: str
    # URL 风格，subdomain 或 base_path。
    url_style: str = "subdomain"
    # base_path 风格下的基路径前缀。
    base_path: str = _DEFAULT_BASE_PATH

    def __post_init__(self) -> None:
        """校验 URL 风格、基址源与端口，并复用基路径校验规则。

        Raises:
            ValueError: 风格不在词表内、源不合规、HTTP 源不是回环地址、端口非法
                或基路径不合规。
        """
        if self.url_style not in _URL_STYLES:
            raise ValueError("workspace URL style is invalid")
        parsed = urlsplit(self.base_origin)
        if (
            parsed.scheme not in {"https", "http"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "workspace public origin must be an HTTPS origin or a loopback HTTP origin"
            )
        hostname = (
            _hostname(parsed.hostname)
            if self.url_style == "subdomain"
            else _normalized_hostname(parsed.hostname)
        )
        if parsed.scheme == "http" and not _is_loopback_hostname(hostname):
            raise ValueError(
                "workspace public origin must be an HTTPS origin or a loopback HTTP origin"
            )
        try:
            port = parsed.port
        except ValueError as error:
            raise ValueError("workspace public origin port is invalid") from error
        _validated_base_path(self.base_path)

    def _origin_parts(self) -> tuple[str, str, int | None, str]:
        """解析基址并返回协议、主机名、端口与完整 origin 四元组。

        Returns:
            协议、主机名、端口与 origin 组成的元组；IPv6 主机名会加方括号。
        """
        parsed = urlsplit(self.base_origin)
        hostname = (
            _hostname(parsed.hostname or "")
            if self.url_style == "subdomain"
            else _normalized_hostname(parsed.hostname or "")
        )
        port = parsed.port
        netloc_host = f"[{hostname}]" if ":" in hostname else hostname
        netloc = netloc_host if port is None else f"{netloc_host}:{port}"
        return parsed.scheme, hostname, port, f"{parsed.scheme}://{netloc}"

    @property
    def origin(self) -> str:
        """面板基址对应的完整 origin。"""
        return self._origin_parts()[3]

    @property
    def hostname(self) -> str:
        """面板基址的主机名。"""
        return self._origin_parts()[1]

    @property
    def style(self) -> str:
        """当前 URL 风格。"""
        return self.url_style

    @property
    def base_path_value(self) -> str:
        """经校验后的基路径。

        Raises:
            ValueError: 基路径不合规。
        """
        return _validated_base_path(self.base_path)

    def host_for(self, workspace_id: str) -> str:
        """派生指定工作区对外服务使用的 Host 头取值。

        子域名风格返回 ws-<去连字符 UUID>.<面板主机名>，基路径风格返回基址的
        netloc（工作区身份由路径承载）。

        Args:
            workspace_id: 工作区 ID，须为规范 UUID。

        Returns:
            可用于请求或比对的工作区 Host 取值，含端口时带端口。

        Raises:
            ValueError: 工作区 ID 不是规范 UUID。
        """
        workspace = _canonical_workspace_id(workspace_id)
        if self.url_style == "base_path":
            _scheme, _hostname_value, _port, origin = self._origin_parts()
            return origin.split("://", 1)[1]
        _scheme, hostname, port, _origin = self._origin_parts()
        host = f"{_WORKSPACE_HOST_PREFIX}{workspace.replace('-', '')}.{hostname}"
        return host if port is None else f"{host}:{port}"

    def origin_for(self, workspace_id: str) -> str:
        """派生指定工作区对外服务的完整 origin。

        Args:
            workspace_id: 工作区 ID，须为规范 UUID。

        Returns:
            子域名风格返回带工作区子域的 origin，基路径风格返回面板 origin。

        Raises:
            ValueError: 工作区 ID 不是规范 UUID。
        """
        if self.url_style == "base_path":
            _canonical_workspace_id(workspace_id)
            return self.origin
        return f"{self._origin_parts()[0]}://{self.host_for(workspace_id)}"

    def _route_prefix(self, project_id: str, workspace_id: str) -> str:
        """拼出基路径风格下工作区 IDE 的路由前缀。

        Args:
            project_id: 项目 ID，须为规范 UUID。
            workspace_id: 工作区 ID，须为规范 UUID。

        Returns:
            形如 <基路径>/<项目>/workspaces/<工作区>/code-server 的前缀。

        Raises:
            ValueError: 项目或工作区 ID 不是规范 UUID。
        """
        project = _canonical_project_id(project_id)
        workspace = _canonical_workspace_id(workspace_id)
        return (
            f"{self.base_path_value}/{project}/{_WORKSPACE_ROUTE_SEGMENT}/"
            f"{workspace}/{_CODE_SERVER_ROUTE_SEGMENT}"
        )

    def ide_path_for(self, workspace_id: str, *, project_id: str | None = None) -> str:
        """派生工作区 IDE 入口的路径部分。

        Args:
            workspace_id: 工作区 ID，须为规范 UUID。
            project_id: 项目 ID；基路径风格下必填。

        Returns:
            子域名风格返回 "/"，基路径风格返回路由前缀。

        Raises:
            ValueError: 工作区 ID 不合规，或基路径风格缺少项目 ID。
        """
        workspace = _canonical_workspace_id(workspace_id)
        if self.url_style == "subdomain":
            return "/"
        if project_id is None:
            raise ValueError("project_id is required for base_path Workspace URLs")
        return self._route_prefix(project_id, workspace)

    def ide_redirect_path_for(
        self, workspace_id: str, *, project_id: str | None = None
    ) -> str:
        """派生 code-server 浏览器入口的重定向路径，保证以斜杠结尾。

        Args:
            workspace_id: 工作区 ID，须为规范 UUID。
            project_id: 项目 ID；基路径风格下必填。

        Returns:
            以斜杠结尾的入口路径。

        Raises:
            ValueError: 工作区 ID 不合规，或基路径风格缺少项目 ID。
        """
        path = self.ide_path_for(workspace_id, project_id=project_id)
        return path if path == "/" else f"{path}/"

    def session_path_for(
        self, workspace_id: str, *, project_id: str | None = None
    ) -> str:
        """派生工作区会话票据交换端点的路径。

        Args:
            workspace_id: 工作区 ID，须为规范 UUID。
            project_id: 项目 ID；基路径风格下必填。

        Returns:
            子域名风格返回 "/_session"，基路径风格返回前缀下的 "/_session"。

        Raises:
            ValueError: 工作区 ID 不合规，或基路径风格缺少项目 ID。
        """
        workspace = _canonical_workspace_id(workspace_id)
        if self.url_style == "subdomain":
            return "/_session"
        if project_id is None:
            raise ValueError("project_id is required for base_path Workspace URLs")
        return f"{self._route_prefix(project_id, workspace)}/_session"

    def ide_url_for(self, workspace_id: str, *, project_id: str | None = None) -> str:
        """拼出工作区 IDE 入口的完整 URL。

        Args:
            workspace_id: 工作区 ID，须为规范 UUID。
            project_id: 项目 ID；基路径风格下必填。

        Returns:
            origin 与 IDE 路径拼接后的完整 URL。

        Raises:
            ValueError: 工作区 ID 不合规，或基路径风格缺少项目 ID。
        """
        return f"{self.origin_for(workspace_id)}{self.ide_path_for(workspace_id, project_id=project_id)}"

    def session_exchange_url_for(
        self, workspace_id: str, *, project_id: str | None = None
    ) -> str:
        """拼出工作区会话票据交换端点的完整 URL。

        Args:
            workspace_id: 工作区 ID，须为规范 UUID。
            project_id: 项目 ID；基路径风格下必填。

        Returns:
            origin 与会话路径拼接后的完整 URL。

        Raises:
            ValueError: 工作区 ID 不合规，或基路径风格缺少项目 ID。
        """
        return f"{self.origin_for(workspace_id)}{self.session_path_for(workspace_id, project_id=project_id)}"

    def cookie_path_for(
        self, workspace_id: str, *, project_id: str | None = None
    ) -> str:
        """派生工作区会话 Cookie 的作用路径，把 Cookie 限定在该项目路径下。

        Args:
            workspace_id: 工作区 ID，须为规范 UUID。
            project_id: 项目 ID；基路径风格下必填。

        Returns:
            Cookie 的 Path 取值。

        Raises:
            ValueError: 工作区 ID 不合规，或基路径风格缺少项目 ID。
        """
        if self.url_style == "subdomain":
            _canonical_workspace_id(workspace_id)
            return "/"
        if project_id is None:
            raise ValueError("project_id is required for base_path Workspace cookies")
        return self._route_prefix(project_id, workspace_id)

    def _path_segments(self, path: str) -> list[str]:
        """把基路径风格的工作区请求路径拆成段并校验项目与工作区标识。

        Args:
            path: 完整的请求路径，须以基路径开头。

        Returns:
            基路径之后的路径段列表，长度不少于 4。

        Raises:
            ValueError: 路径不是字符串、不以斜杠或基路径开头、段数不足、段序不符
                或项目/工作区标识不是规范 UUID。
        """
        if not isinstance(path, str) or not path.startswith("/"):
            raise ValueError("workspace request path is invalid")
        prefix = f"{self.base_path_value}/"
        if not path.startswith(prefix):
            raise ValueError("workspace request path is invalid")
        segments = path[len(prefix) :].split("/")
        if len(segments) < 4 or segments[1] != _WORKSPACE_ROUTE_SEGMENT:
            raise ValueError("workspace request path is invalid")
        _canonical_project_id(segments[0])
        _canonical_workspace_id(segments[2])
        if segments[3] != _CODE_SERVER_ROUTE_SEGMENT:
            raise ValueError("workspace request path is invalid")
        return segments

    def workspace_id_for_request(self, host: str, path: str) -> str:
        """从入站请求的 Host 与路径中反解工作区 ID。

        Args:
            host: 请求 Host 头取值。
            path: 请求路径。

        Returns:
            规范写法的工作区 ID。

        Raises:
            ValueError: URL 风格不支持该取法，或 Host/路径不合规。
        """
        if self.url_style == "subdomain":
            return self.workspace_id_for_host(host)
        return _canonical_workspace_id(self._path_segments(path)[2])

    def project_id_for_request(self, host: str, path: str) -> str:
        """从入站请求路径中反解项目 ID。

        Args:
            host: 请求 Host 头取值，子域名风格下不使用。
            path: 请求路径。

        Returns:
            规范写法的项目 ID。

        Raises:
            ValueError: URL 风格为子域名（不承载项目路径），或路径不合规。
        """
        if self.url_style == "subdomain":
            raise ValueError("workspace URL style does not use a project path")
        return _canonical_project_id(self._path_segments(path)[0])

    def is_session_path(
        self,
        path: str,
        workspace_id: str,
        *,
        project_id: str | None = None,
    ) -> bool:
        """判断请求路径是否恰为该工作区的会话票据交换端点。

        Args:
            path: 请求路径。
            workspace_id: 工作区 ID，须为规范 UUID。
            project_id: 项目 ID；基路径风格下必填。

        Returns:
            路径匹配时返回 True。

        Raises:
            ValueError: 工作区 ID 不合规，或基路径风格缺少项目 ID。
        """
        return path == self.session_path_for(workspace_id, project_id=project_id)

    def upstream_path(
        self,
        path: str,
        workspace_id: str,
        *,
        project_id: str | None = None,
    ) -> str:
        """剥掉基路径前缀，得到转发给上游 code-server 的路径。

        Args:
            path: 入站请求路径。
            workspace_id: 工作区 ID，须为规范 UUID。
            project_id: 项目 ID；基路径风格下必填。

        Returns:
            子域名风格原样返回；基路径风格返回剥去前缀后的路径，前缀本身归一为 "/"。

        Raises:
            ValueError: 工作区 ID 不合规、基路径风格缺少项目 ID，或路径不是前缀下的子路径。
        """
        workspace = _canonical_workspace_id(workspace_id)
        if self.url_style == "subdomain":
            return path
        if project_id is None:
            raise ValueError("project_id is required for base_path Workspace upstream paths")
        prefix = self._route_prefix(project_id, workspace)
        if path == prefix or path == f"{prefix}/":
            return "/"
        if not path.startswith(f"{prefix}/"):
            raise ValueError("workspace request path is invalid")
        return path[len(prefix) :] or "/"

    def workspace_id_for_host(self, value: str) -> str:
        """从子域名形式的 Host 反解工作区 ID，并回算 Host 做等值复核。

        Args:
            value: 请求 Host 头取值，可带端口。

        Returns:
            规范写法的工作区 ID。

        Raises:
            ValueError: URL 风格不是子域名，或 Host 含凭据、路径、查询串、片段、
                端口不匹配、后缀不符、前缀缺失、十六进制段非法或回算结果不等。
        """
        if self.url_style != "subdomain":
            raise ValueError("workspace URL style does not use a workspace host")
        if not isinstance(value, str) or not value or any(
            character.isspace() for character in value
        ):
            raise ValueError("workspace request host is invalid")
        parsed = urlsplit(f"//{value}")
        if (
            parsed.username is not None
            or parsed.password is not None
            or parsed.path
            or parsed.query
            or parsed.fragment
            or not parsed.hostname
        ):
            raise ValueError("workspace request host is invalid")
        try:
            port = parsed.port
        except ValueError as error:
            raise ValueError("workspace request host is invalid") from error
        configured_port = self._origin_parts()[2]
        if port != configured_port:
            raise ValueError("workspace request host is invalid")
        hostname = parsed.hostname.rstrip(".").lower()
        suffix = f".{self.hostname}"
        if not hostname.endswith(suffix):
            raise ValueError("workspace request host is invalid")
        label = hostname[: -len(suffix)]
        if not label.startswith(_WORKSPACE_HOST_PREFIX):
            raise ValueError("workspace request host is invalid")
        workspace_hex = label.removeprefix(_WORKSPACE_HOST_PREFIX)
        if not re.fullmatch(r"[0-9a-f]{32}", workspace_hex):
            raise ValueError("workspace request host is invalid")
        workspace = str(uuid.UUID(hex=workspace_hex))
        if self.host_for(workspace).lower() != value.rstrip(".").lower():
            raise ValueError("workspace request host is invalid")
        return workspace

    def validates_url_pair(
        self,
        *,
        project_id: str,
        workspace_id: str,
        session_exchange_url: object,
        ide_url: object,
    ) -> bool:
        """校验回传的会话交换 URL 与 IDE URL 是否与本对象派生结果完全一致。

        Args:
            project_id: 项目 ID。
            workspace_id: 工作区 ID。
            session_exchange_url: 待校验的会话交换 URL。
            ide_url: 待校验的 IDE 入口 URL。

        Returns:
            两个 URL 都精确匹配派生结果时返回 True，其余情况一律 False。
        """
        if not isinstance(session_exchange_url, str) or not isinstance(ide_url, str):
            return False
        try:
            project = _canonical_project_id(project_id)
            workspace = _canonical_workspace_id(workspace_id)
        except ValueError:
            return False
        return (
            session_exchange_url == self.session_exchange_url_for(workspace, project_id=project)
            and ide_url == self.ide_url_for(workspace, project_id=project)
        )


__all__ = ["WorkspacePublicEndpoint"]
