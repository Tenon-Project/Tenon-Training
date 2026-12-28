"""归档导入失败与重复投递的恢复语义测试。

覆盖外部归档写入失败时的租约中止与终态保持，以及重复投递不重复导入归档。
"""

from __future__ import annotations

import training_cvat_test_factories as F
from import_fakes import FakeCvatClient, FakeImportPlugin
from test_import_runs import _command, _connection


def test_archive_failure_aborts_lease_and_worker_redelivery_stays_terminal():
    """验证归档失败时中止租约、错误摘要脱敏，且重投递保持终态。"""
    from backend.services.import_runs import create_import_run, get_import_run
    from backend.services.import_workers import export_worker_handler, import_worker_handler, poll_worker_handler

    class FailingArchivePlugin(FakeImportPlugin):
        """在宿主归档导入入口注入带签名的失败信息。"""

        def host_import_external_archive(self, *, lease_token, download_url, **kwargs):
            """抛出含私有签名的异常，用于验证脱敏与租约中止。"""
            raise RuntimeError('s3_write_failed https://object-store/file.zip?signature=private')

    plugin = FailingArchivePlugin(member_user_ids=(121,))
    client = FakeCvatClient()
    project_id = '00000000-0000-0000-0000-000000000121'
    connection = _connection(plugin, 121, project_id)
    run = create_import_run(F.actor(121), _command(project_id, connection.id), plugin_service=plugin)
    export_worker_handler({'import_run_id': run.id}, plugin_service=plugin, client_factory=lambda _config: client)
    client.finish()

    failed = poll_worker_handler({'import_run_id': run.id}, plugin_service=plugin, client_factory=lambda _config: client)
    replay = import_worker_handler({'import_run_id': run.id}, plugin_service=plugin, client_factory=lambda _config: client)
    persisted = get_import_run(F.actor(121), project_id=project_id, import_run_id=run.id, plugin_service=plugin)

    assert failed['status'] == 'failed'
    assert replay['status'] == 'failed'
    assert persisted.dataset_version_id is None
    assert plugin.core_calls == [
        'training.dataset.external_tree_import.start',
        'training.dataset.external_tree_import.abort',
    ]
    assert 'signature=private' not in persisted.error_summary


def test_duplicate_completed_delivery_never_reimports_archive():
    """验证已完成的导入被重复投递时不再次导入归档。"""
    from backend.services.import_runs import create_import_run
    from backend.services.import_workers import export_worker_handler, import_worker_handler, poll_worker_handler

    plugin = FakeImportPlugin(member_user_ids=(122,))
    client = FakeCvatClient()
    project_id = '00000000-0000-0000-0000-000000000122'
    connection = _connection(plugin, 122, project_id)
    run = create_import_run(F.actor(122), _command(project_id, connection.id), plugin_service=plugin)
    export_worker_handler({'import_run_id': run.id}, plugin_service=plugin, client_factory=lambda _config: client)
    client.finish()
    poll_worker_handler({'import_run_id': run.id}, plugin_service=plugin, client_factory=lambda _config: client)
    imports_before = len(plugin.archive_imports)

    result = import_worker_handler({'import_run_id': run.id}, plugin_service=plugin, client_factory=lambda _config: client)

    assert result['status'] == 'completed'
    assert len(plugin.archive_imports) == imports_before
