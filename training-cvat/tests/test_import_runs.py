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


def test_cancel_before_dismiss_and_modified_run_is_idempotent():
    from backend.exceptions import CvatConflict, CvatNotFound
    from backend.services.import_runs import cancel_import_run, create_import_run, dismiss_import_run, fail_import_run, get_import_run
    plugin = FakeImportPlugin(member_user_ids=(77,))
    project = '00000000-0000-0000-0000-000000000077'
    other = '00000000-0000-0000-0000-000000000078'
    actor = F.actor(77)
    connection = _connection(plugin, 77, project)
    original = create_import_run(actor, _command(project, connection.id), plugin_service=plugin)
    with pytest.raises(CvatConflict):
        dismiss_import_run(actor, project_id=project, import_run_id=original.id, plugin_service=plugin)
    with pytest.raises(CvatConflict):
        create_import_run(actor, _command(project, connection.id, dataset_name='changed'), plugin_service=plugin, replaces=original.id)
    fail_import_run(original.id, code='download_expired', summary='original failure')
    with pytest.raises(CvatConflict):
        dismiss_import_run(actor, project_id=project, import_run_id=original.id, plugin_service=plugin)
    closed = cancel_import_run(actor, project_id=project, import_run_id=original.id, plugin_service=plugin)
    assert closed.status == 'failed' and closed.card_cancelled and closed.error_summary == 'original failure'
    with pytest.raises(CvatNotFound):
        dismiss_import_run(actor, project_id=other, import_run_id=original.id, plugin_service=plugin)
    updated_command = _command(project, connection.id, dataset_name='changed')
    first = create_import_run(actor, updated_command, plugin_service=plugin, replaces=original.id)
    second = create_import_run(actor, updated_command, plugin_service=plugin, replaces=original.id)
    assert first.id == second.id and first.id != original.id and first.dataset_name == 'changed'
    removed = dismiss_import_run(actor, project_id=project, import_run_id=original.id, plugin_service=plugin)
    assert removed.dismissed and removed.status == 'failed'
    assert get_import_run(actor, project_id=project, import_run_id=original.id, plugin_service=plugin).error_summary == 'original failure'


def test_modify_uses_original_workflow_and_records_supersession():
    from backend.exceptions import CvatConflict
    from backend.services.import_runs import create_import_run, cancel_import_run, modify_import_run, get_import_run
    plugin = FakeImportPlugin(member_user_ids=(79,))
    project = '00000000-0000-0000-0000-000000000079'
    actor = F.actor(79)
    connection = _connection(plugin, 79, project)
    original = create_import_run(actor, _command(project, connection.id), plugin_service=plugin)
    with pytest.raises(CvatConflict):
        modify_import_run(actor, _command(project, connection.id, dataset_name='new'), import_run_id=original.id, plugin_service=plugin)
    cancelled = cancel_import_run(actor, project_id=project, import_run_id=original.id, plugin_service=plugin)
    assert not cancelled.superseded_by_id
    changed = _command(project, connection.id, dataset_name='new')
    first = modify_import_run(actor, changed, import_run_id=original.id, plugin_service=plugin)
    second = modify_import_run(actor, changed, import_run_id=original.id, plugin_service=plugin)
    assert first.id == second.id != original.id
    old = get_import_run(actor, project_id=project, import_run_id=original.id, plugin_service=plugin)
    assert old.superseded_by_id == first.id and old.status == 'cancelled' and not old.dismissed


def test_verified_dataset_source_and_update_preserve_explicit_target():
    from backend import repositories
    from backend.services import import_runs
    from backend.exceptions import CvatConflict

    class ProvenancePlugin(FakeImportPlugin):
        def call_plugin_api(self, target, api, *args):
            if api == "training.dataset.external_tree_import.source":
                p = args[-1]
                return {"dataset_name": "road-signs", "dataset_id": p["dataset_id"],
                    "version_id": p["version_id"], "version": "v1", "archived": False,
                    "content_hash": "a" * 64}
            return super().call_plugin_api(target, api, *args)

    actor = F.actor(71)
    plugin = ProvenancePlugin(member_user_ids=(71,))
    project = '00000000-0000-0000-0000-000000000071'
    did = '00000000-0000-0000-0000-000000008001'
    vid = '00000000-0000-0000-0000-000000008002'
    bid = '00000000-0000-0000-0000-000000008003'
    connection = _connection(plugin, 71, project)
    old = import_runs.create_import_run(actor, _command(project, connection.id), plugin_service=plugin)
    repo = repositories.CvatDataRepository()
    repo.update_import_run(repo.get_import_run(old.id), {
        "status": "completed", "dataset_id": did, "dataset_version_id": vid,
        "content_hash": "a" * 64,
    })
    origin = import_runs.get_dataset_import_source(actor, project_id=project, dataset_id=did,
        version_id=vid, plugin_service=plugin, can_read_connection=True, can_update=True)
    assert origin["run_id"] == old.id and origin["parameters"]["dataset_name"] == "road-signs"
    assert origin["provider"] == "cvat" and origin["source_url"].endswith("/tasks/17")
    assert origin["can_update"] is True
    assert import_runs.get_dataset_import_source(actor, project_id=project, dataset_id=did,
        version_id=bid, plugin_service=plugin) is None
    with pytest.raises(CvatConflict):
        import_runs.update_dataset_import(actor, _command(project, connection.id, source_id=18, version="v2"),
            dataset_id=did, version_id=vid, branch_id=bid, plugin_service=plugin)
    command = _command(project, connection.id, version="v2")
    result = import_runs.update_dataset_import(actor, command, dataset_id=did, version_id=vid,
        branch_id=bid, plugin_service=plugin)
    assert result.target_dataset_id == did and result.target_branch_id == bid and result.source_version_id == vid
    assert result.cvat_request_id == "" and result.status == "queued"
    replay = import_runs.update_dataset_import(actor, command, dataset_id=did, version_id=vid,
        branch_id=bid, plugin_service=plugin)
    assert replay.id == result.id
    import_runs.fail_import_run(result.id, code="download_failed")
    retry = import_runs.retry_import_run(actor, project_id=project, import_run_id=result.id, plugin_service=plugin)
    assert retry.target_dataset_id == did and retry.target_branch_id == bid and retry.source_version_id == vid


def test_branchless_update_reserves_main_id_and_retries_bootstrap():
    from backend import repositories
    from backend.services import import_runs
    from backend.exceptions import CvatConflict

    class ProvenancePlugin(FakeImportPlugin):
        def call_plugin_api(self, target, api, *args):
            if api == "training.dataset.external_tree_import.source":
                p = args[-1]
                return {"dataset_name": "road-signs", "dataset_id": p["dataset_id"],
                    "version_id": p["version_id"], "version": "v1", "archived": False,
                    "content_hash": "a" * 64}
            return super().call_plugin_api(target, api, *args)

    actor = F.actor(71)
    plugin = ProvenancePlugin(member_user_ids=(71,))
    project = '00000000-0000-0000-0000-000000000071'
    did = '00000000-0000-0000-0000-000000008001'
    vid = '00000000-0000-0000-0000-000000008002'
    import uuid
    bid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"training-core:dataset-main:{did}"))
    connection = _connection(plugin, 71, project)
    old = import_runs.create_import_run(actor, _command(project, connection.id), plugin_service=plugin)
    repo = repositories.CvatDataRepository()
    repo.update_import_run(repo.get_import_run(old.id), {
        "status": "completed", "dataset_id": did, "dataset_version_id": vid,
        "content_hash": "a" * 64,
    })
    origin = import_runs.get_dataset_import_source(actor, project_id=project, dataset_id=did,
        version_id=vid, plugin_service=plugin, can_read_connection=True, can_update=True)
    assert origin["run_id"] == old.id and origin["parameters"]["dataset_name"] == "road-signs"
    assert origin["provider"] == "cvat" and origin["source_url"].endswith("/tasks/17")
    assert origin["can_update"] is True
    assert import_runs.get_dataset_import_source(actor, project_id=project, dataset_id=did,
        version_id=bid, plugin_service=plugin) is None
    with pytest.raises(CvatConflict):
        import_runs.update_dataset_import(actor, _command(project, connection.id, source_id=18, version="v2"),
            dataset_id=did, version_id=vid, branch_id="", plugin_service=plugin)
    command = _command(project, connection.id, version="v2")
    result = import_runs.update_dataset_import(actor, command, dataset_id=did, version_id=vid,
        branch_id="", plugin_service=plugin)
    assert result.target_dataset_id == did and result.target_branch_id == bid and result.source_version_id == vid
    assert result.cvat_request_id == "" and result.status == "queued" and result.bootstrap_main
    replay = import_runs.update_dataset_import(actor, command, dataset_id=did, version_id=vid,
        branch_id="", plugin_service=plugin)
    assert replay.id == result.id
    import_runs.fail_import_run(result.id, code="download_failed")
    retry = import_runs.retry_import_run(actor, project_id=project, import_run_id=result.id, plugin_service=plugin)
    assert retry.target_dataset_id == did and retry.target_branch_id == bid and retry.source_version_id == vid and retry.bootstrap_main
