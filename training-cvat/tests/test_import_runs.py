from __future__ import annotations

import pytest

import training_cvat_test_factories as F
from import_fakes import FakeImportPlugin


def _command(project_id: str, connection_id: str, **changes):
    from backend.dtos import CreateCvatImportCommand

    values = {
        'project_id': project_id,
        'connection_id': connection_id,
        'source_kind': 'task',
        'source_id': 17,
        'source_name': 'Road signs',
        'template_id': 'ultralytics-yolo-detect',
        'dataset_name': 'road-signs',
        'version': 'v1',
    }
    values.update(changes)
    return CreateCvatImportCommand(**values)


def _connection(plugin, actor_id: int, project_id: str):
    from backend.services.connections import create_connection

    return create_connection(
        F.actor(actor_id),
        project_id=project_id,
        command=F.connection_command(),
        plugin_service=plugin,
    )


def test_create_import_run_reuses_non_terminal_idempotency_key():
    from backend.services.import_runs import create_import_run

    plugin = FakeImportPlugin(member_user_ids=(71,))
    project_id = '00000000-0000-0000-0000-000000000071'
    connection = _connection(plugin, 71, project_id)
    command = _command(project_id, connection.id)

    first = create_import_run(F.actor(71), command, plugin_service=plugin)
    second = create_import_run(F.actor(71), command, plugin_service=plugin)

    assert first.id == second.id
    assert first.status == 'queued'
    assert plugin.enqueued[0][1] == 'training_cvat.export'
    assert plugin.enqueued[0][2] == {'import_run_id': first.id}


def test_retry_creates_new_run_and_clears_runtime_request_state():
    from backend.services.import_runs import create_import_run, fail_import_run, retry_import_run

    plugin = FakeImportPlugin(member_user_ids=(72,))
    project_id = '00000000-0000-0000-0000-000000000072'
    connection = _connection(plugin, 72, project_id)
    original = create_import_run(F.actor(72), _command(project_id, connection.id), plugin_service=plugin)
    fail_import_run(original.id, code='download_expired', summary='expired URL?token=hidden')

    retried = retry_import_run(
        F.actor(72),
        project_id=project_id,
        import_run_id=original.id,
        plugin_service=plugin,
    )

    assert retried.id != original.id
    assert retried.status == 'queued'
    assert retried.cvat_request_id == ''
    assert 'token' not in retried.error_code.lower()


def test_cross_project_cancel_is_not_disclosed():
    from backend.exceptions import CvatNotFound
    from backend.services.import_runs import cancel_import_run, create_import_run

    plugin = FakeImportPlugin(member_user_ids=(73,))
    project_a = '00000000-0000-0000-0000-000000000073'
    project_b = '00000000-0000-0000-0000-000000000074'
    connection = _connection(plugin, 73, project_a)
    run = create_import_run(F.actor(73), _command(project_a, connection.id), plugin_service=plugin)

    with pytest.raises(CvatNotFound):
        cancel_import_run(
            F.actor(73),
            project_id=project_b,
            import_run_id=run.id,
            plugin_service=plugin,
        )


def test_cancel_aborts_persisted_core_lease_without_exposing_token():
    from backend.repositories import CvatDataRepository
    from backend.services.import_runs import cancel_import_run, create_import_run

    plugin = FakeImportPlugin(member_user_ids=(75,))
    project_id = '00000000-0000-0000-0000-000000000075'
    connection = _connection(plugin, 75, project_id)
    run = create_import_run(F.actor(75), _command(project_id, connection.id), plugin_service=plugin)
    repository = CvatDataRepository()
    row = repository.get_import_run(run.id)
    assert row is not None
    repository.update_import_run(row, {
        'external_lease_id': 'lease-cancel-1',
        'created_blob_hashes_json': ['a' * 64],
    })

    cancelled = cancel_import_run(
        F.actor(75),
        project_id=project_id,
        import_run_id=run.id,
        plugin_service=plugin,
    )

    assert cancelled.status == 'cancelled'
    assert plugin.core_calls == ['training.dataset.external_tree_import.abort']
    assert 'signed-lease-token' not in repr(plugin.core_calls)


def test_cancel_retries_after_worker_optimistic_update_conflict(monkeypatch):
    from src.plugin_sdk.errors import PluginConflictError

    from backend.repositories import CvatDataRepository
    from backend.services.import_runs import cancel_import_run, create_import_run

    plugin = FakeImportPlugin(member_user_ids=(76,))
    project_id = '00000000-0000-0000-0000-000000000076'
    connection = _connection(plugin, 76, project_id)
    run = create_import_run(
        F.actor(76), _command(project_id, connection.id), plugin_service=plugin,
    )
    original = CvatDataRepository.update_import_run
    calls = 0

    def conflict_once(self, import_run, changes):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise PluginConflictError('worker advanced the record')
        return original(self, import_run, changes)

    monkeypatch.setattr(CvatDataRepository, 'update_import_run', conflict_once)
    cancelled = cancel_import_run(
        F.actor(76),
        project_id=project_id,
        import_run_id=run.id,
        plugin_service=plugin,
    )

    assert calls == 2
    assert cancelled.status == 'cancelled'
    assert cancelled.cancel_requested is True
