"""业务场景+故障恢复测试 — Pipeline DAG 完整生命周期.

覆盖:
1. 线性流水线全成功: preprocess → train → evaluate
2. 步骤失败: step1 失败，下游被跳过
3. 步骤重试: step 失败后重试成功
4. 流水线取消: 执行中取消
"""
from __future__ import annotations

import uuid as uuid_mod

import pytest

from backend.services import _common as _C
from backend.services.pipeline import (
    advance_pipeline_run,
    cancel_pipeline_run,
    create_pipeline,
    get_pipeline,
    get_pipeline_lineage,
    get_pipeline_run,
    mark_step_failed,
    trigger_pipeline_run,
)
import training_core_test_factories as F


@pytest.fixture(autouse=True)
def declared_pipeline_data(monkeypatch):
    """为每个用例绑定声明式数据上下文的 worker 插件。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。
    """
    F.bind_declared_worker_plugin(monkeypatch)


@pytest.fixture
def actor():
    """准备带资源池的普通用户操作者上下文。

    Returns:
        ActorContext: 用户 3001 的非超管身份上下文。
    """
    from backend.dtos import ActorContext
    pool = F.make_user_pool(user_id=3001, total='1000')
    return ActorContext(user_id=3001, username='scenario-user', is_superuser=False)


@pytest.fixture
def project(actor):
    """创建场景项目并把操作者登记为属主成员。

    Args:
        actor: 项目归属的操作者上下文。

    Returns:
        Project: 已入库并带属主成员关系的项目记录。
    """
    Project = F.get_model('Project')
    project = Project.objects.create(
        id=uuid_mod.uuid4(),
        name='Scenario Project',
        slug='scenario',
        owner_user_id=actor.user_id,
        budget_source_user_id=actor.user_id,
        pool_total_gpu_hours=100,
        created_by_id=actor.user_id,
    )
    ProjectMember = F.get_model('ProjectMember')
    ProjectMember.objects.create(project_id=project.id, user_id=actor.user_id, role='owner')
    return project


@pytest.fixture
def experiment(project, actor):
    """触发运行必须归属的实验。"""
    return F.make_experiment(project_id=project.id, created_by_id=actor.user_id)


@pytest.fixture
def env_version(project, actor):
    """步骤 job_spec 引用的环境版本。"""
    return F.make_env_preset_version(project_id=project.id, created_by_id=actor.user_id)


def _step_spec(env_version) -> dict:
    """构造可真实派发的步骤 job_spec。"""
    return {'entrypoint': 'step.py', 'env_preset_version_id': str(env_version.id)}


def _step_id_from_key(pipeline_id, step_key):
    """从流水线详情中按 step_key 查找步骤标识。

    Args:
        pipeline_id: 流水线标识。
        step_key: 步骤键名。

    Returns:
        str: 匹配的步骤标识。

    Raises:
        ValueError: 流水线中不存在该步骤键时抛出。
    """
    detail = get_pipeline(pipeline_id)
    for s in detail['steps']:
        if s['step_key'] == step_key:
            return s['step_id']
    raise ValueError(f'Step key not found: {step_key}')


@pytest.mark.django_db(transaction=True)
def test_linear_pipeline_all_success(actor, project, experiment, env_version):
    """preprocess → train → evaluate: 所有步骤成功，流水线最终 completed。"""
    result = create_pipeline(
        actor_user_id=actor.user_id,
        project_id=str(project.id),
        name='Linear Success',
        steps=[
            {'name': 'Preprocess', 'step_key': 'pre', 'job_spec_json': _step_spec(env_version), 'order_index': 0},
            {'name': 'Train', 'step_key': 'train', 'job_spec_json': _step_spec(env_version), 'order_index': 1},
            {'name': 'Evaluate', 'step_key': 'eval', 'job_spec_json': _step_spec(env_version), 'order_index': 2},
        ],
        edges=[
            {'from_step_key': 'pre', 'to_step_key': 'train'},
            {'from_step_key': 'train', 'to_step_key': 'eval'},
        ],
    )
    pipeline_id = result['pipeline_id']

    run = trigger_pipeline_run(
        actor_user_id=actor.user_id, pipeline_id=pipeline_id,
        experiment_id=str(experiment.id))
    run_id = run['run_id']

    # 入口步骤触发后即真实派发任务（running），下游等待依赖
    assert len(run['dispatched_jobs']) == 1
    detail = get_pipeline_run(run_id)
    assert detail['pipeline_name'] == 'Linear Success'
    assert detail['pipeline_version'] == 1
    step_states = {s['step_key']: s['state'] for s in detail['steps']}
    assert {s['step_key']: s['retry_limit'] for s in detail['steps']}['pre'] == 0
    assert step_states['pre'] == 'running'
    assert step_states['train'] == 'waiting_deps'
    assert step_states['eval'] == 'waiting_deps'

    pre_step_id = _step_id_from_key(pipeline_id, 'pre')
    advance_pipeline_run(run_id=run_id, completed_step_id=pre_step_id)
    detail = get_pipeline_run(run_id)
    step_states = {s['step_key']: s['state'] for s in detail['steps']}
    assert step_states['pre'] == 'completed'
    assert step_states['train'] == 'pending'  # 依赖已解除阻塞
    assert step_states['eval'] == 'waiting_deps'

    train_step_id = _step_id_from_key(pipeline_id, 'train')
    advance_pipeline_run(run_id=run_id, completed_step_id=train_step_id)
    detail = get_pipeline_run(run_id)
    step_states = {s['step_key']: s['state'] for s in detail['steps']}
    assert step_states['train'] == 'completed'
    assert step_states['eval'] == 'pending'  # 依赖已解除阻塞

    eval_step_id = _step_id_from_key(pipeline_id, 'eval')
    advance_pipeline_run(run_id=run_id, completed_step_id=eval_step_id)
    detail = get_pipeline_run(run_id)
    step_states = {s['step_key']: s['state'] for s in detail['steps']}
    assert step_states['eval'] == 'completed'
    assert detail['state'] == 'completed'


@pytest.mark.django_db(transaction=True)
def test_pipeline_lineage_rejects_run_from_a_different_pipeline(
        actor, project, experiment, env_version):
    """血缘查询的 run 必须属于被查询的流水线，避免跨流水线数据泄漏。"""
    first = create_pipeline(
        actor_user_id=actor.user_id, project_id=str(project.id), name='First',
        steps=[{'name': 'First step', 'step_key': 'first',
                'job_spec_json': _step_spec(env_version), 'order_index': 0}],
    )
    second = create_pipeline(
        actor_user_id=actor.user_id, project_id=str(project.id), name='Second',
        steps=[{'name': 'Second step', 'step_key': 'second',
                'job_spec_json': _step_spec(env_version), 'order_index': 0}],
    )
    run = trigger_pipeline_run(
        actor_user_id=actor.user_id, pipeline_id=first['pipeline_id'],
        experiment_id=str(experiment.id))

    with pytest.raises(Exception, match='运行不存在'):
        get_pipeline_lineage(second['pipeline_id'], run_id=run['run_id'])


@pytest.mark.django_db(transaction=True)
def test_pipeline_failure_skips_downstream(actor, project, experiment, env_version):
    """preprocess 失败，train 被 mark_step_failed 自动标记为 skipped。"""
    result = create_pipeline(
        actor_user_id=actor.user_id,
        project_id=str(project.id),
        name='Failure Cascade',
        steps=[
            {'name': 'Preprocess', 'step_key': 'pre', 'job_spec_json': _step_spec(env_version), 'order_index': 0},
            {'name': 'Train', 'step_key': 'train', 'job_spec_json': _step_spec(env_version), 'order_index': 1},
        ],
        edges=[
            {'from_step_key': 'pre', 'to_step_key': 'train'},
        ],
    )
    pipeline_id = result['pipeline_id']

    run = trigger_pipeline_run(
        actor_user_id=actor.user_id, pipeline_id=pipeline_id,
        experiment_id=str(experiment.id))
    run_id = run['run_id']

    pre_step_id = _step_id_from_key(pipeline_id, 'pre')
    mark_step_failed(run_id=run_id, step_id=pre_step_id, error_message='OOM')
    detail = get_pipeline_run(run_id)
    step_states = {s['step_key']: s['state'] for s in detail['steps']}
    assert step_states['pre'] == 'failed'
    assert step_states['train'] == 'skipped'
    # 所有步骤均已进入终态，流水线运行应判为 failed
    assert detail['state'] == 'failed'


@pytest.mark.django_db(transaction=True)
def test_pipeline_step_retry_then_success(actor, project, experiment, env_version):
    """step 有 retry_limit，失败后通过 mark_step_failed 自动重试。"""
    result = create_pipeline(
        actor_user_id=actor.user_id,
        project_id=str(project.id),
        name='Retry Pipeline',
        steps=[
            {'name': 'Preprocess', 'step_key': 'pre', 'job_spec_json': _step_spec(env_version), 'order_index': 0, 'retry_limit': 2},
            {'name': 'Train', 'step_key': 'train', 'job_spec_json': _step_spec(env_version), 'order_index': 1},
        ],
        edges=[
            {'from_step_key': 'pre', 'to_step_key': 'train'},
        ],
    )
    pipeline_id = result['pipeline_id']

    run = trigger_pipeline_run(
        actor_user_id=actor.user_id, pipeline_id=pipeline_id,
        experiment_id=str(experiment.id))
    run_id = run['run_id']

    pre_step_id = _step_id_from_key(pipeline_id, 'pre')

    # 首次失败应触发重试（状态保持 pending，retry_attempt=1）
    retry_result = mark_step_failed(run_id=run_id, step_id=pre_step_id, error_message='Disk full')
    assert retry_result['action'] == 'retry'
    assert retry_result['retry_attempt'] == 1

    detail = get_pipeline_run(run_id)
    step_states = {s['step_key']: s['state'] for s in detail['steps']}
    assert step_states['pre'] == 'pending'  # 已重试
    assert step_states['train'] == 'waiting_deps'

    # 让重试后的步骤成功
    advance_pipeline_run(run_id=run_id, completed_step_id=pre_step_id)
    detail = get_pipeline_run(run_id)
    step_states = {s['step_key']: s['state'] for s in detail['steps']}
    assert step_states['pre'] == 'completed'
    assert step_states['train'] == 'pending'  # 依赖已解除阻塞

    train_step_id = _step_id_from_key(pipeline_id, 'train')
    advance_pipeline_run(run_id=run_id, completed_step_id=train_step_id)
    detail = get_pipeline_run(run_id)
    assert detail['state'] == 'completed'


@pytest.mark.django_db(transaction=True)
def test_pipeline_run_cancellation(actor, project, experiment, env_version):
    """执行中取消流水线，已派发任务必须回收。"""
    result = create_pipeline(
        actor_user_id=actor.user_id,
        project_id=str(project.id),
        name='Cancel Pipeline',
        steps=[
            {'name': 'Preprocess', 'step_key': 'pre', 'job_spec_json': _step_spec(env_version), 'order_index': 0},
            {'name': 'Train', 'step_key': 'train', 'job_spec_json': _step_spec(env_version), 'order_index': 1},
        ],
        edges=[
            {'from_step_key': 'pre', 'to_step_key': 'train'},
        ],
    )
    pipeline_id = result['pipeline_id']

    run = trigger_pipeline_run(
        actor_user_id=actor.user_id, pipeline_id=pipeline_id,
        experiment_id=str(experiment.id))
    run_id = run['run_id']

    # 入口步骤任务仍在执行时取消：必须回收已派发任务
    cancel_result = cancel_pipeline_run(run_id=run_id)
    assert cancel_result['state'] == 'cancelled'
    assert cancel_result['cancelled_jobs'] == run['dispatched_jobs']

    # Verify run state：全部未终态步骤（含已完成/未开始）都收敛为 cancelled
    detail = get_pipeline_run(run_id)
    assert detail['state'] == 'cancelled'
    for s in detail['steps']:
        assert s['state'] == 'cancelled'

    # 终态运行的取消请求被拒绝（幂等与终态守卫）
    with pytest.raises(Exception, match='终态'):
        cancel_pipeline_run(run_id=run_id)


@pytest.mark.django_db(transaction=True)
def test_empty_pipeline_trigger_rejected(actor, project, experiment):
    """没有步骤的流水线不能触发。DAG 校验时即拒绝。"""
    result = create_pipeline(
        actor_user_id=actor.user_id,
        project_id=str(project.id),
        name='Empty Pipeline',
        steps=[],
        edges=[],
    )
    pipeline_id = result['pipeline_id']
    assert result['is_valid'] is False  # 空 DAG 属于非法定义

    # 触发应抛异常（跨模块导入时异常类身份可能不同，故捕获任意异常）
    try:
        trigger_pipeline_run(
            actor_user_id=actor.user_id, pipeline_id=pipeline_id,
            experiment_id=str(experiment.id))
        assert False, 'Expected exception for empty pipeline'
    except Exception as e:
        assert '未通过 DAG 校验' in str(e) or '没有步骤' in str(e) or '至少需要一个步骤' in str(e)


@pytest.mark.django_db(transaction=True)
def test_diamond_pipeline_waits_for_both_branches(actor, project, experiment, env_version):
    """Diamond: A → B / C → D。D 必须等 B 和 C 都完成才 unblock。"""
    result = create_pipeline(
        actor_user_id=actor.user_id,
        project_id=str(project.id),
        name='Diamond Pipeline',
        steps=[
            {'name': 'A', 'step_key': 'a', 'job_spec_json': _step_spec(env_version), 'order_index': 0},
            {'name': 'B', 'step_key': 'b', 'job_spec_json': _step_spec(env_version), 'order_index': 1},
            {'name': 'C', 'step_key': 'c', 'job_spec_json': _step_spec(env_version), 'order_index': 2},
            {'name': 'D', 'step_key': 'd', 'job_spec_json': _step_spec(env_version), 'order_index': 3},
        ],
        edges=[
            {'from_step_key': 'a', 'to_step_key': 'b'},
            {'from_step_key': 'a', 'to_step_key': 'c'},
            {'from_step_key': 'b', 'to_step_key': 'd'},
            {'from_step_key': 'c', 'to_step_key': 'd'},
        ],
    )
    pipeline_id = result['pipeline_id']

    run = trigger_pipeline_run(
        actor_user_id=actor.user_id, pipeline_id=pipeline_id,
        experiment_id=str(experiment.id))
    run_id = run['run_id']

    # 先完成 A
    a_step_id = _step_id_from_key(pipeline_id, 'a')
    advance_pipeline_run(run_id=run_id, completed_step_id=a_step_id)
    detail = get_pipeline_run(run_id)
    step_states = {s['step_key']: s['state'] for s in detail['steps']}
    assert step_states['b'] == 'pending'
    assert step_states['c'] == 'pending'
    assert step_states['d'] == 'waiting_deps'

    # 只完成 B，D 仍应等待 C
    b_step_id = _step_id_from_key(pipeline_id, 'b')
    advance_pipeline_run(run_id=run_id, completed_step_id=b_step_id)
    detail = get_pipeline_run(run_id)
    step_states = {s['step_key']: s['state'] for s in detail['steps']}
    assert step_states['d'] == 'waiting_deps'  # 仍在等待 C

    # 完成 C，D 才解锁
    c_step_id = _step_id_from_key(pipeline_id, 'c')
    advance_pipeline_run(run_id=run_id, completed_step_id=c_step_id)
    detail = get_pipeline_run(run_id)
    step_states = {s['step_key']: s['state'] for s in detail['steps']}
    assert step_states['d'] == 'pending'

    d_step_id = _step_id_from_key(pipeline_id, 'd')
    advance_pipeline_run(run_id=run_id, completed_step_id=d_step_id)
    detail = get_pipeline_run(run_id)
    assert detail['state'] == 'completed'
