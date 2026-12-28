"""training-cvat 资源目录 API 视图。

提供 CVAT 项目与任务的分页浏览端点，统一执行认证、参数校验
并将领域异常转换为统一响应结构。
"""

from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..exceptions import TrainingCvatError
from ..services import catalog as catalog_service
from . import _helpers as H


def list_projects(request: HttpRequest, project_id, connection_id) -> JsonResponse:
    """分页列出训练项目关联的 CVAT 项目目录。

    Args:
        request: HTTP 请求，携带分页参数。
        project_id: 训练项目 ID。
        connection_id: CVAT 连接 ID。

    Returns:
        统一 JSON 响应；领域异常时返回对应失败响应。
    """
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
    """分页列出指定 CVAT 项目下的任务目录。

    Args:
        request: HTTP 请求，携带分页参数。
        project_id: 训练项目 ID。
        connection_id: CVAT 连接 ID。
        cvat_project_id: CVAT 侧项目 ID，必须可转为正整数。

    Returns:
        统一 JSON 响应；cvat_project_id 非法或领域异常时返回对应失败响应。
    """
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
