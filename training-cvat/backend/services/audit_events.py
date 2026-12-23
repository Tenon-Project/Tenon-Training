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
    if event_name not in _IMPORT_EVENTS:
        raise ValueError('未声明的 training-cvat import event')
    payload = import_summary(row)
    plugin_service.publish_event(event_name, payload)
    return payload


def emit_import_audit(plugin_service, action: str, actor_user_id: int, row) -> dict[str, object]:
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
