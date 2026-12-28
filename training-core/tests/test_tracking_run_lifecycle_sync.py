"""U-21 单元测试：TrackingRun 终态传播与历史数据对账。"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from django.utils import timezone as dj_timezone

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def _declared_data_plugin(monkeypatch):
    """绑定声明式 Worker 插件到当前测试的调用上下文。

    Args:
        monkeypatch: pytest 猴子补丁夹具，测试结束后自动还原绑定。
    """
    F.bind_declared_worker_plugin(monkeypatch)


def _create_job_and_run(
    *,
    user_id: int,
    job_state: str = 'running',
    run_status: str = 'running',
    finished_at=None,
):
    """创建指定状态的任务与关联 TrackingRun 存量数据。

    Args:
        user_id: 项目所有者与创建者用户 ID。
        job_state: 任务状态。
        run_status: TrackingRun 状态。
        finished_at: 可选的任务结束时间。

    Returns:
        (项目, 实验, 任务, TrackingRun) 四元组。
    """
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    TrainingJob = F.get_model('TrainingJob')
    TrackingRun = F.get_model('TrackingRun')
    now = dj_timezone.now()
    job = TrainingJob.objects.create(
        id=uuid.uuid4(),
        experiment_id=exp.id,
        project_id=project.id,
        submitted_by_user_id=user_id,
        state=job_state,
        gpu_request_json={'count': 1, 'kind': 'gpu'},
        estimated_gpu_hours=Decimal('1.0'),
        reserved_gpu_hours=Decimal('1.0'),
        max_runtime_seconds=3600,
        env_preset_version_id=env.id,
        dataset_version_ids_json=[],
        entrypoint='train.py',
        args_json=[],
        env_vars_json={},
        repro_bundle_json={},
        assigned_node_uuids_json=[],
        assigned_gpu_alloc_ids_json=[],
        idempotency_key=f'u21-{uuid.uuid4().hex}',
        submitted_at=now,
        started_at=now,
        finished_at=finished_at,
    )
    run = TrackingRun.objects.create(
        id=uuid.uuid4(),
        project_id=project.id,
        experiment_id=exp.id,
        job_id=job.id,
        name='u21-run',
        status=run_status,
        source='runner',
        created_by_user_id=user_id,
        tags_json={},
        started_at=now,
        ended_at=None if run_status == 'running' else now,
    )
    return project, exp, job, run


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ('target_job_state', 'expected_run_status'),
    [
        ('failed', 'failed'),
        ('completed', 'finished'),
        ('cancelled', 'cancelled'),
        ('preempted', 'killed'),
    ],
)
def test_job_transition_propagates_terminal_state_to_running_tracking_run(
    target_job_state: str, expected_run_status: str,
):
    """验证任务状态迁移将终态映射传播给 running 状态的 TrackingRun 并写结束时间。"""
    user_id = 850
    _project, _exp, job, run = _create_job_and_run(user_id=user_id, job_state='running', run_status='running')
    from backend import _get_plugin
    from backend.repositories.job_queries import JobQueryRepository

    repo = JobQueryRepository(_get_plugin().ctx.data)
    current = repo.get(str(job.id))
    assert current is not None
    now = dj_timezone.now()
    repo.transition(
        current,
        changes={'state': target_job_state, 'finished_at': now},
        attempt_changes={},
        event_payload={'job_id': str(job.id), 'new_state': target_job_state},
    )

    run.refresh_from_db()
    assert run.status == expected_run_status
    assert run.ended_at is not None


@pytest.mark.django_db(transaction=True)
def test_job_transition_does_not_overwrite_already_terminal_tracking_run():
    """验证已终态的 TrackingRun 不被后续任务状态迁移覆盖。"""
    user_id = 851
    _project, _exp, job, run = _create_job_and_run(user_id=user_id, job_state='running', run_status='finished')
    from backend import _get_plugin
    from backend.repositories.job_queries import JobQueryRepository

    repo = JobQueryRepository(_get_plugin().ctx.data)
    current = repo.get(str(job.id))
    assert current is not None
    repo.transition(
        current,
        changes={'state': 'failed', 'finished_at': dj_timezone.now()},
        attempt_changes={},
        event_payload={'job_id': str(job.id), 'new_state': 'failed'},
    )

    run.refresh_from_db()
    assert run.status == 'finished'


@pytest.mark.django_db(transaction=True)
def test_settlement_syncs_running_tracking_run_to_terminal_status():
    """验证结算将 running 状态的 TrackingRun 同步为对应终态并写结束时间。"""
    user_id = 852
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    spec = F.make_job_spec(
        project_id=project.id,
        experiment_id=exp.id,
        env_version_id=env.id,
        gpu_count=1,
        runtime_seconds=3600,
    )
    from backend.dtos import ActorContext
    from backend.services.settlement import SettlementService
    from backend.services.submission import SubmissionService

    submitted = SubmissionService.submit(F.actor(user_id), spec)
    TrackingRun = F.get_model('TrackingRun')
    run = TrackingRun.objects.create(
        id=uuid.uuid4(),
        project_id=project.id,
        experiment_id=exp.id,
        job_id=submitted.job_id,
        name='settle-run',
        status='running',
        source='runner',
        created_by_user_id=user_id,
        tags_json={},
    )

    SettlementService.settle(
        caller_plugin_id='training-scheduler',
        actor=ActorContext(user_id=user_id, username='', is_superuser=False),
        job_id=submitted.job_id,
        actual_gpu_hours=Decimal('0.25'),
        outcome='failed',
    )

    run.refresh_from_db()
    assert run.status == 'failed'
    assert run.ended_at is not None


@pytest.mark.django_db(transaction=True)
def test_historical_running_tracking_run_reconciles_with_failed_job_on_read_and_search():
    """验证历史存量（Job 已 failed 但 Run 仍 running）在读取、列表、分页与搜索路径上全部对账为 failed。"""
    user_id = 853
    finished_at = dj_timezone.now()
    # 模拟历史存量数据：Job 早已 failed，但 TrackingRun 仍停留在 running
    project, _exp, _job, run = _create_job_and_run(
        user_id=user_id, job_state='failed', run_status='running', finished_at=finished_at,
    )
    actor = F.actor(user_id)

    from backend.services import run_search_executor, tracking

    single = tracking.get_run(actor, str(run.id))
    assert single['status'] == 'failed'
    assert single['ended_at'] is not None

    detail = tracking.get_run_detail(actor, str(run.id))
    assert detail['status'] == 'failed'
    assert detail['ended_at'] is not None

    listed = tracking.list_runs(actor, str(project.id))
    assert listed[0]['status'] == 'failed'

    paged, total = tracking.list_runs_page(actor, str(project.id))
    assert total == 1
    assert paged[0]['status'] == 'failed'

    searched = run_search_executor.search_runs(actor, str(project.id), query='status = "failed"')
    assert searched['total'] == 1
    assert searched['items'][0]['id'] == str(run.id)
    assert searched['items'][0]['status'] == 'failed'

    still_running = run_search_executor.search_runs(actor, str(project.id), query='status = "running"')
    assert still_running['total'] == 0

    # 按状态过滤的 list_runs / list_runs_page 同样必须对账历史滞留行
    listed_failed = tracking.list_runs(actor, str(project.id), status='failed')
    assert [r['id'] for r in listed_failed] == [str(run.id)]
    assert listed_failed[0]['status'] == 'failed'

    listed_running = tracking.list_runs(actor, str(project.id), status='running')
    assert listed_running == []

    paged_failed, total_failed = tracking.list_runs_page(actor, str(project.id), status='failed')
    assert total_failed == 1
    assert paged_failed[0]['id'] == str(run.id)

    paged_running, total_running = tracking.list_runs_page(actor, str(project.id), status='running')
    assert total_running == 0
    assert paged_running == []
