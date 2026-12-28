"""训练项目代码仓库只读浏览 HTTP API。

代码页通过这四个端点展示「仓库 → 分支/提交 → 文件树」，
底层读数全部经宿主中性 SCM Provider 转发，面板不暴露 Gitea 原生界面。
"""
from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..exceptions import TrainingCoreError, UnknownFieldError, ValidationError
from ..serializers import parse_str
from ..services import code_refs as service
from . import _helpers as H

_BRANCH_QUERY = {'page', 'limit'}
_COMMIT_QUERY = {'ref', 'page', 'limit'}
_TREE_QUERY = {'commit', 'path', 'q', 'page'}
_FILE_QUERY = {'commit', 'path'}
# 四个端点都以查询参数 project_id 定界（路由不含项目段）。
_PROJECT_QUERY = {'project_id'}


def _reject_unknown_query(request: HttpRequest, allowed: set[str]) -> None:
    """拒绝未知查询字段与重复键。"""
    unknown = set(request.GET.keys()) - allowed
    if unknown:
        raise UnknownFieldError(unknown)
    for key in allowed:
        if len(request.GET.getlist(key)) > 1:
            raise ValidationError(f'{key} 只能提供一次')


def _query_str(request: HttpRequest, name: str, *, max_length: int, required: bool = False) -> str:
    """读取查询字符串参数。"""
    return parse_str(
        request.GET.get(name, ''),
        name,
        max_length=max_length,
        allow_blank=not required,
    )


def list_repository_branches(request: HttpRequest, repository_id: object) -> JsonResponse:
    """列出仓库分支。"""
    try:
        actor = H.require_actor(request)
        _reject_unknown_query(request, _BRANCH_QUERY | _PROJECT_QUERY)
        project_id = _query_str(request, 'project_id', max_length=36, required=True)
        return H.json_response(service.list_branches(
            actor,
            project_id=project_id,
            repository_id=str(repository_id),
            page=request.GET.get('page'),
            limit=request.GET.get('limit'),
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_repository_commits(request: HttpRequest, repository_id: object) -> JsonResponse:
    """列出仓库提交历史。"""
    try:
        actor = H.require_actor(request)
        _reject_unknown_query(request, _COMMIT_QUERY | _PROJECT_QUERY)
        project_id = _query_str(request, 'project_id', max_length=36, required=True)
        return H.json_response(service.list_commits(
            actor,
            project_id=project_id,
            repository_id=str(repository_id),
            ref=request.GET.get('ref'),
            page=request.GET.get('page'),
            limit=request.GET.get('limit'),
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def browse_repository_tree(request: HttpRequest, repository_id: object) -> JsonResponse:
    """浏览仓库目录内容。"""
    try:
        actor = H.require_actor(request)
        _reject_unknown_query(request, _TREE_QUERY | _PROJECT_QUERY)
        project_id = _query_str(request, 'project_id', max_length=36, required=True)
        if 'q' in request.GET:
            if 'path' in request.GET:
                raise ValidationError('搜索不能指定目录')
            return H.json_response(service.search_tree(
                actor, project_id=project_id, repository_id=str(repository_id),
                commit=_query_str(request, 'commit', max_length=64, required=True),
                query=_query_str(request, 'q', max_length=128, required=True),
                page=request.GET.get('page'),
            ))
        if 'page' in request.GET:
            raise ValidationError('目录浏览不支持页码')
        return H.json_response(service.browse_tree(
            actor,
            project_id=project_id,
            repository_id=str(repository_id),
            commit=_query_str(request, 'commit', max_length=64, required=True),
            path=_query_str(request, 'path', max_length=512),
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def read_repository_file(request: HttpRequest, repository_id: object) -> JsonResponse:
    """读取仓库单个文件内容。"""
    try:
        actor = H.require_actor(request)
        _reject_unknown_query(request, _FILE_QUERY | _PROJECT_QUERY)
        project_id = _query_str(request, 'project_id', max_length=36, required=True)
        return H.json_response(service.read_file(
            actor,
            project_id=project_id,
            repository_id=str(repository_id),
            commit=_query_str(request, 'commit', max_length=64, required=True),
            path=_query_str(request, 'path', max_length=512, required=True),
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def commit_repository_file(request: HttpRequest, repository_id: object) -> JsonResponse:
    """向仓库分支提交单个文件的修改。"""
    from ..services.code_file_edit import commit_file
    try:
        actor = H.require_actor(request)
        fields = {'project_id', 'branch', 'path', 'base_commit', 'content', 'message'}
        payload = H.parse_request_body(request, allowed=fields, required=fields - {'message', 'content'})
        return H.json_response(commit_file(actor, repository_id=str(repository_id), payload=payload))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def commit_repository_files(request: HttpRequest, repository_id: object) -> JsonResponse:
    """向仓库分支一次性提交多个文件的修改。"""
    from ..services.code_file_edit import commit_files
    try:
        actor = H.require_actor(request)
        required = {'project_id', 'branch', 'base_commit', 'files', 'message'}
        payload = H.parse_request_body(request, allowed=required | {'description', 'target_branch'}, required=required - {'base_commit'})
        return H.json_response(commit_files(actor, repository_id=str(repository_id), payload=payload))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


__all__ = (
    'browse_repository_tree',
    'list_repository_branches',
    'list_repository_commits',
    'read_repository_file',
)
