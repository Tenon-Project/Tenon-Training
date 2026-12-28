"""Nginx 工作区数据面路由契约测试。

校验面板配置只让精确的工作区 code-server 路由绕过 SPA，并把可信的工作区
入口配置以请求头形式透传给后端 API。
"""
from __future__ import annotations
from src.tests.plugin_modules import REPOSITORY_ROOT

from pathlib import Path


ROOT = REPOSITORY_ROOT
CONFIG = ROOT / "deploy/nginx/default.conf"


def _panel_server() -> str:
    """从 Nginx 默认配置中截取面板 server 块文本。"""
    text = CONFIG.read_text(encoding="utf-8")
    start = text.index("server {\n", text.index("upstream gitea_backend"))
    end = text.index("\n}\n\n#", start)
    return text[start:end + 2]


def test_only_exact_workspace_code_server_routes_bypass_the_panel_spa():
    """验证只有精确的工作区 code-server 路由绕过面板 SPA 并关闭请求缓冲。"""
    panel = _panel_server()
    workspace_regex = panel.index(
        'location ~ "^__WORKSPACE_RUNTIME_WORKSPACE_BASE_PATH__/[0-9a-f]{8}',
    )
    workspace_block = panel[
        workspace_regex:panel.index("\n\tlocation /ws/", workspace_regex)
    ]

    assert 'location ^~ "__WORKSPACE_RUNTIME_WORKSPACE_BASE_PATH__/"' not in panel
    assert "location ^~ /workspaces/" not in panel
    assert "/workspaces/[0-9a-f]{8}" in workspace_block
    assert "/code-server(?:/|$)" in workspace_block
    assert "proxy_pass http://workspace_runtime_gateway:8080;" in workspace_block
    assert "proxy_request_buffering off;" in workspace_block


def test_panel_api_proxies_the_trusted_workspace_ingress_configuration():
    """验证面板 API 代理透传可信的工作区入口来源、URL 风格与基址。"""
    panel = _panel_server()
    api_start = panel.index("\tlocation /api/ {")
    api_block = panel[api_start : panel.index("\n\t}", api_start) + 3]

    assert (
        'proxy_set_header X-Runtime-Ingress-Workspace-Origin '
        '"__WORKSPACE_RUNTIME_WORKSPACE_ORIGIN__";'
    ) in api_block
    assert (
        'proxy_set_header X-Runtime-Ingress-Workspace-Url-Style '
        '"__WORKSPACE_RUNTIME_WORKSPACE_URL_STYLE__";'
    ) in api_block
    assert (
        'proxy_set_header X-Runtime-Ingress-Workspace-Base-Path '
        '"__WORKSPACE_RUNTIME_WORKSPACE_BASE_PATH__";'
    ) in api_block
