"""Shared helpers for training-core HTTP views.

Goals:
  * Convert ``request`` → ``ActorContext`` from JWT middleware data.
  * Reject unauthenticated requests at the HTTP edge.
  * Convert ``TrainingCoreError`` subclasses into stable error envelopes.
  * Provide unknown-field rejection helpers that map onto the manifest
    promise (AGENTS.md "default reject unknown fields").
"""
from __future__ import annotations

import json
from dataclasses import asdict, is_dataclass
from decimal import Decimal
from datetime import datetime
from typing import Any, Iterable, Optional

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..dtos import ActorContext
from ..exceptions import (
    InsufficientProjectQuota,
    InsufficientUserQuota,
    InvalidStateTransition,
    MissingFieldError,
    OptimisticLockConflict,
    TrainingCoreError,
    UnauthenticatedError,
    UnknownFieldError,
)
from ..serializers import (
    enforce_field_shape,
    parse_body,
    parse_int,
)


def actor_from_request(request: HttpRequest) -> ActorContext:
    try:
        context = request.context
    except AttributeError:
        context = None
    try:
        payload = request.jwt_payload
    except AttributeError:
        payload = None
    principal = context.principal if context is not None else None
    user_id = 0
    username = ''
    is_superuser = False
    if principal is not None and not principal.is_anonymous:
        user_id = int(principal.user_id or 0)
        username = str(principal.username or '')
        is_superuser = bool(principal.is_superuser)
    if not user_id and payload is not None:
        user_id = int(payload.user_id or 0)
        username = str(payload.username or username)
        is_superuser = bool(payload.is_superuser)
    return ActorContext(user_id=user_id, username=username, is_superuser=is_superuser)


def require_actor(request: HttpRequest) -> ActorContext:
    actor = actor_from_request(request)
    if actor.is_anonymous:
        raise UnauthenticatedError('未授权访问')
    return actor


def has_permission(request: HttpRequest, permission: str) -> bool:
    """判断当前请求主体是否持有指定权限；缺少请求上下文时按拒绝处理。"""
    try:
        principal = request.context.principal
        allowed = principal.has_permission(permission)
    except AttributeError:
        return False
    return bool(allowed)


def _coerce(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_coerce(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _coerce(v) for k, v in value.items()}
    if is_dataclass(value):
        return _coerce(asdict(value))
    return str(value)


def json_response(data: Any, *, status: int = 200) -> JsonResponse:
    return JsonResponse({'status': 1, 'data': _coerce(data)}, status=status, safe=False)


def error_response(message: str, *, code: str = 'training.error', status: int = 400, extra: Optional[dict] = None) -> JsonResponse:
    body = {'status': 0, 'code': code, 'message': message}
    if extra:
        body.update({'extra': _coerce(extra)})
    return JsonResponse(body, status=status, safe=False)


def from_exception(exc: TrainingCoreError) -> JsonResponse:
    extra = None
    if isinstance(exc, (UnknownFieldError, MissingFieldError)):
        extra = {'fields': exc.fields}
    elif isinstance(exc, (InsufficientProjectQuota, InsufficientUserQuota)):
        extra = {'requested': str(exc.requested), 'remaining': str(exc.remaining)}
    elif isinstance(exc, InvalidStateTransition):
        extra = {'current': exc.current, 'requested': exc.requested}
    elif isinstance(exc, OptimisticLockConflict):
        extra = {'expected': exc.expected, 'actual': exc.actual}
    return error_response(exc.message or exc.code, code=exc.code, status=exc.http_status, extra=extra)


def parse_request_body(request: HttpRequest, *, allowed: Iterable[str], required: Iterable[str] = ()) -> dict:
    # DRF 会在视图分发前消费 body stream 解析到 request.data；之后再读 request.body 会抛 RawPostDataException
    raw = request.data
    if raw is None:
        raw = request.body
    try:
        body = parse_body(raw)
    except TrainingCoreError as exc:
        raise exc
    enforce_field_shape(body, allowed=allowed, required=required)
    return body


def has_request_body(request: HttpRequest) -> bool:
    # 与 parse_request_body 对称：优先看 DRF 已解析的 request.data，避免触发 RawPostDataException
    data = request.data
    if data is not None:
        return bool(data)
    try:
        return bool(request.body)
    except Exception:
        return False


def parse_pagination(request: HttpRequest, *, default_page_size: int = 50, max_page_size: int = 200) -> tuple[int, int]:
    page = parse_int(request.GET.get('page', 1) or 1, 'page', minimum=1)
    page_size = parse_int(
        request.GET.get('pageSize') or default_page_size,
        'pageSize',
        minimum=1,
        maximum=max_page_size,
    )
    return page, page_size


def paginated_payload(items: Iterable[Any], *, total: int | None = None, page: int = 1, page_size: int | None = None) -> dict:
    rows = list(items)
    resolved_total = len(rows) if total is None else max(int(total), 0)
    resolved_page_size = page_size if page_size is not None else (resolved_total or 1)
    max_page = (resolved_total + resolved_page_size - 1) // resolved_page_size if resolved_page_size > 0 else 0
    return {
        'list': rows,
        'maxPage': max_page,
        'currentPage': page if max_page == 0 or page <= max_page else max_page,
    }


def paginated_response(items: Iterable[Any], *, total: int | None = None, page: int = 1, page_size: int | None = None, status: int = 200) -> JsonResponse:
    return json_response(paginated_payload(items, total=total, page=page, page_size=page_size), status=status)


def safe_run(view_callable, *args, **kwargs) -> JsonResponse:
    try:
        result = view_callable(*args, **kwargs)
    except TrainingCoreError as exc:
        return from_exception(exc)
    return result


__all__ = (
    'actor_from_request',
    'require_actor',
    'json_response',
    'error_response',
    'from_exception',
    'parse_request_body',
    'parse_pagination',
    'paginated_payload',
    'paginated_response',
    'safe_run',
)
