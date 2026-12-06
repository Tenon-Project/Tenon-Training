from __future__ import annotations

from pathlib import Path
import uuid


def test_import_worker_payload_and_core_calls_are_narrowly_scoped():
    root = Path(__file__).resolve().parents[1]
    source = (root / 'backend' / 'services' / 'import_workers.py').read_text(encoding='utf-8')
    assert 'import_run_id' in source
    assert 'result_url' not in source.split('def _worker_payload', 1)[1].split('\n\n', 1)[0]
    for api_name in (
        'training.dataset.external_tree_import.start',
        'training.dataset.external_tree_import.finalize',
        'training.dataset.external_tree_import.abort',
        'training.dataset.consumption.register',
    ):
        assert api_name in source


def test_cvat_project_access_uses_declared_training_core_api():
    from backend.dtos import ActorContext
    from backend.services.connections import assert_project_member

    project_id = uuid.uuid4()

    class PluginApiClient:
        def __init__(self):
            self.calls = []

        def call_plugin_api(self, plugin_id, api_name, actor_payload, requested_project_id):
            self.calls.append((plugin_id, api_name, actor_payload, requested_project_id))
            return {"id": requested_project_id}

    plugin = PluginApiClient()

    result = assert_project_member(
        ActorContext(user_id=991, username='registry-owner'),
        str(project_id),
        plugin,
    )

    assert result == str(project_id)
    assert plugin.calls == [
        (
            'training-core',
            'training.project.get',
            {'user_id': 991, 'username': 'registry-owner', 'is_superuser': False},
            str(project_id),
        ),
    ]
