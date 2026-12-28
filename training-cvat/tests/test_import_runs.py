"""导入运行的创建、取消、修改与数据集来源追溯测试。

覆盖非终态幂等键复用、重试新建运行、跨项目取消不泄露、租约中止脱敏、
乐观冲突重试、关闭/忽略幂等，以及数据集来源与更新目标的保持。
"""

from __future__ import annotations

import pytest

import training_cvat_test_factories as F
from import_fakes import FakeImportPlugin


def _command(project_id: str, connection_id: str, **changes):
    """构造导入命令，可按需覆盖个别字段。"""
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
    """以指定身份在指定项目下创建一条 CVAT 连接。"""
    from backend.services.connections import create_connection

    return create_connection(
        F.actor(actor_id),
        project_id=project_id,
        command=F.connection_command(),
        plugin_service=plugin,
    )


def test_create_import_run_reuses_non_terminal_idempotency_key():
    """验证非终态运行复用同一幂等键，只入队一次导出任务。"""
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
    """验证重试新建运行、清空 CVAT 请求标识且错误码不含令牌字样。"""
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
    """验证跨项目取消返回未找到，不泄露该运行存在。"""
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
    """验证取消中止已落库的宿主租约，且调用记录不含租约令牌。"""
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
    """验证 worker 乐观更新冲突后取消会重试并最终成功。"""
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
        """首次更新注入版本冲突，其后透传原实现。"""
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
    """验证关闭前禁止忽略、替换前禁止改名，且取消与忽略保持幂等。"""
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
    """验证修改沿用原工作流并记录被替代关系。"""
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
    """验证数据集来源可追溯，且更新保持显式目标并在重试后不变。"""
    from backend import repositories
    from backend.services import import_runs
    from backend.exceptions import CvatConflict

    class ProvenancePlugin(FakeImportPlugin):
        """为来源查询 API 返回固定数据集溯源信息的插件替身。"""

        def call_plugin_api(self, target, api, *args):
            """拦截来源查询 API，其余调用透传父类实现。"""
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
    """验证无分支更新预留 main 标识并标记引导，重试后保持一致。"""
    from backend import repositories
    from backend.services import import_runs
    from backend.exceptions import CvatConflict

    class ProvenancePlugin(FakeImportPlugin):
        """为来源查询 API 返回固定数据集溯源信息的插件替身。"""

        def call_plugin_api(self, target, api, *args):
            """拦截来源查询 API，其余调用透传父类实现。"""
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
