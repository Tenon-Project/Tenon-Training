from __future__ import annotations
from src.tests.plugin_modules import REPOSITORY_ROOT

from pathlib import Path


ROOT = REPOSITORY_ROOT
CONFIG = ROOT / "deploy/nginx/default.conf"


def _panel_server() -> str:
    text = CONFIG.read_text(encoding="utf-8")
    start = text.index("server {\n", text.index("upstream gitea_backend"))
    end = text.index("\n}\n\n#", start)
    return text[start:end + 2]


def test_only_exact_workspace_code_server_routes_bypass_the_panel_spa():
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
