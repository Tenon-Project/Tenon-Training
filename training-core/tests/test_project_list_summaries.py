"""项目列表页聚合指标测试（P01 UI/UX 重构）。

覆盖：
1. service project_list_summaries 的 member/experiment/running_job 计数
2. current_user_role 与 can_manage_project（owner / developer / 外部用户 / superuser）
3. running_job_count 只统计 ACTIVE 状态（allocating/dispatching/running）
4. HTTP 列表行包含聚合字段（依赖 Redis，沙箱缺 Redis 时 503）
"""
from __future__ import annotations

import uuid
from decimal import Decimal
from datetime import timedelta

import pytest
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.db import connection
from django.utils import timezone as dj_timezone

import training_core_test_factories as F
from training_core_test_security import (
    bootstrap_plain_user,
    bootstrap_super_admin,
    grant_permissions,
    get_with_token,
)


@pytest.fixture(autouse=True)
def _declared_plugin(monkeypatch):
    """绑定声明式 Worker 插件到当前测试的调用上下文。

    Args:
        monkeypatch: pytest 猴子补丁夹具，测试结束后自动还原绑定。
    """
    return F.bind_declared_worker_plugin(monkeypatch)


def _po():
    """在测试函数内按序导入服务层：先 project 完成初始化，再取 project_operations。

    插件宿主会在 `plugins.training-core.backend.*` 命名空间加载同一批模块；
    测试模块顶层导入会早于宿主加载完成，产生两套类对象（isinstance 失败）。
    与本套件其余测试一致，统一在测试函数内导入。
    """
    from backend.services import project  # noqa: F401  # 先完成 project 初始化（project ↔ project_operations 循环导入顺序）
    from backend.services import project_operations as operations

    return operations


def _require_http_auth_backend(resp):
    """沙箱环境无 Redis 时 JWT 认证中间件返回 503（AUTH_BACKEND_UNAVAILABLE）。

    HTTP 层断言依赖真实认证后端；该签名出现时按“环境阻断”跳过，
    不得视为通过（禁止制造虚假通过）。
    """
    if resp.status_code == 503 and b'AUTH_BACKEND_UNAVAILABLE' in resp.content:
        pytest.skip('环境阻断：沙箱无 Redis，JWT 认证后端不可用（HTTP 503）')


def _make_job(*, project, exp, env, user_id: int, state: str):
    """创建指定状态的训练任务记录，用于列表聚合指标测试。

    Args:
        project: 任务所属项目。
        exp: 任务所属实验。
        env: 任务使用的训练环境预设版本。
        user_id: 任务提交者用户 ID。
        state: 任务初始状态。

    Returns:
        创建出的 TrainingJob 实例。
    """
    TrainingJob = F.get_model('TrainingJob')
    return TrainingJob.objects.create(
        id=uuid.uuid4(),
        experiment_id=exp.id,
        project_id=project.id,
        submitted_by_user_id=user_id,
        state=state,
        gpu_request_json={'count': 1, 'kind': 'gpu'},
        estimated_gpu_hours=Decimal('2.0'),
        reserved_gpu_hours=Decimal('2.0'),
        actual_gpu_hours=Decimal('0.0'),
        max_runtime_seconds=3600,
        env_preset_version_id=env.id,
        dataset_version_ids_json=[],
        entrypoint='train.py',
        args_json=[],
        env_vars_json={},
        repro_bundle_json={'git_commit_sha': 'a' * 40, 'image_digest_at_submit': 'sha256:a', 'seed': 42},
        assigned_node_uuids_json=[],
        assigned_gpu_alloc_ids_json=[],
        idempotency_key=f'test-p01-{uuid.uuid4().hex}',
        submitted_at=dj_timezone.now(),
    )


@pytest.mark.django_db(transaction=True)
def test_project_list_summaries_counts_and_roles():
    """验证项目列表聚合的成员/实验/运行中/总任务计数、项目状态与角色摘要（owner/developer/外部用户）。"""
    F.make_user_pool(user_id=510, total=None)
    F.make_user_pool(user_id=511, total=None)
    F.make_user_pool(user_id=512, total=None)
    project = F.make_project(owner_user_id=510, pool_total='100')
    F.add_member(project.id, 511, role='developer')

    exp = F.make_experiment(project_id=project.id, created_by_id=510)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=510)
    _make_job(project=project, exp=exp, env=env, user_id=510, state='running')
    _make_job(project=project, exp=exp, env=env, user_id=510, state='completed')
    _make_job(project=project, exp=exp, env=env, user_id=510, state='queued')

    po = _po()
    rows, _total = po.list_projects_page(F.actor(510), page=1, page_size=50)
    summaries = po.project_list_summaries(F.actor(510), rows)

    row = summaries[str(project.id)]
    assert row['member_count'] == 2  # owner + developer
    assert row['experiment_count'] == 1
    assert row['running_job_count'] == 1  # 仅 running 属于 ACTIVE
    assert row['total_job_count'] == 3
    assert row['project_status'] == 'running'
    assert row['job_status_counts'] == {
        'running': 1, 'queued': 1, 'completed': 1, 'error': 0,
    }
    assert row['current_user_role'] == 'owner'
    assert row['can_manage_project'] is True

    developer_rows, _ = po.list_projects_page(F.actor(511), page=1, page_size=50)
    dev_summary = po.project_list_summaries(F.actor(511), developer_rows)
    dev_row = dev_summary[str(project.id)]
    assert dev_row['current_user_role'] == 'developer'
    assert dev_row['can_manage_project'] is False

    outsider_rows, _ = po.list_projects_page(F.actor(512), page=1, page_size=500)
    outsider_summary = po.project_list_summaries(F.actor(512), outsider_rows)
    assert str(project.id) not in outsider_summary  # 外部用户列表不可见该项目


@pytest.mark.django_db(transaction=True)
def test_project_list_summaries_superuser_role():
    """验证 superuser 的项目角色显示为 superuser 且可管理项目，无任务项目状态为 idle。"""
    owner, _ = bootstrap_super_admin(username='sb-p01-sum-admin')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')

    po = _po()
    # F.actor 默认 is_superuser=False；显式构造 superuser actor 验证 superuser 分支
    from backend.dtos import ActorContext

    admin_actor = ActorContext(user_id=owner.id, username='sb-p01-sum-admin', is_superuser=True)
    rows, _ = po.list_projects_page(admin_actor, page=1, page_size=50)
    summaries = po.project_list_summaries(admin_actor, rows)
    row = summaries[str(project.id)]
    assert row['current_user_role'] == 'superuser'
    assert row['can_manage_project'] is True
    assert row['project_status'] == 'idle'


@pytest.mark.django_db(transaction=True)
def test_project_list_summaries_empty_dtos():
    """验证空项目行集合返回空摘要字典。"""
    po = _po()
    assert po.project_list_summaries(F.actor(1), ()) == {}


@pytest.mark.django_db(transaction=True)
def test_project_list_summaries_uses_constant_batch_queries():
    """回归 F-15：一页多个项目不能退化为每行四次 DB 查询。"""
    F.make_user_pool(user_id=530, total=None)
    F.make_user_pool(user_id=531, total=None)
    projects = [F.make_project(owner_user_id=530, pool_total='100') for _ in range(3)]
    for project in projects:
        F.add_member(project.id, 531, role='developer')

    po = _po()
    rows, _ = po.list_projects_page(F.actor(531), page=1, page_size=50)
    with CaptureQueriesContext(connection) as captured:
        summaries = po.project_list_summaries(F.actor(531), rows)

    assert set(summaries) == {str(project.id) for project in projects}
    # 成员/实验/活动/排队/完成/异常/全部任务及两条最新终态时间；SDK 的一页成员角色
    # 读取会执行 count + select 两条；后台删除状态和原发起人最近失败状态
    # 均按页批量读取，共多两组 count + select，不随项目数增长。
    assert len(captured) == 15
    with CaptureQueriesContext(connection) as one_project:
        po.project_list_summaries(F.actor(531), rows[:1])
    assert len(one_project) == len(captured)


@pytest.mark.django_db(transaction=True)
def test_project_list_http_rows_include_summaries():
    """验证 HTTP 项目列表行包含聚合字段（成员/实验/运行中计数、项目状态、角色与管理权限）。"""
    user, token = bootstrap_super_admin(username='sb-p01-list')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=user.id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user.id)
    _make_job(project=project, exp=exp, env=env, user_id=user.id, state='dispatching')

    client = Client()
    resp = get_with_token(client, '/api/plugins/training-core/projects?pageSize=50', token=token)
    _require_http_auth_backend(resp)
    assert resp.status_code == 200, resp.content
    rows = {str(row['id']): row for row in resp.json()['data']['list']}
    row = rows[str(project.id)]
    assert row['member_count'] == 1
    assert row['experiment_count'] == 1
    assert row['running_job_count'] == 1  # dispatching 属于 ACTIVE
    assert row['total_job_count'] == 1
    assert row['project_status'] == 'running'
    assert row['job_status_counts']['running'] == 1
    assert row['current_user_role'] in {'superuser', 'owner'}
    assert row['can_manage_project'] is True


@pytest.mark.django_db(transaction=True)
def test_project_list_http_requires_authentication():
    """无 token 请求必须被认证层拒绝（401/403），不泄漏任何项目行。"""
    owner, _ = bootstrap_super_admin(username='sb-p01-list-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    F.make_project(owner_user_id=owner.id, pool_total='100')

    client = Client()
    resp = client.get('/api/plugins/training-core/projects')
    assert resp.status_code in (401, 403), resp.content


@pytest.mark.django_db(transaction=True)
def test_project_status_not_error_when_some_jobs_succeeded():
    """历史失败任务不应把项目永久标成「异常」。

    项目是容器不是任务。只要曾出现一次失败就判 project_status='error'，
    会让一个完全可用、之后还成功跑过任务的项目在列表页永远是红色，
    与详情页显示的「可用」自相矛盾。
    """
    F.make_user_pool(user_id=520, total=None)
    project = F.make_project(owner_user_id=520, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=520)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=520)
    _make_job(project=project, exp=exp, env=env, user_id=520, state='failed')
    _make_job(project=project, exp=exp, env=env, user_id=520, state='completed')

    po = _po()
    rows, _total = po.list_projects_page(F.actor(520), page=1, page_size=50)
    row = po.project_list_summaries(F.actor(520), rows)[str(project.id)]

    assert row['job_status_counts']['error'] == 1
    assert row['job_status_counts']['completed'] == 1
    assert row['project_status'] == 'idle', (
        '有成功任务的项目不应因历史失败任务被判为异常'
    )


@pytest.mark.django_db(transaction=True)
def test_project_status_error_when_every_job_failed():
    """从未成功过、只有失败任务的项目仍然标记异常。"""
    F.make_user_pool(user_id=521, total=None)
    project = F.make_project(owner_user_id=521, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=521)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=521)
    _make_job(project=project, exp=exp, env=env, user_id=521, state='failed')

    po = _po()
    rows, _total = po.list_projects_page(F.actor(521), page=1, page_size=50)
    row = po.project_list_summaries(F.actor(521), rows)[str(project.id)]

    assert row['project_status'] == 'error'


@pytest.mark.django_db(transaction=True)
def test_preempted_jobs_do_not_mark_project_as_error():
    """被抢占不是失败，不应让项目显示「异常」。

    PREEMPTED 是资源竞争下的正常调度结果（低优先级任务让位）。把它算进
    error 桶会让一个完全合规、正常被抢占的项目在列表页显示红色「异常」。
    """
    F.make_user_pool(user_id=522, total=None)
    project = F.make_project(owner_user_id=522, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=522)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=522)
    _make_job(project=project, exp=exp, env=env, user_id=522, state='preempted')

    po = _po()
    rows, _total = po.list_projects_page(F.actor(522), page=1, page_size=50)
    row = po.project_list_summaries(F.actor(522), rows)[str(project.id)]

    assert row['job_status_counts']['error'] == 0, (
        '被抢占的任务不应计入 error 桶'
    )
    assert row['project_status'] != 'error'


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(('states', 'expected'), [
    ((), 'idle'),
    (('completed',), 'idle'),
    (('failed', 'completed'), 'idle'),
    (('completed', 'failed'), 'error'),
    (('failed', 'cancelled'), 'idle'),
    (('failed', 'preempted'), 'idle'),
    (('failed', 'queued'), 'running'),
    (('failed', 'allocating'), 'running'),
    (('failed', 'dispatching'), 'running'),
    (('failed', 'pending_approval'), 'running'),
    (('failed', 'pending_approval_unavailable'), 'running'),
    (('failed', 'blocked_no_runner'), 'running'),
    (('running', 'failed'), 'running'),
])
def test_activity_status_uses_latest_job_and_active_priority(states, expected):
    """验证项目活动状态由 ACTIVE 任务优先、否则由最新终态任务决定，且 include_activity_status=False 时不计算。"""
    F.make_user_pool(user_id=523, total=None)
    project = F.make_project(owner_user_id=523, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=523)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=523)
    timestamp = dj_timezone.now() - timedelta(days=1)
    for index, state in enumerate(states):
        job = _make_job(project=project, exp=exp, env=env, user_id=523, state=state)
        F.get_model('TrainingJob').objects.filter(id=job.id).update(submitted_at=timestamp + timedelta(seconds=index))
    po = _po()
    rows, _ = po.list_projects_page(F.actor(523), page=1, page_size=50)
    summary = po.project_list_summaries(F.actor(523), rows)[str(project.id)]
    assert summary['project_status'] == expected
    assert summary['total_job_count'] == len(states)
    no_activity = po.project_list_summaries(F.actor(523), rows, include_activity_status=False)[str(project.id)]
    assert no_activity['project_status'] is None
    assert no_activity['job_status_counts'] == summary['job_status_counts']


@pytest.mark.django_db(transaction=True)
def test_activity_status_same_submission_time_does_not_invent_failure_order():
    """验证提交时间相同的成功与失败任务不会因臆造先后顺序把项目误判为异常。"""
    F.make_user_pool(user_id=524, total=None)
    project = F.make_project(owner_user_id=524, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=524)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=524)
    for state in ('completed', 'failed'):
        _make_job(project=project, exp=exp, env=env, user_id=524, state=state)
    F.get_model('TrainingJob').objects.filter(project_id=project.id).update(submitted_at=dj_timezone.now())
    po = _po()
    rows, _ = po.list_projects_page(F.actor(524), page=1, page_size=50)
    assert po.project_list_summaries(F.actor(524), rows)[str(project.id)]['project_status'] == 'idle'
