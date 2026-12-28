"""导入运行 worker 载荷与失败信息的脱敏测试。

覆盖 worker 载荷拒绝未知/敏感字段，以及失败摘要剔除令牌与查询串。
"""

from __future__ import annotations

import pytest

import training_cvat_test_factories as F
from import_fakes import FakeImportPlugin
from test_import_runs import _command, _connection


def test_worker_payload_rejects_unknown_or_secret_fields():
    """验证 worker 载荷含未知或敏感字段时被拒绝。"""
    from backend.exceptions import CvatValidationError
    from backend.services.import_workers import export_worker_handler

    plugin = FakeImportPlugin(member_user_ids=(91,))
    with pytest.raises(CvatValidationError):
        export_worker_handler(
            {'import_run_id': '00000000-0000-0000-0000-000000000091', 'token': 'secret'},
            plugin_service=plugin,
        )


def test_failed_run_sanitizes_result_urls_tokens_and_query_strings():
    """验证失败摘要剔除令牌、结果地址与查询串后再落库。"""
    from backend.repositories import CvatDataRepository
    from backend.services.import_runs import create_import_run, fail_import_run, get_import_run

    plugin = FakeImportPlugin(member_user_ids=(92,))
    project_id = '00000000-0000-0000-0000-000000000092'
    connection = _connection(plugin, 92, project_id)
    run = create_import_run(F.actor(92), _command(project_id, connection.id), plugin_service=plugin)

    fail_import_run(
        run.id,
        code='download_failed',
        summary='GET https://cvat.example/file.zip?token=super-secret Authorization: Token hidden',
    )
    failed = get_import_run(F.actor(92), project_id=project_id, import_run_id=run.id, plugin_service=plugin)

    assert failed.status == 'failed'
    assert 'super-secret' not in repr(failed)
    row = CvatDataRepository().get_import_run(run.id)
    assert row is not None
    assert 'super-secret' not in row.error_summary
    assert '?' not in row.error_summary
