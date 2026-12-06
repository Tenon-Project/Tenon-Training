from __future__ import annotations

from types import SimpleNamespace

from src.plugin_sdk.runtime import bind_context
from src.plugin_sdk.testing import FakeHost


class _PluginService:
    pass


class _Client:
    def __init__(self):
        self.project_calls = 0

    def list_projects(self, *, page: int, page_size: int):
        self.project_calls += 1
        return SimpleNamespace(
            items=(SimpleNamespace(id=9, name="Road signs", updated_date="2026-07-14", subset=""),),
            count=1,
            next_page=None,
        )


def test_catalog_cache_uses_declared_namespace_and_recovers_by_refetch(monkeypatch):
    from backend.dtos import ActorContext, CvatConnectionConfig
    from backend.services import catalog

    host = FakeHost(plugin_id="training-cvat").declare_cache_namespace(
        "catalog_page",
        operations=("get", "set"),
        key_fields=(
            ("kind", "enum"), ("project_id", "str"), ("connection_id", "str"),
            ("resource_id", "int"), ("page", "int"), ("page_size", "int"),
        ),
        enum_values={"kind": ("projects", "tasks")},
        default_ttl_seconds=60,
        max_ttl_seconds=60,
        max_value_bytes=524288,
        recovery="refetch_from_cvat",
    )
    config = CvatConnectionConfig(
        id="connection-a",
        project_id="project-a",
        base_url="https://cvat.example",
        token_secret_ref="plugin-secret://training-cvat/project-a/connection-a",
    )
    client = _Client()
    monkeypatch.setattr(catalog, "get_connection_config", lambda _actor, **_kwargs: config)

    with bind_context(host.context()):
        first = catalog.list_projects(
            ActorContext(user_id=7),
            project_id="project-a",
            connection_id="connection-a",
            page=1,
            page_size=20,
            plugin_service=_PluginService(),
            client_factory=lambda _config: client,
        )
        second = catalog.list_projects(
            ActorContext(user_id=7),
            project_id="project-a",
            connection_id="connection-a",
            page=1,
            page_size=20,
            plugin_service=_PluginService(),
            client_factory=lambda _config: client,
        )

    assert first == second
    assert client.project_calls == 1
