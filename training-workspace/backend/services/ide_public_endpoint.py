from __future__ import annotations

import ipaddress
import re
import uuid
from collections.abc import Mapping
from urllib.parse import urlsplit

from .external_url import is_https_or_loopback_http


TRUSTED_INGRESS_VERIFIED_HEADER = "X-Sm-Trusted-Ingress-Verified"


WORKSPACE_PUBLIC_ORIGIN_SETTING_KEY = "workspace_public_origin"
WORKSPACE_PUBLIC_URL_STYLE_SETTING_KEY = "workspace_public_url_style"
WORKSPACE_PUBLIC_BASE_PATH_SETTING_KEY = "workspace_public_base_path"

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
DEFAULT_WORKSPACE_PUBLIC_ORIGIN = "https://workspaces.example.test"
DEFAULT_WORKSPACE_PUBLIC_BASE_PATH = "/panel/plugins/training"
WORKSPACE_HOST_PREFIX = "ws-"
WORKSPACE_ROUTE_WORKSPACES_SEGMENT = "workspaces"
WORKSPACE_ROUTE_CODE_SERVER_SEGMENT = "code-server"
PUBLIC_ORIGIN_PORTS = frozenset({80, 443, 18443})
WORKSPACE_INGRESS_ORIGIN_HEADER = "X-Runtime-Ingress-Workspace-Origin"
WORKSPACE_INGRESS_URL_STYLE_HEADER = "X-Runtime-Ingress-Workspace-Url-Style"
WORKSPACE_INGRESS_BASE_PATH_HEADER = "X-Runtime-Ingress-Workspace-Base-Path"

_HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def _canonical_workspace_id(value: str) -> str:
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError) as error:
        raise ValueError("workspace_id must be a UUID") from error
    normalized = str(parsed)
    if normalized != value:
        raise ValueError("workspace_id must use canonical UUID form")
    return normalized


def _canonical_project_id(value: str) -> str:
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError) as error:
        raise ValueError("project_id must be a UUID") from error
    normalized = str(parsed)
    if normalized != value:
        raise ValueError("project_id must use canonical UUID form")
    return normalized


def _normalized_host(value: str) -> str:
    host = value.rstrip(".").lower()
    if not host:
        raise ValueError("workspace public host is invalid")
    return host


def _subdomain_base_host(value: str) -> str:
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
    def __init__(
        self,
        public_origin: str,
        *,
        url_style: str = WORKSPACE_PUBLIC_URL_STYLE_SUBDOMAIN,
        base_path: str = DEFAULT_WORKSPACE_PUBLIC_BASE_PATH,
    ) -> None:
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
        if port is not None and port not in PUBLIC_ORIGIN_PORTS:
            raise ValueError("workspace public origin must not expose an arbitrary port")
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
        return self._origin

    def origin_for(self, workspace_id: str) -> str:
        if self.url_style == WORKSPACE_PUBLIC_URL_STYLE_BASE_PATH:
            _canonical_workspace_id(workspace_id)
            return self._origin
        return f"{self._scheme}://{self.host_for(workspace_id)}"

    def host_for(self, workspace_id: str) -> str:
        workspace = _canonical_workspace_id(workspace_id)
        if self.url_style == WORKSPACE_PUBLIC_URL_STYLE_BASE_PATH:
            return self._netloc
        host = (
            f"{WORKSPACE_HOST_PREFIX}{workspace.replace('-', '')}."
            f"{self._subdomain_base_host}"
        )
        return host if self._port is None else f"{host}:{self._port}"

    def _path_prefix(self, *, project_id: str, workspace_id: str) -> str:
        project = _canonical_project_id(project_id)
        workspace = _canonical_workspace_id(workspace_id)
        return (
            f"{self._base_path}/{project}/{WORKSPACE_ROUTE_WORKSPACES_SEGMENT}/"
            f"{workspace}/{WORKSPACE_ROUTE_CODE_SERVER_SEGMENT}"
        )

    def ide_url_for(self, workspace_id: str, *, project_id: str | None = None) -> str:
        workspace = _canonical_workspace_id(workspace_id)
        if self.url_style == WORKSPACE_PUBLIC_URL_STYLE_SUBDOMAIN:
            return f"{self.origin_for(workspace)}/"
        return f"{self._origin}{self._path_prefix(project_id=project_id, workspace_id=workspace)}"

    def session_exchange_url_for(
        self, workspace_id: str, *, project_id: str | None = None
    ) -> str:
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
