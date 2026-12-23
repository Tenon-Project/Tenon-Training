from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..dtos import CreateCvatImportCommand
from ..exceptions import CvatForbidden, CvatValidationError, TrainingCvatError
from ..services.audit_events import emit_import_audit
from ..services import import_runs as import_service
from . import _helpers as H


def _positive_int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise CvatValidationError(f'{field} 必须是正整数')
    return value


def _has_permission(request: HttpRequest, permission: str) -> bool:
    try:
        return bool(request.context.principal.has_permission(permission))
    except AttributeError:
        return False


def get_dataset_source(request: HttpRequest, project_id, dataset_id, version_id) -> JsonResponse:
    try:
        actor = H.require_actor(request)
        H.require_empty_query(request)
        if not _has_permission(request, "plugin.training-core.dataset.read"):
            raise CvatForbidden("无权查看数据集来源")
        return H.success(import_service.get_dataset_import_source(
            actor, project_id=str(project_id), dataset_id=str(dataset_id), version_id=str(version_id),
            plugin_service=H.plugin_service(), can_read_connection=_has_permission(request, "plugin.training-cvat.connection.read"),
            can_update=(_has_permission(request, "plugin.training-cvat.import.write")
                        and _has_permission(request, "plugin.training-core.dataset.write"))))
    except TrainingCvatError as exc:
        return H.failure(exc)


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


def create_import(request: HttpRequest, project_id, import_run_id=None, dataset_id=None, version_id=None) -> JsonResponse:
    try:
        actor = H.require_actor(request)
        H.require_empty_query(request)
        fields = {"branch_id"} if dataset_id is not None else set()
        if dataset_id is not None and not _has_permission(request, "plugin.training-core.dataset.write"):
            raise CvatForbidden("无权更新数据集")
        body = H.parse_body(
            request,
            allowed=fields | {'connection_id', 'source_kind', 'source_id', 'template_id', 'dataset_name', 'version'},
            required=fields | {'connection_id', 'source_kind', 'source_id', 'template_id', 'dataset_name', 'version'},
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
        created = (import_service.update_dataset_import(actor, command, plugin_service=service, dataset_id=str(dataset_id),
                   version_id=str(version_id), branch_id=body["branch_id"]) if dataset_id is not None else
                   import_service.modify_import_run(actor, command, plugin_service=service, import_run_id=str(import_run_id))
                   if import_run_id else import_service.create_import_run(actor, command, plugin_service=service))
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
        if result.status == 'cancelled' or result.card_cancelled:
            emit_import_audit(
                service,
                'training.cvat.import.closed' if result.card_cancelled else 'training.cvat.import.cancelled',
                actor.user_id,
                import_service._row(result.id),
            )
        return H.success(result)
    except TrainingCvatError as exc:
        return H.failure(exc)


def dismiss_import(request: HttpRequest, project_id, import_run_id) -> JsonResponse:
    try:
        actor = H.require_actor(request)
        H.require_empty_query(request)
        H.parse_body(request, allowed=set())
        service = H.plugin_service()
        result = import_service.dismiss_import_run(
            actor, project_id=str(project_id), import_run_id=str(import_run_id), plugin_service=service,
        )
        emit_import_audit(service, 'training.cvat.import.dismissed', actor.user_id, import_service._row(result.id))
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
