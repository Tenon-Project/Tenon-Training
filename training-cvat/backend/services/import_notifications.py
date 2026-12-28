"""training-cvat 导入终态通知服务。

在导入任务进入 completed/failed 终态后，经幂等任务队列投递通知，
并向导入发起人发送站内通知；通知内容严格脱敏，不携带 CVAT 原始
响应或签名 URL。
"""

from __future__ import annotations

from collections.abc import Mapping
from uuid import UUID

from src.plugin_sdk.errors import PluginPermissionError, PluginNotFoundError
from src.plugin_sdk.runtime import get_plugin

from ..exceptions import CvatForbidden, CvatValidationError
from .import_continuation import call_import_core
from .import_runs import _row, _sanitize_summary

_TERMINAL = frozenset({'completed', 'failed'})
_TASK_NAME = 'training_cvat.notify'
_ERROR_SUMMARIES = {
    'template_validation_failed': '数据集目录、格式或标注校验未通过。',
    'cvat_export_timeout': '等待 CVAT 导出超过时限或进度长时间停滞。',
    'cvat_export_failed': 'CVAT 导出失败。',
    'cvat_export_start_failed': '未能启动 CVAT 导出。',
    'cvat_poll_failed': '读取 CVAT 导出状态失败。',
    'dataset_import_failed': '下载、保存或校验数据集时出错。',
    'dataset_content_unchanged': '源数据暂无变化，未创建新版本。',
    'download_expired': 'CVAT 导出下载链接已失效。',
    'download_failed': '下载 CVAT 导出文件失败。',
}


def _run_id(payload: Mapping[str, object]) -> str:
    """校验通知任务负载并提取规范化的导入任务 ID。

    负载只允许携带 import_run_id 单个键。

    Args:
        payload: worker 任务负载。

    Returns:
        标准格式的 UUID 字符串。

    Raises:
        CvatValidationError: 负载含多余键或 ID 非法时。
    """
    if not isinstance(payload, Mapping) or set(payload) != {'import_run_id'}:
        raise CvatValidationError('通知任务只允许 import_run_id')
    try:
        return str(UUID(str(payload['import_run_id'])))
    except (TypeError, ValueError) as exc:
        raise CvatValidationError('import_run_id 必须是有效 UUID') from exc


def enqueue_terminal_notification(plugin, import_run_id: str) -> None:
    """为终态导入任务入队通知任务（幂等键防重）。

    仅当任务状态为 completed/failed 时入队；worker 重放沿用同一
    幂等键，不会重复投递。

    Args:
        plugin: 插件服务对象。
        import_run_id: 导入任务 ID。
    """
    row = _row(import_run_id)
    if row.status not in _TERMINAL:
        return
    plugin.host_enqueue_task(
        'default', _TASK_NAME, {'import_run_id': row.id},
        idempotency_key=f'training-cvat:terminal-notify:{row.id}',
    )


def dispatch_import_work(handler, payload: Mapping[str, object], *, plugin_service=None, **kwargs):
    """先完成导入处理，再调度终态通知；worker 重放仅经同一幂等键重新调度。

    Args:
        handler: 导入处理函数（导出/轮询/导入 worker）。
        payload: worker 任务负载。
        plugin_service: 可选插件服务对象，缺省按 ID 获取。

    Returns:
        handler 的处理结果。
    """
    plugin = plugin_service if plugin_service is not None else get_plugin('training-cvat')
    result = handler(payload, plugin_service=plugin, **kwargs)
    if isinstance(result, Mapping) and result.get('status') in _TERMINAL:
        # 此处的失败只会重试原 worker，其持久化的终态保持不变。
        enqueue_terminal_notification(plugin, _run_id(payload))
    return result


def notify_import_terminal(payload: Mapping[str, object], *, plugin_service=None) -> dict[str, object]:
    """向导入发起人发送终态（completed/failed）站内通知。

    通知前经委托校验发起人仍是项目成员；被移出项目的成员不会收到
    任何项目数据。失败通知仅携带预置错误摘要，绝不包含 CVAT 原始
    响应或签名 URL。

    Args:
        payload: worker 任务负载，只允许携带 import_run_id。
        plugin_service: 可选插件服务对象，缺省按 ID 获取。

    Returns:
        处理结果字典：notified（已发送）、ignored（非终态）或
        recipient_unavailable（发起人已非项目成员）。

    Raises:
        CvatValidationError: 负载非法或导入发起人无效时。
    """
    plugin = plugin_service if plugin_service is not None else get_plugin('training-cvat')
    row = _row(_run_id(payload))
    if row.status not in _TERMINAL:
        return {'status': 'ignored'}
    if type(row.created_by_user_id) is not int or row.created_by_user_id <= 0:
        raise CvatValidationError('导入发起人无效')
    try:
        # 终态任务只允许委托这一项只读调用，绝不做变更操作。
        call_import_core(plugin, row, 'training.project.get', row.project_id, notification_read=True)
    except (CvatForbidden, PluginPermissionError, PluginNotFoundError):
        # 已被移出项目的成员不得接收项目数据。
        return {'status': 'recipient_unavailable'}

    project_id = str(UUID(row.project_id))
    run_id = str(UUID(row.id))
    variables = {
        'dataset_name': _sanitize_summary(row.dataset_name)[:160],
        'version': _sanitize_summary(row.requested_version)[:100],
    }
    if row.status == 'completed' and row.dataset_id:
        dataset_id = str(UUID(row.dataset_id))
        link_url = f'/plugins/training-core/datasets/{dataset_id}?projectId={project_id}'
    else:
        link_url = f'/plugins/training-cvat/projects/{project_id}/imports/{run_id}'
    if row.status == 'failed':
        # 项目范围内的完整失败详情仍留在鉴权 API 之后；
        # 通知内容绝不携带 CVAT 原始响应或签名 URL。
        variables['error_summary'] = _ERROR_SUMMARIES.get(row.error_code, '导入处理失败，请查看详情。')
    result = plugin.host_send_notification(
        [row.created_by_user_id],
        category='import',
        template_key='import_completed' if row.status == 'completed' else 'import_failed',
        variables=variables,
        level='success' if row.status == 'completed' else 'error',
        idempotency_key=f'cvat-import-terminal:{run_id}',
        link_url=link_url,
    )
    # 宿主的原子投递回执使重放安全，即使响应丢失也不会重复通知。
    return {'status': 'notified', 'delivery': result}
