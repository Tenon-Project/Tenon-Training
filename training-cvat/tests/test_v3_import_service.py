"""导入创建幂等与失败重试的 V3 数据宿主测试。"""

from __future__ import annotations

from src.plugin_sdk.runtime import bind_context

import training_cvat_test_factories as F
from import_fakes import FakeImportPlugin
from test_import_runs import _command
from v3_fixtures import declared_data_host


def test_import_create_replay_and_failed_retry_enqueue_only_new_runs():
    """重复投递不得重复副作用，失败重试必须产生一个新运行记录。"""
    from backend.services.connections import create_connection
    from backend.services.import_runs import create_import_run, fail_import_run, retry_import_run

    project_id = "00000000-0000-0000-0000-000000000071"
    actor = F.actor(71)
    plugin = FakeImportPlugin(member_user_ids=(71,))

    with bind_context(declared_data_host(user_id=71).context()):
        connection = create_connection(
            actor,
            project_id=project_id,
            command=F.connection_command(),
            plugin_service=plugin,
        )
        command = _command(project_id, connection.id)
        first = create_import_run(actor, command, plugin_service=plugin)
        replayed = create_import_run(actor, command, plugin_service=plugin)

        assert replayed.id == first.id
        assert [entry[1] for entry in plugin.enqueued] == ["training_cvat.export"]

        failed = fail_import_run(first.id, code="download_expired", summary="expired URL?token=hidden")
        retried = retry_import_run(
            actor,
            project_id=project_id,
            import_run_id=failed.id,
            plugin_service=plugin,
        )

    assert retried.id != first.id
    assert retried.status == "queued"
    assert [entry[2] for entry in plugin.enqueued] == [
        {"import_run_id": first.id},
        {"import_run_id": retried.id},
    ]
