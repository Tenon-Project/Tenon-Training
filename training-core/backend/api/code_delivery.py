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
