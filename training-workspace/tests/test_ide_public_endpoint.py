"""工作区 IDE 公网入口 URL 形态与可信入口配置校验的单元测试。"""
from __future__ import annotations

import pytest

from backend.services.ide_public_endpoint import (
    WORKSPACE_INGRESS_BASE_PATH_HEADER,
    WORKSPACE_INGRESS_ORIGIN_HEADER,
    WORKSPACE_INGRESS_URL_STYLE_HEADER,
    WorkspaceIdePublicEndpoint,
    workspace_ide_public_endpoint,
)


WORKSPACE_ID = "123e4567-e89b-12d3-a456-426614174001"
PROJECT_ID = "123e4567-e89b-12d3-a456-426614174002"


def test_public_endpoint_uses_one_exact_subdomain_per_workspace():
    """子域名风格下每个工作区映射到唯一精确主机与对应 URL。"""
    endpoint = WorkspaceIdePublicEndpoint("https://workspaces.example.com")

    assert endpoint.host_for(WORKSPACE_ID) == (
        "ws-123e4567e89b12d3a456426614174001.workspaces.example.com"
    )
    assert endpoint.origin_for(WORKSPACE_ID) == (
        "https://ws-123e4567e89b12d3a456426614174001.workspaces.example.com"
    )
    assert endpoint.session_exchange_url_for(WORKSPACE_ID, project_id=PROJECT_ID) == (
        "https://ws-123e4567e89b12d3a456426614174001.workspaces.example.com/_session"
    )
    assert endpoint.ide_url_for(WORKSPACE_ID, project_id=PROJECT_ID) == (
        "https://ws-123e4567e89b12d3a456426614174001.workspaces.example.com/"
    )


def test_public_endpoint_supports_panel_base_path_style():
    """基础路径风格下主机回退为面板域，URL 按项目与工作区路径拼接。"""
    endpoint = WorkspaceIdePublicEndpoint(
        "https://panel.example.com",
        url_style="base_path",
        base_path="/panel/plugins/training",
    )
    assert endpoint.host_for(WORKSPACE_ID) == "panel.example.com"
    assert endpoint.session_exchange_url_for(WORKSPACE_ID, project_id=PROJECT_ID) == (
        "https://panel.example.com/panel/plugins/training/"
        f"{PROJECT_ID}/workspaces/{WORKSPACE_ID}/code-server/_session"
    )
    assert endpoint.ide_url_for(WORKSPACE_ID, project_id=PROJECT_ID) == (
        "https://panel.example.com/panel/plugins/training/"
        f"{PROJECT_ID}/workspaces/{WORKSPACE_ID}/code-server"
    )


@pytest.mark.parametrize(
    ("origin", "expected_host"),
    [
        ("https://127.0.0.1", "127.0.0.1"),
        ("https://[::1]", "[::1]"),
        ("http://localhost", "localhost"),
    ],
)
def test_public_endpoint_base_path_style_accepts_non_subdomain_hosts(
    origin, expected_host
):
    """基础路径风格接受回环地址等非子域名主机。"""
    endpoint = WorkspaceIdePublicEndpoint(
        origin,
        url_style="base_path",
        base_path="/panel/plugins/training",
    )

    assert endpoint.host_for(WORKSPACE_ID) == expected_host


def test_plugin_endpoint_uses_declared_plugin_settings():
    """从插件声明的设置读取公网源、URL 风格与基础路径。"""
    class Plugin:
        @staticmethod
        def get_setting(key, default=None):
            values = {
                "workspace_public_origin": "https://panel.example.test",
                "workspace_public_url_style": "base_path",
                "workspace_public_base_path": "/workspace",
            }
            return values.get(key, default)

    endpoint = workspace_ide_public_endpoint(Plugin())

    assert endpoint.origin == "https://panel.example.test"
    assert endpoint.url_style == "base_path"
    assert endpoint.base_path == "/workspace"


def test_plugin_endpoint_requires_complete_matching_trusted_ingress_configuration():
    """可信入口要求头齐全、完整且与插件设置一致，否则 fail-closed。"""
    class Plugin:
        @staticmethod
        def get_setting(key, default=None):
            values = {
                "workspace_public_origin": "https://panel.example.test",
                "workspace_public_url_style": "base_path",
                "workspace_public_base_path": "/workspace",
            }
            return values.get(key, default)

    headers = {
        WORKSPACE_INGRESS_ORIGIN_HEADER: "https://panel.example.test",
        WORKSPACE_INGRESS_URL_STYLE_HEADER: "base_path",
        WORKSPACE_INGRESS_BASE_PATH_HEADER: "/workspace",
    }

    endpoint = workspace_ide_public_endpoint(Plugin(), ingress_headers=headers)

    assert endpoint.origin == "https://panel.example.test"
    with pytest.raises(ValueError, match="missing"):
        workspace_ide_public_endpoint(Plugin(), require_trusted_ingress=True)
    with pytest.raises(ValueError, match="incomplete"):
        workspace_ide_public_endpoint(
            Plugin(),
            ingress_headers={WORKSPACE_INGRESS_ORIGIN_HEADER: "https://panel.example.test"},
        )
    with pytest.raises(ValueError, match="must match"):
        workspace_ide_public_endpoint(
            Plugin(),
            ingress_headers={
                **headers,
                WORKSPACE_INGRESS_BASE_PATH_HEADER: "/different-workspace-path",
            },
        )


def test_public_endpoint_rejects_http_non_loopback_subdomain_origin():
    """非回环的 HTTP 子域名源被拒绝，避免明文公网入口。"""
    with pytest.raises(ValueError, match="loopback HTTP"):
        WorkspaceIdePublicEndpoint("http://workspaces.example.com")


def test_public_endpoint_rejects_loopback_http_listener_port():
    """回环 HTTP 监听端口被拒绝，公网源不能指向内部监听端口。"""
    with pytest.raises(ValueError, match="public origin"):
        WorkspaceIdePublicEndpoint("http://localhost:55312")


@pytest.mark.parametrize(
    "origin",
    ["https://workspaces.example.com:55312", "https://192.168.1.112:18443"],
)
def test_public_endpoint_accepts_https_origin_with_configured_port(origin):
    """HTTPS 源允许携带已配置端口。"""
    endpoint = WorkspaceIdePublicEndpoint(origin, url_style="base_path")
    assert endpoint.origin == origin
