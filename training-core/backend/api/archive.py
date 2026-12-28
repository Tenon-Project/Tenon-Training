"""归档 HTTP 视图——ExperimentArchive 记录的列表与详情。

只读端点；归档创建发生在 ``archival.archive_job_handler`` worker 内。
前端可按项目列出归档或读取单个归档（预签名 URL 由存储适配器端口提供）。
"""
from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse
from src.plugin_sdk.runtime import get_context

from ..exceptions import TrainingCoreError
from ..services import archive as archive_service
from . import _helpers as H


def list_project_archives(request: HttpRequest, project_id) -> JsonResponse:
    """分页列出指定项目的实验归档。

    Args:
        request: 当前 HTTP 请求。
        project_id: 目标项目 ID。

    Returns:
        分页归档列表；未认证或项目无权访问时返回错误响应。
    """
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
    """读取单个实验归档的详情。

    Args:
        request: 当前 HTTP 请求。
        archive_id: 归档记录 ID。

    Returns:
        归档详情；未认证或归档不存在时返回错误响应。
    """
    try:
        actor = H.require_actor(request)
        return H.json_response(
            archive_service.get_archive(get_context().data, actor, str(archive_id)),
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


__all__ = ('list_project_archives', 'get_archive')
