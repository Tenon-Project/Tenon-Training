from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..dtos import CreateCvatImportCommand
from ..exceptions import CvatValidationError, TrainingCvatError
from ..services.audit_events import emit_import_audit
from ..services import import_runs as import_service
from . import _helpers as H


def _positive_int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise CvatValidationError(f'{field} 必须是正整数')
    return value


def list_imports(request: HttpRequest, project_id) -> JsonResponse:
    try:
        actor = H.require_actor(request)
        H.require_empty_query(request)
        rows = import_service.list_import_runs(
            actor,
            project_id=str(project_id),
            plugin_service=H.plugin_service(),
        )
        return H.success({'items': rows})
    except TrainingCvatError as exc:
        return H.failure(exc)


def create_import(request: HttpRequest, project_id) -> JsonResponse:
    try:
        actor = H.require_actor(request)
        H.require_empty_query(request)
        body = H.parse_body(
            request,
            allowed={'connection_id', 'source_kind', 'source_id', 'template_id', 'dataset_name', 'version'},
            required={'connection_id', 'source_kind', 'source_id', 'template_id', 'dataset_name', 'version'},
        )
        source_kind = body['source_kind']
        source_id = _positive_int(body['source_id'], 'source_id')
        command = CreateCvatImportCommand(
            project_id=str(project_id),
            connection_id=body['connection_id'],
            source_kind=source_kind,
            source_id=source_id,
            source_name=f'CVAT {source_kind} {source_id}',
            template_id=body['template_id'],
            dataset_name=body['dataset_name'],
            version=body['version'],
        )
        service = H.plugin_service()
        created = import_service.create_import_run(actor, command, plugin_service=service)
        row = import_service._row(created.id)
        emit_import_audit(
            service,
            'training.cvat.import.started',
            actor.user_id,
            row,
        )
        return H.success(created, status=201)
    except TrainingCvatError as exc:
        return H.failure(exc)


def get_import(request: HttpRequest, project_id, import_run_id) -> JsonResponse:
    try:
        actor = H.require_actor(request)
        H.require_empty_query(request)
        result = import_service.get_import_run(
            actor,
            project_id=str(project_id),
            import_run_id=str(import_run_id),
            plugin_service=H.plugin_service(),
        )
        return H.success(result)
    except TrainingCvatError as exc:
        return H.failure(exc)


def cancel_import(request: HttpRequest, project_id, import_run_id) -> JsonResponse:
    try:
        actor = H.require_actor(request)
        H.require_empty_query(request)
        H.parse_body(request, allowed=set())
        service = H.plugin_service()
        result = import_service.cancel_import_run(
            actor,
            project_id=str(project_id),
            import_run_id=str(import_run_id),
            plugin_service=service,
        )
        emit_import_audit(
            service,
            'training.cvat.import.cancelled',
            actor.user_id,
            import_service._row(result.id),
        )
        return H.success(result)
    except TrainingCvatError as exc:
        return H.failure(exc)


def retry_import(request: HttpRequest, project_id, import_run_id) -> JsonResponse:
    try:
        actor = H.require_actor(request)
        H.require_empty_query(request)
        H.parse_body(request, allowed=set())
        service = H.plugin_service()
        result = import_service.retry_import_run(
            actor,
            project_id=str(project_id),
            import_run_id=str(import_run_id),
            plugin_service=service,
        )
        emit_import_audit(
            service,
            'training.cvat.import.retried',
            actor.user_id,
            import_service._row(result.id),
        )
        return H.success(result, status=201)
    except TrainingCvatError as exc:
        return H.failure(exc)


__all__ = ('cancel_import', 'create_import', 'get_import', 'list_imports', 'retry_import')
