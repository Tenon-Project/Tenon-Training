"""通知偏好与 Webhook 分发测试，覆盖站内通知、告警去重与投递重试死信。"""
from __future__ import annotations

from types import SimpleNamespace
import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.cache import cache
from django.utils import timezone as dj_timezone
from src.plugin_sdk.testing import FakeHost

import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, bootstrap_super_admin


@pytest.fixture(autouse=True)
def declared_notification_data(monkeypatch, request):
    """清理通知投递记录与限流窗口，并为每个用例绑定声明式 worker 插件。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。
        request: 当前测试项，用于判定是否需要访问数据库。

    Yields:
        None: 用例执行前后各做一次状态清理。
    """
    from src.apps.plugin.models import PluginNotificationDelivery
    from src.apps.plugin.core.port_adapters import NotificationPortAdapter

    uses_database = request.node.get_closest_marker('django_db') is not None
    if uses_database:
        PluginNotificationDelivery.objects.filter(plugin__name='training-core').delete()
    NotificationPortAdapter._rate_windows.clear()
    NotificationPortAdapter._rate_limit_reported.clear()
    NotificationPortAdapter._issued_attempt_permits.clear()
    F.bind_declared_worker_plugin(monkeypatch)
    yield
    if uses_database:
        PluginNotificationDelivery.objects.filter(plugin__name='training-core').delete()
    NotificationPortAdapter._rate_windows.clear()
    NotificationPortAdapter._rate_limit_reported.clear()
    NotificationPortAdapter._issued_attempt_permits.clear()


@pytest.mark.django_db(transaction=True)
def test_retry_exhausted_outbox_replay_creates_one_alert_and_message(monkeypatch):
    """重试耗尽事件重放两次只产生一条告警事实与一条站内消息。"""
    from backend import hooks
    from backend.services import notifications
    from backend.services.workers_live_v3 import outbox_publisher_service_v3
    from src.apps.message.models import UserMessage
    from src.plugin_sdk.data import CreateRecord
    from src.plugin_sdk.events import PluginEvent

    owner, _ = bootstrap_super_admin(username='notify-outbox-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    job = _make_retry_exhausted_job(user_id=owner.id, project=project, retry_attempt=3)
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    fake_host = _FakeWebhookHost()
    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: fake_host)
    event_name = 'training.job.auto_retry_exhausted'
    payload = {'project_id': str(project.id), 'job_id': str(job.id), 'retry_attempt': 3}

    def publish(name, data):
        """把事件转交真实 hook 处理，并校验事件名。

        Args:
            name: 事件名。
            data: 事件载荷。

        Returns:
            object: 重试耗尽 hook 的处理结果。

        Raises:
            AssertionError: 事件名与预期不一致时失败。
        """
        assert name == event_name
        return hooks._event_training_job_auto_retry_exhausted(
            PluginEvent(name=name, source_plugin='training-core', data=data),
        )

    monkeypatch.setattr(plugin, 'publish_event_strict', publish, raising=False)
    service = outbox_publisher_service_v3(plugin)
    for index in range(2):
        record = plugin.ctx.data.repository('JobOutboxEvent').create(CreateRecord({
            'aggregate_id': str(job.id), 'project_id': str(project.id),
            'event_type': event_name, 'payload_json': payload, 'published': False,
        }), idempotency_key=f'notify:{job.id}:{index}')
        assert service.publish_event(record.key.id)['published_count'] == 1
    assert notifications._operations.repo().alert_fact(str(project.id), 'retry.exhausted', str(job.id))
    assert UserMessage.objects.filter(user_id=owner.id).count() == 1


@pytest.mark.django_db(transaction=True)
def test_actionable_alerts_are_scoped_deduplicated_and_resolvable(monkeypatch):
    """可处置告警按项目与实体去重，无关节点不建告警，处置后不再重复激活。"""
    from backend.scheduler import hooks
    from backend.scheduler.services import live_events_v3
    from backend.services import notifications, notification_operations

    owner, _ = bootstrap_super_admin(username='notify-actionable-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    job = _make_running_job(user_id=owner.id, project=project)
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: _FakeWebhookHost())
    monkeypatch.setattr(hooks, '_require_plugin', lambda: plugin)
    monkeypatch.setattr(live_events_v3, 'handle_node_offline_event', lambda data: {'node_uuid': data['uuid']})
    Alert = F.get_model('TrainingAlertState')
    hooks._event_6_node_offline({'uuid': 'other-node'})
    assert not Alert.objects.filter(job_id=job.id).exists()
    payload = {'project_id': str(project.id), 'job_id': str(job.id)}
    for _ in range(2):
        hooks._event_6_node_offline({'uuid': 'node-a'})
        notifications.on_training_event('training.scheduler.queue.wait_overdue', payload)
        notifications.on_training_event('training.job.state_changed', {**payload, 'new_state': 'failed'})
    rows = list(Alert.objects.filter(project_id=project.id, job_id=job.id))
    assert sorted(row.alert_type for row in rows) == ['job.failed', 'node.offline', 'queue.wait_overdue']
    for row in rows:
        assert row.status == 'active'
        response = notification_operations.resolve_alert(
            F.actor(owner.id, is_superuser=True), str(project.id), str(row.id),
        )
        assert response['status'] == 'resolved'
    hooks._event_6_node_offline({'uuid': 'node-a'})
    assert Alert.objects.filter(job_id=job.id, status='resolved').count() == 3


class _FakeWebhookHost:
    """记录宿主端口调用的替身，覆盖 Webhook 校验、投递与站内通知能力。"""

    def __init__(self):
        """初始化各类调用记录容器并声明限流缓存命名空间。"""
        self.enqueued = []
        self.delivered = []
        self.delivery_results = []
        self.notifications = []
        self.notification_links = []
        self.validated = []
        self.enqueue_error = None
        self._cache_host = FakeHost(plugin_id='training-core').declare_cache_namespace(
            'notification_rate_limit',
            operations=('add',),
            key_fields=(
                ('channel', 'enum'),
                ('project_id', 'uuid'),
                ('recipient_id', 'str'),
                ('alert_type', 'str'),
                ('entity_id', 'str'),
            ),
            default_ttl_seconds=300,
            max_ttl_seconds=86400,
            max_value_bytes=8,
            recovery='resend_notification_if_event_replayed',
            enum_values={'channel': ('site', 'webhook')},
        )
        self.context = self._cache_host.context()

    def host_validate_webhook_url(self, url: str) -> str:
        """按宿主出口策略校验 Webhook 地址，仅放行白名单前缀。

        Args:
            url: 待校验的 Webhook 地址。

        Returns:
            str: 去除首尾空白后的合法地址。

        Raises:
            PermissionError: 地址不属于允许前缀时抛出。
        """
        self.validated.append(url)
        value = str(url or '').strip()
        if not value.startswith('https://8.8.8.8/'):
            raise PermissionError('blocked by host webhook policy')
        return value

    def host_enqueue_task(self, queue: str, task_type: str, payload: dict, idempotency_key=None):
        """记录宿主任务入队并按需模拟队列不可用。

        Args:
            queue: 目标队列名。
            task_type: 任务类型名。
            payload: 任务载荷。
            idempotency_key: 幂等键。

        Returns:
            str: 自增的任务标识。

        Raises:
            RuntimeError: enqueue_error 已设置时抛出队列不可用错误。
        """
        if self.enqueue_error is not None:
            raise RuntimeError(self.enqueue_error)
        task_id = f'task-{len(self.enqueued) + 1}'
        self.enqueued.append((queue, task_type, dict(payload), idempotency_key))
        return task_id

    def host_deliver_webhook(self, url: str, payload: dict, **kwargs):
        """记录一次 Webhook 投递并按预置结果返回回执。

        Args:
            url: 目标地址。
            payload: 投递载荷。
            **kwargs: 附加投递选项。

        Returns:
            SimpleNamespace: 含 delivered、status_code 与 error 的投递回执；
                预置结果耗尽时默认返回成功。
        """
        self.delivered.append((url, dict(payload), dict(kwargs)))
        if self.delivery_results:
            return self.delivery_results.pop(0)
        return SimpleNamespace(delivered=True, status_code=204, error='')

    def host_send_notification(
        self,
        user_ids: list[int],
        title: str,
        content: str,
        level: str = 'info',
        *,
        idempotency_key: str = '',
        link_url: str = '',
        link_label: str = '',
    ):
        """记录站内通知参数并转交真实通知端口适配器执行。

        Args:
            user_ids: 收件人用户标识列表。
            title: 通知标题。
            content: 通知正文。
            level: 通知级别。
            idempotency_key: 幂等键。
            link_url: 跳转地址。
            link_label: 跳转按钮文案。

        Returns:
            object: 通知端口的发送结果。
        """
        from src.apps.plugin.core.port_adapters import NotificationPortAdapter
        from src.apps.plugin.ports.notifications import NotificationSendRequest

        self.notifications.append((tuple(user_ids), title, content, level))
        self.notification_links.append((link_url, link_label))
        return NotificationPortAdapter().send(NotificationSendRequest(
            plugin_id='training-core',
            user_ids=tuple(user_ids),
            title=title,
            content=content,
            level=level,
            idempotency_key=idempotency_key,
            link_url=link_url,
            link_label=link_label,
        ))

@pytest.mark.django_db(transaction=True)
def test_training_event_sends_site_notifications_to_project_members(monkeypatch):
    """任务提交事件只通知项目成员并带跳转链接，重复投递被去重、缓存丢失后可重投。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='notify-site-owner')
    member, _ = bootstrap_plain_user(username='notify-site-member')
    outsider, _ = bootstrap_plain_user(username='notify-site-outsider')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    F.add_member(project.id, member.id, role='developer')

    from src.apps.message.models import UserMessage
    from backend.services import notifications

    fake_host = _FakeWebhookHost()
    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: fake_host)
    result = notifications.on_training_event(
        'training.job.submitted',
        {
            'project_id': str(project.id),
            'job_id': 'job-site-1',
            'estimated_gpu_hours': '1.5',
        },
    )

    assert result['notified'] == 2
    assert UserMessage.objects.filter(user_id=owner.id).count() == 1
    assert UserMessage.objects.filter(user_id=member.id).count() == 1
    assert UserMessage.objects.filter(user_id=outsider.id).count() == 0
    assert len(fake_host.notifications) == 2
    # 站内通知必须带任务跳转，按钮文案由前端按收件人语言渲染（发送端不固化语言）
    assert fake_host.notification_links == [
        ('/plugins/training-core/jobs/job-site-1', ''),
        ('/plugins/training-core/jobs/job-site-1', ''),
    ]

    duplicate = notifications.on_training_event(
        'training.job.submitted',
        {
            'project_id': str(project.id),
            'job_id': 'job-site-1',
            'estimated_gpu_hours': '1.5',
        },
    )
    assert duplicate['notified'] == 0

    fake_host._cache_host.gateway.v3_cache_values.clear()
    replay_after_cache_loss = notifications.on_training_event(
        'training.job.submitted',
        {
            'project_id': str(project.id),
            'job_id': 'job-site-1',
            'estimated_gpu_hours': '1.5',
        },
    )
    assert replay_after_cache_loss['notified'] == 2
    assert UserMessage.objects.filter(user_id=owner.id).count() == 1
    assert UserMessage.objects.filter(user_id=member.id).count() == 1


@pytest.mark.django_db(transaction=True)
def test_settled_notification_uses_job_name_and_compact_gpu_hours(monkeypatch):
    """结算通知使用任务入口名并压缩 GPU 小时精度，同时入队归档任务。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='notify-settled-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    job = _make_running_job(user_id=owner.id, project=project)
    fake_host = _FakeWebhookHost()

    from backend.services import notifications

    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: fake_host)
    from backend import hooks
    from backend.services import archival

    monkeypatch.setattr(archival, '_resolve_plugin', lambda: fake_host)
    result = hooks._event_training_job_settled(
        {
            'project_id': str(project.id),
            'job_id': str(job.id),
            'actual_gpu_hours': '0.0147222222222222222222222222',
            'refund_amount': '0.9852777777777777777777777778',
        },
    )

    assert result['notified'] == 1
    assert any(task == archival.ARCHIVE_TASK_TYPE and key == f'archive:{job.id}'
               for _, task, _, key in fake_host.enqueued)
    assert fake_host.notifications[0][2] == (
        f'训练任务 train.py（UUID：{job.id}）已结算，'
        '实际消耗 0.014722 GPU·小时，退还 0.985278 GPU·小时。'
    )


@pytest.mark.django_db(transaction=True)
def test_diagnosis_updated_event_sends_site_notifications(monkeypatch):
    """诊断更新事件按成员发送 error 级别的站内通知。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='notify-diagnosis-owner')
    member, _ = bootstrap_plain_user(username='notify-diagnosis-member')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    F.add_member(project.id, member.id, role='developer')
    fake_host = _FakeWebhookHost()

    from src.apps.message.models import UserMessage
    from backend.services import notifications

    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: fake_host)
    result = notifications.on_training_event(
        'training.job.diagnosis.updated',
        {
            'project_id': str(project.id),
            'job_id': str(uuid.uuid4()),
            'created_count': 1,
            'updated_count': 0,
            'resolved_count': 0,
            'codes': ['cuda_oom'],
            'severity': 'error',
        },
    )

    assert result['notified'] == 2
    assert UserMessage.objects.filter(user_id=owner.id).count() == 1
    assert UserMessage.objects.filter(user_id=member.id).count() == 1
    assert fake_host.notifications[0][1] == '训练任务诊断已更新'
    assert fake_host.notifications[0][3] == 'error'


@pytest.mark.django_db(transaction=True)
def test_scheduler_queue_wait_event_sends_notifications_and_webhook(monkeypatch):
    """排队超时事件发送站内通知并入队 Webhook，幂等键绑定订阅与任务。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='notify-queue-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    fake_host = _FakeWebhookHost()

    from src.apps.message.models import UserMessage
    from backend.services import notifications

    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: fake_host)
    webhook = notifications.create_webhook(
        F.actor(owner.id, is_superuser=True),
        str(project.id),
        name='queue',
        url='https://8.8.8.8/queue',
        events=['queue.wait_overdue'],
    )
    result = notifications.on_training_event(
        'training.scheduler.queue.wait_overdue',
        {
            'project_id': str(project.id),
            'job_id': 'job-queue-1',
            'queue_entry_id': 'queue-entry-1',
            'queue_state': 'waiting',
            'wait_seconds': 7200,
            'threshold_seconds': 3600,
        },
    )

    assert result['notified'] == 1
    assert result['webhooks_enqueued'] == 1
    assert UserMessage.objects.filter(user_id=owner.id).count() == 1
    assert fake_host.notifications[0][1] == '训练任务排队时间过长'
    _, task_type, payload, idempotency_key = fake_host.enqueued[0]
    assert task_type == notifications.WEBHOOK_TASK_TYPE
    assert payload['webhook_id'] == webhook['id']
    assert payload['alert_type'] == 'queue.wait_overdue'
    assert payload['job_id'] == 'job-queue-1'
    assert idempotency_key == f"training-webhook:{webhook['id']}:queue.wait_overdue:job-queue-1"


@pytest.mark.django_db(transaction=True)
def test_scheduler_gang_failed_event_sends_notifications_and_webhook(monkeypatch):
    """Gang 调度失败事件发送站内通知并入队 Webhook。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='notify-gang-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    fake_host = _FakeWebhookHost()

    from src.apps.message.models import UserMessage
    from backend.services import notifications

    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: fake_host)
    webhook = notifications.create_webhook(
        F.actor(owner.id, is_superuser=True),
        str(project.id),
        name='gang',
        url='https://8.8.8.8/gang',
        events=['gang.scheduling_failed'],
    )
    result = notifications.on_training_event(
        'training.scheduler.gang.scheduling_failed',
        {
            'project_id': str(project.id),
            'job_id': 'job-gang-1',
            'queue_entry_id': 'queue-entry-gang-1',
            'expected_members': 2,
            'reason': 'no_capacity',
            'error': 'need 2 nodes with 4 GPUs each',
        },
    )

    assert result['notified'] == 1
    assert result['webhooks_enqueued'] == 1
    assert UserMessage.objects.filter(user_id=owner.id).count() == 1
    assert fake_host.notifications[0][1] == 'Gang 调度失败'
    _, task_type, payload, idempotency_key = fake_host.enqueued[0]
    assert task_type == notifications.WEBHOOK_TASK_TYPE
    assert payload['webhook_id'] == webhook['id']
    assert payload['alert_type'] == 'gang.scheduling_failed'
    assert payload['job_id'] == 'job-gang-1'
    assert idempotency_key == f"training-webhook:{webhook['id']}:gang.scheduling_failed:job-gang-1"


@pytest.mark.django_db(transaction=True)
def test_scheduler_gpu_offline_event_sends_notifications_and_webhook(monkeypatch):
    """节点或 GPU 离线事件发送站内通知，Webhook 幂等键额外带上节点标识。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='notify-node-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    fake_host = _FakeWebhookHost()

    from src.apps.message.models import UserMessage
    from backend.services import notifications

    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: fake_host)
    webhook = notifications.create_webhook(
        F.actor(owner.id, is_superuser=True),
        str(project.id),
        name='node',
        url='https://8.8.8.8/node',
        events=['node.offline'],
    )
    result = notifications.on_training_event(
        'training.scheduler.gpu_device.state_changed',
        {
            'project_id': str(project.id),
            'job_id': 'job-node-1',
            'node_uuid': 'node-a',
            'accelerator_id': 'gpu-0',
            'previous_state': 'online',
            'state': 'offline',
        },
    )

    assert result['notified'] == 1
    assert result['webhooks_enqueued'] == 1
    assert UserMessage.objects.filter(user_id=owner.id).count() == 1
    assert fake_host.notifications[0][1] == '训练节点或 GPU 离线'
    _, task_type, payload, idempotency_key = fake_host.enqueued[0]
    assert task_type == notifications.WEBHOOK_TASK_TYPE
    assert payload['webhook_id'] == webhook['id']
    assert payload['alert_type'] == 'node.offline'
    assert payload['job_id'] == 'job-node-1'
    assert idempotency_key == f"training-webhook:{webhook['id']}:node.offline:job-node-1:node-a"


@pytest.mark.django_db(transaction=True)
def test_scheduler_gpu_low_utilization_event_sends_notifications_and_webhook(monkeypatch):
    """GPU 低利用率事件发送通知并按分配标识落一条 active 告警状态。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='notify-gpu-low-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    fake_host = _FakeWebhookHost()

    from src.apps.message.models import UserMessage
    from backend.services import notifications

    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: fake_host)
    webhook = notifications.create_webhook(
        F.actor(owner.id, is_superuser=True),
        str(project.id),
        name='gpu-low',
        url='https://8.8.8.8/gpu-low',
        events=['gpu.low_utilization'],
    )
    result = notifications.on_training_event(
        'training.scheduler.gpu.low_utilization',
        {
            'project_id': str(project.id),
            'job_id': 'job-gpu-low-1',
            'allocation_id': 'alloc-gpu-low-1',
            'node_uuid': 'node-a',
            'accelerator_id': 'gpu-0',
            'average_utilization': 3.5,
            'threshold': 10.0,
            'window_seconds': 900,
            'sample_count': 9,
        },
    )

    assert result['notified'] == 1
    assert result['webhooks_enqueued'] == 1
    assert UserMessage.objects.filter(user_id=owner.id).count() == 1
    assert fake_host.notifications[0][1] == 'GPU 长时间低利用率'
    _, task_type, payload, idempotency_key = fake_host.enqueued[0]
    assert task_type == notifications.WEBHOOK_TASK_TYPE
    assert payload['webhook_id'] == webhook['id']
    assert payload['alert_type'] == 'gpu.low_utilization'
    assert payload['job_id'] == 'job-gpu-low-1'
    assert payload['event_payload']['average_utilization'] == 3.5
    assert idempotency_key == f"training-webhook:{webhook['id']}:gpu.low_utilization:alloc-gpu-low-1"

    AlertState = F.get_model('TrainingAlertState')
    state = AlertState.objects.get(alert_type='gpu.low_utilization', entity_id='alloc-gpu-low-1')
    assert state.status == 'active'
    assert str(state.project_id) == str(project.id)
    assert state.payload_json['average_utilization'] == 3.5


@pytest.mark.django_db(transaction=True)
def test_nonrecoverable_alerts_do_not_create_alert_state(monkeypatch):
    """不可恢复的事件照常通知但不产生告警状态记录。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='notify-nonrecoverable-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    fake_host = _FakeWebhookHost()

    from backend.services import notifications

    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: fake_host)
    result = notifications.on_training_event(
        'training.job.submitted',
        {
            'project_id': str(project.id),
            'job_id': 'job-nonrecoverable-state-1',
            'estimated_gpu_hours': '1.5',
        },
    )

    assert result['skipped'] is False
    AlertState = F.get_model('TrainingAlertState')
    assert AlertState.objects.filter(alert_type='job.submitted').count() == 0


@pytest.mark.django_db(transaction=True)
def test_scheduler_gpu_low_utilization_recovery_resolves_active_alert(monkeypatch):
    """低利用率恢复事件解除对应告警状态，并按同一分配标识重发 Webhook。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='notify-gpu-recovery-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    fake_host = _FakeWebhookHost()

    from src.apps.message.models import UserMessage
    from backend.services import notifications

    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: fake_host)
    webhook = notifications.create_webhook(
        F.actor(owner.id, is_superuser=True),
        str(project.id),
        name='gpu-recovery',
        url='https://8.8.8.8/gpu-recovery',
        events=['gpu.low_utilization'],
    )
    active_payload = {
        'project_id': str(project.id),
        'job_id': 'job-gpu-recovery-1',
        'allocation_id': 'alloc-gpu-recovery-1',
        'node_uuid': 'node-a',
        'accelerator_id': 'gpu-0',
        'average_utilization': 2.0,
        'threshold': 10.0,
        'window_seconds': 900,
        'sample_count': 8,
    }
    notifications.on_training_event('training.scheduler.gpu.low_utilization', active_payload)
    fake_host._cache_host.gateway.v3_cache_values.clear()
    result = notifications.on_training_event(
        'training.scheduler.gpu.low_utilization_recovered',
        {
            **active_payload,
            'average_utilization': 42.0,
            'sample_count': 6,
        },
    )

    assert result['resolved'] is True
    assert result['notified'] == 1
    assert result['webhooks_enqueued'] == 1
    assert UserMessage.objects.filter(user_id=owner.id).count() == 2
    assert fake_host.notifications[-1][1] == 'GPU 利用率已恢复'
    _, task_type, payload, idempotency_key = fake_host.enqueued[-1]
    assert task_type == notifications.WEBHOOK_TASK_TYPE
    assert payload['webhook_id'] == webhook['id']
    assert payload['alert_type'] == 'gpu.low_utilization'
    assert payload['event_payload']['resolved'] is True
    assert payload['event_payload']['average_utilization'] == 42.0
    assert idempotency_key == f"training-webhook:{webhook['id']}:gpu.low_utilization:alloc-gpu-recovery-1"

    AlertState = F.get_model('TrainingAlertState')
    state = AlertState.objects.get(alert_type='gpu.low_utilization', entity_id='alloc-gpu-recovery-1')
    assert state.status == 'resolved'
    assert state.resolved_at is not None


@pytest.mark.django_db(transaction=True)
def test_scheduler_gpu_low_utilization_recovery_is_project_scoped(monkeypatch):
    """恢复事件按项目隔离，他项目的同名分配标识不会解除本项目告警。"""
    cache.clear()
    owner_a, _ = bootstrap_super_admin(username='notify-gpu-scope-owner-a')
    owner_b, _ = bootstrap_super_admin(username='notify-gpu-scope-owner-b')
    F.make_user_pool(user_id=owner_a.id, total=None)
    F.make_user_pool(user_id=owner_b.id, total=None)
    project_a = F.make_project(owner_user_id=owner_a.id, pool_total='100')
    project_b = F.make_project(owner_user_id=owner_b.id, pool_total='100')
    fake_host = _FakeWebhookHost()

    from backend.services import notifications

    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: fake_host)
    shared_allocation_id = 'alloc-shared-id'
    active_payload = {
        'project_id': str(project_a.id),
        'job_id': 'job-gpu-scope-a',
        'allocation_id': shared_allocation_id,
        'node_uuid': 'node-a',
        'accelerator_id': 'gpu-0',
        'average_utilization': 2.0,
        'threshold': 10.0,
        'window_seconds': 900,
        'sample_count': 8,
    }
    notifications.on_training_event('training.scheduler.gpu.low_utilization', active_payload)
    cache.clear()

    result = notifications.on_training_event(
        'training.scheduler.gpu.low_utilization_recovered',
        {
            **active_payload,
            'project_id': str(project_b.id),
            'job_id': 'job-gpu-scope-b',
            'average_utilization': 42.0,
            'sample_count': 6,
        },
    )

    assert result == {'notified': 0, 'webhooks_enqueued': 0, 'skipped': True, 'resolved': False}
    AlertState = F.get_model('TrainingAlertState')
    state = AlertState.objects.get(
        project_id=project_a.id,
        alert_type='gpu.low_utilization',
        entity_id=shared_allocation_id,
    )
    assert state.status == 'active'


@pytest.mark.django_db(transaction=True)
def test_scheduler_gpu_low_utilization_recovery_without_active_alert_is_skipped(monkeypatch):
    """没有对应 active 告警时恢复事件整体跳过，不发通知也不入队。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='notify-gpu-recovery-skip-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    fake_host = _FakeWebhookHost()

    from src.apps.message.models import UserMessage
    from backend.services import notifications

    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: fake_host)
    result = notifications.on_training_event(
        'training.scheduler.gpu.low_utilization_recovered',
        {
            'project_id': str(project.id),
            'job_id': 'job-gpu-recovery-skip-1',
            'allocation_id': 'alloc-gpu-recovery-skip-1',
            'node_uuid': 'node-a',
            'accelerator_id': 'gpu-0',
            'average_utilization': 42.0,
            'threshold': 10.0,
            'window_seconds': 900,
            'sample_count': 6,
        },
    )

    assert result == {'notified': 0, 'webhooks_enqueued': 0, 'skipped': True, 'resolved': False}
    assert UserMessage.objects.filter(user_id=owner.id).count() == 0
    assert fake_host.notifications == []
    assert fake_host.enqueued == []


@pytest.mark.django_db(transaction=True)
def test_notification_preferences_can_disable_site_channel(monkeypatch):
    """偏好只订阅 webhook 通道时不再发送站内通知。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='notify-pref-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')

    from src.apps.message.models import UserMessage
    from backend.services import notifications

    fake_host = _FakeWebhookHost()
    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: fake_host)
    notifications.update_my_preferences(
        F.actor(owner.id, is_superuser=True),
        str(project.id),
        enabled=True,
        channels=['webhook'],
        alert_types=['job.failed'],
        rate_limit_seconds=60,
    )
    result = notifications.on_training_event(
        'training.job.state_changed',
        {'project_id': str(project.id), 'job_id': 'job-pref-1', 'new_state': 'failed'},
    )

    assert result['notified'] == 0
    assert UserMessage.objects.filter(user_id=owner.id).count() == 0
    assert fake_host.notifications == []


@pytest.mark.django_db(transaction=True)
def test_webhook_subscription_enqueue_and_delivery_use_host_port(monkeypatch):
    """创建订阅时校验地址，投递经宿主端口完成并回写成功状态。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='notify-webhook-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    fake_host = _FakeWebhookHost()

    from backend.services import notifications

    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: fake_host)
    webhook = notifications.create_webhook(
        F.actor(owner.id, is_superuser=True),
        str(project.id),
        name='ops',
        url='https://8.8.8.8/hook',
        events=['job.failed'],
    )

    result = notifications.on_training_event(
        'training.job.state_changed',
        {'project_id': str(project.id), 'job_id': 'job-hook-1', 'new_state': 'failed'},
    )

    assert fake_host.validated == ['https://8.8.8.8/hook']
    assert result['webhooks_enqueued'] == 1
    assert fake_host.enqueued[0][1] == notifications.WEBHOOK_TASK_TYPE
    assert fake_host.enqueued[0][3] == f"training-webhook:{webhook['id']}:job.failed:job-hook-1"

    delivered = notifications.deliver_webhook_handler(fake_host.enqueued[0][2])
    assert delivered == {'delivered': True, 'status': 204, 'attempt': 1}
    assert fake_host.delivered[0][0] == 'https://8.8.8.8/hook'
    assert fake_host.delivered[0][1]['alert_type'] == 'job.failed'
    assert fake_host.delivered[0][2]['headers']['X-Tenon-Plugin'] == 'training-core'

    Webhook = F.get_model('TrainingWebhookSubscription')
    row = Webhook.objects.get(id=webhook['id'])
    assert row.last_delivered_at is not None
    assert row.last_error == ''
    assert row.failure_count == 0
    assert row.dlq_at is None


@pytest.mark.django_db(transaction=True)
def test_webhook_delivery_failure_reenqueues_retry(monkeypatch):
    """投递失败时重新入队下一次重试，记录失败计数但不进死信。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='notify-webhook-retry-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    fake_host = _FakeWebhookHost()
    fake_host.delivery_results.append(SimpleNamespace(delivered=False, status_code=500, error='HTTP 500'))

    from backend.services import notifications

    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: fake_host)
    webhook = notifications.create_webhook(
        F.actor(owner.id, is_superuser=True),
        str(project.id),
        name='ops-retry',
        url='https://8.8.8.8/retry',
        events=['job.failed'],
    )
    payload = {
        'webhook_id': webhook['id'],
        'project_id': str(project.id),
        'alert_type': 'job.failed',
        'title': '训练任务失败',
        'content': '任务失败',
        'level': 'error',
        'job_id': 'job-hook-retry-1',
        'event_payload': {'new_state': 'failed'},
        'attempt': 1,
        'max_attempts': 3,
    }

    result = notifications.deliver_webhook_handler(payload)

    assert result['delivered'] is False
    assert result['retry_enqueued'] is True
    assert result['next_attempt'] == 2
    _, task_type, retry_payload, idempotency_key = fake_host.enqueued[0]
    assert task_type == notifications.WEBHOOK_TASK_TYPE
    assert retry_payload['attempt'] == 2
    assert retry_payload['max_attempts'] == 3
    assert idempotency_key == f"training-webhook-retry:{webhook['id']}:job.failed:job-hook-retry-1:2"

    Webhook = F.get_model('TrainingWebhookSubscription')
    row = Webhook.objects.get(id=webhook['id'])
    assert row.failure_count == 1
    assert row.last_error == 'HTTP 500'
    assert row.dlq_at is None


@pytest.mark.django_db(transaction=True)
def test_webhook_delivery_failure_handles_retry_enqueue_failure(monkeypatch):
    """重试入队自身失败时把错误记入 last_error，不吞掉投递失败事实。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='notify-retry-enqueue-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    fake_host = _FakeWebhookHost()
    fake_host.delivery_results.append(SimpleNamespace(delivered=False, status_code=500, error='HTTP 500'))
    fake_host.enqueue_error = 'queue unavailable'

    from backend.services import notifications

    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: fake_host)
    webhook = notifications.create_webhook(
        F.actor(owner.id, is_superuser=True),
        str(project.id),
        name='ops-retry-enqueue',
        url='https://8.8.8.8/retry-enqueue',
        events=['job.failed'],
    )
    payload = {
        'webhook_id': webhook['id'],
        'project_id': str(project.id),
        'alert_type': 'job.failed',
        'title': '训练任务失败',
        'content': '任务失败',
        'level': 'error',
        'job_id': 'job-hook-retry-enqueue-1',
        'event_payload': {'new_state': 'failed'},
        'attempt': 1,
        'max_attempts': 3,
    }

    result = notifications.deliver_webhook_handler(payload)

    assert result['delivered'] is False
    assert result['retry_enqueued'] is False
    assert result['next_attempt'] == 2
    assert result['enqueue_error'] == 'queue unavailable'
    assert fake_host.enqueued == []

    Webhook = F.get_model('TrainingWebhookSubscription')
    row = Webhook.objects.get(id=webhook['id'])
    assert row.failure_count == 1
    assert 'retry enqueue failed: queue unavailable' in row.last_error
    assert row.dlq_at is None


@pytest.mark.django_db(transaction=True)
def test_webhook_delivery_failure_moves_to_dlq_after_max_attempts(monkeypatch):
    """达到最大投递次数后转入死信，不再入队重试。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='notify-webhook-dlq-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    fake_host = _FakeWebhookHost()
    fake_host.delivery_results.append(SimpleNamespace(delivered=False, status_code=503, error='HTTP 503'))

    from backend.services import notifications

    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: fake_host)
    webhook = notifications.create_webhook(
        F.actor(owner.id, is_superuser=True),
        str(project.id),
        name='ops-dlq',
        url='https://8.8.8.8/dlq',
        events=['job.failed'],
    )
    payload = {
        'webhook_id': webhook['id'],
        'project_id': str(project.id),
        'alert_type': 'job.failed',
        'title': '训练任务失败',
        'content': '任务失败',
        'level': 'error',
        'job_id': 'job-hook-dlq-1',
        'event_payload': {'new_state': 'failed'},
        'attempt': 3,
        'max_attempts': 3,
    }

    result = notifications.deliver_webhook_handler(payload)

    assert result['delivered'] is False
    assert result['dlq'] is True
    assert result['attempt'] == 3
    assert fake_host.enqueued == []

    Webhook = F.get_model('TrainingWebhookSubscription')
    row = Webhook.objects.get(id=webhook['id'])
    assert row.failure_count == 3
    assert row.last_error == 'DLQ: HTTP 503'
    assert row.dlq_at is not None


@pytest.mark.django_db(transaction=True)
def test_budget_alert_scan_sends_project_near_exhausted_notifications(monkeypatch):
    """预算扫描对逼近耗尽的项目发一条 warning 通知，重复扫描被去重。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='notify-budget-project-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(
        owner_user_id=owner.id,
        pool_total='10',
        pool_used='8',
        pool_reserved='1.5',
    )
    F.get_model('Project').objects.exclude(id=project.id).update(archived=True)
    fake_host = _FakeWebhookHost()

    from src.apps.message.models import UserMessage
    from backend.services import notifications

    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: fake_host)
    result = notifications.scan_budget_alerts()

    assert result['scanned_projects'] == 1
    assert result['alerts_emitted'] == 1
    assert result['notified'] == 1
    assert UserMessage.objects.filter(user_id=owner.id).count() == 1
    assert fake_host.notifications[0][3] == 'warning'
    assert 'budget.project_near_exhausted' in fake_host.notifications[0][1] or '预算即将耗尽' in fake_host.notifications[0][1]

    duplicate = notifications.scan_budget_alerts()
    assert duplicate['notified'] == 0


@pytest.mark.django_db(transaction=True)
def test_budget_alert_scan_enqueues_budget_webhooks(monkeypatch):
    """用户预算逼近耗尽时为订阅者入队 Webhook，任务载荷不带任务标识。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='notify-budget-webhook-owner')
    F.make_user_pool(user_id=owner.id, total='10', used='9.5', reserved='0')
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    F.get_model('Project').objects.exclude(id=project.id).update(archived=True)
    fake_host = _FakeWebhookHost()

    from backend.services import notifications

    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: fake_host)
    notifications.create_webhook(
        F.actor(owner.id, is_superuser=True),
        str(project.id),
        name='budget',
        url='https://8.8.8.8/budget',
        events=['budget.user_near_exhausted'],
    )

    result = notifications.scan_budget_alerts()

    assert result['alerts_emitted'] == 1
    assert result['webhooks_enqueued'] == 1
    _, task_type, payload, idempotency_key = fake_host.enqueued[0]
    assert task_type == notifications.WEBHOOK_TASK_TYPE
    assert payload['alert_type'] == 'budget.user_near_exhausted'
    assert payload['job_id'] == ''
    assert idempotency_key.startswith('training-webhook:')


@pytest.mark.django_db(transaction=True)
def test_budget_scan_does_not_repair_decimal_columns_at_runtime(monkeypatch):
    """预算扫描不在运行时修复 decimal 字段，也不触碰旧数据库接口。"""
    from backend.services import notifications

    class FakePlugin:
        """任何 db_ 前缀访问都判定失败的插件替身。"""

        def __getattr__(self, name: str):
            """拦截旧数据库接口访问，仅放行非 db_ 属性。

            Args:
                name: 被访问的属性名。

            Returns:
                object: 非 db_ 前缀属性抛 AttributeError 交由默认行为处理。

            Raises:
                AssertionError: 访问 db_ 前缀属性时失败。
            """
            if name.startswith('db_'):
                raise AssertionError(f'预算扫描不得调用旧数据库接口: {name}')
            raise AttributeError(name)

    fake_plugin = FakePlugin()
    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: fake_plugin)
    monkeypatch.setattr(notifications, '_dispatch_alert', lambda *args, **kwargs: {'skipped': True})

    result = notifications.scan_budget_alerts(limit=1)

    assert result['repaired_user_pool_fields'] == 0


def test_budget_user_alert_skips_invalid_budget_source_user_id():
    """预算来源用户标识为空时不解析归属人也不发用户级告警。"""
    from backend.services import notifications

    project = SimpleNamespace(budget_source_user_id='', name='bad-project')
    user_pool = SimpleNamespace(
        total_gpu_hours_per_month=Decimal('10'),
        used_this_cycle=Decimal('9.5'),
        reserved_this_cycle=Decimal('0'),
    )

    assert notifications._budget_source_user_id(project) is None
    assert notifications._budget_user_alert(project, user_pool) is None


def _make_running_job(*, user_id, project, started_seconds_ago=3600):
    """创建一个从指定时间前开始运行的训练任务。

    Args:
        user_id: 提交人用户标识。
        project: 任务所属项目记录。
        started_seconds_ago: 开始时间距当前时间的秒数。

    Returns:
        TrainingJob: 处于 running 状态的任务记录。
    """
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    TrainingJob = F.get_model('TrainingJob')
    TrainingJob.objects.filter(state='running').update(state='completed')
    started_at = dj_timezone.now() - timedelta(seconds=started_seconds_ago)
    return TrainingJob.objects.create(
        id=uuid.uuid4(),
        experiment_id=exp.id,
        project_id=project.id,
        submitted_by_user_id=user_id,
        state='running',
        gpu_request_json={'count': 1, 'kind': 'gpu'},
        estimated_gpu_hours=Decimal('1.0'),
        reserved_gpu_hours=Decimal('1.0'),
        actual_gpu_hours=None,
        max_runtime_seconds=7200,
        env_preset_version_id=env.id,
        dataset_version_ids_json=[],
        entrypoint='train.py',
        args_json=[],
        env_vars_json={},
        repro_bundle_json={'git_commit_sha': 'a' * 40, 'image_digest_at_submit': 'sha256:a', 'seed': 42},
        assigned_node_uuids_json=['node-a'],
        assigned_gpu_alloc_ids_json=[],
        runner_exec_handle='runner-job-stall',
        runner_kind='docker',
        state_changed_at=started_at,
        started_at=started_at,
        idempotency_key=f'test-stall-{uuid.uuid4().hex}',
    )


def _make_retry_exhausted_job(*, user_id, project, retry_attempt=3, state='failed'):
    """创建一条重试血缘的训练任务，用于重试耗尽告警场景。

    Args:
        user_id: 提交人用户标识。
        project: 任务所属项目记录。
        retry_attempt: 已消耗的重试次数。
        state: 任务终态，默认 failed。

    Returns:
        TrainingJob: 带重试血缘的任务记录。
    """
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    TrainingJob = F.get_model('TrainingJob')
    TrainingJob.objects.filter(lineage_kind='retry').delete()
    parent_id = uuid.uuid4()
    changed_at = dj_timezone.now() - timedelta(minutes=5)
    return TrainingJob.objects.create(
        id=uuid.uuid4(),
        experiment_id=exp.id,
        project_id=project.id,
        submitted_by_user_id=user_id,
        parent_job_id=parent_id,
        derived_from_job_id=parent_id,
        retry_attempt=retry_attempt,
        lineage_kind='retry',
        state=state,
        gpu_request_json={'count': 1, 'kind': 'gpu'},
        estimated_gpu_hours=Decimal('1.0'),
        reserved_gpu_hours=Decimal('0'),
        actual_gpu_hours=Decimal('0'),
        max_runtime_seconds=7200,
        env_preset_version_id=env.id,
        dataset_version_ids_json=[],
        entrypoint='train.py',
        args_json=[],
        env_vars_json={},
        repro_bundle_json={'git_commit_sha': 'a' * 40, 'image_digest_at_submit': 'sha256:a', 'seed': 42},
        assigned_node_uuids_json=['node-a'],
        assigned_gpu_alloc_ids_json=[],
        runner_exec_handle='runner-retry-exhausted',
        runner_kind='docker',
        state_changed_at=changed_at,
        started_at=changed_at - timedelta(minutes=10),
        finished_at=changed_at,
        exit_code=1,
        idempotency_key=f'test-retry-exhausted-{uuid.uuid4().hex}',
    )


@pytest.mark.django_db(transaction=True)
def test_job_stall_scan_sends_no_logs_and_metrics_stalled_notifications(monkeypatch):
    """停滞扫描对同一任务发出无日志与指标未变化两条告警，重复扫描被去重。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='notify-stall-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    job = _make_running_job(user_id=owner.id, project=project, started_seconds_ago=3600)
    fake_host = _FakeWebhookHost()

    from src.apps.message.models import UserMessage
    from backend.services import notifications

    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: fake_host)
    webhook = notifications.create_webhook(
        F.actor(owner.id, is_superuser=True),
        str(project.id),
        name='stall',
        url='https://8.8.8.8/stall',
        events=['job.no_logs'],
    )
    result = notifications.scan_job_stall_alerts(
        no_log_seconds=900,
        metric_stall_seconds=1800,
        min_runtime_seconds=300,
    )

    assert result['scanned_jobs'] == 1
    assert result['alerts_emitted'] == 2
    assert result['notified'] == 2
    titles = {item[1] for item in fake_host.notifications}
    assert '训练任务长时间无日志' in titles
    assert '训练任务指标长期未变化' in titles
    assert UserMessage.objects.filter(user_id=owner.id).count() == 2
    assert result['webhooks_enqueued'] == 1
    _, task_type, payload, idempotency_key = fake_host.enqueued[0]
    assert task_type == notifications.WEBHOOK_TASK_TYPE
    assert payload['webhook_id'] == webhook['id']
    assert payload['alert_type'] == 'job.no_logs'
    assert payload['job_id'] == str(job.id)
    assert idempotency_key == f"training-webhook:{webhook['id']}:job.no_logs:{job.id}"

    duplicate = notifications.scan_job_stall_alerts(
        no_log_seconds=900,
        metric_stall_seconds=1800,
        min_runtime_seconds=300,
    )
    assert duplicate['notified'] == 0
    assert duplicate['webhooks_enqueued'] == 0
    assert str(job.id)


@pytest.mark.django_db(transaction=True)
def test_job_stall_scan_skips_recent_log_and_metric(monkeypatch):
    """日志与指标均有新鲜写入的任务不触发停滞告警。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='notify-stall-recent-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    job = _make_running_job(user_id=owner.id, project=project, started_seconds_ago=3600)

    TrainingJobLogChunk = F.get_model('TrainingJobLogChunk')
    TrainingJobMetric = F.get_model('TrainingJobMetric')
    TrainingJobLogChunk.objects.create(
        job_id=job.id,
        project_id=job.project_id,
        seq=1,
        object_key=f'logs/{job.id}/stdout/1.bin',
        byte_size=128,
        lines_count=3,
        level='info',
    )
    TrainingJobMetric.objects.create(
        job_id=job.id,
        project_id=job.project_id,
        step=1,
        name='loss',
        value=Decimal('0.5'),
    )
    fake_host = _FakeWebhookHost()

    from backend.services import notifications

    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: fake_host)
    result = notifications.scan_job_stall_alerts(
        no_log_seconds=900,
        metric_stall_seconds=1800,
        min_runtime_seconds=300,
    )

    assert result['scanned_jobs'] == 1
    assert result['alerts_emitted'] == 0
    assert fake_host.notifications == []


@pytest.mark.django_db(transaction=True)
def test_retry_exhaustion_scan_sends_notifications_and_webhook(monkeypatch):
    """重试次数达阈值时发通知并入队 Webhook，重复扫描不再产告警。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='notify-retry-exhausted-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    job = _make_retry_exhausted_job(user_id=owner.id, project=project, retry_attempt=3)
    fake_host = _FakeWebhookHost()

    from src.apps.message.models import UserMessage
    from backend.services import notifications

    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: fake_host)
    webhook = notifications.create_webhook(
        F.actor(owner.id, is_superuser=True),
        str(project.id),
        name='retry',
        url='https://8.8.8.8/retry',
        events=['retry.exhausted'],
    )
    result = notifications.scan_retry_exhaustion_alerts(max_retry_attempts=3)

    assert result['scanned_jobs'] == 1
    assert result['alerts_emitted'] == 1
    assert result['notified'] == 1
    assert result['webhooks_enqueued'] == 1
    assert UserMessage.objects.filter(user_id=owner.id).count() == 1
    assert fake_host.notifications[0][1] == '训练任务重试已耗尽'
    _, task_type, payload, idempotency_key = fake_host.enqueued[0]
    assert task_type == notifications.WEBHOOK_TASK_TYPE
    assert payload['webhook_id'] == webhook['id']
    assert payload['alert_type'] == 'retry.exhausted'
    assert payload['job_id'] == str(job.id)
    assert payload['event_payload']['retry_attempt'] == 3
    assert payload['event_payload']['max_retry_attempts'] == 3
    assert idempotency_key == f"training-webhook:{webhook['id']}:retry.exhausted:{job.id}"

    cache.clear()
    duplicate = notifications.scan_retry_exhaustion_alerts(max_retry_attempts=3)
    assert duplicate['alerts_emitted'] == 0
    assert duplicate['notified'] == 0
    assert duplicate['webhooks_enqueued'] == 0
    TrainingAlertState = F.get_model('TrainingAlertState')
    assert TrainingAlertState.objects.filter(
        project_id=project.id,
        alert_type='retry.exhausted',
        entity_id=str(job.id),
    ).count() == 1


@pytest.mark.django_db(transaction=True)
def test_retry_exhaustion_scan_skips_below_threshold(monkeypatch):
    """重试次数未达阈值时不纳入扫描也不发告警。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='notify-retry-below-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    _make_retry_exhausted_job(user_id=owner.id, project=project, retry_attempt=2)
    fake_host = _FakeWebhookHost()

    from backend.services import notifications

    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: fake_host)
    result = notifications.scan_retry_exhaustion_alerts(max_retry_attempts=3)

    assert result['scanned_jobs'] == 0
    assert result['alerts_emitted'] == 0
    assert fake_host.notifications == []


@pytest.mark.django_db(transaction=True)
def test_webhook_url_validation_delegates_to_host(monkeypatch):
    """Webhook 地址校验委托宿主出口策略，被拒地址不入库。"""
    owner, _ = bootstrap_super_admin(username='notify-webhook-policy-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    fake_host = _FakeWebhookHost()

    from backend.exceptions import ValidationError
    from backend.services import notifications

    monkeypatch.setattr(notifications, '_resolve_plugin', lambda: fake_host)
    with pytest.raises(ValidationError):
        notifications.create_webhook(
            F.actor(owner.id, is_superuser=True),
            str(project.id),
            name='bad',
            url='https://127.0.0.1/hook',
            events=['job.failed'],
        )
    assert fake_host.validated == ['https://127.0.0.1/hook']
