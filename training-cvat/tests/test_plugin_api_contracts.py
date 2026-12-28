"""插件 API 调用面的静态与行为契约测试。"""

from __future__ import annotations

from pathlib import Path
import uuid


def test_import_worker_payload_and_core_calls_are_narrowly_scoped():
    """验证 worker 载荷不含结果地址，且只声明必要的宿主数据集 API。"""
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
    """验证项目成员校验经声明的 training-core API 并透传最终用户身份。"""
    from backend.dtos import ActorContext
    from backend.services.connections import assert_project_member

    project_id = uuid.uuid4()

    class PluginApiClient:
        """记录插件 API 调用参数的客户端替身。"""

        def __init__(self):
            """初始化调用记录列表。"""
            self.calls = []

        def call_plugin_api(self, plugin_id, api_name, actor_payload, requested_project_id):
            """记录调用参数并回显请求的项目标识。"""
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
