"""数据集数据卡、配置与切分 HTTP API。

对齐 HuggingFace 组织方式：数据卡描述数据集，配置区分子集，切分把配置拆成
train/validation/test。三者都是数据集级事实，写入需要项目成员身份。
"""
from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..exceptions import TrainingCoreError, UnknownFieldError, ValidationError
from ..serializers import parse_str
from ..services import dataset_catalog as service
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


def get_card(request: HttpRequest, dataset_id) -> JsonResponse:
    """读取数据集数据卡。

    Args:
        request: HTTP 请求。
        dataset_id: 数据集 ID。

    Returns:
        数据卡响应。
    """
    try:
        actor = H.require_actor(request)
        _reject_unknown_query(request, set())
        return H.json_response(service.get_card(actor, str(dataset_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def set_card(request: HttpRequest, dataset_id) -> JsonResponse:
    """写入数据集数据卡。

    Args:
        request: HTTP 请求。
        dataset_id: 数据集 ID。

    Returns:
        写入后的数据卡。
    """
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request, allowed={'content', 'metadata'}, required={'content'},
        )
        metadata = body.get('metadata') or {}
        if not isinstance(metadata, dict):
            raise ValidationError('metadata 必须是对象')
        return H.json_response(service.set_card(
            actor,
            str(dataset_id),
            content=parse_str(body['content'], 'content', max_length=200_000, allow_blank=True),
            metadata=metadata,
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_configs(request: HttpRequest, dataset_id) -> JsonResponse:
    """列出数据集配置与切分。

    Args:
        request: HTTP 请求。
        dataset_id: 数据集 ID。

    Returns:
        配置列表。
    """
    try:
        actor = H.require_actor(request)
        _reject_unknown_query(request, set())
        return H.json_response(service.list_configs(actor, str(dataset_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def upsert_config(request: HttpRequest, dataset_id) -> JsonResponse:
    """创建或更新配置。

    Args:
        request: HTTP 请求。
        dataset_id: 数据集 ID。

    Returns:
        配置摘要。
    """
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request, allowed={'name', 'default_split'}, required={'name'},
        )
        return H.json_response(service.upsert_config(
            actor,
            str(dataset_id),
            name=parse_str(body['name'], 'name', max_length=100),
            default_split=parse_str(
                body.get('default_split', ''), 'default_split',
                max_length=100, allow_blank=True,
            ),
        ), status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def upsert_split(request: HttpRequest, dataset_id, config_id) -> JsonResponse:
    """创建或更新切分。

    Args:
        request: HTTP 请求。
        dataset_id: 数据集 ID。
        config_id: 配置 ID。

    Returns:
        切分摘要。
    """
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'name', 'version_ref', 'file_patterns'},
            required={'name'},
        )
        patterns = body.get('file_patterns') or []
        if not isinstance(patterns, (list, tuple)):
            raise ValidationError('file_patterns 必须是字符串列表')
        return H.json_response(service.upsert_split(
            actor,
            str(dataset_id),
            str(config_id),
            name=parse_str(body['name'], 'name', max_length=100),
            version_ref=parse_str(
                body.get('version_ref', ''), 'version_ref',
                max_length=100, allow_blank=True,
            ),
            file_patterns=[str(item) for item in patterns],
        ), status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def delete_config(request: HttpRequest, dataset_id, config_id) -> JsonResponse:
    """删除配置及其切分。

    Args:
        request: HTTP 请求。
        dataset_id: 数据集 ID。
        config_id: 配置 ID。

    Returns:
        删除结果。
    """
    try:
        actor = H.require_actor(request)
        H.parse_request_body(request, allowed=set())
        return H.json_response(service.delete_config(actor, str(dataset_id), str(config_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


__all__ = (
    'delete_config',
    'get_card',
    'list_configs',
    'set_card',
    'upsert_config',
    'upsert_split',
)
