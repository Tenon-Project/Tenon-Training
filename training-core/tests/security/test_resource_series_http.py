"""资源曲线 HTTP 端点的真实链路安全测试。

请求经 Django + DRF + 插件路由 + 沙箱分发全程，验证：

- 非项目成员访问 403（IDOR）
- 未知查询字段 400
- 非法 interval 400
- 服务不可用时降级而不是 500
- 节点范围完全由任务分配决定，不接受调用方指定
"""
from __future__ import annotations

import pytest
from django.test import Client

import training_core_test_factories as F
from training_core_test_security import (
    bootstrap_plain_user,
    bootstrap_super_admin,
    get_with_token,
)


RESOURCE_PATH = '/api/plugins/training-core/jobs/{job_id}/resource-series'


def _grant_job_read(user) -> None:
    """给用户授予任务只读权限，把失败点隔离到归属校验。"""
    from src.apps.permission_manager.models import (
        GroupPermissionNode,
        PermissionCode,
        PermissionGroup,
        UserGroupMembership,
    )

    role, _ = PermissionGroup.objects.get_or_create(
        key='training_resource_reader',
        defaults={
            'name': 'training_resource_reader',
            'builtin': False,
            'disable': False,
        },
    )
    perm, _ = PermissionCode.objects.get_or_create(
        code='plugin.training-core.job.read',
        defaults={'module_id': 'training-core', 'risk_level': 'normal'},
    )
    GroupPermissionNode.objects.get_or_create(
        group=role,
        node=perm.code,
        defaults={'value': True},
    )
    UserGroupMembership.objects.get_or_create(user=user, group=role)


def _submit_job(owner) -> str:
    """创建一条可直接查询的任务。"""
    from backend.services.submission import SubmissionService

    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    result = SubmissionService.submit(
        F.actor(owner.id, is_superuser=True),
        F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id),
    )
    return str(result.job_id)


@pytest.mark.django_db(transaction=True)
def test_resource_series_rejects_non_member():
    """跨项目访问必须 403，且错误码为 idor。"""
    owner, _ = bootstrap_super_admin(username='sb-resource-owner')
    outsider, outsider_token = bootstrap_plain_user(username='sb-resource-outsider')
    _grant_job_read(outsider)
    job_id = _submit_job(owner)

    resp = get_with_token(
        Client(), RESOURCE_PATH.format(job_id=job_id), token=outsider_token,
    )

    assert resp.status_code == 403, resp.content
    assert resp.json()['code'] == 'training.idor'


@pytest.mark.django_db(transaction=True)
def test_resource_series_rejects_unknown_query_field():
    """未知查询参数必须 400，避免调用方塞入节点选择等未声明语义。"""
    owner, token = bootstrap_super_admin(username='sb-resource-unknown-field')
    job_id = _submit_job(owner)

    resp = get_with_token(
        Client(),
        RESOURCE_PATH.format(job_id=job_id) + '?node_uuid=11111111-1111-1111-1111-111111111111',
        token=token,
    )

    assert resp.status_code == 400, resp.content


@pytest.mark.parametrize('bad_interval', ['0m', '1x', 'm', '-1m', '1m30s'])
@pytest.mark.django_db(transaction=True)
def test_resource_series_rejects_invalid_interval(bad_interval):
    """非法或落零的间隔必须 400，而不是降级成空曲线。"""
    owner, token = bootstrap_super_admin(username=f'sb-resource-interval-{abs(hash(bad_interval)) % 10000}')
    job_id = _submit_job(owner)

    resp = get_with_token(
        Client(),
        RESOURCE_PATH.format(job_id=job_id) + f'?interval={bad_interval}',
        token=token,
    )

    assert resp.status_code == 400, resp.content


@pytest.mark.django_db(transaction=True)
def test_resource_series_rejects_end_before_start():
    """结束早于开始时必须 400。"""
    owner, token = bootstrap_super_admin(username='sb-resource-window')
    job_id = _submit_job(owner)

    resp = get_with_token(
        Client(),
        RESOURCE_PATH.format(job_id=job_id) + '?start_ts=1700000000000&end_ts=1699999999000',
        token=token,
    )

    assert resp.status_code == 400, resp.content


@pytest.mark.django_db(transaction=True)
def test_resource_series_returns_envelope_for_owner():
    """所有者请求必须 200，并返回约定的三段曲线与精度元数据。"""
    owner, token = bootstrap_super_admin(username='sb-resource-owner-ok')
    job_id = _submit_job(owner)

    resp = get_with_token(
        Client(), RESOURCE_PATH.format(job_id=job_id), token=token,
    )

    assert resp.status_code == 200, resp.content
    body = resp.json()['data']
    for key in (
        'job_id', 'start_ts', 'end_ts', 'interval',
        'node_series', 'accelerator_series', 'task_series',
        'precision', 'degraded',
    ):
        assert key in body, f'响应缺少字段 {key}'
    assert set(body['precision']) == {'node', 'accelerator', 'task'}
    assert body['job_id'] == job_id


@pytest.mark.django_db(transaction=True)
def test_resource_series_degrades_without_500():
    """时序后端不可用时必须降级返回 200，而不是把异常暴露给前端。"""
    owner, token = bootstrap_super_admin(username='sb-resource-degrade')
    job_id = _submit_job(owner)

    from backend.services import resource_series as resource_service

    def boom(*args, **kwargs):
        raise RuntimeError('tdengine down')

    with pytest.MonkeyPatch.context() as patch_ctx:
        patch_ctx.setattr(resource_service, '_telemetry_rows', boom)
        resp = get_with_token(
            Client(), RESOURCE_PATH.format(job_id=job_id), token=token,
        )

    assert resp.status_code == 200, resp.content
    body = resp.json()['data']
    assert 'accelerator_series' in body
    # 分段失败必须出现在 degraded 中，让前端能提示而不是静默空图。
    assert isinstance(body['degraded'], list)