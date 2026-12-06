from __future__ import annotations

import pytest

from backend.dtos import CvatPage, CvatResource
import training_cvat_test_factories as F


class _CatalogClient:
    def __init__(self):
        self.project_calls = 0
        self.task_calls = 0

    def list_projects(self, *, page, page_size):
        self.project_calls += 1
        return CvatPage((CvatResource(7, 'Road signs', '2026-07-12T10:00:00Z'),), 1, None)

    def list_project_tasks(self, project_id, *, page, page_size):
        self.task_calls += 1
        return CvatPage((CvatResource(17, 'Day subset', '2026-07-12T11:00:00Z', 'train'),), 1, None)


def test_catalog_caches_only_sanitized_project_fields_for_60_seconds():
    from backend.services.catalog import list_projects
    from backend.services.connections import create_connection

    plugin = F.FakePluginService(member_user_ids=(51,))
    project_id = '00000000-0000-0000-0000-000000000051'
    connection = create_connection(
        F.actor(51), project_id=project_id, command=F.connection_command(), plugin_service=plugin,
    )
    client = _CatalogClient()

    first = list_projects(
        F.actor(51), project_id=project_id, connection_id=connection.id,
        page=1, page_size=50, plugin_service=plugin, client_factory=lambda _connection: client,
    )
    second = list_projects(
        F.actor(51), project_id=project_id, connection_id=connection.id,
        page=1, page_size=50, plugin_service=plugin, client_factory=lambda _connection: client,
    )

    assert first == second
    assert client.project_calls == 1
    assert first['items'] == [{'id': 7, 'name': 'Road signs', 'updated_date': '2026-07-12T10:00:00Z', 'subset': ''}]
    assert 'token' not in repr(first).lower()


def test_catalog_tasks_are_scoped_to_connection_project():
    from backend.exceptions import CvatForbidden
    from backend.services.catalog import list_project_tasks
    from backend.services.connections import create_connection

    plugin = F.FakePluginService(member_user_ids=(52,))
    project_id = '00000000-0000-0000-0000-000000000052'
    connection = create_connection(
        F.actor(52), project_id=project_id, command=F.connection_command(), plugin_service=plugin,
    )

    with pytest.raises(CvatForbidden):
        list_project_tasks(
            F.actor(53), project_id=project_id, connection_id=connection.id,
            cvat_project_id=7, page=1, page_size=50,
            plugin_service=plugin, client_factory=lambda _connection: _CatalogClient(),
        )
