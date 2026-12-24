from __future__ import annotations

from src.plugin_sdk import Log, PluginService

from . import hooks as _hooks  # noqa: F401


def publish_domain_event(event_name: str, payload: dict[str, object]):
    return plugin.publish_event(event_name, payload)


def publish_import_event(event_kind: str, payload: dict[str, object]):
    if event_kind == 'queued':
        return publish_domain_event('training.cvat.import.queued', payload)
    if event_kind == 'progressed':
        return publish_domain_event('training.cvat.import.progressed', payload)
    if event_kind == 'completed':
        return publish_domain_event('training.cvat.import.completed', payload)
    if event_kind == 'failed':
        return publish_domain_event('training.cvat.import.failed', payload)
    if event_kind == 'cancelled':
        return publish_domain_event('training.cvat.import.cancelled', payload)
    raise ValueError(f'unsupported CVAT import event kind: {event_kind}')


def export_worker_handler(payload):
    from .services.import_workers import export_worker_handler as handler
    from .services.import_notifications import dispatch_import_work
    return dispatch_import_work(handler, payload)


def poll_worker_handler(payload):
    from .services.import_workers import poll_worker_handler as handler
    from .services.import_notifications import dispatch_import_work
    return dispatch_import_work(handler, payload)


def import_worker_handler(payload):
    from .services.import_workers import import_worker_handler as handler
    from .services.import_notifications import dispatch_import_work
    return dispatch_import_work(handler, payload)


def notification_worker_handler(payload):
    from .services.import_notifications import notify_import_terminal
    return notify_import_terminal(payload)


class TrainingCvat(PluginService):
    plugin_id = 'training-cvat'
    plugin_name = 'Training CVAT Connector'
    version = '0.1.1'
    author = 'Tenon'
    description = 'CVAT 连接、资源浏览与训练数据集快照导入'

    def on_load(self):
        self.host_register_worker_handler('training_cvat.export', export_worker_handler)
        self.host_register_worker_handler('training_cvat.poll', poll_worker_handler)
        self.host_register_worker_handler('training_cvat.import', import_worker_handler)
        self.host_register_worker_handler('training_cvat.notify', notification_worker_handler)
        Log.info('[training-cvat] worker handlers registered')


plugin = TrainingCvat()


__all__ = (
    'TrainingCvat',
    'export_worker_handler',
    'import_worker_handler',
    'plugin',
    'poll_worker_handler',
    'publish_domain_event',
    'publish_import_event',
)
