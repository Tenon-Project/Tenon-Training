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
    if not isinstance(payload, Mapping) or set(payload) != {'import_run_id'}:
        raise CvatValidationError('通知任务只允许 import_run_id')
    try:
        return str(UUID(str(payload['import_run_id'])))
    except (TypeError, ValueError) as exc:
        raise CvatValidationError('import_run_id 必须是有效 UUID') from exc


def enqueue_terminal_notification(plugin, import_run_id: str) -> None:
    row = _row(import_run_id)
    if row.status not in _TERMINAL:
        return
    plugin.host_enqueue_task(
        'default', _TASK_NAME, {'import_run_id': row.id},
        idempotency_key=f'training-cvat:terminal-notify:{row.id}',
    )


def dispatch_import_work(handler, payload: Mapping[str, object], *, plugin_service=None, **kwargs):
    """Complete the import before scheduling notification; replay only schedules via the same key."""
    plugin = plugin_service if plugin_service is not None else get_plugin('training-cvat')
    result = handler(payload, plugin_service=plugin, **kwargs)
    if isinstance(result, Mapping) and result.get('status') in _TERMINAL:
        # Failure here retries the original worker, whose persisted terminal state is unchanged.
        enqueue_terminal_notification(plugin, _run_id(payload))
    return result


def notify_import_terminal(payload: Mapping[str, object], *, plugin_service=None) -> dict[str, object]:
    plugin = plugin_service if plugin_service is not None else get_plugin('training-cvat')
    row = _row(_run_id(payload))
    if row.status not in _TERMINAL:
        return {'status': 'ignored'}
    if type(row.created_by_user_id) is not int or row.created_by_user_id <= 0:
        raise CvatValidationError('导入发起人无效')
    try:
        # A terminal task may only delegate this read, never a mutation.
        call_import_core(plugin, row, 'training.project.get', row.project_id, notification_read=True)
    except (CvatForbidden, PluginPermissionError, PluginNotFoundError):
        # A removed project member must not receive project data.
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
        # The full project-scoped failure detail remains behind the authorized API;
        # notification content must never include raw CVAT responses or signed URLs.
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
    # The host's atomic delivery receipt makes replays safe even when the response is lost.
    return {'status': 'notified', 'delivery': result}
