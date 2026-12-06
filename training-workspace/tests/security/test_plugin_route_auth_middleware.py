from __future__ import annotations


def test_public_plugin_route_lazily_recovers_matching_allow_any_callback(monkeypatch):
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
