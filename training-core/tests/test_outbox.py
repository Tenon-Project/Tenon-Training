"""Tests for the outbox publisher worker handler."""
from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from django.utils import timezone

import training_core_test_factories as F


class _OutboxPlugin:
    def __init__(self) -> None:
        self.audits: list[tuple[int, str, str, str]] = []
        self.enqueued: list[tuple[str, str, dict[str, object], str]] = []

    def publish_event_strict(self, event_type: str, payload: dict[str, object]):
        import backend

        return backend.publish_domain_event(event_type, payload)

    def write_audit(self, user_id: int, action: str, module: str, content: str) -> None:
        self.audits.append((int(user_id), str(action), str(module), str(content)))

    def host_enqueue_task(self, queue, task_type, payload, *, idempotency_key):
        self.enqueued.append((str(queue), str(task_type), dict(payload), str(idempotency_key)))
        return {"task_id": f"task-{len(self.enqueued)}"}


@pytest.fixture(autouse=True)
def _bound_outbox_plugin(monkeypatch):
    import backend

    plugin = F.bind_declared_data_context(F.bind_sdk_context(_OutboxPlugin()))
    monkeypatch.setattr(backend, "_get_plugin", lambda: plugin)
    return plugin


def _get_model(name: str):
    from training_core_test_factories import get_model
    return get_model(name)


def _create_outbox_event(event_type: str = 'training.job.state_changed', **kwargs):
    JobOutboxEvent = _get_model('JobOutboxEvent')
    defaults = {
        'id': uuid.uuid4(),
        'aggregate_id': uuid.uuid4(),
        'event_type': event_type,
        'payload_json': {'job_id': str(uuid.uuid4()), 'old_state': 'queued', 'new_state': 'running'},
        'published': False,
    }
    defaults.update(kwargs)
    return JobOutboxEvent.objects.create(**defaults)


@pytest.mark.django_db
def test_outbox_drains_unpublished_events():
    from backend.services.outbox import publish_outbox_events_handler

    e1 = _create_outbox_event()
    e2 = _create_outbox_event()
    e3 = _create_outbox_event()

    with patch('backend.publish_domain_event') as publish_event:
        result = publish_outbox_events_handler({})

    assert result['processed_count'] == 3
    assert result['published_count'] == 3
    assert result['failed_count'] == 0
    assert result['dead_lettered_count'] == 0
    assert publish_event.call_count == 3

    JobOutboxEvent = _get_model('JobOutboxEvent')
    for eid in (e1.id, e2.id, e3.id):
        row = JobOutboxEvent.objects.get(id=eid)
        assert row.published is True
        assert row.published_at is not None
        assert row.last_error == ''


@pytest.mark.django_db
def test_publish_outbox_event_publishes_only_requested_row():
    from backend.services.outbox import publish_outbox_event

    target = _create_outbox_event(event_type='training.job.cancel_requested')
    other = _create_outbox_event()

    with patch('backend.publish_domain_event') as publish_event:
        result = publish_outbox_event(target.id)

    assert result == {
        'processed_count': 1,
        'published_count': 1,
        'failed_count': 0,
        'dead_lettered_count': 0,
    }
    publish_event.assert_called_once()
    JobOutboxEvent = _get_model('JobOutboxEvent')
    assert JobOutboxEvent.objects.get(id=target.id).published is True
    assert JobOutboxEvent.objects.get(id=other.id).published is False


@pytest.mark.django_db
def test_outbox_worker_event_id_publishes_only_requested_row():
    from backend.services.outbox import publish_outbox_events_handler

    target = _create_outbox_event(event_type='training.job.cancel_requested')
    other = _create_outbox_event()

    with patch('backend.publish_domain_event') as publish_event:
        result = publish_outbox_events_handler({'event_id': str(target.id)})

    assert result['published_count'] == 1
    publish_event.assert_called_once()
    JobOutboxEvent = _get_model('JobOutboxEvent')
    assert JobOutboxEvent.objects.get(id=target.id).published is True
    assert JobOutboxEvent.objects.get(id=other.id).published is False


@pytest.mark.django_db
def test_outbox_mirrors_auditable_event_to_host_audit(_bound_outbox_plugin):
    """可审计 Outbox 事件发布成功后必须写入宿主审计。"""
    from backend.services.outbox import publish_outbox_events_handler
    plugin = _bound_outbox_plugin
    event = _create_outbox_event(
        event_type='training.project.created',
        payload_json={
            'project_id': str(uuid.uuid4()),
            'owner_user_id': 42,
            'name': 'demo',
        },
    )

    with patch('backend.publish_domain_event'):
        result = publish_outbox_events_handler({})

    assert result['published_count'] == 1
    assert plugin.audits
    user_id, action, module, content = plugin.audits[0]
    assert user_id == 42
    assert action == 'training.project.created'
    assert module == 'TrainingProjects'
    assert f'event_id={event.id}' in content


@pytest.mark.django_db
def test_outbox_projects_only_the_published_event_to_unified_timeline(
    _bound_outbox_plugin,
):
    """每个已发布事件只投影自身，禁止重复扫描同一任务的全部 Outbox。"""
    from backend.services.outbox import publish_outbox_events_handler

    job_id = uuid.uuid4()
    project_id = uuid.uuid4()
    event = _create_outbox_event(
        aggregate_id=job_id,
        project_id=project_id,
        payload_json={
            'job_id': str(job_id),
            'project_id': str(project_id),
            'old_state': 'queued',
            'new_state': 'running',
        },
    )

    with patch('backend.publish_domain_event'):
        result = publish_outbox_events_handler({})

    assert result['published_count'] == 1
    assert _bound_outbox_plugin.enqueued == [(
        'default',
        'training_core.materialize_unified_timeline',
        {'job_id': str(job_id), 'project_id': str(project_id), 'limit': 1},
        f'outbox-timeline:{event.id}',
    )]


@pytest.mark.django_db
def test_webhook_audit_outbox_retries_audit_failure_without_losing_event(_bound_outbox_plugin):
    from backend.services.outbox import publish_outbox_events_handler

    event = _create_outbox_event(
        event_type='training.webhook.updated',
        aggregate_id=uuid.uuid4(),
        payload_json={
            'actor_user_id': 42, 'project_id': str(uuid.uuid4()),
            'webhook_id': str(uuid.uuid4()), 'changed_fields': ['enabled'], 'enabled': True,
        },
    )
    original = _bound_outbox_plugin.write_audit
    calls = 0

    def flaky_audit(*args):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError('audit unavailable')
        original(*args)

    _bound_outbox_plugin.write_audit = flaky_audit
    with patch('backend.publish_domain_event') as publish_event:
        first = publish_outbox_events_handler({'event_id': str(event.id)})
        row = _get_model('JobOutboxEvent').objects.get(id=event.id)
        assert first['failed_count'] == 1 and row.published is False
        assert publish_event.call_count == 0
        second = publish_outbox_events_handler({'event_id': str(event.id)})

    row.refresh_from_db()
    assert second['published_count'] == 1 and row.published is True
    assert calls == 2
    assert len(_bound_outbox_plugin.audits) == 1
    audit = _bound_outbox_plugin.audits[0]
    assert audit[:3] == (42, 'training.webhook.updated', 'TrainingWebhooks')
    assert f'event_id={event.id}' in audit[3]
    assert f'project_id={event.payload_json["project_id"]}' in audit[3]
    assert f'webhook_id={event.payload_json["webhook_id"]}' in audit[3]
    assert "changed_fields=['enabled']" in audit[3] and audit[3].endswith('enabled=True')
    assert _bound_outbox_plugin.enqueued == []


@pytest.mark.django_db
@pytest.mark.parametrize('event_type', ['training.code_repository.requested', 'training.code_repository.provisioned', 'training.code_repository.ready', 'training.code_repository.failed', 'training.code_repository.retry_requested'])
def test_managed_repository_audit_retries_before_publication_and_never_materializes_job_timeline(_bound_outbox_plugin, event_type):
    from backend.services.outbox import publish_outbox_events_handler

    event = _create_outbox_event(event_type=event_type, aggregate_id=uuid.uuid4(), payload_json={
        'actor_user_id': 42, 'project_id': str(uuid.uuid4()), 'operation_id': str(uuid.uuid4()),
        'repository_id': str(uuid.uuid4()), 'repository_name': 'classifier',
    })
    original = _bound_outbox_plugin.write_audit
    attempts = []

    def audit(*args):
        attempts.append(args)
        if len(attempts) == 1:
            raise RuntimeError('audit unavailable')
        return original(*args)

    _bound_outbox_plugin.write_audit = audit
    with patch('backend.publish_domain_event') as publish:
        first = publish_outbox_events_handler({'event_id': str(event.id)})
        assert first['failed_count'] == 1
        assert not _get_model('JobOutboxEvent').objects.get(id=event.id).published
        second = publish_outbox_events_handler({'event_id': str(event.id)})
    assert second['published_count'] == 1
    assert _get_model('JobOutboxEvent').objects.get(id=event.id).published
    assert not publish.called and not _bound_outbox_plugin.enqueued
    assert _bound_outbox_plugin.audits[0][:3] == (42, event_type, 'TrainingProjects')


@pytest.mark.django_db
def test_outbox_skips_already_published():
    from backend.services.outbox import publish_outbox_events_handler

    _create_outbox_event(published=True)
    _create_outbox_event(published=True)
    unpublished = _create_outbox_event(published=False)

    with patch('backend.publish_domain_event') as publish_event:
        result = publish_outbox_events_handler({})

    assert result['processed_count'] == 1
    assert result['published_count'] == 1
    assert result['failed_count'] == 0
    assert publish_event.call_count == 1

    JobOutboxEvent = _get_model('JobOutboxEvent')
    assert JobOutboxEvent.objects.get(id=unpublished.id).published is True


@pytest.mark.django_db
def test_outbox_continues_on_publish_failure():
    from backend.services.outbox import publish_outbox_events_handler

    e1 = _create_outbox_event()
    e2 = _create_outbox_event()
    e3 = _create_outbox_event()

    call_count = 0

    def _mock_publish_event(event_name, data=None):
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise RuntimeError('bus down')

    with patch('backend.publish_domain_event', side_effect=_mock_publish_event):
        result = publish_outbox_events_handler({})

    assert result['processed_count'] == 3
    assert result['published_count'] == 2
    assert result['failed_count'] == 1
    assert result['dead_lettered_count'] == 0

    JobOutboxEvent = _get_model('JobOutboxEvent')
    assert JobOutboxEvent.objects.get(id=e1.id).published is True
    failed_row = JobOutboxEvent.objects.get(id=e2.id)
    assert failed_row.published is False
    assert failed_row.failure_count == 1
    assert failed_row.last_error == 'RuntimeError'
    assert failed_row.dead_lettered_at is None
    assert JobOutboxEvent.objects.get(id=e3.id).published is True


@pytest.mark.django_db
def test_outbox_batch_limit_100():
    from backend.services.outbox import publish_outbox_events_handler

    for _ in range(150):
        _create_outbox_event()

    with patch('backend.publish_domain_event') as publish_event:
        result = publish_outbox_events_handler({})

    assert result['processed_count'] == 100
    assert result['published_count'] == 100
    assert publish_event.call_count == 100

    JobOutboxEvent = _get_model('JobOutboxEvent')
    remaining = JobOutboxEvent.objects.filter(published=False).count()
    assert remaining == 50


@pytest.mark.django_db
def test_outbox_ordering_by_created_at():
    from backend.services.outbox import publish_outbox_events_handler

    created = []
    for i in range(5):
        ev = _create_outbox_event(
            event_type=f'training.test.event_{i}',
            payload_json={'index': i},
        )
        created.append(ev)

    published_order = []

    def _tracking_publish(event_name, data=None):
        published_order.append(data.get('index'))

    with patch('backend.publish_domain_event', side_effect=_tracking_publish):
        publish_outbox_events_handler({})

    assert published_order == [0, 1, 2, 3, 4]


@pytest.mark.django_db
def test_outbox_dead_letters_after_max_attempts_and_skips_dlq():
    from backend.services.outbox import publish_outbox_events_handler

    event = _create_outbox_event()

    with patch('backend.publish_domain_event', side_effect=RuntimeError('bus down')):
        first = publish_outbox_events_handler({'max_attempts': 2})
        second = publish_outbox_events_handler({'max_attempts': 2})
        third = publish_outbox_events_handler({'max_attempts': 2})

    assert first['failed_count'] == 1
    assert first['dead_lettered_count'] == 0
    assert second['failed_count'] == 1
    assert second['dead_lettered_count'] == 1
    assert third['processed_count'] == 0

    JobOutboxEvent = _get_model('JobOutboxEvent')
    row = JobOutboxEvent.objects.get(id=event.id)
    assert row.published is False
    assert row.failure_count == 2
    assert row.last_error == 'RuntimeError'
    assert row.dead_lettered_at is not None


@pytest.mark.django_db
def test_replay_dead_letter_event_resets_publish_state():
    from backend.services.outbox import replay_dead_letter_event
    import training_core_test_factories as F

    event = _create_outbox_event(
        failure_count=3,
        last_error='bus down',
        last_attempted_at=timezone.now(),
        dead_lettered_at=timezone.now(),
    )

    result = replay_dead_letter_event(F.actor(1, is_superuser=True), str(event.id))

    assert result['replayed'] is True
    assert result['event']['id'] == str(event.id)
    JobOutboxEvent = _get_model('JobOutboxEvent')
    row = JobOutboxEvent.objects.get(id=event.id)
    assert row.published is False
    assert row.failure_count == 0
    assert row.last_error == ''
    assert row.last_attempted_at is None
    assert row.dead_lettered_at is None


@pytest.mark.django_db
def test_replay_outbox_event_rejects_non_superuser_and_published_event():
    from backend.exceptions import Conflict, Forbidden
    from backend.services.outbox import replay_dead_letter_event
    import training_core_test_factories as F

    dead_letter = _create_outbox_event(dead_lettered_at=timezone.now(), failure_count=2)
    with pytest.raises(Forbidden):
        replay_dead_letter_event(F.actor(2), str(dead_letter.id))

    published = _create_outbox_event(published=True, published_at=timezone.now())
    with pytest.raises(Conflict):
        replay_dead_letter_event(F.actor(1, is_superuser=True), str(published.id))
