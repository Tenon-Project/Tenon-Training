"""Settlement service tests."""
from __future__ import annotations

from decimal import Decimal

import pytest

import training_core_test_factories as F


class _Plugin(F.DeclaredWorkerPlugin):
    def __init__(self) -> None:
        super().__init__()
        self.enqueued = []

    def host_enqueue_task(self, queue, task_type, payload, *, idempotency_key):
        self.enqueued.append((queue, task_type, dict(payload), idempotency_key))
        return {"task_id": f"task-{len(self.enqueued)}"}


@pytest.fixture(autouse=True)
def _bound_settlement_plugin(monkeypatch):
    import backend

    plugin = F.bind_declared_data_context(F.bind_sdk_context(_Plugin()))
    monkeypatch.setattr(backend, "_get_plugin", lambda: plugin)
    return plugin


def _make_job_ready_for_settle(*, user_id: int, pool_total='100', reserved='2'):
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total=pool_total)
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    spec = F.make_job_spec(
        project_id=project.id,
        experiment_id=exp.id,
        env_version_id=env.id,
        gpu_count=2,
        runtime_seconds=3600,
    )
    from backend.services.submission import SubmissionService
    result = SubmissionService.submit(F.actor(user_id), spec)
    return project, result.job_id


def _settle(*, job_id, actual, outcome='completed', caller='training-scheduler', user_id=1):
    from backend.dtos import ActorContext
    from backend.services.settlement import SettlementService
    return SettlementService.settle(
        caller_plugin_id=caller,
        actor=ActorContext(user_id=user_id, username='', is_superuser=False),
        job_id=job_id,
        actual_gpu_hours=Decimal(actual),
        outcome=outcome,
    )


def _make_running_attempt(*, project, job_id):
    import uuid as uuid_mod

    TrainingJob = F.get_model('TrainingJob')
    TrainingJobAttempt = F.get_model('TrainingJobAttempt')
    job = TrainingJob.objects.get(id=job_id)
    return TrainingJobAttempt.objects.create(
        id=uuid_mod.uuid4(),
        job_id=job.id,
        project_id=project.id,
        experiment_id=job.experiment_id,
        attempt_no=1,
        state='running',
        assigned_node_uuids_json=[],
        assigned_gpu_alloc_ids_json=[],
    )


@pytest.mark.django_db(transaction=True)
def test_settle_refund_when_actual_less_than_reserved():
    project, job_id = _make_job_ready_for_settle(user_id=101)

    result = _settle(job_id=job_id, actual='1.5', user_id=101)

    assert result.settled is True
    assert result.refund_amount == Decimal('0.500000')
    assert result.charge_amount == Decimal('1.500000')

    project.refresh_from_db()
    assert project.pool_reserved_gpu_hours == Decimal('0.000000')
    assert project.pool_used_gpu_hours == Decimal('1.500000')


@pytest.mark.django_db(transaction=True)
def test_settle_charge_when_actual_above_reserved():
    project, job_id = _make_job_ready_for_settle(user_id=102, pool_total='1000')

    result = _settle(job_id=job_id, actual='5.0', user_id=102)

    assert result.refund_amount == Decimal('0.000000')
    assert result.charge_amount == Decimal('5.000000')

    project.refresh_from_db()
    assert project.pool_used_gpu_hours == Decimal('5.000000')


@pytest.mark.django_db(transaction=True)
def test_settle_exact_reserved():
    project, job_id = _make_job_ready_for_settle(user_id=103)

    result = _settle(job_id=job_id, actual='2.0', user_id=103)

    assert result.refund_amount == Decimal('0.000000')
    assert result.charge_amount == Decimal('2.000000')


@pytest.mark.django_db(transaction=True)
def test_settle_idempotent_second_call_returns_same_result_no_double_debit():
    project, job_id = _make_job_ready_for_settle(user_id=104)

    first = _settle(job_id=job_id, actual='1.5', user_id=104)
    project.refresh_from_db()
    used_after_first = project.pool_used_gpu_hours

    second = _settle(job_id=job_id, actual='99.9', user_id=104)

    project.refresh_from_db()
    assert project.pool_used_gpu_hours == used_after_first
    assert first.actual_gpu_hours == second.actual_gpu_hours
    assert second.actual_gpu_hours == Decimal('1.500000')


@pytest.mark.django_db(transaction=True)
def test_settle_closes_latest_running_attempt():
    project, job_id = _make_job_ready_for_settle(user_id=115)
    attempt = _make_running_attempt(project=project, job_id=job_id)

    _settle(job_id=job_id, actual='0', outcome='cancelled', user_id=115)

    attempt.refresh_from_db()
    assert attempt.state == 'cancelled'
    assert attempt.finished_at is not None


@pytest.mark.django_db(transaction=True)
def test_settle_idempotently_repairs_stale_running_attempt():
    project, job_id = _make_job_ready_for_settle(user_id=116)
    attempt = _make_running_attempt(project=project, job_id=job_id)
    _settle(job_id=job_id, actual='0.25', outcome='completed', user_id=116)
    type(attempt).objects.filter(id=attempt.id).update(state='running', finished_at=None)

    _settle(job_id=job_id, actual='99', outcome='completed', user_id=116)

    attempt.refresh_from_db()
    assert attempt.state == 'completed'
    assert attempt.finished_at is not None


@pytest.mark.django_db(transaction=True)
def test_settle_preserves_accepted_cancel_intent_when_runner_reports_failed():
    project, job_id = _make_job_ready_for_settle(user_id=113)
    TrainingJob = F.get_model('TrainingJob')
    JobOutboxEvent = F.get_model('JobOutboxEvent')
    import uuid as uuid_mod

    TrainingJob.objects.filter(id=job_id).update(
        state='failed',
        exit_code=137,
        failure_type='process_exit',
        failure_reason='terminated by signal',
    )
    JobOutboxEvent.objects.create(
        id=uuid_mod.uuid4(),
        aggregate_id=job_id,
        project_id=project.id,
        event_type='training.job.cancel_requested',
        payload_json={'job_id': job_id, 'cancelled_by_user_id': 113},
        published=True,
    )

    result = _settle(job_id=job_id, actual='0.25', outcome='failed', user_id=113)

    assert result.final_state == 'cancelled'
    job = TrainingJob.objects.get(id=job_id)
    assert job.state == 'cancelled'
    assert job.exit_code == 137
    assert job.failure_type == 'user_cancelled'
    assert job.failure_reason == '用户已取消训练任务'
    correction = JobOutboxEvent.objects.filter(
        aggregate_id=job_id,
        event_type='training.job.state_changed',
        payload_json__new_state='cancelled',
    ).latest('created_at')
    assert correction.payload_json['reason'] == 'cancel_request_precedes_runner_failure'


@pytest.mark.django_db(transaction=True)
def test_settle_idempotently_corrects_previously_failed_cancelled_job():
    project, job_id = _make_job_ready_for_settle(user_id=114)
    TrainingJob = F.get_model('TrainingJob')
    JobOutboxEvent = F.get_model('JobOutboxEvent')
    import uuid as uuid_mod

    TrainingJob.objects.filter(id=job_id).update(
        state='failed',
        actual_gpu_hours=Decimal('0.125'),
        exit_code=137,
    )
    JobOutboxEvent.objects.create(
        id=uuid_mod.uuid4(),
        aggregate_id=job_id,
        project_id=project.id,
        event_type='training.job.cancel_requested',
        payload_json={'job_id': job_id, 'cancelled_by_user_id': 114},
        published=True,
    )

    result = _settle(job_id=job_id, actual='99', outcome='failed', user_id=114)

    assert result.final_state == 'cancelled'
    assert result.actual_gpu_hours == Decimal('0.125000')
    assert TrainingJob.objects.get(id=job_id).state == 'cancelled'


@pytest.mark.django_db(transaction=True)
def test_settle_authz_rejects_non_scheduler_caller():
    _, job_id = _make_job_ready_for_settle(user_id=105)

    from backend.exceptions import CrossPluginAuthzError

    with pytest.raises(CrossPluginAuthzError):
        _settle(job_id=job_id, actual='1.0', caller='training-runner-docker', user_id=105)

    with pytest.raises(CrossPluginAuthzError):
        _settle(job_id=job_id, actual='1.0', caller='', user_id=105)

    with pytest.raises(CrossPluginAuthzError):
        _settle(job_id=job_id, actual='1.0', caller='agent-core', user_id=105)


@pytest.mark.django_db(transaction=True)
def test_settle_rejects_non_terminal_outcome():
    _, job_id = _make_job_ready_for_settle(user_id=106)

    from backend.exceptions import InvalidStateTransition

    with pytest.raises(InvalidStateTransition):
        _settle(job_id=job_id, actual='1.0', outcome='running', user_id=106)


@pytest.mark.django_db(transaction=True)
def test_settle_auto_clears_over_committed_when_math_allows():
    F.make_user_pool(user_id=107, total=None, reserved='2')
    project = F.make_project(owner_user_id=107, pool_total='1', pool_reserved='2', over_committed=True)
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)

    # Insert a job manually since SubmissionService refuses over_committed projects.
    import uuid as uuid_mod
    TrainingJob = F.get_model('TrainingJob')
    job = TrainingJob.objects.create(
        id=uuid_mod.uuid4(),
        experiment_id=exp.id,
        project_id=project.id,
        submitted_by_user_id=107,
        submitted_via='human',
        state='running',
        priority=0,
        version=0,
        gpu_request_json={'count': 2, 'kind': 'gpu'},
        estimated_gpu_hours=Decimal('2'),
        reserved_gpu_hours=Decimal('2'),
        max_runtime_seconds=3600,
        env_preset_version_id=env.id,
        dataset_version_ids_json=[],
        entrypoint='train.py',
        args_json=[],
        env_vars_json={},
        repro_bundle_json={},
        assigned_node_uuids_json=[],
        assigned_gpu_alloc_ids_json=[],
    )

    result = _settle(job_id=str(job.id), actual='0.5', user_id=107)

    assert result.over_commit_cleared is True
    project.refresh_from_db()
    assert project.over_committed is False
    assert project.pool_reserved_gpu_hours == Decimal('0.000000')
    assert project.pool_used_gpu_hours == Decimal('0.500000')


@pytest.mark.django_db(transaction=True)
def test_settle_does_not_clear_over_committed_when_math_still_negative():
    F.make_user_pool(user_id=108, total=None, reserved='2')
    project = F.make_project(owner_user_id=108, pool_total='1', pool_reserved='5', over_committed=True)
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)

    import uuid as uuid_mod
    TrainingJob = F.get_model('TrainingJob')
    job = TrainingJob.objects.create(
        id=uuid_mod.uuid4(),
        experiment_id=exp.id,
        project_id=project.id,
        submitted_by_user_id=108,
        state='running',
        gpu_request_json={'count': 2, 'kind': 'gpu'},
        estimated_gpu_hours=Decimal('2'),
        reserved_gpu_hours=Decimal('2'),
        max_runtime_seconds=3600,
        env_preset_version_id=env.id,
        dataset_version_ids_json=[],
        entrypoint='train.py',
        args_json=[],
        env_vars_json={},
        repro_bundle_json={},
        assigned_node_uuids_json=[],
        assigned_gpu_alloc_ids_json=[],
    )

    result = _settle(job_id=str(job.id), actual='2.0', user_id=108)

    assert result.over_commit_cleared is False
    project.refresh_from_db()
    assert project.over_committed is True


@pytest.mark.django_db(transaction=True)
def test_settle_writes_outbox_event():
    _, job_id = _make_job_ready_for_settle(user_id=109)

    _settle(job_id=job_id, actual='1.0', user_id=109)

    JobOutboxEvent = F.get_model('JobOutboxEvent')
    settled_events = JobOutboxEvent.objects.filter(
        event_type='training.job.settled',
        published=False,
    )
    event = next(e for e in settled_events if str(e.aggregate_id) == job_id)
    assert event.payload_json['job_name'] == 'train.py'


@pytest.mark.django_db(transaction=True)
def test_settle_decrements_user_pool_used_and_reserved():
    F.make_user_pool(user_id=110, total='1000', reserved='2', used='10')
    project = F.make_project(owner_user_id=110, pool_total='1000', pool_reserved='2')

    import uuid as uuid_mod
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    TrainingJob = F.get_model('TrainingJob')
    job = TrainingJob.objects.create(
        id=uuid_mod.uuid4(),
        experiment_id=exp.id,
        project_id=project.id,
        submitted_by_user_id=110,
        state='running',
        gpu_request_json={'count': 2, 'kind': 'gpu'},
        estimated_gpu_hours=Decimal('2'),
        reserved_gpu_hours=Decimal('2'),
        max_runtime_seconds=3600,
        env_preset_version_id=env.id,
        dataset_version_ids_json=[],
        entrypoint='train.py',
        args_json=[],
        env_vars_json={},
        repro_bundle_json={},
        assigned_node_uuids_json=[],
        assigned_gpu_alloc_ids_json=[],
    )

    _settle(job_id=str(job.id), actual='1.5', user_id=110)

    user_pool = F.get_model('UserResourcePool').objects.get(user_id=110)
    assert user_pool.reserved_this_cycle == Decimal('0.000000')
    assert user_pool.used_this_cycle == Decimal('11.500000')


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(('kind', 'cancel'), [('venv', True), ('venv', False), ('docker', False)])
def test_runner_terminal_event_settles_once_and_acknowledges_replay(
    _bound_settlement_plugin, monkeypatch, kind, cancel,
):
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.terminal_events_v3 import handle_runner_exec_state_changed_v3
    from src.plugin_sdk.events import PluginEvent

    project, job_id = _make_job_ready_for_settle(user_id=117)
    plugin = _bound_settlement_plugin
    events = []
    monkeypatch.setattr(plugin, 'publish_event', lambda name, body: events.append((name, body)), raising=False)
    jobs = F.get_model('TrainingJob').objects
    from uuid import uuid4
    node_uuid = str(uuid4())
    dispatch_id = 'a' * 64
    handle = 'dispatch-' + dispatch_id if cancel else 'terminal-handle'
    jobs.filter(id=job_id).update(
        state='allocating' if cancel else 'running', runner_kind=kind,
        runner_exec_handle=handle, assigned_node_uuids_json=[node_uuid] if cancel else [],
    )
    attempt = _make_running_attempt(project=project, job_id=job_id)
    repository = SchedulerDataRepository(plugin.ctx.data)
    entry = repository.enqueue_queue_entry(job_id=job_id, priority=1)
    claimed = repository.claim_queue_entry(entry.id)
    if cancel:
        # Bind the exact allocating queue generation before the dispatched state.
        repository.record_venv_dispatch_identity(
            entry_id=entry.id, job_id=job_id, project_id=str(project.id),
            dispatch_id=dispatch_id, node_uuid=node_uuid, queue_entry_version=claimed.version,
        )
        jobs.filter(id=job_id).update(state='running')
        attempt.runner_exec_handle = handle
        attempt.runner_kind = kind
        attempt.assigned_node_uuids_json = [node_uuid]
        attempt.save(update_fields=['runner_exec_handle', 'runner_kind', 'assigned_node_uuids_json'])
    repository.mark_queue_entry_dispatched(entry.id)
    if cancel:
        requested = repository.cancel_queue_entry(job_id=job_id)
        assert requested.request_runner_cancellation_after_commit is True
        assert requested.settle_budget_after_commit is False
    source = 'training-runner-' + kind
    event_data = {
        'job_id': job_id, 'runner_kind': kind, 'handle_id': handle,
        'state': 'failed' if cancel else 'completed', 'exit_code': -15 if cancel else 0,
        'started_at': 1700000000, 'finished_at': 1700000060,
    }
    with F.sdk_call_context(caller_plugin_id=source, target_plugin_id='training-core',
                            capability='plugin.api', callable_name='runner.exec.state_changed'):
        if cancel:
            # A pre-cancel terminal frame and wrong generation must not settle.
            old = PluginEvent(name='runner.exec.state_changed', source_plugin=source, data=event_data)
            pending = handle_runner_exec_state_changed_v3(plugin, old)
            assert pending['cancel_cleanup_pending'] is True
            assert jobs.get(id=job_id).actual_gpu_hours is None
            event_data.update(state='cancelled', cancel_cleanup_ack=True, dispatch_id=dispatch_id,
                              queue_entry_version=claimed.version, node_uuid=node_uuid)
            stale = PluginEvent(name='runner.exec.state_changed', source_plugin=source,
                                data={**event_data, 'queue_entry_version': claimed.version + 1})
            with pytest.raises(ValueError, match='取消清理回执与当前派发不匹配'):
                handle_runner_exec_state_changed_v3(plugin, stale)
            assert jobs.get(id=job_id).actual_gpu_hours is None
        event = PluginEvent(name='runner.exec.state_changed', source_plugin=source, data=event_data)
        first = handle_runner_exec_state_changed_v3(plugin, event)
        replay = handle_runner_exec_state_changed_v3(plugin, event)
    expected = 'cancelled' if cancel else 'completed'
    assert first['state'] == replay['state'] == expected
    assert replay['already_done'] and len(events) == 1
    job = jobs.get(id=job_id)
    attempt.refresh_from_db()
    assert job.state == attempt.state == expected
    assert job.actual_gpu_hours == 0
    if cancel:
        assert job.failure_type == attempt.failure_type == 'user_cancelled'
        assert job.failure_reason == attempt.failure_reason == '用户已取消训练任务'
    assert repository.get_queue_entry_by_job(job_id).state == 'done'
    outbox = F.get_model('JobOutboxEvent').objects.filter(aggregate_id=job_id)
    assert outbox.filter(event_type='training.job.settled').count() == 1
    states = [row.payload_json['new_state'] for row in outbox.filter(event_type='training.job.state_changed')]
    assert states.count(expected) == 1 and 'failed' not in states


@pytest.mark.django_db(transaction=True)
def test_settle_via_api_handler_resolves_caller_from_invocation_context():
    """The api_settle plugin_api handler must read caller_plugin_id from the
    invocation context — never from the payload — and refuse when not
    scheduler."""
    from backend.exceptions import CrossPluginAuthzError
    from backend.services.settlement import api_settle

    _, job_id = _make_job_ready_for_settle(user_id=111)

    with F.sdk_call_context(
        caller_plugin_id='training-runner-docker',
        target_plugin_id='training-core',
        capability='plugin.api',
        callable_name='training.budget.settle',
    ):
        with pytest.raises(CrossPluginAuthzError):
            api_settle({'user_id': 111}, job_id, Decimal('1.0'), 'completed', None)


@pytest.mark.django_db(transaction=True)
def test_settle_via_api_handler_succeeds_for_scheduler():
    from backend.services.settlement import api_settle

    _, job_id = _make_job_ready_for_settle(user_id=112)

    with F.sdk_call_context(
        caller_plugin_id='training-scheduler',
        target_plugin_id='training-core',
        capability='plugin.api',
        callable_name='training.budget.settle',
    ):
        result = api_settle({'user_id': 112}, job_id, Decimal('1.0'), 'completed', None)

    assert result['settled'] is True
    assert isinstance(result['actual_gpu_hours'], Decimal)
    assert result['actual_gpu_hours'] == Decimal('1.000000')
