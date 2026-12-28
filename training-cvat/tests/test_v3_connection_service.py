"""连接服务在 V3 声明式数据宿主上的生命周期测试。

覆盖创建/轮换/删除的 Secret 清理、进行中导入的删除拒绝，
以及测试结果的乐观版本门禁（过期结果不得覆盖轮换后的状态）。
"""

from __future__ import annotations

from src.plugin_sdk.runtime import bind_context
import pytest

import training_cvat_test_factories as F
from import_fakes import FakeImportPlugin
from test_import_runs import _command
from v3_fixtures import declared_data_host


def test_connection_lifecycle_uses_declared_data_and_deletes_secret_after_commit():
    """验证连接全生命周期走声明式数据，删除提交后清理两个 Secret。"""
    from backend.services.connections import (
        create_connection,
        delete_connection,
        get_connection_config,
        list_connections,
        rotate_connection_token,
    )

    project_id = "00000000-0000-0000-0000-000000000081"
    plugin = F.FakePluginService(member_user_ids=(81,))
    actor = F.actor(81)

    with bind_context(declared_data_host().context()):
        created = create_connection(
            actor,
            project_id=project_id,
            command=F.connection_command(),
            plugin_service=plugin,
        )
        config = get_connection_config(
            actor,
            project_id=project_id,
            connection_id=created.id,
            plugin_service=plugin,
        )
        rotated = rotate_connection_token(
            actor,
            project_id=project_id,
            connection_id=created.id,
            token="rotated-secret-token",
            plugin_service=plugin,
        )
        deleted = delete_connection(
            actor,
            project_id=project_id,
            connection_id=created.id,
            plugin_service=plugin,
        )

        assert config.version == 1
        assert rotated.id == created.id
        assert tuple(item.id for item in list_connections(actor, project_id=project_id, plugin_service=plugin)) == ()
    assert deleted == {"id": created.id, "deleted": True}
    assert list(plugin.secrets.values()) == []
    assert len(plugin.deleted_secrets) == 2


def test_connection_delete_uses_declared_reverse_relation_to_reject_active_imports():
    """验证存在进行中导入时经反向关联拒绝删除连接。"""
    from backend.exceptions import CvatConflict
    from backend.services.connections import create_connection, delete_connection
    from backend.services.import_runs import create_import_run

    project_id = "00000000-0000-0000-0000-000000000082"
    actor = F.actor(82)
    plugin = FakeImportPlugin(member_user_ids=(82,))

    with bind_context(declared_data_host(user_id=82).context()):
        connection = create_connection(
            actor,
            project_id=project_id,
            command=F.connection_command(),
            plugin_service=plugin,
        )
        create_import_run(actor, _command(project_id, connection.id), plugin_service=plugin)

        with pytest.raises(CvatConflict, match="进行中的导入"):
            delete_connection(
                actor,
                project_id=project_id,
                connection_id=connection.id,
                plugin_service=plugin,
            )


def test_connection_test_result_is_persistent_and_stale_results_cannot_overwrite_rotation():
    """验证测试结果按版本落库，轮换后的过期结果不得覆盖新状态。"""
    from backend.services.connections import (
        create_connection,
        record_connection_test,
        rotate_connection_token,
    )

    project_id = "00000000-0000-0000-0000-000000000083"
    actor = F.actor(83)
    plugin = F.FakePluginService(member_user_ids=(83,))

    with bind_context(declared_data_host(user_id=83).context()):
        connection = create_connection(
            actor,
            project_id=project_id,
            command=F.connection_command(),
            plugin_service=plugin,
        )
        failed = record_connection_test(
            project_id=project_id,
            connection_id=connection.id,
            expected_version=1,
            status='failed',
            error_code='training_cvat.upstream_status',
        )
        assert failed is not None
        assert failed.last_test_status == 'failed'
        assert failed.last_test_error_code == 'training_cvat.upstream_status'
        assert failed.last_tested_at is not None

        rotated = rotate_connection_token(
            actor,
            project_id=project_id,
            connection_id=connection.id,
            token='rotated-secret-token',
            plugin_service=plugin,
        )
        assert rotated.last_test_status == 'never'
        assert rotated.last_tested_at is None

        stale = record_connection_test(
            project_id=project_id,
            connection_id=connection.id,
            expected_version=1,
            status='connected',
            version='CVAT 2.15',
            template_count=3,
        )
        assert stale is None

        connected = record_connection_test(
            project_id=project_id,
            connection_id=connection.id,
            expected_version=3,
            status='connected',
            version='CVAT 2.15',
            template_count=3,
        )
        assert connected is not None
        assert connected.last_test_status == 'connected'
        assert connected.last_test_version == 'CVAT 2.15'
        assert connected.last_test_template_count == 3
        assert connected.last_test_error_code == ''
