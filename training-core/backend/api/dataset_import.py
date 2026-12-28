"""外部数据集导入 HTTP API。

用户按 repo id 从 HuggingFace 或 ModelScope 导入数据集；并行下载、断点续传与
重试由宿主传输端口完成，本端点只负责参数校验、作业记录与结果返回。
"""
from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..exceptions import TrainingCoreError, UnknownFieldError, ValidationError
from ..serializers import parse_str, parse_uuid
from ..services import dataset_import as service
from . import _helpers as H


def _reject_unknown_query(request: HttpRequest, allowed: set[str]) -> None:
    """拒绝未知查询字段与重复键。

    Args:
        request: HTTP 请求。
        allowed: 允许的查询键。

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


def start_import(request: HttpRequest, project_id, job_id=None) -> JsonResponse:
    """从外部数据集源导入到项目。

    Args:
        request: HTTP 请求。
        project_id: 目标项目 ID。

    Returns:
        导入结果。
    """
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'provider', 'repo_id', 'revision', 'dataset_name', 'version_label'},
            required={'provider', 'repo_id', 'dataset_name'},
        )
        submit = service.modify_import if job_id else service.start_import
        return H.json_response(submit(
            actor,
            **({'job_id': str(job_id)} if job_id else {}),
            project_id=str(project_id),
            provider=parse_str(body['provider'], 'provider', max_length=16),
            repo_id=parse_str(body['repo_id'], 'repo_id', max_length=200),
            revision=parse_str(
                body.get('revision') or '', 'revision',
                max_length=200, allow_blank=True,
            ),
            dataset_name=parse_str(body['dataset_name'], 'dataset_name', max_length=200),
            version_label=parse_str(
                body.get('version_label', ''), 'version_label',
                max_length=100, allow_blank=True,
            ),
        ), status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_import_source(request: HttpRequest, project_id, dataset_id, version_id) -> JsonResponse:
    """读取数据集版本的导入来源信息。"""
    try:
        actor = H.require_actor(request)
        _reject_unknown_query(request, set())
        return H.json_response(service.get_import_source(
            actor, project_id=str(project_id), dataset_id=str(dataset_id), version_id=str(version_id),
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def update_import(request: HttpRequest, project_id, dataset_id, version_id) -> JsonResponse:
    """更新数据集版本的导入来源配置。"""
    try:
        actor = H.require_actor(request)
        _reject_unknown_query(request, set())
        body = H.parse_request_body(
            request, allowed={'provider', 'repo_id', 'revision', 'dataset_name', 'version_label', 'branch_id'},
            required={'provider', 'repo_id'},
        )
        return H.json_response(service.update_import(
            actor, project_id=str(project_id), dataset_id=str(dataset_id), version_id=str(version_id),
            provider=parse_str(body['provider'], 'provider', max_length=16),
            repo_id=parse_str(body['repo_id'], 'repo_id', max_length=200),
            revision=parse_str(body.get('revision') or '', 'revision', max_length=200, allow_blank=True),
            dataset_name=parse_str(body.get('dataset_name') or '', 'dataset_name', max_length=200, allow_blank=True),
            version_label=parse_str(body.get('version_label') or '', 'version_label', max_length=100, allow_blank=True),
            branch_id=parse_uuid(body['branch_id'], 'branch_id') if body.get('branch_id') else '',
        ), status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_imports(request: HttpRequest, project_id) -> JsonResponse:
    """列出项目的导入作业。

    Args:
        request: HTTP 请求。
        project_id: 项目 ID。

    Returns:
        作业列表。
    """
    try:
        actor = H.require_actor(request)
        _reject_unknown_query(request, set())
        return H.json_response(service.list_imports(actor, project_id=str(project_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def cancel_import(request: HttpRequest, project_id, job_id) -> JsonResponse:
    """取消一个排队中或运行中的导入作业。

    Args:
        request: HTTP 请求。
        project_id: 项目 ID。
        job_id: 作业 ID。

    Returns:
        更新后的作业。
    """
    try:
        actor = H.require_actor(request)
        _reject_unknown_query(request, set())
        return H.json_response(service.cancel_import(
            actor, project_id=str(project_id), job_id=str(job_id),
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def dismiss_import(request: HttpRequest, project_id, job_id) -> JsonResponse:
    """从列表中忽略一个已结束的外部数据集导入作业。"""
    try:
        actor = H.require_actor(request)
        _reject_unknown_query(request, set())
        H.parse_request_body(request, allowed=set())
        return H.json_response(service.dismiss_import(actor, project_id=str(project_id), job_id=str(job_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def resubmit_import(request: HttpRequest, project_id, job_id) -> JsonResponse:
    """原地重置并重新提交已失败、已取消或已卡死的外部数据集导入作业。"""
    try:
        actor = H.require_actor(request)
        _reject_unknown_query(request, set())
        H.parse_request_body(request, allowed=set())
        return H.json_response(service.resubmit_import(
            actor, project_id=str(project_id), job_id=str(job_id),
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_remote_revisions(request: HttpRequest, project_id) -> JsonResponse:
    """列出远端仓库可选的修订。

    Args:
        request: HTTP 请求。
        project_id: 项目 ID。

    Returns:
        含修订列表的响应。
    """
    try:
        actor = H.require_actor(request)
        _reject_unknown_query(request, {'provider', 'repo_id'})
        return H.json_response(service.list_remote_revisions(
            actor,
            project_id=str(project_id),
            provider=parse_str(request.GET.get('provider', ''), 'provider', max_length=16),
            repo_id=parse_str(request.GET.get('repo_id', ''), 'repo_id', max_length=200),
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_remote_commits(request: HttpRequest, project_id) -> JsonResponse:
    """列出远端仓库某个分支下的提交历史。

    Args:
        request: HTTP 请求。
        project_id: 项目 ID。

    Returns:
        含提交列表的响应。
    """
    try:
        actor = H.require_actor(request)
        _reject_unknown_query(request, {'provider', 'repo_id', 'revision'})
        return H.json_response(service.list_remote_commits(
            actor,
            project_id=str(project_id),
            provider=parse_str(request.GET.get('provider', ''), 'provider', max_length=16),
            repo_id=parse_str(request.GET.get('repo_id', ''), 'repo_id', max_length=200),
            revision=parse_str(request.GET.get('revision') or '', 'revision', max_length=200, allow_blank=True),
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


__all__ = (
    'cancel_import',
    'list_imports',
    'list_remote_commits',
    'list_remote_revisions',
    'resubmit_import',
    'start_import',
)
