"""调度器插件 API 的 IDOR（越权对象访问）测试。

queue.snapshot 必须过滤掉 actor 在 training-core 项目成员范围外看不到的作业。
cluster.capacity 有意不做范围过滤——它返回任何已授权调用方可见的集群聚合数字。

调度器子包 2026-12 并入 training-core：服务函数仍按本地裸权限码判定；
HTTP 层的 ``plugin.training-core.*`` 前缀码由 ``scheduler_facade`` 投影回
本地码，因此这里直调服务时 actor 携带本地码。
"""
from __future__ import annotations

import uuid

import pytest
from src.plugin_sdk.runtime import bind_context
from src.apps.plugin.core.database import PluginModelRegistry
from src.apps.plugin.core.manager import plugin_manager


pytestmark = pytest.mark.security


def _queue_entry():
    """取得已注册的 QueueEntry 模型，未注册时断言失败。"""
    model = PluginModelRegistry.get('training-core', 'QueueEntry')
    assert model is not None
    return model


def _read_actor(user_id: int = 42):
    """构造仅持有调度器读权限的普通用户 actor 上下文。"""
    return {
        'user_id': user_id,
        'is_superuser': False,
        'permissions': ('training.scheduler.read',),
    }


@pytest.mark.django_db
def test_queue_snapshot_drops_jobs_invisible_to_actor(monkeypatch):
    """队列快照只返回 actor 可见的作业，其余被过滤掉。"""
    from backend.scheduler.services.plugin_apis_v3 import api_queue_snapshot, configure_plugin_apis

    QE = _queue_entry()
    own = uuid.uuid4()
    others = [uuid.uuid4() for _ in range(3)]
    QE.objects.create(job_id=own, state=QE.STATE_WAITING)
    for j in others:
        QE.objects.create(job_id=j, state=QE.STATE_WAITING)

    visible = {str(own)}

    def filter_visible(actor, job_ids):
        return [j for j in job_ids if j in visible]

    configure_plugin_apis(filter_visible_job_ids=filter_visible)

    plugin = plugin_manager.registry.get_plugin('training-core')
    assert plugin is not None
    with bind_context(plugin.sdk_service.ctx):
        snap = api_queue_snapshot(_read_actor())
    seen_ids = {e.job_id for e in snap.waiting}
    assert seen_ids == visible, (
        f'actor saw extra jobs: {seen_ids - visible}'
    )


@pytest.mark.django_db
def test_queue_snapshot_superuser_sees_all(monkeypatch):
    """超级用户绕过可见性过滤，看到全部排队作业。"""
    from backend.scheduler.services.plugin_apis_v3 import api_queue_snapshot, configure_plugin_apis

    QE = _queue_entry()
    for _ in range(3):
        QE.objects.create(job_id=uuid.uuid4(), state=QE.STATE_WAITING)

    configure_plugin_apis(filter_visible_job_ids=lambda actor, ids: list(ids))

    plugin = plugin_manager.registry.get_plugin('training-core')
    assert plugin is not None
    with bind_context(plugin.sdk_service.ctx):
        snap = api_queue_snapshot({'user_id': 1, 'is_superuser': True})
    assert len(snap.waiting) == 3
