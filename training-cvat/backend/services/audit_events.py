"""training-cvat 审计与领域事件发布辅助。

集中维护导入事件、导入审计与连接审计的白名单集合，
提供统一的事件发布与审计写入入口，保证动作名与载荷结构一致。
"""

from __future__ import annotations

import json


_IMPORT_EVENTS = frozenset({
    'training.cvat.import.queued',
    'training.cvat.import.progressed',
    'training.cvat.import.completed',
    'training.cvat.import.failed',
    'training.cvat.import.cancelled',
})
_IMPORT_AUDITS = frozenset({
    'training.cvat.import.started',
    'training.cvat.import.retried',
    'training.cvat.import.closed',
    'training.cvat.import.dismissed',
    'training.cvat.import.cancelled',
    'training.cvat.import.completed',
    'training.cvat.import.failed',
})
_CONNECTION_AUDITS = frozenset({
    'training.cvat.connection.created',
    'training.cvat.connection.rotated',
    'training.cvat.connection.deleted',
    'training.cvat.connection.tested',
})


def import_summary(row) -> dict[str, object]:
    """构造导入任务的事件/审计摘要载荷。

    Args:
        row: 导入任务记录（含 id、状态、进度等字段）。

    Returns:
        统一结构的摘要字典，供领域事件与审计载荷复用。
    """
    return {
        'import_run_id': str(row.id),
        'project_id': str(row.project_id),
        'connection_id': str(row.connection_id),
        'source_kind': str(row.source_kind),
        'source_id': int(row.source_id),
        'template_id': str(row.template_id),
        'dataset_version_id': str(row.dataset_version_id) if row.dataset_version_id else None,
        'consumption_profile_id': str(row.consumption_profile_id) if row.consumption_profile_id else None,
        'status': str(row.status),
        'progress': int(row.progress),
        'error_code': str(row.error_code or ''),
    }


def emit_import_event(plugin_service, event_name: str, row) -> dict[str, object]:
    """发布 training.cvat.import.* 领域事件。

    Args:
        plugin_service: 插件服务对象，提供事件发布能力。
        event_name: 事件名，必须在 _IMPORT_EVENTS 白名单内。
        row: 导入任务记录。

    Returns:
        实际发布的事件载荷。

    Raises:
        ValueError: 事件名未在白名单声明时。
    """
    if event_name not in _IMPORT_EVENTS:
        raise ValueError('未声明的 training-cvat import event')
    payload = import_summary(row)
    plugin_service.publish_event(event_name, payload)
    return payload


def emit_import_audit(plugin_service, action: str, actor_user_id: int, row) -> dict[str, object]:
    """写入导入审计记录。

    Args:
        plugin_service: 插件服务对象，提供审计写入能力。
        action: 审计动作名，必须在 _IMPORT_AUDITS 白名单内。
        actor_user_id: 触发操作的用户 ID。
        row: 导入任务记录。

    Returns:
        实际写入的审计载荷。

    Raises:
        ValueError: 动作名未在白名单声明时。
    """
    if action not in _IMPORT_AUDITS:
        raise ValueError('未声明的 training-cvat import audit')
    payload = import_summary(row)
    plugin_service.write_audit(
        int(actor_user_id),
        action,
        'TrainingCvat',
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')),
    )
    return payload


def emit_connection_audit(
    plugin_service,
    action: str,
    actor_user_id: int,
    *,
    project_id: object,
    connection_id: object,
    ok: bool | None = None,
) -> dict[str, object]:
    """写入连接变更审计记录。

    Args:
        plugin_service: 插件服务对象，提供审计写入能力。
        action: 审计动作名，必须在 _CONNECTION_AUDITS 白名单内。
        actor_user_id: 触发操作的用户 ID。
        project_id: 训练项目 ID。
        connection_id: CVAT 连接 ID。
        ok: 可选，连通性测试结果（仅测试动作使用）。

    Returns:
        实际写入的审计载荷。

    Raises:
        ValueError: 动作名未在白名单声明时。
    """
    if action not in _CONNECTION_AUDITS:
        raise ValueError('未声明的 training-cvat connection audit')
    payload: dict[str, object] = {
        'project_id': str(project_id),
        'connection_id': str(connection_id),
    }
    if ok is not None:
        payload['ok'] = bool(ok)
    plugin_service.write_audit(
        int(actor_user_id),
        action,
        'TrainingCvat',
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')),
    )
    return payload


__all__ = ('emit_connection_audit', 'emit_import_audit', 'emit_import_event', 'import_summary')
