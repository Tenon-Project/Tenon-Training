from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..exceptions import TrainingCvatError
from ..services import catalog as catalog_service
from . import _helpers as H


def list_projects(request: HttpRequest, project_id, connection_id) -> JsonResponse:
    try:
        actor = H.require_actor(request)
        page, page_size = H.parse_pagination(request)
        result = catalog_service.list_projects(
            actor,
            project_id=str(project_id),
            connection_id=str(connection_id),
            page=page,
            page_size=page_size,
            plugin_service=H.plugin_service(),
        )
        return H.success(result)
    except TrainingCvatError as exc:
        return H.failure(exc)


def list_project_tasks(request: HttpRequest, project_id, connection_id, cvat_project_id) -> JsonResponse:
    try:
        actor = H.require_actor(request)
        page, page_size = H.parse_pagination(request)
        result = catalog_service.list_project_tasks(
            actor,
            project_id=str(project_id),
            connection_id=str(connection_id),
            cvat_project_id=int(cvat_project_id),
            page=page,
            page_size=page_size,
            plugin_service=H.plugin_service(),
        )
        return H.success(result)
    except (TypeError, ValueError):
        from ..exceptions import CvatValidationError
        return H.failure(CvatValidationError('cvat_project_id 必须是正整数'))
    except TrainingCvatError as exc:
        return H.failure(exc)


__all__ = ('list_project_tasks', 'list_projects')
