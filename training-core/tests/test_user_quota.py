"""用户额度聚合的策略、上游契约与汇总测试。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from backend.dtos import ActorContext
from backend.exceptions import IDORError, ValidationError
from backend.services import user_quota


def _pool(**overrides):
    """构造用户资源池策略桩对象。

    Args:
        **overrides: 覆盖默认限额与配额字段的键值。

    Returns:
        携带各维度限额与配额 JSON 的 SimpleNamespace 桩。
    """
    values = {
        'gpu_cards_limit': 4,
        'runtime_instances_limit': 2,
        'training_concurrency_limit': 3,
        'workspace_concurrency_limit': 1,
        'gpu_quotas_json': [{'vendor': 'nvidia', 'model': 'H100', 'memory_gb': 80, 'limit': 4}],
        'runtime_instance_quotas_json': [{'type': 'code-server', 'limit': 2}],
        'storage_quotas_json': [{'type': 'shared', 'quota_bytes': 10 * 1024 ** 3}],
        'storage_gb_limit': None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_quota_policy_rejects_unknown_and_duplicate_dimensions():
    """验证额度策略归一化拒绝未知字段、重复维度与非整数值。"""
    with pytest.raises(ValidationError):
        user_quota.normalize_gpu_quotas([{
            'vendor': 'nvidia', 'model': 'H100', 'memory_gb': 80, 'limit': 1, 'extra': True,
        }])
    with pytest.raises(ValidationError):
        user_quota.normalize_gpu_quotas([
            {'vendor': 'nvidia', 'model': 'H100', 'memory_gb': 80, 'limit': 1},
            {'vendor': 'NVIDIA', 'model': 'h100', 'memory_gb': 80, 'limit': 2},
        ])
    with pytest.raises(ValidationError):
        user_quota.normalize_runtime_instance_quotas([{'type': 'code-server', 'limit': True}])


def test_workspace_snapshot_is_strict_and_preserves_unavailable_as_null():
    """验证工作区快照严格校验字段集且不可用时保持 null 语义。"""
    payload = {
        'runtime_instances_used': 1,
        'workspace_concurrency_used': 1,
        'workspace_concurrency_limit': 2,
        'storage_used_bytes': 1024,
        'runtime_instance_types': [{'type': 'code-server', 'used': 1}],
        'storage_types': [{'type': 'shared', 'used_bytes': 1024}],
        'source_state': 'fresh',
    }
    plugin = SimpleNamespace(call_plugin_api=lambda *args: payload)
    assert user_quota._workspace_snapshot(plugin, user_id=7, project_id='11111111-1111-4111-8111-111111111111') == payload

    malformed = dict(payload, unexpected='field')
    malformed_plugin = SimpleNamespace(call_plugin_api=lambda *args: malformed)
    with pytest.raises(ValidationError):
        user_quota._workspace_snapshot(
            malformed_plugin, user_id=7, project_id='11111111-1111-4111-8111-111111111111',
        )


def test_quota_overview_merges_policy_and_real_source_states(monkeypatch: pytest.MonkeyPatch):
    """验证额度总览合并策略限额、任务/调度器/工作区三来源真实用量与状态。"""
    actor = ActorContext(user_id=1, username='admin', is_superuser=True)
    project_id = '11111111-1111-4111-8111-111111111111'
    project = SimpleNamespace(id=project_id, name='Vision project', slug='vision', archived=False)
    monkeypatch.setattr(user_quota.identity, 'active_user_summaries', lambda: [
        {'id': 7, 'display_name': 'Training user', 'username': 'training-user'},
    ])
    # project 门面持有旧操作别名，必须先完成初始化
    # 才能导入其实现模块。
    from backend.services import project as _project_facade  # noqa: F401
    from backend.services import project_operations
    monkeypatch.setattr(project_operations, 'repo', lambda: SimpleNamespace(
        project=lambda value: project,
        user_pool=lambda value: _pool(),
    ))
    monkeypatch.setattr(user_quota, '_active_job_usage', lambda *args, **kwargs: (2, 2, {('nvidia', 80): 2}))
    monkeypatch.setattr(user_quota, '_scheduler_inventory', lambda *args, **kwargs: ([{
        'vendor': 'nvidia', 'model': 'H100', 'memory_gb': 80.0, 'free': 2, 'total': 4,
    }], 'fresh'))
    monkeypatch.setattr(user_quota, '_workspace_snapshot', lambda *args, **kwargs: {
        'runtime_instances_used': 1,
        'workspace_concurrency_used': 1,
        'workspace_concurrency_limit': 1,
        'storage_used_bytes': 2 * 1024 ** 3,
        'runtime_instance_types': [{'type': 'code-server', 'used': 1}],
        'storage_types': [{'type': 'shared', 'used_bytes': 2 * 1024 ** 3}],
        'source_state': 'fresh',
    })
    import backend as training_backend
    monkeypatch.setattr(
        training_backend,
        '_get_plugin',
        lambda: SimpleNamespace(ctx=SimpleNamespace(data=object())),
    )

    result = user_quota.quota_overview(actor, user_id=7, project_id=project_id)

    assert result['summary']['gpu_cards'] == {'quota': 4, 'used': 2, 'remaining': 2}
    assert result['summary']['training_concurrency'] == {'quota': 3, 'used': 2, 'remaining': 1}
    assert result['summary']['persistent_storage']['used_bytes'] == 2 * 1024 ** 3
    assert result['gpu_quotas'][0]['free'] == 2
    assert result['runtime_instance_quotas'][0]['used'] == 1
    assert result['sources'] == {
        'jobs': {'state': 'fresh'}, 'scheduler': {'state': 'fresh'}, 'workspace': {'state': 'fresh'},
    }


def test_quota_overview_fails_closed_for_non_admin():
    """验证非管理员查询他人额度总览被 IDOR 拦截（fail-closed）。"""
    with pytest.raises(IDORError):
        user_quota.quota_overview(
            ActorContext(user_id=7, username='user', is_superuser=False),
            user_id=7,
            project_id='11111111-1111-4111-8111-111111111111',
        )
