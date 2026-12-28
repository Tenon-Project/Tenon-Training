"""导入终态通知的调度、失败重排与真实消息投递测试。

覆盖终态后只通知发起人、重复投递不重复入队、入队失败不改终态但可重排，
以及重试成为新发起人后通知对象随之转移。
"""

from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

import training_cvat_test_factories as F
from import_fakes import FakeCvatClient, FakeImportPlugin
from test_import_runs import _command, _connection


def test_notification_scheduling_after_terminal_and_replay():
    """验证通知只在终态后调度，重复投递复用同一通知载荷。"""
    from backend.services.import_notifications import dispatch_import_work
    from backend.services.import_runs import create_import_run
    from backend.services.import_workers import export_worker_handler, poll_worker_handler

    plugin = FakeImportPlugin(member_user_ids=(81, 82))
    client = FakeCvatClient()
    project_id = '00000000-0000-0000-0000-000000000081'
    connection = _connection(plugin, 81, project_id)
    run = create_import_run(F.actor(81), _command(project_id, connection.id), plugin_service=plugin)
    payload = {'import_run_id': run.id}
    dispatch_import_work(export_worker_handler, payload, plugin_service=plugin, client_factory=lambda _: client)
    assert not any(task[1] == 'training_cvat.notify' for task in plugin.enqueued)
    client.finish()
    for _ in range(2):
        assert dispatch_import_work(poll_worker_handler, payload, plugin_service=plugin, client_factory=lambda _: client)['status'] == 'completed'
    tasks = [task for task in plugin.enqueued if task[1] == 'training_cvat.notify']
    assert len(tasks) == 2
    assert tasks[0][2:] == tasks[1][2:]
    assert tasks[0][2] == payload


def test_failed_notification_enqueue_does_not_change_terminal_and_replay_reschedules():
    """验证通知入队失败不改变终态，重投递会重新调度通知。"""
    from backend.services.import_notifications import dispatch_import_work
    from backend.services.import_runs import create_import_run, get_import_run
    from backend.services.import_workers import export_worker_handler

    class EnqueueFailure(FakeImportPlugin):
        """首次通知入队抛错、其后放行的插件替身。"""

        def host_enqueue_task(self, queue, task_type, payload, **kwargs):
            """对首次通知入队注入临时队列错误。"""
            if task_type == 'training_cvat.notify' and not getattr(self, 'retried', False):
                self.retried = True
                raise RuntimeError('temporary notification queue error')
            return super().host_enqueue_task(queue, task_type, payload, **kwargs)

    plugin = EnqueueFailure(member_user_ids=(81,))
    project_id = '00000000-0000-0000-0000-000000000081'
    connection = _connection(plugin, 81, project_id)
    run = create_import_run(F.actor(81), _command(project_id, connection.id), plugin_service=plugin)
    payload = {'import_run_id': run.id}

    def broken_client(_):
        """始终抛出临时导出错误，用于驱动失败路径。"""
        raise RuntimeError('temporary export error')

    with pytest.raises(RuntimeError, match='temporary notification queue error'):
        dispatch_import_work(export_worker_handler, payload, plugin_service=plugin, client_factory=broken_client)
    assert get_import_run(F.actor(81), project_id=project_id, import_run_id=run.id, plugin_service=plugin).status == 'failed'
    assert dispatch_import_work(export_worker_handler, payload, plugin_service=plugin, client_factory=broken_client)['status'] == 'failed'
    assert plugin.enqueued[-1][1] == 'training_cvat.notify'


@pytest.mark.django_db(transaction=True)
def test_real_host_messages_only_initiator_and_retry_is_independent(monkeypatch):
    """验证通知只发给发起人且内容脱敏，重试后新发起人独立收到通知。"""
    from backend.services.import_notifications import notify_import_terminal
    from backend.services.import_runs import create_import_run, fail_import_run, retry_import_run
    from backend.services.import_workers import _complete_import_run, _update_run, export_worker_handler, poll_worker_handler
    from src.apps.message.models import UserMessage
    from src.apps.plugin.core.port_adapters import NotificationPortAdapter
    from src.apps.plugin.models import Plugin, PluginNotificationDelivery
    from src.apps.plugin.ports.notifications import NotificationSendRequest
    from src.apps.user_manager.models import User

    initiator = User.objects.create(userName='cvat-notify-starter', password='fixture', passwordSalt='cvat-notify-starter-salt')
    other = User.objects.create(userName='cvat-notify-other', password='fixture', passwordSalt='cvat-notify-other-salt')
    manifest = yaml.safe_load((Path(__file__).resolve().parents[1] / 'plugin.yaml').read_text())
    Plugin.objects.update_or_create(name='training-cvat', defaults={
        'version': '0.1.0', 'directory_name': 'training-cvat', 'status': 'enabled', 'manifest': manifest,
    })

    class RealMessages(FakeImportPlugin):
        """把通知转发到真实宿主通知适配器的插件替身。"""

        def host_send_notification(self, user_ids, **kwargs):
            """经真实 NotificationPortAdapter 发送站内通知。"""
            return NotificationPortAdapter().send(NotificationSendRequest(
                plugin_id='training-cvat', user_ids=user_ids, **kwargs))

    plugin = RealMessages(member_user_ids=(initiator.id, other.id))
    project_id = '00000000-0000-0000-0000-000000000081'
    connection = _connection(plugin, initiator.id, project_id)
    original = create_import_run(F.actor(initiator.id), _command(project_id, connection.id), plugin_service=plugin)
    fail_import_run(original.id, code='template_validation_failed', summary='Token abc https://example.invalid/export?sig=private-secret')
    # 终态事实不可变，确保重试不会替换原通知的载荷。
    fail_import_run(original.id, code='other_error', summary='another secret')
    for _ in range(2):
        notify_import_terminal({'import_run_id': original.id}, plugin_service=plugin)
    first = UserMessage.objects.get(user=initiator, message__source='plugin:training-cvat').message
    assert first.level == 'error'
    assert '数据集目录、格式或标注校验未通过' in first.content
    assert 'private-secret' not in first.content
    assert 'another secret' not in first.content
    assert first.link_url.endswith('/imports/' + original.id)
    assert not UserMessage.objects.filter(user=other, message__source='plugin:training-cvat').exists()
    assert PluginNotificationDelivery.objects.filter(plugin__name='training-cvat').count() == 1

    # 其他成员重试时，该成员而非原创建者成为新运行的发起人。
    retried = retry_import_run(F.actor(other.id), project_id=project_id, import_run_id=original.id, plugin_service=plugin)
    client = FakeCvatClient()
    export_worker_handler({'import_run_id': retried.id}, plugin_service=plugin, client_factory=lambda _: client)
    client.finish()
    assert poll_worker_handler({'import_run_id': retried.id}, plugin_service=plugin, client_factory=lambda _: client)['status'] == 'completed'
    for _ in range(2):
        notify_import_terminal({'import_run_id': retried.id}, plugin_service=plugin)
    assert UserMessage.objects.filter(user=initiator, message__source='plugin:training-cvat').count() == 1
    second = UserMessage.objects.get(user=other, message__source='plugin:training-cvat').message
    assert second.level == 'success'
    assert second.link_url.startswith('/plugins/training-core/datasets/')
    assert second.link_url.endswith('?projectId=' + project_id)
    assert PluginNotificationDelivery.objects.filter(plugin__name='training-cvat').count() == 2
