"""归档详情跨项目 IDOR 的真实 HTTP 回归。

归档详情路由 `GET /archives/<uuid:archive_id>` 先按 RecordKey 主键读取行，
再在读取后做成员校验（`backend/services/archive.py::get_archive`）。既有覆盖只触及
权限门（无 archive.read 时 403）与仓储层 list IDOR，未验证「持有
archive.read、但是 A 项目成员的用户，读取 B 项目归档 id」会命中服务层
IDOR 分支。本测试经真实 Django → 插件路由 → 声明数据网关 → 服务层链路回归。
"""
from __future__ import annotations

import importlib
import uuid
from types import SimpleNamespace

import pytest
from django.test import Client

import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, get_with_token, grant_permissions


@pytest.fixture(autouse=True)
def _bind_declared_data_runtime(monkeypatch: pytest.MonkeyPatch):
    """把宿主插件运行器替换为暴露声明数据 ctx 的假插件。

    Yields:
        供视图取用的插件对象，其 ``ctx.data`` 走读取真实数据库的声明数据网关。
    """
    # 与 test_drf_pipeline.py 同一绑定方式：向宿主插件运行器暴露声明数据 ctx，
    # 使视图内 `get_context().data` 走读取真实 DB 的声明网关。
    canonical_backend = importlib.import_module('plugins.training-core.backend')
    compatibility_backend = importlib.import_module('backend')
    live_plugin = canonical_backend._get_plugin() or compatibility_backend._get_plugin()
    declared = F.bind_declared_data_context(
        F.bind_sdk_context(F.DeclaredWorkerPlugin()),
    )

    class _DeclaredDataLivePorts:
        """把声明数据 ctx 与真实插件其余能力组合在一起的适配器。"""

        ctx = SimpleNamespace(data=declared.ctx.data)
        context = ctx

        def __getattr__(self, name):
            """未覆写的属性一律转发给真实插件实例。"""
            return getattr(live_plugin, name)

    plugin = _DeclaredDataLivePorts()
    monkeypatch.setattr(canonical_backend, '_get_plugin', lambda: plugin)
    monkeypatch.setattr(compatibility_backend, '_get_plugin', lambda: plugin)
    return plugin


def _make_archive(project_id: uuid.UUID, experiment_id: uuid.UUID, job_id: uuid.UUID) -> object:
    """在指定项目与实验下创建一条实验归档记录。

    Args:
        project_id: 归档归属的项目 ID。
        experiment_id: 关联的实验 ID。
        job_id: 产生该归档的训练任务 ID。

    Returns:
        新建的 ExperimentArchive 实例。
    """
    ExperimentArchive = F.get_model('ExperimentArchive')
    return ExperimentArchive.objects.create(
        id=uuid.uuid4(),
        experiment_id=experiment_id,
        project_id=project_id,
        job_id=job_id,
        bundle_object_key=f'training/archive-{uuid.uuid4().hex}.tar.zst',
        bundle_size_bytes=1024,
        bundle_sha256='b' * 64,
        idempotency_key=f'archive-idor-{uuid.uuid4().hex}',
        summary_json={'state': 'completed'},
    )


@pytest.mark.django_db(transaction=True)
def test_archive_detail_http_enforces_cross_project_idor() -> None:
    """持 archive.read 的成员只能读本项目归档；跨项目 id 返回 403，不存在的 id 返回 404。"""
    member, member_token = bootstrap_plain_user('archive-idor-member')
    other_owner, _ = bootstrap_plain_user('archive-idor-other-owner')
    grant_permissions(
        member,
        ('plugin.training-core.archive.read',),
        role_key=f'archive-idor-member-{member.id}',
    )

    own_project = F.make_project(owner_user_id=member.id, pool_total='100')
    other_project = F.make_project(owner_user_id=other_owner.id, pool_total='100')
    own_experiment = F.make_experiment(project_id=own_project.id, created_by_id=member.id)
    other_experiment = F.make_experiment(project_id=other_project.id, created_by_id=other_owner.id)
    own_archive = _make_archive(own_project.id, own_experiment.id, uuid.uuid4())
    other_archive = _make_archive(other_project.id, other_experiment.id, uuid.uuid4())

    client = Client()

    # 正常路径：成员可以读取本项目归档（证明端点本身可用，403 不是路由/参数问题）。
    ok = get_with_token(
        client, f'/api/plugins/training-core/archives/{own_archive.id}', token=member_token,
    )
    assert ok.status_code == 200, ok.content
    assert ok.json()['data']['id'] == str(own_archive.id)
    assert ok.json()['data']['bundle_size_bytes'] == 1024

    # 跨项目：A 项目成员读 B 项目归档 id → 403 training.idor「不是项目成员」。
    cross = get_with_token(
        client, f'/api/plugins/training-core/archives/{other_archive.id}', token=member_token,
    )
    assert cross.status_code == 403, cross.content
    cross_body = cross.json()
    assert cross_body['status'] == 0
    assert cross_body['code'] == 'training.idor'
    assert cross_body['message'] == '不是项目成员'

    # 不存在的 id → 404 training.not_found（先按主键读取未命中，不被 IDOR 分支抢先）。
    missing = get_with_token(
        client, f'/api/plugins/training-core/archives/{uuid.uuid4()}', token=member_token,
    )
    assert missing.status_code == 404, missing.content
    missing_body = missing.json()
    assert missing_body['status'] == 0
    assert missing_body['code'] == 'training.not_found'
