"""训练代码仓库 HTTP API。"""
from __future__ import annotations

import uuid

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..exceptions import TrainingCoreError, UnknownFieldError, ValidationError
from ..serializers import parse_str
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


def list_code_snapshots(request: HttpRequest, project_id) -> JsonResponse:
    """列出本项目可选的不可变代码快照；不暴露对象键或 Worker 原始错误。"""
    try:
        actor = H.require_actor(request)
        if request.GET.keys():
            raise UnknownFieldError(set(request.GET.keys()))
        snapshots = service.list_snapshots(
            actor, project_id=_canonical_route_uuid(str(project_id), 'project_id'),
        )
        fields = (
            'id', 'source_kind', 'commit_sha', 'commit_subject', 'content_hash',
            'branch', 'archive_format', 'size_bytes', 'status', 'created_at',
        )
        return H.json_response({'list': [
            {field: item[field] for field in fields}
            for item in snapshots
        ]})
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def prepare_code_upload(request: HttpRequest, project_id) -> JsonResponse:
    """签发用户代码包直传地址（S3 预签名 PUT）。

    复用插件间 API ``training.code_upload.prepare`` 的服务实现，
    为没有工作区运行环境的用户提供 Web/客户端整包上传入口。
    """
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'source_filename', 'size_bytes', 'content_hash'},
            required={'source_filename', 'size_bytes'},
        )
        source_filename = parse_str(body['source_filename'], 'source_filename', max_length=255)
        raw_size = body['size_bytes']
        if isinstance(raw_size, bool) or not isinstance(raw_size, int):
            raise ValidationError('size_bytes 必须是整数')
        raw_hash = body.get('content_hash')
        content_hash = ''
        if raw_hash is not None:
            content_hash = parse_str(raw_hash, 'content_hash', max_length=64)
        result = service.api_prepare_upload_package(
            actor,
            project_id=_canonical_route_uuid(str(project_id), 'project_id'),
            source_filename=source_filename,
            size_bytes=raw_size,
            content_hash=content_hash,
        )
        return H.json_response(result, status=200)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def complete_code_upload(request: HttpRequest, project_id, upload_id) -> JsonResponse:
    """确认代码包上传完成并固化为可提交的代码镜像。"""
    try:
        actor = H.require_actor(request)
        H.parse_request_body(request, allowed=set(), required=set())
        result = service.api_complete_upload_package(
            actor,
            project_id=_canonical_route_uuid(str(project_id), 'project_id'),
            upload_id=_canonical_route_uuid(str(upload_id), 'upload_id'),
        )
        return H.json_response(result, status=200)
    except TrainingCoreError as exc:
        return H.from_exception(exc)

