"""训练通知偏好与 Webhook 的 HTTP 视图。"""
from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..exceptions import TrainingCoreError, UnknownFieldError, ValidationError
from ..iso_datetime import parse_iso_datetime
from ..serializers import parse_bool, parse_int, parse_json_object, parse_optional_str, parse_str, parse_str_list
from ..services import notifications as notification_service
from . import _helpers as H


def get_my_preferences(request: HttpRequest, project_id) -> JsonResponse:
    """读取当前用户在项目内的通知偏好。"""
    try:
        actor = H.require_actor(request)
        return H.json_response(notification_service.get_my_preferences(actor, str(project_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def update_my_preferences(request: HttpRequest, project_id) -> JsonResponse:
    """更新当前用户在项目内的通知偏好。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'enabled', 'channels', 'alert_types', 'quiet_hours', 'muted_until', 'rate_limit_seconds'},
        )
        muted_until = None
        if 'muted_until' in body and body.get('muted_until'):
            muted_until = parse_iso_datetime(body.get('muted_until'))
            if muted_until is None:
                raise ValidationError('muted_until 必须是 ISO datetime')
        result = notification_service.update_my_preferences(
            actor,
            str(project_id),
            enabled=parse_bool(body['enabled'], 'enabled') if 'enabled' in body else None,
            channels=parse_str_list(body.get('channels'), 'channels', item_max_length=32, max_items=8) if 'channels' in body else None,
            alert_types=parse_str_list(body.get('alert_types'), 'alert_types', item_max_length=80, max_items=32) if 'alert_types' in body else None,
            quiet_hours=parse_json_object(body.get('quiet_hours'), 'quiet_hours') if 'quiet_hours' in body else None,
            muted_until=muted_until,
            rate_limit_seconds=parse_int(body['rate_limit_seconds'], 'rate_limit_seconds', minimum=60, maximum=86400) if 'rate_limit_seconds' in body else None,
        )
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_webhooks(request: HttpRequest, project_id) -> JsonResponse:
    """分页列出项目的 Webhook。"""
    try:
        actor = H.require_actor(request)
        result = notification_service.list_webhooks(actor, str(project_id))
        return H.paginated_response(result.get('items', []))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def create_webhook(request: HttpRequest, project_id) -> JsonResponse:
    """在项目中创建 Webhook，支持 Idempotency-Key 去重。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'name', 'url', 'events', 'enabled'},
            required={'name', 'url'},
        )
        result = notification_service.create_webhook(
            actor,
            str(project_id),
            name=parse_str(body['name'], 'name', max_length=120),
            url=parse_str(body['url'], 'url', max_length=1000),
            events=parse_str_list(body.get('events'), 'events', item_max_length=80, max_items=32) if 'events' in body else None,
            enabled=parse_bool(body['enabled'], 'enabled') if 'enabled' in body else True,
            idempotency_key=parse_str(request.headers['Idempotency-Key'], 'Idempotency-Key', max_length=64) if 'Idempotency-Key' in request.headers else '',
        )
        return H.json_response(result, status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def update_webhook(request: HttpRequest, project_id, webhook_id) -> JsonResponse:
    """更新指定 Webhook 的名称、地址、事件或启用状态。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'name', 'url', 'events', 'enabled'},
        )
        result = notification_service.update_webhook(
            actor,
            str(project_id),
            str(webhook_id),
            name=parse_optional_str(body, 'name', max_length=120),
            url=parse_optional_str(body, 'url', max_length=1000),
            events=parse_str_list(body.get('events'), 'events', item_max_length=80, max_items=32) if 'events' in body else None,
            enabled=parse_bool(body['enabled'], 'enabled') if 'enabled' in body else None,
        )
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def delete_webhook(request: HttpRequest, project_id, webhook_id) -> JsonResponse:
    """删除指定 Webhook。"""
    try:
        actor = H.require_actor(request)
        body = {}
        if H.has_request_body(request):
            body = H.parse_request_body(request, allowed=set())
        _ = body
        return H.json_response(notification_service.delete_webhook(actor, str(project_id), str(webhook_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_alert_projects(request: HttpRequest) -> JsonResponse:
    """列出当前身份可见的告警项目选项。"""
    try:
        actor = H.require_actor(request)
        _assert_single_value_query_params(request, allowed={'page', 'pageSize'})
        page, page_size = H.parse_pagination(request, default_page_size=50, max_page_size=200)
        rows, total = notification_service.list_alert_projects(actor, page=page, page_size=page_size)
        return H.paginated_response(rows, total=total, page=page, page_size=page_size)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_alerts(request: HttpRequest, project_id=None) -> JsonResponse:
    """分页列出项目告警，支持状态、类型、级别与关键词过滤。"""
    try:
        actor = H.require_actor(request)
        _assert_single_value_query_params(
            request,
            allowed={'status', 'alert_type', 'level', 'q', 'page', 'pageSize'} | ({'project_ids'} if project_id is None else set()),
        )
        status = (request.GET.get('status') or '').strip() or None
        alert_type = (request.GET.get('alert_type') or '').strip() or None
        level = (request.GET.get('level') or '').strip() or None
        search = (request.GET.get('q') or '').strip()
        if status is not None and status not in {'active', 'resolved'}:
            raise ValidationError('status 必须是 active 或 resolved')
        if level is not None and level not in {'info', 'warning', 'error', 'success'}:
            raise ValidationError('level 必须是 info、warning、error 或 success')
        if alert_type is not None and alert_type not in notification_service.ALERT_TYPES:
            raise ValidationError('alert_type 不是受支持的告警类型')
        if len(search) > 200:
            raise ValidationError('q 最多 200 个字符')
        page, page_size = H.parse_pagination(request, default_page_size=50, max_page_size=200)
        result = notification_service.list_alerts(
            actor,
            str(project_id) if project_id is not None else None,
            project_ids=_parse_alert_projects(request) if project_id is None else None,
            include_job_link=H.has_permission(request, "plugin.training-core.job.read") or actor.is_superuser,
            status=status,
            alert_type=alert_type,
            level=level,
            search=search,
            page=page,
            page_size=page_size,
        )
        payload = H.paginated_payload(
            result['items'], total=result['total'], page=result['page'], page_size=result['page_size'],
        )
        payload['total'] = result['total']
        return H.json_response(payload)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def summarize_alerts(request: HttpRequest, project_id=None) -> JsonResponse:
    """汇总项目告警的数量与分布。"""
    try:
        actor = H.require_actor(request)
        _assert_single_value_query_params(request, allowed={'project_ids'} if project_id is None else set())
        return H.json_response(notification_service.summarize_alerts(actor, str(project_id) if project_id is not None else None,
            project_ids=_parse_alert_projects(request) if project_id is None else None))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def _parse_alert_projects(request: HttpRequest):
    """读取 CSV 项目 UUID，空值与非法值不能退化为全部项目。"""
    import uuid
    raw = request.GET.get('project_ids')
    if raw is None:
        return None
    values = raw.split(',')
    if len(values) > 200:
        raise ValidationError('最多筛选 200 个项目')
    try:
        return tuple(dict.fromkeys(str(uuid.UUID(value.strip())) for value in values))
    except ValueError as exc:
        raise ValidationError('project_ids 必须为 UUID 列表') from exc


def _assert_single_value_query_params(request: HttpRequest, *, allowed: set[str]) -> None:
    """拒绝未知查询字段与重复键。

    Args:
        request: HTTP 请求。
        allowed: 允许的查询键集合。

    Raises:
        UnknownFieldError: 存在未知键。
        ValidationError: 某个允许键重复提供。
    """
    unknown = set(request.GET.keys()) - allowed
    if unknown:
        raise UnknownFieldError(unknown)
    for name in allowed:
        if len(request.GET.getlist(name)) > 1:
            raise ValidationError(f'{name} 只能提供一次')


def resolve_alert(request: HttpRequest, project_id, alert_id) -> JsonResponse:
    """标记指定告警为已解决。"""
    try:
        actor = H.require_actor(request)
        body = {}
        if H.has_request_body(request):
            body = H.parse_request_body(request, allowed=set())
        _ = body
        result = notification_service.resolve_alert(actor, str(project_id), str(alert_id))
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


__all__ = (
    'get_my_preferences',
    'update_my_preferences',
    'list_webhooks',
    'create_webhook',
    'update_webhook',
    'delete_webhook',
    'list_alerts',
    'summarize_alerts',
    'resolve_alert',
)
