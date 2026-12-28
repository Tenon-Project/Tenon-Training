"""Outbox 发布 worker 处理器测试，覆盖批量排空、重试、死信与审计镜像。"""
from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from django.utils import timezone

import training_core_test_factories as F


class _OutboxPlugin:
    """记录审计与任务入队调用的插件替身，供 Outbox 处理器绑定使用。"""

    def __init__(self) -> None:
        """初始化审计记录与入队记录的收集容器。"""
        self.audits: list[tuple[int, str, str, str]] = []
        self.enqueued: list[tuple[str, str, dict[str, object], str]] = []

    def publish_event_strict(self, event_type: str, payload: dict[str, object]):
        """严格发布领域事件。

        Args:
            event_type: 领域事件类型名。
            payload: 事件载荷。

        Returns:
            object: 领域事件总线的发布结果。
        """
        import backend

        return backend.publish_domain_event(event_type, payload)

    def write_audit(self, user_id: int, action: str, module: str, content: str) -> None:
        """记录一次宿主审计写入。

        Args:
            user_id: 审计归属用户标识。
            action: 审计动作名。
            module: 审计所属模块名。
            content: 审计正文。
        """
        self.audits.append((int(user_id), str(action), str(module), str(content)))

    def host_enqueue_task(self, queue, task_type, payload, *, idempotency_key):
        """记录一次宿主任务入队并返回任务标识。

        Args:
            queue: 目标队列名。
            task_type: 任务类型名。
            payload: 任务载荷。
            idempotency_key: 幂等键。

        Returns:
            dict: 含自增 task_id 的入队回执。
        """
        self.enqueued.append((str(queue), str(task_type), dict(payload), str(idempotency_key)))
        return {"task_id": f"task-{len(self.enqueued)}"}


@pytest.fixture(autouse=True)
def _bound_outbox_plugin(monkeypatch):
    """将插件替身绑定到后端上下文，供全部 Outbox 测试自动使用。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。

    Returns:
        _OutboxPlugin: 已绑定的插件替身。
    """
    import backend

    plugin = F.bind_declared_data_context(F.bind_sdk_context(_OutboxPlugin()))
    monkeypatch.setattr(backend, "_get_plugin", lambda: plugin)
    return plugin


def _get_model(name: str):
    """按名称取回测试用的模型类。

    Args:
        name: 模型名称。

    Returns:
        type: 对应的 Django 模型类。
    """
    from training_core_test_factories import get_model
    return get_model(name)


def _create_outbox_event(event_type: str = 'training.job.state_changed', **kwargs):
    """创建一条未发布的 Outbox 事件记录。

    Args:
        event_type: 领域事件类型名。
        **kwargs: 需要覆盖的默认字段，如 published、failure_count。

    Returns:
        JobOutboxEvent: 已入库的 Outbox 事件记录。
    """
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
    """未发布的 Outbox 事件被全部排空，逐条标记发布时间并清空错误。"""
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
    """按事件标识发布只处理指定那一行，其它行保持未发布。"""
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
    """worker 载荷指定 event_id 时只发布该行，不影响其它待发布事件。"""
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
    """Webhook 事件审计首次失败时整轮失败且不丢事件，重试后发布成功且审计仅一条。"""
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
        """首次写入审计失败、其后转调原始实现。

        Args:
            *args: 透传给原始 write_audit 的参数。
        """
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
    """托管仓库事件先审计后发布，审计重试成功后不发布领域事件也不投影时间线。"""
    from backend.services.outbox import publish_outbox_events_handler

    event = _create_outbox_event(event_type=event_type, aggregate_id=uuid.uuid4(), payload_json={
        'actor_user_id': 42, 'project_id': str(uuid.uuid4()), 'operation_id': str(uuid.uuid4()),
        'repository_id': str(uuid.uuid4()), 'repository_name': 'classifier',
    })
    original = _bound_outbox_plugin.write_audit
    attempts = []

    def audit(*args):
        """首次写入审计失败、其后转调原始实现。

        Args:
            *args: 透传给原始 write_audit 的参数。

        Returns:
            None: 首次抛错，其余返回原始实现的返回值。
        """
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
    """已标记发布的事件被跳过，只处理剩余未发布行。"""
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
    """单条发布失败不中断整批，失败行累加计数并记录错误类型且不进死信。"""
    from backend.services.outbox import publish_outbox_events_handler

    e1 = _create_outbox_event()
    e2 = _create_outbox_event()
    e3 = _create_outbox_event()

    call_count = 0

    def _mock_publish_event(event_name, data=None):
        """替身领域事件总线：第二次调用抛错模拟总线不可用。

        Args:
            event_name: 领域事件类型名。
            data: 事件载荷。
        """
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
    """单轮最多处理 100 条，超出部分留待下一轮。"""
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
    """发布顺序按创建时间先后，保证事件保序。"""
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
        """按发布顺序记录事件载荷中的序号。

        Args:
            event_name: 领域事件类型名。
            data: 事件载荷，取其中的 index 字段。
        """
        published_order.append(data.get('index'))

    with patch('backend.publish_domain_event', side_effect=_tracking_publish):
        publish_outbox_events_handler({})

    assert published_order == [0, 1, 2, 3, 4]


@pytest.mark.django_db
def test_outbox_dead_letters_after_max_attempts_and_skips_dlq():
    """达到最大重试次数后转入死信，死信行不再被后续轮次处理。"""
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
    """超管重放死信事件后发布状态、失败计数与错误信息被全部重置。"""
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
    """非超管无权重放死信，已发布的事件重放按冲突拒绝。"""
    from backend.exceptions import Conflict, Forbidden
    from backend.services.outbox import replay_dead_letter_event
    import training_core_test_factories as F

    dead_letter = _create_outbox_event(dead_lettered_at=timezone.now(), failure_count=2)
    with pytest.raises(Forbidden):
        replay_dead_letter_event(F.actor(2), str(dead_letter.id))

    published = _create_outbox_event(published=True, published_at=timezone.now())
    with pytest.raises(Conflict):
        replay_dead_letter_event(F.actor(1, is_superuser=True), str(published.id))
