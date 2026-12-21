from __future__ import annotations

import ipaddress
import re
import uuid
from dataclasses import dataclass
from urllib.parse import urlsplit


_HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_WORKSPACE_HOST_PREFIX = "ws-"
_URL_STYLES = frozenset({"subdomain", "base_path"})
_DEFAULT_BASE_PATH = "/panel/plugins/training"
_WORKSPACE_ROUTE_SEGMENT = "workspaces"
_CODE_SERVER_ROUTE_SEGMENT = "code-server"
_PUBLIC_ORIGIN_PORTS = frozenset({80, 443, 18443})


def _is_loopback_hostname(hostname: str) -> bool:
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
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError) as error:
        raise ValueError(f"{field} must be a UUID") from error
    normalized = str(parsed)
    if normalized != value:
        raise ValueError(f"{field} must use canonical UUID form")
    return normalized


def _canonical_workspace_id(value: str) -> str:
    return _canonical_uuid(value, field="workspace_id")


def _canonical_project_id(value: str) -> str:
    return _canonical_uuid(value, field="project_id")


def _normalized_hostname(value: str) -> str:
    normalized = value.rstrip(".").lower()
    if not normalized or len(normalized) > 253:
        raise ValueError("workspace public hostname is invalid")
    return normalized


def _hostname(value: str) -> str:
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

    base_origin: str
    url_style: str = "subdomain"
    base_path: str = _DEFAULT_BASE_PATH

    def __post_init__(self) -> None:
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
        if port is not None and port not in _PUBLIC_ORIGIN_PORTS:
            raise ValueError("workspace public origin must not expose an arbitrary port")
        _validated_base_path(self.base_path)

    def _origin_parts(self) -> tuple[str, str, int | None, str]:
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
        return self._origin_parts()[3]

    @property
    def hostname(self) -> str:
        return self._origin_parts()[1]

    @property
    def style(self) -> str:
        return self.url_style

    @property
    def base_path_value(self) -> str:
        return _validated_base_path(self.base_path)

    def host_for(self, workspace_id: str) -> str:
        workspace = _canonical_workspace_id(workspace_id)
        if self.url_style == "base_path":
            _scheme, _hostname_value, _port, origin = self._origin_parts()
            return origin.split("://", 1)[1]
        _scheme, hostname, port, _origin = self._origin_parts()
        host = f"{_WORKSPACE_HOST_PREFIX}{workspace.replace('-', '')}.{hostname}"
        return host if port is None else f"{host}:{port}"

    def origin_for(self, workspace_id: str) -> str:
        if self.url_style == "base_path":
            _canonical_workspace_id(workspace_id)
            return self.origin
        return f"{self._origin_parts()[0]}://{self.host_for(workspace_id)}"

    def _route_prefix(self, project_id: str, workspace_id: str) -> str:
        project = _canonical_project_id(project_id)
        workspace = _canonical_workspace_id(workspace_id)
        return (
            f"{self.base_path_value}/{project}/{_WORKSPACE_ROUTE_SEGMENT}/"
            f"{workspace}/{_CODE_SERVER_ROUTE_SEGMENT}"
        )

    def ide_path_for(self, workspace_id: str, *, project_id: str | None = None) -> str:
        workspace = _canonical_workspace_id(workspace_id)
        if self.url_style == "subdomain":
            return "/"
        if project_id is None:
            raise ValueError("project_id is required for base_path Workspace URLs")
        return self._route_prefix(project_id, workspace)

    def ide_redirect_path_for(
        self, workspace_id: str, *, project_id: str | None = None
    ) -> str:
        """Return the slash-terminated browser entry path for code-server."""
        path = self.ide_path_for(workspace_id, project_id=project_id)
        return path if path == "/" else f"{path}/"

    def session_path_for(
        self, workspace_id: str, *, project_id: str | None = None
    ) -> str:
        workspace = _canonical_workspace_id(workspace_id)
        if self.url_style == "subdomain":
            return "/_session"
        if project_id is None:
            raise ValueError("project_id is required for base_path Workspace URLs")
        return f"{self._route_prefix(project_id, workspace)}/_session"

    def ide_url_for(self, workspace_id: str, *, project_id: str | None = None) -> str:
        return f"{self.origin_for(workspace_id)}{self.ide_path_for(workspace_id, project_id=project_id)}"

    def session_exchange_url_for(
        self, workspace_id: str, *, project_id: str | None = None
    ) -> str:
        return f"{self.origin_for(workspace_id)}{self.session_path_for(workspace_id, project_id=project_id)}"

    def cookie_path_for(
        self, workspace_id: str, *, project_id: str | None = None
    ) -> str:
        if self.url_style == "subdomain":
            _canonical_workspace_id(workspace_id)
            return "/"
        if project_id is None:
            raise ValueError("project_id is required for base_path Workspace cookies")
        return self._route_prefix(project_id, workspace_id)

    def _path_segments(self, path: str) -> list[str]:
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
        if self.url_style == "subdomain":
            return self.workspace_id_for_host(host)
        return _canonical_workspace_id(self._path_segments(path)[2])

    def project_id_for_request(self, host: str, path: str) -> str:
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
        return path == self.session_path_for(workspace_id, project_id=project_id)

    def upstream_path(
        self,
        path: str,
        workspace_id: str,
        *,
        project_id: str | None = None,
    ) -> str:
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
