"""流水线运行详情 404 与跨项目 IDOR 的真实 HTTP 回归。

运行详情路由 `GET /pipeline-runs/<uuid:run_id>` 受 `plugin.training-core.pipeline.read`
权限门控制；视图读取运行后由 `_can_access_project` 做项目成员校验。既有覆盖在
服务层（test_pipeline_security.py 的跨项目/越权用例）与权限门，本测试补齐真实
HTTP 契约（Django → 插件路由 → 视图成员校验 → 真实 JSON 响应）：

- 不存在的运行 id → 404，不泄漏运行存在性；
- 持 pipeline.read 且为 A 项目成员，读取 B 项目运行 → 403，不泄漏运行数据；
- 读取本项目运行 → 200 返回真实数据。
"""
from __future__ import annotations

import importlib
import uuid
from types import SimpleNamespace

import pytest
from django.test import Client
from django.utils import timezone

import training_core_test_factories as F
from training_core_test_security import (
    bootstrap_plain_user,
    bootstrap_super_admin,
    get_with_token,
    grant_permissions,
    post_json,
)


@pytest.fixture(autouse=True)
def _bind_declared_data_runtime(monkeypatch: pytest.MonkeyPatch):
    """把两套后端模块的插件入口替换为暴露声明数据 ctx 的假插件。

    Returns:
        供视图取用的插件对象，其 ``ctx.data`` 走读取真实数据库的声明数据网关。
    """
    # 与 test_drf_pipeline.py / test_archive_detail_idor_http.py 同一绑定方式：
    # 向宿主插件运行器暴露声明数据 ctx，使视图内 `get_context().data` 走真实 DB 网关。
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


def _create_real_pipeline(client: Client, admin_token: str, project_id: str, name: str) -> str:
    """经真实 API 在指定项目下创建一条最小流水线，返回 pipeline_id。"""
    resp = post_json(
        client,
        f'/api/plugins/training-core/projects/{project_id}/pipelines/create',
        {'name': name, 'description': '', 'steps': [{'step_key': 'train', 'name': 'Train'}], 'edges': []},
        token=admin_token,
    )
    assert resp.status_code == 201, resp.content
    return resp.json()['data']['pipeline_id']


def _make_pipeline_run(
    *, project_id: uuid.UUID, pipeline_id: str, triggered_by_user_id: int,
) -> object:
    """直接 ORM 创建一条 running 运行行（步骤运行由序列化器按空集处理）。"""
    PipelineRun = F.get_model('PipelineRun')
    now = timezone.now()
    return PipelineRun.objects.create(
        id=uuid.uuid4(),
        row_version=0,
        idempotency_key=f'run-http-{uuid.uuid4().hex}',
        pipeline_id=uuid.UUID(pipeline_id),
        project_id=project_id,
        experiment_id=None,
        triggered_by_user_id=triggered_by_user_id,
        triggered_by_is_superuser=False,
        state='running',
        started_at=now,
        finished_at=None,
        error_message=None,
        created_at=now,
        updated_at=now,
    )


@pytest.mark.django_db(transaction=True)
def test_pipeline_run_detail_http_404_and_cross_project_403() -> None:
    """运行详情 HTTP 契约：不存在 404、跨项目 403 不泄漏、本项目 200 返回真实数据。"""
    admin, admin_token = bootstrap_super_admin('pipeline-run-http-admin')
    member, member_token = bootstrap_plain_user('pipeline-run-http-member')
    other_owner, other_token = bootstrap_plain_user('pipeline-run-http-other-owner')
    grant_permissions(
        member,
        ('plugin.training-core.pipeline.read',),
        role_key=f'pipeline-run-http-member-{member.id}',
    )

    client = Client()
    project_a = post_json(
        client, '/api/plugins/training-core/projects/create',
        {'name': 'pipeline-run-http-a', 'pool_total_gpu_hours': 1.0}, token=admin_token)
    assert project_a.status_code in (200, 201), project_a.content
    project_b = post_json(
        client, '/api/plugins/training-core/projects/create',
        {'name': 'pipeline-run-http-b', 'pool_total_gpu_hours': 1.0}, token=admin_token)
    assert project_b.status_code in (200, 201), project_b.content
    project_a_id = project_a.json()['data']['id']
    project_b_id = project_b.json()['data']['id']

    pipeline_a = _create_real_pipeline(client, admin_token, project_a_id, 'run-http-pipeline-a')
    pipeline_b = _create_real_pipeline(client, admin_token, project_b_id, 'run-http-pipeline-b')
    F.add_member(project_a_id, member.id, role='viewer')

    run_a = _make_pipeline_run(
        project_id=uuid.UUID(project_a_id),
        pipeline_id=pipeline_a, triggered_by_user_id=member.id)
    run_b = _make_pipeline_run(
        project_id=uuid.UUID(project_b_id),
        pipeline_id=pipeline_b, triggered_by_user_id=other_owner.id)

    # 不存在的运行 id → 404，响应不含运行数据
    missing = get_with_token(
        client, f'/api/plugins/training-core/pipeline-runs/{uuid.uuid4()}', token=member_token)
    assert missing.status_code == 404, missing.content
    assert 'run_id' not in missing.json()

    # 跨项目读取 → 403，不泄漏运行数据
    cross = get_with_token(
        client, f'/api/plugins/training-core/pipeline-runs/{run_b.id}', token=member_token)
    assert cross.status_code == 403, cross.content
    body = cross.json()
    assert body['code'] == 'training.idor'
    assert body['message'] == '无权访问该运行'
    assert 'run_id' not in body

    # 本项目读取 → 200，返回真实运行数据
    own = get_with_token(
        client, f'/api/plugins/training-core/pipeline-runs/{run_a.id}', token=member_token)
    assert own.status_code == 200, own.content
    data = own.json()['data']
    assert data['run_id'] == str(run_a.id)
    assert data['state'] == 'running'
    assert data['pipeline_name'] == str(run_a.id)
    assert data['pipeline_version'] is None
    assert data['inputs']['entrypoints'] == []
    runs_before = F.get_model('PipelineRun').objects.count()
    events_before = F.get_model('JobOutboxEvent').objects.count()
    rejected = post_json(client, f'/api/plugins/training-core/pipelines/{pipeline_a}/run',
        {'experiment_id': str(uuid.uuid4()), 'definition_snapshot': {'format_version': 1}}, token=admin_token)
    assert rejected.status_code == 400
    assert rejected.json()['code'] == 'training.unknown_fields'
    for token in (member_token, other_token):
        denied = post_json(client, f'/api/plugins/training-core/pipelines/{pipeline_a}/run',
            {'experiment_id': str(uuid.uuid4())}, token=token)
        assert denied.status_code == 403 and denied.json()['code'] == 'PERMISSION_DENIED'
    assert F.get_model('PipelineRun').objects.count() == runs_before
    assert F.get_model('JobOutboxEvent').objects.count() == events_before
