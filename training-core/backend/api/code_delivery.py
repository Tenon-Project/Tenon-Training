"""训练代码仓库、快照与上传包 HTTP API。"""
from __future__ import annotations

import uuid

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..exceptions import TrainingCoreError, UnknownFieldError, ValidationError
from ..serializers import parse_int, parse_optional_str, parse_str
from ..services import code_delivery as service
from . import _helpers as H


def _canonical_route_uuid(value: object, field_name: str) -> str:
    """把路径参数归一为规范 UUID；非 UUID 输入返回 400 而非穿透路由层的 404。"""
    text = str(value or '')
    try:
        return str(uuid.UUID(text))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValidationError(f'{field_name} 必须是 UUID') from exc


def _parse_project_query(request: HttpRequest) -> str:
    """拒绝重复和未知查询字段，并解析项目 UUID。"""
    unknown = set(request.GET.keys()) - {'project_id'}
    if unknown:
        raise UnknownFieldError(unknown)
    if len(request.GET.getlist('project_id')) > 1:
        raise ValidationError('project_id 不允许重复')
    value = parse_str(request.GET.get('project_id') or '', 'project_id', max_length=36)
    if value != _canonical_route_uuid(value, 'project_id'):
        raise ValidationError('project_id 必须是 UUID')
    return value


def list_repositories(request: HttpRequest) -> JsonResponse:
    """列出项目代码仓库。"""
    try:
        actor = H.require_actor(request)
        project_id = _parse_project_query(request)
        return H.json_response(service.repository_catalog(actor, project_id=project_id))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def create_repository_snapshot(request: HttpRequest, repository_id: object) -> JsonResponse:
    """为仓库指定 ref 异步创建不可变快照。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(request, allowed={'ref'})
        return H.json_response(service.create_git_snapshot(
            actor,
            repository_id=_canonical_route_uuid(repository_id, 'repository_id'),
            ref=parse_optional_str(body, 'ref', max_length=255) or '',
        ), status=202)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def ensure_commit_snapshot(request: HttpRequest, repository_id: object) -> JsonResponse:
    """按「分支 + 提交」确保镜像存在，提交页据此无感固化代码。

    与 ``create_repository_snapshot`` 的差别是去重键：本端点以提交 SHA 为准，
    同一提交无论从哪个分支选到都复用同一镜像，force-push 也不会污染。

    Args:
        request: HTTP 请求。
        repository_id: 路由中的仓库 ID。

    Returns:
        镜像响应，含 ``reused`` 标记。
    """
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'commit_sha', 'branch_name'},
            required={'commit_sha'},
        )
        return H.json_response(service.ensure_snapshot_for_commit(
            actor,
            repository_id=_canonical_route_uuid(repository_id, 'repository_id'),
            commit_sha=parse_str(body['commit_sha'], 'commit_sha', max_length=64),
            branch_name=parse_optional_str(body, 'branch_name', max_length=255) or '',
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_code_snapshots(request: HttpRequest) -> JsonResponse:
    """列出项目可选择的代码快照。"""
    try:
        actor = H.require_actor(request)
        project_id = _parse_project_query(request)
        return H.json_response({'list': service.list_snapshots(actor, project_id=project_id)})
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def browse_code_snapshot_files(request: HttpRequest, snapshot_id: object) -> JsonResponse:
    """读取 Ready 代码快照的目录或单个文件只读预览。"""
    try:
        actor = H.require_actor(request)
        unknown = set(request.GET.keys()) - {'path'}
        if unknown:
            raise UnknownFieldError(unknown)
        if len(request.GET.getlist('path')) > 1:
            raise ValidationError('path 只能提供一次')
        path = parse_str(
            request.GET.get('path', ''),
            'path',
            max_length=512,
            allow_blank=True,
        )
        from ..services import code_snapshot_browser as browser_service

        return H.json_response(browser_service.browse_code_snapshot_files(
            actor,
            snapshot_id=_canonical_route_uuid(snapshot_id, 'snapshot_id'),
            path=path,
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def create_upload_package(request: HttpRequest) -> JsonResponse:
    """创建代码上传包并返回 S3存储 预签名 PUT URL。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'project_id', 'source_filename', 'size_bytes'},
            required={'project_id', 'source_filename', 'size_bytes'},
        )
        return H.json_response(service.prepare_upload_package(
            actor,
            project_id=parse_str(body['project_id'], 'project_id', max_length=36),
            source_filename=parse_str(body['source_filename'], 'source_filename', max_length=255),
            size_bytes=parse_int(body['size_bytes'], 'size_bytes', minimum=1, maximum=10 * 1024 * 1024 * 1024),
        ), status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def complete_upload_package(request: HttpRequest, upload_id: object) -> JsonResponse:
    """确认代码包上传完成并排队校验快照。"""
    try:
        actor = H.require_actor(request)
        H.parse_request_body(request, allowed=set())
        return H.json_response(
            service.complete_upload_package(actor, upload_id=_canonical_route_uuid(upload_id, 'upload_id')),
            status=202,
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


__all__ = (
    'browse_code_snapshot_files',
    'complete_upload_package',
    'create_repository_snapshot',
    'create_upload_package',
    'list_code_snapshots',
    'list_repositories',
)
