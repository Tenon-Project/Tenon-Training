"""Tests for the job state reconciler worker handler."""
from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.utils import timezone

import training_core_test_factories as F


class _Plugin:
    def __init__(self) -> None:
        self.enqueued = []

    def host_resolve_runner(self, _kind: str):
        return None

    def host_enqueue_task(self, queue, task_type, payload, *, idempotency_key):
        self.enqueued.append((queue, task_type, dict(payload), idempotency_key))
        return {"task_id": f"task-{len(self.enqueued)}"}


@pytest.fixture(autouse=True)
def _bound_reconciler_plugin(monkeypatch):
    import backend

    plugin = F.bind_declared_data_context(F.bind_sdk_context(_Plugin()))
    monkeypatch.setattr(backend, "_get_plugin", lambda: plugin)
    return plugin


def _get_model(name: str):
    from training_core_test_factories import get_model
    return get_model(name)


def _create_env_preset_version(kind: str = 'docker'):
    EnvPresetVersion = _get_model('EnvPresetVersion')
    EnvPreset = _get_model('EnvPreset')
    Project = _get_model('Project')

    project = Project.objects.create(
        id=uuid.uuid4(),
        name=f'proj-{uuid.uuid4().hex[:8]}',
        slug=f'proj-{uuid.uuid4().hex[:8]}',
        owner_user_id=1,
        budget_source_user_id=1,
        created_by_id=1,
    )
    preset = EnvPreset.objects.create(
        id=uuid.uuid4(),
        project_id=project.id,
        name=f'preset-{uuid.uuid4().hex[:8]}',
    )
    return EnvPresetVersion.objects.create(
        id=uuid.uuid4(),
        preset_id=preset.id,
        project_id=project.id,
        version=1,
        kind=kind,
        spec_json={},
        created_by_id=1,
    )


def _create_job(state: str, env_preset_version_id, submitted_at=None, **kwargs):
    TrainingJob = _get_model('TrainingJob')
    env_version = _get_model('EnvPresetVersion').objects.get(id=env_preset_version_id)
    uid = uuid.uuid4()
    defaults = {
        'id': uid,
        'experiment_id': uuid.uuid4(),
        'project_id': env_version.project_id,
        'submitted_by_user_id': 1,
        'state': state,
        'env_preset_version_id': env_preset_version_id,
        'entrypoint': 'train.py',
        'idempotency_key': str(uid),
    }
    defaults.update(kwargs)
    job = TrainingJob.objects.create(**defaults)
    if submitted_at is not None:
        TrainingJob.objects.filter(id=job.id).update(submitted_at=submitted_at)
        job.submitted_at = submitted_at
    return job


@pytest.mark.django_db(transaction=True)
def test_reconciler_blocks_stuck_queued_job_with_no_runner():
    from backend.services.reconciler import reconcile_job_states_handler

    env_ver = _create_env_preset_version(kind='docker')
    old_time = timezone.now() - timedelta(minutes=10)
    job = _create_job(state='queued', env_preset_version_id=env_ver.id, submitted_at=old_time)

    with patch('backend.services.reconciler._has_runner_for_kind', return_value=False):
        result = reconcile_job_states_handler({})

    assert result['checked_count'] == 1
    assert result['blocked_count'] == 1

    TrainingJob = _get_model('TrainingJob')
    refreshed = TrainingJob.objects.get(id=job.id)
    assert refreshed.state == 'blocked_no_runner'
    assert refreshed.version == 1

    JobOutboxEvent = _get_model('JobOutboxEvent')
    events = JobOutboxEvent.objects.filter(aggregate_id=str(job.id))
    assert events.count() == 1
    assert events.first().event_type == 'training.job.state_changed'


@pytest.mark.django_db(transaction=True)
def test_reconciler_leaves_queued_job_with_runner_available():
    from backend.services.reconciler import reconcile_job_states_handler

    env_ver = _create_env_preset_version(kind='docker')
    old_time = timezone.now() - timedelta(minutes=10)
    job = _create_job(state='queued', env_preset_version_id=env_ver.id, submitted_at=old_time)

    with patch('backend.services.reconciler._has_runner_for_kind', return_value=True):
        result = reconcile_job_states_handler({})

    assert result['checked_count'] == 1
    assert result['blocked_count'] == 0

    TrainingJob = _get_model('TrainingJob')
    refreshed = TrainingJob.objects.get(id=job.id)
    assert refreshed.state == 'queued'


@pytest.mark.django_db(transaction=True)
def test_reconciler_skips_recent_jobs():
    from backend.services.reconciler import reconcile_job_states_handler

    env_ver = _create_env_preset_version(kind='docker')
    recent_time = timezone.now() - timedelta(seconds=30)
    _create_job(state='queued', env_preset_version_id=env_ver.id, submitted_at=recent_time)

    with patch('backend.services.reconciler._has_runner_for_kind', return_value=False):
        result = reconcile_job_states_handler({})

    assert result['checked_count'] == 0
    assert result['blocked_count'] == 0


@pytest.mark.django_db(transaction=True)
def test_reconciler_skips_non_queued_jobs():
    from backend.services.reconciler import reconcile_job_states_handler

    env_ver = _create_env_preset_version(kind='docker')
    old_time = timezone.now() - timedelta(minutes=10)

    for state in ('running', 'completed', 'failed', 'cancelled'):
        _create_job(state=state, env_preset_version_id=env_ver.id, submitted_at=old_time)

    with patch('backend.services.reconciler._has_runner_for_kind', return_value=False):
        result = reconcile_job_states_handler({})

    assert result['checked_count'] == 0
    assert result['blocked_count'] == 0


@pytest.mark.django_db(transaction=True)
def test_reconciler_idempotent_on_already_blocked():
    from backend.services.reconciler import reconcile_job_states_handler

    env_ver = _create_env_preset_version(kind='docker')
    old_time = timezone.now() - timedelta(minutes=10)
    job = _create_job(state='queued', env_preset_version_id=env_ver.id, submitted_at=old_time)

    with patch('backend.services.reconciler._has_runner_for_kind', return_value=False):
        reconcile_job_states_handler({})

    TrainingJob = _get_model('TrainingJob')
    refreshed = TrainingJob.objects.get(id=job.id)
    assert refreshed.state == 'blocked_no_runner'

    with patch('backend.services.reconciler._has_runner_for_kind', return_value=False):
        result = reconcile_job_states_handler({})

    assert result['checked_count'] == 0
    assert result['blocked_count'] == 0


@pytest.mark.django_db(transaction=True)
def test_reconciler_settles_terminal_job_through_declared_transaction(
    _bound_reconciler_plugin,
):
    from backend.services.reconciler import reconcile_job_states_handler

    env_ver = _create_env_preset_version(kind='docker')
    now = timezone.now()
    job = _create_job(
        state='completed',
        env_preset_version_id=env_ver.id,
        submitted_at=now - timedelta(hours=2),
        started_at=now - timedelta(hours=1),
        finished_at=now - timedelta(minutes=10),
        gpu_request_json={'count': 2},
        reserved_gpu_hours=Decimal('0'),
        actual_gpu_hours=None,
    )

    result = reconcile_job_states_handler({})

    assert result['settled'] == 1
    job.refresh_from_db()
    assert job.actual_gpu_hours is not None
    assert job.actual_gpu_hours > Decimal('1.6')
    assert job.actual_gpu_hours < Decimal('1.7')
    assert _bound_reconciler_plugin.enqueued
    assert all(
        item[1] == 'training_core.publish_outbox_events'
        for item in _bound_reconciler_plugin.enqueued
    )


@pytest.mark.django_db
def test_reconciler_rejects_unknown_worker_payload_before_data_access():
    from backend.services.reconciler import reconcile_job_states_handler

    with pytest.raises(ValueError, match="未知字段"):
        reconcile_job_states_handler({"limit": 200})
