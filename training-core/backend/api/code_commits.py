"""代码分支与提交投影 HTTP API。

代码页与训练提交页通过这两个端点读取已落库的分支与提交投影，从而在
SCM Provider 短暂不可用时仍能展示一致的引用视图。同步本身由 worker 与
webhook 驱动，端点不触发长耗时回源。
"""
from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..exceptions import TrainingCoreError, UnknownFieldError, ValidationError
from ..serializers import parse_str
from ..services import code_commits as service
from . import _helpers as H

_PROJECT_QUERY = {'project_id'}
_COMMIT_QUERY = _PROJECT_QUERY | {'branch', 'limit'}
_RESOLVE_QUERY = _PROJECT_QUERY | {'ref'}


def _reject_unknown_query(request: HttpRequest, allowed: set[str]) -> None:
    """拒绝未知查询字段与重复键。

    Args:
        request: HTTP 请求。
        allowed: 允许的查询键集合。

    Raises:
        UnknownFieldError: 存在未知键。
        ValidationError: 某个键重复提供。
    """
    unknown = set(request.GET.keys()) - allowed
    if unknown:
        raise UnknownFieldError(unknown)
    for key in allowed:
        if len(request.GET.getlist(key)) > 1:
            raise ValidationError(f'{key} 只能提供一次')


def _query_str(request: HttpRequest, name: str, *, max_length: int, required: bool = False) -> str:
    """读取查询字符串参数。

    Args:
        request: HTTP 请求。
        name: 参数名。
        max_length: 最大长度。
        required: 是否必需。

    Returns:
        参数值。
    """
    return parse_str(
        request.GET.get(name, ''),
        name,
        max_length=max_length,
        allow_blank=not required,
    )


def list_commits(request: HttpRequest, repository_id: object) -> JsonResponse:
    """列出仓库的提交投影。

    Args:
        request: HTTP 请求。
        repository_id: 路由中的仓库 ID。

    Returns:
        提交列表响应。
    """
    try:
        actor = H.require_actor(request)
        _reject_unknown_query(request, _COMMIT_QUERY)
        project_id = _query_str(request, 'project_id', max_length=36, required=True)
        limit_text = _query_str(request, 'limit', max_length=4)
        limit = int(limit_text) if limit_text else 50
        return H.json_response(service.list_commits(
            actor,
            project_id=project_id,
            repository_id=str(repository_id),
            branch=_query_str(request, 'branch', max_length=255),
            limit=limit,
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def resolve_ref(request: HttpRequest, repository_id: object) -> JsonResponse:
    """把分支、标签或 SHA 前缀解析为完整提交 SHA。

    Args:
        request: HTTP 请求。
        repository_id: 路由中的仓库 ID。

    Returns:
        解析结果响应。
    """
    try:
        actor = H.require_actor(request)
        _reject_unknown_query(request, _RESOLVE_QUERY)
        project_id = _query_str(request, 'project_id', max_length=36, required=True)
        return H.json_response(service.resolve_ref(
            actor,
            project_id=project_id,
            repository_id=str(repository_id),
            ref=_query_str(request, 'ref', max_length=255, required=True),
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


__all__ = (
    'list_commits',
    'resolve_ref',
)
