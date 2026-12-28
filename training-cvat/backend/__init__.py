"""training-cvat 插件入口。

定义 CVAT 连接器插件服务（TrainingCvat），注册导入相关 worker handler，
并提供领域事件发布辅助函数。
"""

from __future__ import annotations

from src.plugin_sdk import Log, PluginService

from . import hooks as _hooks  # noqa: F401


def publish_domain_event(event_name: str, payload: dict[str, object]):
    """发布 training-cvat 领域事件到宿主事件总线。

    Args:
        event_name: 事件名称，如 training.cvat.import.queued。
        payload: 事件负载。

    Returns:
        宿主事件总线的发布结果。
    """
    return plugin.publish_event(event_name, payload)


def publish_import_event(event_kind: str, payload: dict[str, object]):
    """按导入事件类型发布对应的 training.cvat.import.* 领域事件。

    Args:
        event_kind: 导入事件类型，支持 queued/progressed/completed/failed/cancelled。
        payload: 事件负载。

    Returns:
        宿主事件总线的发布结果。

    Raises:
        ValueError: event_kind 不在支持的事件类型集合内。
    """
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
    """导出任务 worker 入口：委托 import_workers 执行导出并统一走导入工作分发。

    Args:
        payload: worker 任务负载。

    Returns:
        导入工作分发结果。
    """
    from .services.import_workers import export_worker_handler as handler
    from .services.import_notifications import dispatch_import_work
    return dispatch_import_work(handler, payload)


def poll_worker_handler(payload):
    """轮询任务 worker 入口：委托 import_workers 执行轮询并统一走导入工作分发。

    Args:
        payload: worker 任务负载。

    Returns:
        导入工作分发结果。
    """
    from .services.import_workers import poll_worker_handler as handler
    from .services.import_notifications import dispatch_import_work
    return dispatch_import_work(handler, payload)


def import_worker_handler(payload):
    """导入任务 worker 入口：委托 import_workers 执行导入并统一走导入工作分发。

    Args:
        payload: worker 任务负载。

    Returns:
        导入工作分发结果。
    """
    from .services.import_workers import import_worker_handler as handler
    from .services.import_notifications import dispatch_import_work
    return dispatch_import_work(handler, payload)


def notification_worker_handler(payload):
    """通知任务 worker 入口：将导入终态通知委派给 import_notifications 处理。

    Args:
        payload: worker 任务负载。

    Returns:
        终态通知处理结果。
    """
    from .services.import_notifications import notify_import_terminal
    return notify_import_terminal(payload)


class TrainingCvat(PluginService):
    """CVAT 连接器插件服务。

    负责插件加载时注册导入流水线所需的四个 worker handler
    （导出、轮询、导入、通知），并持有插件级事件发布能力。
    """

    plugin_id = 'training-cvat'
    plugin_name = 'Training CVAT Connector'
    version = '0.1.1'
    author = 'Tenon'
    description = 'CVAT 连接、资源浏览与训练数据集快照导入'

    def on_load(self):
        """插件加载钩子：注册 training_cvat.* worker handler。"""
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
