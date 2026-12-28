"""training-cvat API 层共享辅助函数。

提供插件服务获取、请求主体解析、请求体 JSON 校验、分页解析、
序列化辅助以及统一成功/失败响应构造。
"""

from __future__ import annotations

import json
from dataclasses import asdict, is_dataclass
from datetime import datetime

from src.plugin_sdk.http import HttpRequest, JsonResponse
from src.plugin_sdk.runtime import get_plugin

from ..dtos import ActorContext
from ..exceptions import CvatForbidden, CvatValidationError, TrainingCvatError


def plugin_service():
    """获取 training-cvat 插件服务实例。

    Returns:
        已加载的插件服务对象。
    """
    return get_plugin('training-cvat')


def actor_from_request(request: HttpRequest) -> ActorContext:
    """从 HTTP 请求解析操作主体上下文。

    优先使用请求上下文中的 principal；principal 缺失或为匿名时回退到
    JWT payload；两者皆不可用时返回匿名主体（user_id=0）。

    Args:
        request: 传入的 HTTP 请求。

    Returns:
        携带 user_id/username/is_superuser 的操作主体上下文。
    """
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
    """要求请求来自已认证用户。

    Args:
        request: 传入的 HTTP 请求。

    Returns:
        已认证用户的操作主体上下文。

    Raises:
        CvatForbidden: 请求主体为匿名用户时。
    """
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
    """解析并校验 JSON 请求体，拒绝未知字段与缺失必填字段。

    Args:
        request: 传入的 HTTP 请求。
        allowed: 允许的字段名集合，超出即拒绝。
        required: 必填字段名集合，缺失即拒绝。

    Returns:
        校验通过的请求体字典。

    Raises:
        CvatValidationError: 请求体不是 JSON 对象、包含未知字段或缺少必填字段时。
    """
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
    """拒绝携带未声明查询参数的请求，不回显查询内容。

    Args:
        request: 传入的 HTTP 请求。

    Raises:
        CvatValidationError: 请求包含任何查询参数时。
    """
    unknown = sorted(request.GET)
    if unknown:
        raise CvatValidationError(f'包含未知查询参数: {", ".join(unknown)}')


def parse_pagination(request: HttpRequest) -> tuple[int, int]:
    """解析并校验分页查询参数 page 与 pageSize。

    仅接受 page/pageSize 两个参数；page 必须为正整数，
    pageSize 必须在 1 到 200 之间。

    Args:
        request: 传入的 HTTP 请求。

    Returns:
        (页码, 每页条数) 元组。

    Raises:
        CvatValidationError: 包含未知查询参数、参数非整数或超出范围时。
    """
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
    """递归将响应值转换为可 JSON 序列化的基础类型。

    Args:
        value: 待转换的值，支持 None/bool/int/str/datetime/dataclass/列表/字典。

    Returns:
        转换后的 JSON 可序列化值；无法识别的类型回退为 str。
    """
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
    """构造统一成功响应。

    Args:
        data: 响应数据，经 _coerce 转换后放入 data 字段。
        status: HTTP 状态码，默认 200。

    Returns:
        status=1 的统一 JSON 响应。
    """
    return JsonResponse({'status': 1, 'data': _coerce(data)}, status=status, safe=False)


def failure(exc: TrainingCvatError) -> JsonResponse:
    """将插件领域异常转换为统一失败响应。

    Args:
        exc: training-cvat 领域异常实例。

    Returns:
        status=0、携带业务 code 与 message 的 JSON 响应，
        HTTP 状态码取自异常的 http_status。
    """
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
