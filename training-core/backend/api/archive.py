"""Archive HTTP views — list + detail for ExperimentArchive rows.

Read-only endpoints; archive creation happens inside `archival.archive_job_handler`
worker. Frontend can list archives for a project or fetch an individual one
(presigned URL provided by the storage adapter port).
"""
from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse
from src.plugin_sdk.runtime import get_context

from ..exceptions import TrainingCoreError
from ..services import archive as archive_service
from . import _helpers as H


def list_project_archives(request: HttpRequest, project_id) -> JsonResponse:
    try:
        actor = H.require_actor(request)
        page, page_size = H.parse_pagination(request)
        result = archive_service.list_project_archives(
            get_context().data,
            actor,
            str(project_id),
            page=page,
            page_size=page_size,
        )
        return H.paginated_response(
            result['items'],
            total=result['total'],
            page=result['page'],
            page_size=result['page_size'],
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_archive(request: HttpRequest, archive_id) -> JsonResponse:
    try:
        actor = H.require_actor(request)
        return H.json_response(
            archive_service.get_archive(get_context().data, actor, str(archive_id)),
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


__all__ = ('list_project_archives', 'get_archive')
