from __future__ import annotations

import json
from dataclasses import asdict, is_dataclass
from datetime import datetime

from src.plugin_sdk.http import HttpRequest, JsonResponse
from src.plugin_sdk.runtime import get_plugin

from ..dtos import ActorContext
from ..exceptions import CvatForbidden, CvatValidationError, TrainingCvatError


def plugin_service():
    return get_plugin('training-cvat')


def actor_from_request(request: HttpRequest) -> ActorContext:
    try:
        context = request.context
    except AttributeError:
        context = None
    principal = context.principal if context is not None else None
    try:
        payload = request.jwt_payload
    except AttributeError:
        payload = None
    source = principal if principal is not None and not principal.is_anonymous else payload
    if source is None:
        return ActorContext(user_id=0)
    return ActorContext(
        user_id=int(source.user_id or 0),
        username=str(source.username or ''),
        is_superuser=bool(source.is_superuser),
    )


def require_actor(request: HttpRequest) -> ActorContext:
    actor = actor_from_request(request)
    if actor.is_anonymous:
        raise CvatForbidden('需要已认证用户')
    return actor


def parse_body(
    request: HttpRequest,
    *,
    allowed: set[str],
    required: set[str] | None = None,
) -> dict[str, object]:
    try:
        raw = request.data
    except AttributeError:
        raw = None
    if raw is None:
        raw = request.body
    if isinstance(raw, dict):
        body = dict(raw)
    else:
        try:
            text = raw.decode('utf-8') if isinstance(raw, bytes) else str(raw or '')
            body = json.loads(text) if text.strip() else {}
        except (UnicodeDecodeError, TypeError, ValueError) as exc:
            raise CvatValidationError('请求体必须是 JSON 对象') from exc
    if not isinstance(body, dict):
        raise CvatValidationError('请求体必须是 JSON 对象')
    keys = set(body)
    unknown = sorted(keys - allowed)
    missing = sorted((required or set()) - keys)
    if unknown:
        raise CvatValidationError(f'包含未知字段: {", ".join(unknown)}')
    if missing:
        raise CvatValidationError(f'缺少必填字段: {", ".join(missing)}')
    return body


def require_empty_query(request: HttpRequest) -> None:
    """拒绝未声明的查询字段，不回显查询内容。"""
    unknown = sorted(request.GET)
    if unknown:
        raise CvatValidationError(f'包含未知查询参数: {", ".join(unknown)}')


def parse_pagination(request: HttpRequest) -> tuple[int, int]:
    unknown = sorted(set(request.GET) - {'page', 'pageSize'})
    if unknown:
        raise CvatValidationError(f'包含未知查询参数: {", ".join(unknown)}')
    raw_page = request.GET.get('page', 1)
    raw_page_size = request.GET.get('pageSize', 50)
    try:
        page = int(raw_page)
        page_size = int(raw_page_size)
    except (TypeError, ValueError) as exc:
        raise CvatValidationError('page 和 pageSize 必须是整数') from exc
    if page < 1:
        raise CvatValidationError('page 必须是正整数')
    if not 1 <= page_size <= 200:
        raise CvatValidationError('pageSize 必须在 1 到 200 之间')
    return page, page_size


def _coerce(value):
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if is_dataclass(value):
        return _coerce(asdict(value))
    if isinstance(value, (tuple, list)):
        return [_coerce(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _coerce(item) for key, item in value.items()}
    return str(value)


def success(data, *, status: int = 200) -> JsonResponse:
    return JsonResponse({'status': 1, 'data': _coerce(data)}, status=status, safe=False)


def failure(exc: TrainingCvatError) -> JsonResponse:
    return JsonResponse(
        {'status': 0, 'code': exc.code, 'message': exc.message or exc.code},
        status=exc.http_status,
        safe=False,
    )


__all__ = (
    'actor_from_request',
    'failure',
    'parse_body',
    'parse_pagination',
    'plugin_service',
    'require_actor',
    'success',
)
