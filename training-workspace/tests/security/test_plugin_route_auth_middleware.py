"""校验插件公开路由的鉴权豁免判定：只按已声明的方法放行，且按需惰性恢复路由。

验证 allowAny 回调路由在匹配方法下被识别为公开路由并触发一次路由恢复，
而未声明的方法不会被豁免认证。
"""

from __future__ import annotations


def test_public_plugin_route_lazily_recovers_matching_allow_any_callback(monkeypatch):
    """验证匹配的 allowAny 回调被识别为公开路由，并恰好触发一次路由惰性恢复。"""
    from src.apps.plugin.api import plugin_api
    from src.middleware.AuthMiddleware import AuthMiddleware

    calls: list[tuple[str, str]] = []

    def recover(plugin_id: str, route_path: str):
        calls.append((plugin_id, route_path))
        return [{
            "path": "callbacks/runtime-event",
            "methods": ["POST"],
            "required_permission": "allowAny",
            "authentication": "user",
        }]

    monkeypatch.setattr(plugin_api, "_ensure_plugin_api_routes_registered", recover)

    path = (
        "/api/plugins/training-workspace/callbacks/runtime-event"
    )
    assert AuthMiddleware._is_public_plugin_route(path, "POST") is True
    assert calls == [(
        "training-workspace",
        "callbacks/runtime-event",
    )]


def test_public_plugin_route_does_not_bypass_auth_for_an_undeclared_method(monkeypatch):
    """验证未声明的方法不会因路径匹配而绕过认证。"""
    from src.apps.plugin.api import plugin_api
    from src.middleware.AuthMiddleware import AuthMiddleware

    monkeypatch.setattr(
        plugin_api,
        "_ensure_plugin_api_routes_registered",
        lambda _plugin_id, _route_path: [{
            "path": "callbacks/receive",
            "methods": ["POST"],
            "required_permission": "allowAny",
            "authentication": "user",
        }],
    )

    assert (
        AuthMiddleware._is_public_plugin_route(
            "/api/plugins/example/callbacks/receive",
            "GET",
        )
        is False
    )
