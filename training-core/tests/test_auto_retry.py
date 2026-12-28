"""作业自动重试：失败类型门控、退避、幂等扫描与耗尽标记。"""
from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def _declared_worker(monkeypatch):
    """绑定已声明的 worker 插件并返回其上下文。"""
    return F.bind_declared_worker_plugin(monkeypatch)


def _make_policy_job(*, user_id: int, failure_type='infrastructure', failure_reason='node offline', backoff=0, max_attempts=2):
    """构造已结算失败且带自动重试策略的作业，返回 (项目, 作业)。"""
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)

    from backend.models import JobState
    from backend.services.settlement import SettlementService
    from backend.services.submission import SubmissionService

    result = SubmissionService.submit(
        F.actor(user_id),
        F.make_job_spec(
            project_id=project.id,
            experiment_id=exp.id,
            env_version_id=env.id,
            auto_retry_enabled=True,
            auto_retry_max_attempts=max_attempts,
            auto_retry_backoff_seconds=backoff,
        ),
    )
    TrainingJob = F.get_model('TrainingJob')
    TrainingJob.objects.filter(id=result.job_id).update(state=JobState.RUNNING)
    SettlementService.settle(
        caller_plugin_id='training-scheduler',
        actor=F.actor(user_id),
        job_id=result.job_id,
        actual_gpu_hours=Decimal('0.250000'),
        outcome=JobState.FAILED,
    )
    older = timezone.now() - timedelta(seconds=120)
    TrainingJob.objects.filter(id=result.job_id).update(
        failure_type=failure_type,
        failure_reason=failure_reason,
        exit_code=1,
        state_changed_at=older,
        finished_at=older,
    )
    return project, TrainingJob.objects.get(id=result.job_id)


@pytest.mark.django_db(transaction=True)
def test_auto_retry_retries_infrastructure_failure_after_settlement(_declared_worker):
    """验证基础设施失败在结算后自动重试：派生子任务继承谱系与工作区，GPU 池计数正确。"""
    project, source = _make_policy_job(user_id=301, failure_type='node_offline', backoff=0)
    source_workspace_id = uuid.uuid4()
    TrainingJob = F.get_model('TrainingJob')
    TrainingJob.objects.filter(id=source.id).update(
        source_workspace_id=source_workspace_id,
    )

    from backend.services.auto_retry import attempt_auto_retry

    decision = attempt_auto_retry(_declared_worker.ctx.data, str(source.id), now=timezone.now())

    assert decision.action == 'retried'
    child = TrainingJob.objects.get(id=decision.retry_job_id)
    assert str(child.parent_job_id) == str(source.id)
    assert str(child.derived_from_job_id) == str(source.id)
    assert child.retry_attempt == 1
    assert child.lineage_kind == 'retry'
    assert child.source_workspace_id == source_workspace_id
    assert child.auto_retry_enabled is True
    project.refresh_from_db()
    assert project.pool_reserved_gpu_hours == Decimal('1.000000')
    assert project.pool_used_gpu_hours == Decimal('0.250000')


@pytest.mark.django_db(transaction=True)
def test_auto_retry_skips_user_code_failure_by_default(_declared_worker):
    """验证用户代码失败默认不自动重试，不产生派生任务。"""
    _, source = _make_policy_job(user_id=302, failure_type='user_code', failure_reason='Traceback: boom', backoff=0)

    from backend.services.auto_retry import attempt_auto_retry

    decision = attempt_auto_retry(_declared_worker.ctx.data, str(source.id), now=timezone.now())

    assert decision.action == 'skipped'
    assert decision.reason == 'failure_type_not_retryable'
    TrainingJob = F.get_model('TrainingJob')
    assert TrainingJob.objects.filter(derived_from_job_id=source.id, lineage_kind='retry').count() == 0


@pytest.mark.django_db(transaction=True)
def test_auto_retry_respects_backoff(_declared_worker):
    """验证退避窗口未到期的作业被跳过（backoff_not_due）。"""
    _, source = _make_policy_job(user_id=303, failure_type='infrastructure', backoff=300)

    from backend.services.auto_retry import attempt_auto_retry

    decision = attempt_auto_retry(_declared_worker.ctx.data, str(source.id), now=timezone.now())

    assert decision.action == 'skipped'
    assert decision.reason == 'backoff_not_due'


@pytest.mark.django_db(transaction=True)
def test_auto_retry_scan_is_idempotent(_declared_worker):
    """验证自动重试扫描幂等：重复扫描不产生第二个派生任务。"""
    _, source = _make_policy_job(user_id=304, failure_type='image_pull_failed', failure_reason='image pull failed', backoff=0)

    from backend.services.auto_retry import scan_auto_retries

    first = scan_auto_retries(_declared_worker.ctx.data, limit=10, now=timezone.now())
    second = scan_auto_retries(_declared_worker.ctx.data, limit=10, now=timezone.now())

    assert first['retried'] == 1
    assert second['retried'] == 0
    TrainingJob = F.get_model('TrainingJob')
    assert TrainingJob.objects.filter(derived_from_job_id=source.id, lineage_kind='retry').count() == 1


@pytest.mark.django_db(transaction=True)
def test_auto_retry_marks_exhausted_after_max_attempts(_declared_worker):
    """验证达到最大重试次数后标记耗尽并发出 auto_retry_exhausted 事件。"""
    _, source = _make_policy_job(user_id=305, failure_type='infrastructure', backoff=0, max_attempts=1)
    TrainingJob = F.get_model('TrainingJob')
    TrainingJob.objects.filter(id=source.id).update(retry_attempt=1)

    from backend.services.auto_retry import attempt_auto_retry

    decision = attempt_auto_retry(_declared_worker.ctx.data, str(source.id), now=timezone.now())

    assert decision.action == 'exhausted'
    source.refresh_from_db()
    assert source.auto_retry_exhausted_at is not None
    JobOutboxEvent = F.get_model('JobOutboxEvent')
    assert JobOutboxEvent.objects.filter(aggregate_id=source.id, event_type='training.job.auto_retry_exhausted').exists()


@pytest.mark.django_db(transaction=True)
def test_auto_retry_skips_unsettled_terminal_job(_declared_worker):
    """验证未结算的终态作业不被自动重试（not_settled）。"""
    F.make_user_pool(user_id=306, total=None)
    project = F.make_project(owner_user_id=306, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)

    from backend.models import JobState
    from backend.services.submission import SubmissionService
    from backend.services.auto_retry import attempt_auto_retry

    result = SubmissionService.submit(
        F.actor(306),
        F.make_job_spec(
            project_id=project.id,
            experiment_id=exp.id,
            env_version_id=env.id,
            auto_retry_enabled=True,
            auto_retry_max_attempts=2,
            auto_retry_backoff_seconds=0,
        ),
    )
    TrainingJob = F.get_model('TrainingJob')
    TrainingJob.objects.filter(id=result.job_id).update(
        state=JobState.FAILED,
        failure_type='infrastructure',
        state_changed_at=timezone.now() - timedelta(seconds=60),
    )

    decision = attempt_auto_retry(_declared_worker.ctx.data, result.job_id, now=timezone.now())

    assert decision.action == 'skipped'
    assert decision.reason == 'not_settled'
