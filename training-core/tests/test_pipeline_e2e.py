"""流水线 API 端到端测试，覆盖所有身份与所有场景。

运行: cd /Volumes/Projects/Tenon && pytest plugins/training-core/tests/test_pipeline_e2e.py -v
"""
from __future__ import annotations

import uuid

import pytest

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
    """准备带资源池的超管操作者上下文。

    Returns:
        ActorContext: 用户 1001 的超管身份上下文。
    """
    from backend.dtos import ActorContext
    pool = F.make_user_pool(user_id=1001, total='1000')
    return ActorContext(user_id=1001, username='e2e-user', is_superuser=True)


@pytest.fixture
def project(actor):
    """为操作者创建一个项目。

    Args:
        actor: 项目归属的操作者上下文。

    Returns:
        Project: 已入库的项目记录。
    """
    return F.make_project(owner_user_id=actor.user_id, pool_total='100')


@pytest.mark.django_db(transaction=True)
def test_pipeline_crud_and_run(actor, project):
    """端到端覆盖创建流水线、读详情、触发运行、读运行与取消运行。"""
    from backend.services import pipeline as pipeline_service
    from backend.services import _common as _C

    experiment = F.make_experiment(project_id=project.id, created_by_id=actor.user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=actor.user_id)
    spec = {'entrypoint': 'prep.py', 'env_preset_version_id': str(env.id)}

    result = pipeline_service.create_pipeline(
        actor_user_id=actor.user_id,
        project_id=str(project.id),
        name='E2E Pipeline',
        description='End-to-end test',
        steps=[
            {'name': 'Preprocess', 'step_key': 'pre', 'job_spec_json': dict(spec), 'order_index': 0},
            {'name': 'Train', 'step_key': 'train', 'job_spec_json': dict(spec), 'order_index': 1},
        ],
        edges=[
            {'from_step_key': 'pre', 'to_step_key': 'train'},
        ],
    )
    pipeline_id = result['pipeline_id']
    assert result['is_valid'] is True
    assert result['step_count'] == 2
    assert result['edge_count'] == 1

    detail = pipeline_service.get_pipeline(pipeline_id)
    assert detail['pipeline_id'] == pipeline_id
    assert len(detail['steps']) == 2
    assert len(detail['edges']) == 1
    assert detail['is_valid'] is True

    Pipeline = F.get_model('Pipeline')
    pipelines = list(Pipeline.objects.filter(project_id=project.id))
    assert len(pipelines) == 1

    # 触发 pipeline run 必须选择实验；入口步骤会真实派发任务。
    run_result = pipeline_service.trigger_pipeline_run(
        actor_user_id=actor.user_id,
        pipeline_id=pipeline_id,
        experiment_id=str(experiment.id),
    )
    run_id = run_result['run_id']
    assert run_result['state'] == 'running'
    # 触发后入口步骤真实派发任务
    assert len(run_result['dispatched_jobs']) == 1

    run_detail = pipeline_service.get_pipeline_run(run_id)
    assert run_detail['run_id'] == run_id
    assert run_detail['state'] == 'running'
    assert len(run_detail['steps']) == 2
    # 入口步骤已派发（running），第二步等待依赖
    step_states = {s['step_key']: s['state'] for s in run_detail['steps']}
    assert step_states['pre'] == 'running'
    assert step_states['train'] == 'waiting_deps'

    # 取消必须同时回收已派发的入口步骤任务。
    cancel_result = pipeline_service.cancel_pipeline_run(run_id=run_id)
    assert cancel_result['state'] == 'cancelled'
    assert cancel_result['cancelled_jobs'] == run_result['dispatched_jobs']

    run_detail = pipeline_service.get_pipeline_run(run_id)
    assert run_detail['state'] == 'cancelled'


@pytest.mark.django_db(transaction=True)
def test_pipeline_list_empty_project(actor, project):
    """空项目下查询流水线返回空结果。"""
    from backend.services import _common as _C
    Pipeline = F.get_model('Pipeline')
    pipelines = list(Pipeline.objects.filter(project_id=project.id))
    assert len(pipelines) == 0


@pytest.mark.django_db(transaction=True)
def test_pipeline_dag_validation(actor, project):
    """环形依赖被识别为非法，流水线仍创建但 is_valid 为假。"""
    from backend.services import pipeline as pipeline_service

    env = F.make_env_preset_version(project_id=project.id, created_by_id=actor.user_id)
    spec = {'entrypoint': 'step.py', 'env_preset_version_id': str(env.id)}
    result = pipeline_service.create_pipeline(
        actor_user_id=actor.user_id,
        project_id=str(project.id),
        name='Circular Pipeline',
        steps=[
            {'name': 'A', 'step_key': 'a', 'job_spec_json': dict(spec), 'order_index': 0},
            {'name': 'B', 'step_key': 'b', 'job_spec_json': dict(spec), 'order_index': 1},
        ],
        edges=[
            {'from_step_key': 'a', 'to_step_key': 'b'},
            {'from_step_key': 'b', 'to_step_key': 'a'},
        ],
    )
    assert result['is_valid'] is False
    assert result['step_count'] == 2
