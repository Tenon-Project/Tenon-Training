"""平台自有 Git 凭据 HTTP API。

用户在这里自助管理 HTTPS 访问令牌与 SSH 公钥，无需接触底层代码托管服务。
明文令牌只在创建响应里出现一次，列表与吊销接口永不回显。
"""
from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..exceptions import TrainingCoreError, UnknownFieldError, ValidationError
from ..serializers import parse_int, parse_str
from ..services import git_credentials as service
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


def list_tokens(request: HttpRequest) -> JsonResponse:
    """列出当前用户的访问令牌。

    Args:
        request: HTTP 请求。

    Returns:
        令牌列表。
    """
    try:
        actor = H.require_actor(request)
        _reject_unknown_query(request, set())
        return H.json_response(service.list_tokens(actor))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def create_token(request: HttpRequest) -> JsonResponse:
    """创建访问令牌，响应含一次性明文。

    Args:
        request: HTTP 请求。

    Returns:
        含明文令牌的响应。
    """
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'project_id', 'name', 'scope', 'ttl_days'},
            required={'project_id', 'name'},
        )
        ttl_days = parse_int(
            body.get('ttl_days', 90), 'ttl_days', minimum=1, maximum=365,
        )
        return H.json_response(service.create_token(
            actor,
            project_id=parse_str(body['project_id'], 'project_id', max_length=36),
            name=parse_str(body['name'], 'name', max_length=100),
            scope=parse_str(body.get('scope', 'read'), 'scope', max_length=16),
            ttl_days=ttl_days,
        ), status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def revoke_token(request: HttpRequest, token_id: object) -> JsonResponse:
    """吊销访问令牌。

    Args:
        request: HTTP 请求。
        token_id: 令牌记录 ID。

    Returns:
        吊销后的令牌摘要。
    """
    try:
        actor = H.require_actor(request)
        H.parse_request_body(request, allowed=set())
        return H.json_response(service.revoke_token(actor, token_id=str(token_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_ssh_keys(request: HttpRequest) -> JsonResponse:
    """列出当前用户的 SSH 公钥。

    Args:
        request: HTTP 请求。

    Returns:
        公钥列表。
    """
    try:
        actor = H.require_actor(request)
        _reject_unknown_query(request, set())
        return H.json_response(service.list_ssh_keys(actor))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def add_ssh_key(request: HttpRequest) -> JsonResponse:
    """登记 SSH 公钥。

    Args:
        request: HTTP 请求。

    Returns:
        登记后的公钥摘要。
    """
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'title', 'public_key'},
            required={'title', 'public_key'},
        )
        return H.json_response(service.add_ssh_key(
            actor,
            title=parse_str(body['title'], 'title', max_length=100),
            public_key=parse_str(body['public_key'], 'public_key', max_length=4096),
        ), status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def sync_ssh_key(request: HttpRequest, key_id: object) -> JsonResponse:
    """Synchronize the current user's SSH key with its native account."""
    try:
        actor = H.require_actor(request)
        H.parse_request_body(request, allowed=set())
        return H.json_response(service.sync_ssh_key(actor, key_id=str(key_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def delete_ssh_key(request: HttpRequest, key_id: object) -> JsonResponse:
    """删除 SSH 公钥。

    Args:
        request: HTTP 请求。
        key_id: 公钥记录 ID。

    Returns:
        被删除公钥的摘要。
    """
    try:
        actor = H.require_actor(request)
        H.parse_request_body(request, allowed=set())
        return H.json_response(service.delete_ssh_key(actor, key_id=str(key_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def probe_repository_access(request: HttpRequest, repository_id) -> JsonResponse:
    """探测当前身份能否读取指定仓库的引用。

    Args:
        request: HTTP 请求。
        repository_id: 代码仓库 ID。

    Returns:
        含 ``ok`` 与 ``detail`` 的结果。
    """
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(request, allowed={'project_id'}, required={'project_id'})
        return H.json_response(service.probe_repository_access(
            actor,
            project_id=parse_str(body['project_id'], 'project_id', max_length=64),
            repository_id=str(repository_id),
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


__all__ = (
    'add_ssh_key',
    'create_token',
    'delete_ssh_key',
    'list_ssh_keys',
    'list_tokens',
    'probe_repository_access',
    'revoke_token',
)
