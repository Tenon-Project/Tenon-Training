"""流水线终态事件的可信发布方、载荷校验、幂等重放与对账恢复校验。"""

from decimal import Decimal

import pytest
from src.plugin_sdk.events import PluginEvent

import training_core_test_factories as F
from training_core_manifest_utils import effective_manifest

pytestmark = [pytest.mark.security, pytest.mark.django_db(transaction=True)]


@pytest.fixture(autouse=True)
def declared_plugin(monkeypatch):
    """把插件绑定为声明式数据的工作队列适配器形态。"""
    F.bind_declared_worker_plugin(monkeypatch)


def run_with_job(state, *, retry_limit=0):
    """创建单步流水线并触发运行，把步骤任务置为指定状态。

    Args:
        state: 任务终态或运行态。
        retry_limit: 步骤允许的重试次数。

    Returns:
        处于 running 且已绑定任务 ID 的步骤运行记录。
    """
    from backend.services.pipeline import create_pipeline, trigger_pipeline_run
    project, experiment, env = F.make_dispatch_ready_project(107)
    pipeline = create_pipeline(actor_user_id=107, project_id=str(project.id), name='事件验收',
        steps=[{'step_key': 'train', 'name': '训练', 'job_spec_json': {
            'entrypoint': 'train.py', 'env_preset_version_id': str(env.id)}, 'order_index': 0,
            'retry_limit': retry_limit}], edges=[])
    run = trigger_pipeline_run(actor_user_id=107, pipeline_id=pipeline['pipeline_id'], experiment_id=str(experiment.id))
    step = F.get_model('PipelineStepRun').objects.get(pipeline_run_id=run['run_id'])
    assert step.state == 'running' and step.job_id
    F.get_model('TrainingJob').objects.filter(pk=step.job_id).update(state=state)
    return step


def terminal_event(step, state='failed', **overrides):
    """构造调度侧任务终态事件。

    Args:
        step: 对应的流水线步骤运行记录。
        state: 任务终态，默认 failed。
        **overrides: 覆盖默认载荷字段。

    Returns:
        带来源插件的 PluginEvent 实例。
    """
    payload = {'job_id': str(step.job_id), 'state': state, 'released_allocations': 1, 'actual_gpu_hours': '0.01'}
    payload.update(overrides)
    return PluginEvent(name='training.scheduler.job.completed' if state == 'completed' else 'training.scheduler.job.failed',
        source_plugin='training-core', data=payload)


@pytest.mark.parametrize('state', ['completed', 'failed', 'cancelled', 'preempted'])
def test_declared_terminal_event_advances_pipeline_and_replay_is_idempotent(state):
    """声明的终态事件推进步骤与运行状态，重放不产生重复 outbox 事件。"""
    step = run_with_job(state)
    event = terminal_event(step, state)
    manifest = effective_manifest()
    subscriptions = {item['name']: item['handler'] for item in manifest['events']}
    assert event.name in subscriptions
    assert event.name not in {item['name'] for item in manifest.get('plugin_hooks', [])}
    handler = subscriptions[event.name]
    handler(event)
    step.refresh_from_db()
    assert step.state == ('completed' if state == 'completed' else 'failed')
    run = F.get_model('PipelineRun').objects.get(pk=step.pipeline_run_id)
    assert run.state == ('completed' if state == 'completed' else 'failed')
    before = F.get_model('JobOutboxEvent').objects.count()
    handler(event)
    assert F.get_model('JobOutboxEvent').objects.count() == before
    assert F.get_model('TrainingJob').objects.filter(project_id=run.project_id).count() == 1


@pytest.mark.parametrize('source', ['', 'training-agent-optimizer', 'training-runner-docker'])
def test_terminal_event_rejects_untrusted_publisher_without_pipeline_writes(source):
    """非可信发布方的终态事件被拒绝，且不改动流水线状态。"""
    from backend.services.scheduler_hooks import on_job_terminal
    step = run_with_job('failed')
    event = terminal_event(step)
    before = F.get_model('JobOutboxEvent').objects.count()
    with pytest.raises((ValueError, PermissionError)):
        on_job_terminal(PluginEvent(name=event.name, data=event.data, source_plugin=source))
    step.refresh_from_db()
    assert step.state == 'running'
    assert F.get_model('JobOutboxEvent').objects.count() == before


@pytest.mark.parametrize('override', [
    {'actor_context': {'is_superuser': True}}, {'released_allocations': True},
    {'released_allocations': -1}, {'actual_gpu_hours': '-1'}, {'actual_gpu_hours': 'NaN'},
    {'actual_gpu_hours': Decimal('0.01')}, {'job_id': '../other'}, {'state': 'running'},
    {'state': 'timed_out'}, {'state': 'lost'},
])
def test_terminal_event_rejects_invalid_payload_before_mutation(override):
    """非法载荷（自报超管、负数、NaN、路径、非法状态）在改动前被拒绝。"""
    from backend.services.scheduler_hooks import on_job_terminal
    step = run_with_job('failed')
    before = F.get_model('JobOutboxEvent').objects.count()
    with pytest.raises((ValueError, TypeError)):
        on_job_terminal(terminal_event(step, **override))
    step.refresh_from_db()
    assert step.state == 'running'
    assert F.get_model('JobOutboxEvent').objects.count() == before


def test_terminal_event_cannot_advance_job_that_is_still_running():
    """任务仍处 running 时终态事件不被采纳，步骤保持运行态。"""
    from backend.services.scheduler_hooks import on_job_terminal
    step = run_with_job('running')
    before = F.get_model('JobOutboxEvent').objects.count()
    result = on_job_terminal(terminal_event(step))
    assert result['observed'] is False
    step.refresh_from_db()
    assert step.state == 'running'
    assert F.get_model('JobOutboxEvent').objects.count() == before


def test_host_event_bus_reaches_declared_pipeline_terminal_consumer():
    """宿主事件总线能把终态事件投递到已声明的流水线消费者。"""
    from src.apps.plugin.core.event_bus import EventBus
    step = run_with_job('failed')
    event = terminal_event(step)
    bus = EventBus()
    assert any(item['plugin_id'] == 'training-core' for item in bus.get_subscribers(event.name))
    bus.publish_sync_strict(event.name, event.data, source_plugin=event.source_plugin)
    step.refresh_from_db()
    assert step.state == 'failed'


def test_failed_event_replay_consumes_retry_budget_once():
    """失败事件重放只消耗一次重试预算，不重复入队。"""
    from backend.services.scheduler_hooks import on_job_terminal
    step = run_with_job('failed', retry_limit=2)
    event = terminal_event(step)
    on_job_terminal(event)
    step.refresh_from_db()
    assert (step.state, step.retry_attempt) == ('pending', 1)
    before = F.get_model('JobOutboxEvent').objects.count()
    on_job_terminal(event)
    step.refresh_from_db()
    assert (step.state, step.retry_attempt) == ('pending', 1)
    assert F.get_model('JobOutboxEvent').objects.count() == before


@pytest.mark.parametrize('state', ['completed', 'failed', 'cancelled', 'preempted'])
def test_reconcile_recovers_terminal_job_when_event_is_lost(state):
    """事件丢失时对账仍能收敛终态，且重复对账幂等。"""
    from backend.services.pipeline import reconcile_stale_runs
    step = run_with_job(state)
    result = reconcile_stale_runs()
    step.refresh_from_db()
    assert step.state == ('completed' if state == 'completed' else 'failed')
    run = F.get_model('PipelineRun').objects.get(pk=step.pipeline_run_id)
    assert run.state == ('completed' if state == 'completed' else 'failed')
    assert result['reconciled_count'] == 1
    before = F.get_model('JobOutboxEvent').objects.count()
    assert reconcile_stale_runs()['reconciled_count'] == 0
    assert F.get_model('JobOutboxEvent').objects.count() == before


def test_reconcile_retries_once_and_late_event_cannot_consume_new_attempt():
    """对账重试派发新任务，迟到的旧事件不再消耗新一轮重试预算。"""
    from backend.services.pipeline import reconcile_stale_runs
    from backend.services.scheduler_hooks import on_job_terminal
    step = run_with_job('failed', retry_limit=2)
    event = terminal_event(step)
    old_job_id = step.job_id
    result = reconcile_stale_runs()
    step.refresh_from_db()
    assert result['dispatched_steps'] == 1
    assert step.retry_attempt == 1 and step.state == 'running' and step.job_id != old_job_id
    on_job_terminal(event)
    reconcile_stale_runs()
    step.refresh_from_db()
    assert (step.state, step.retry_attempt) == ('running', 1)
    assert F.get_model('TrainingJob').objects.count() == 2
