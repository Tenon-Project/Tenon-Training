"""声明式数据层的通知偏好、Webhook 与告警操作。"""

from __future__ import annotations

import uuid

from src.plugin_sdk.errors import PluginConflictError
from src.plugin_sdk.time import system_now

from ..dtos import ActorContext
from ..exceptions import Conflict, IDORError, NotFound, ValidationError
from ..models import ProjectRole
from ..repositories.notifications import NotificationRepository
from ..repositories.project_management import ProjectManagementRepository
from . import notifications as facade


def _data():
    """返回当前插件的数据层；插件上下文不可用时抛 RuntimeError。"""
    from .. import _get_plugin

    plugin = _get_plugin()
    if plugin is None:
        raise RuntimeError('training-core 插件上下文不可用')
    return plugin.ctx.data


def repo() -> NotificationRepository:
    """构造通知仓库实例。"""
    return NotificationRepository(_data())


def _project_access(actor: ActorContext, project_id: str, *, admin: bool = False):
    """校验调用者对项目（可选管理员级）的访问；返回项目记录。"""
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    repository = ProjectManagementRepository(_data())
    project = repository.project(project_id)
    if project is None:
        raise NotFound('项目不存在')
    if actor.is_superuser:
        return project
    if project.owner_user_id == actor.user_id:
        role = ProjectRole.OWNER
    else:
        member = repository.member(project_id, actor.user_id)
        role = '' if member is None else member.role
    allowed = {ProjectRole.OWNER, ProjectRole.ADMIN} if admin else ProjectRole.ALL
    if role not in allowed:
        raise IDORError('需要项目管理员权限' if admin else '不是项目成员')
    return project


def _alert_scope(actor, repository, project_id, project_ids):
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    if project_id is not None:
        _project_access(actor, project_id)
        project_ids = (project_id,)
    roles = repository.alert_project_scope(actor.user_id, actor.is_superuser, project_ids)
    if roles is None:
        return None, None
    roles = {key: role for key, role in roles.items() if role in ProjectRole.ALL}
    if project_ids is not None and set(project_ids) != set(roles):
        raise IDORError('不是项目成员')
    return tuple(roles), roles


def _alert_response(row, job_names, *, can_resolve, include_job_link):
    result = facade._alert_to_response(row)
    result['can_resolve'] = can_resolve
    name = job_names.get((row.project_id, row.job_id)) if row.job_id else None
    if row.job_id:
        # 兼容事件告警的「名称（UUID：…）」及定时扫描告警的裸 UUID。
        if row.content.startswith('训练任务 '):
            for identifier in (str(row.job_id), uuid.UUID(str(row.job_id)).hex):
                _start, sep, tail = row.content.partition(f'（UUID：{identifier}）')
                bare = f'训练任务 {identifier}'
                if sep or row.content.startswith(bare):
                    content = tail.strip() if sep else row.content[len(bare):].strip()
                    result['job_content'] = content if name is not None and include_job_link else f'训练任务 {content}'
                    break
        if name is not None and include_job_link:
            result['job_name'] = name.strip() or '未命名任务'
    return result


def list_alerts(
    actor: ActorContext, project_id: str | None = None, *, project_ids: tuple[str, ...] | None = None,
    status: str | None = None, alert_type: str | None = None, level: str | None = None,
    search: str = "", page: int = 1, page_size: int = 50, include_job_link: bool = True,
) -> dict:
    """分页列出授权项目告警，支持跨项目过滤与关键词搜索。"""
    repository = repo()
    scope, roles = _alert_scope(actor, repository, project_id, project_ids)
    rows, total = repository.alerts_page(
        scope, status=status, alert_type=alert_type, level=level, search=search,
        page=max(1, page), page_size=page_size,
    )
    names = repository.alert_job_names(rows) if include_job_link else {}
    return {
        'items': [_alert_response(row, names, can_resolve=actor.is_superuser or (
            roles is not None and roles.get(row.project_id) in {ProjectRole.OWNER, ProjectRole.ADMIN}),
            include_job_link=include_job_link) for row in rows],
        'total': total, 'page': page, 'page_size': page_size,
    }


def list_alert_projects(actor: ActorContext, *, page: int, page_size: int):
    """告警筛选器的轻量分页项目列表。"""
    repository = repo()
    scope, _roles = _alert_scope(actor, repository, None, None)
    return repository.alert_projects_page(scope, page=page, page_size=page_size)


def summarize_alerts(actor: ActorContext, project_id: str | None = None, *,
                     project_ids: tuple[str, ...] | None = None) -> dict:
    """返回授权项目告警状态计数。"""
    repository = repo()
    scope, _roles = _alert_scope(actor, repository, project_id, project_ids)
    return repository.alert_counts(scope)


def resolve_alert(actor: ActorContext, project_id: str, alert_id: str) -> dict:
    """管理员解决指定告警；已解决时幂等返回，CAS 冲突提示重试。"""
    _project_access(actor, project_id, admin=True)
    repository = repo()
    row = repository.alert(project_id, alert_id)
    if row is None:
        raise NotFound('告警不存在')
    if row.status == 'resolved':
        return facade._alert_to_response(row)
    now = system_now()
    try:
        row = repository.update_alert(
            row, {'status': 'resolved', 'resolved_at': now, 'last_seen_at': now},
        )
    except PluginConflictError as exc:
        raise Conflict('告警已被其他请求修改，请重试') from exc
    return facade._alert_to_response(row)


def get_my_preferences(actor: ActorContext, project_id: str) -> dict:
    """读取当前用户在项目的通知偏好；不存在时惰性创建。"""
    _project_access(actor, project_id)
    try:
        row = repo().ensure_preference(project_id, actor.user_id)
    except PluginConflictError as exc:
        raise Conflict('通知偏好创建发生并发冲突，请重试') from exc
    return facade._preference_to_response(row)


def update_my_preferences(
    actor: ActorContext, project_id: str, *, enabled: bool | None = None,
    channels=None, alert_types=None, quiet_hours: dict | None = None,
    muted_until=None, rate_limit_seconds: int | None = None,
) -> dict:
    """更新当前用户的通知偏好；仅写入提供的字段，CAS 冲突提示重试。"""
    _project_access(actor, project_id)
    repository = repo()
    current = repository.ensure_preference(project_id, actor.user_id)
    changes = {}
    if enabled is not None:
        changes['enabled'] = bool(enabled)
    if channels is not None:
        changes['channels_json'] = facade._normalize_channels(channels)
    if alert_types is not None:
        changes['alert_types_json'] = facade._normalize_alert_types(alert_types)
    if quiet_hours is not None:
        facade._validate_quiet_hours(quiet_hours)
        changes['quiet_hours_json'] = dict(quiet_hours)
    if muted_until is not None:
        changes['muted_until'] = muted_until
    if rate_limit_seconds is not None:
        if not 60 <= int(rate_limit_seconds) <= 86400:
            raise ValidationError('rate_limit_seconds 必须在 60 到 86400 之间')
        changes['rate_limit_seconds'] = int(rate_limit_seconds)
    if changes:
        try:
            current = repository.update_preference(current, changes)
        except PluginConflictError as exc:
            raise Conflict('通知偏好已被其他请求修改，请重试') from exc
    return facade._preference_to_response(current)


def list_webhooks(actor: ActorContext, project_id: str) -> dict:
    """管理员列出项目全部 Webhook。"""
    _project_access(actor, project_id, admin=True)
    items = [facade._webhook_to_response(row) for row in repo().webhooks(project_id)]
    return {'items': items, 'total': len(items)}


def create_webhook(
    actor: ActorContext, project_id: str, *, name: str, url: str,
    events=None, enabled: bool = True, idempotency_key: str = '',
) -> dict:
    """管理员创建 Webhook；URL 校验，Idempotency-Key 派生幂等键防重。"""
    project = _project_access(actor, project_id, admin=True)
    if not isinstance(idempotency_key, str) or len(idempotency_key) > 64 or any(
        not (character.isascii() and (character.isalnum() or character in '._:-'))
        for character in idempotency_key
    ):
        raise ValidationError('Idempotency-Key 无效')
    operation_key = uuid.uuid5(uuid.NAMESPACE_URL, f'{project.id}:{actor.user_id}:{idempotency_key}') if idempotency_key else uuid.uuid4()
    try:
        row = repo().create_webhook({
            'project_id': project_id,
            'name': str(name or '').strip()[:120] or 'Training Webhook',
            'url': facade._validate_webhook_url(url),
            'events_json': facade._normalize_alert_types(events),
            'enabled': bool(enabled), 'created_by_id': actor.user_id,
            'last_error': '', 'failure_count': 0,
        }, idempotency_key=f'notification-webhook:{operation_key}')
    except PluginConflictError as exc:
        raise Conflict('Webhook 创建冲突') from exc
    return facade._webhook_to_response(row)


def update_webhook(
    actor: ActorContext, project_id: str, webhook_id: str, *,
    name: str | None = None, url: str | None = None, events=None,
    enabled: bool | None = None,
) -> dict:
    """管理员更新 Webhook；无变化时跳过写入，CAS 冲突提示重试。"""
    _project_access(actor, project_id, admin=True)
    repository = repo()
    current = repository.webhook(project_id, webhook_id)
    if current is None:
        raise NotFound('Webhook 不存在')
    changes = {}
    if name is not None:
        changes['name'] = str(name or '').strip()[:120] or current.name
    if url is not None:
        changes['url'] = facade._validate_webhook_url(url)
    if events is not None:
        changes['events_json'] = facade._normalize_alert_types(events)
    if enabled is not None:
        changes['enabled'] = bool(enabled)
    changes = {
        key: value for key, value in changes.items()
        if value != {
            'name': current.name,
            'url': current.url,
            'events_json': list(current.events_json),
            'enabled': current.enabled,
        }[key]
    }
    if changes:
        try:
            current = repository.update_webhook(current, changes, actor_id=actor.user_id)
        except PluginConflictError as exc:
            raise Conflict('Webhook 已被其他请求修改，请重试') from exc
    return facade._webhook_to_response(current)


def delete_webhook(actor: ActorContext, project_id: str, webhook_id: str) -> dict:
    """管理员删除 Webhook；不存在时幂等返回未删除。"""
    _project_access(actor, project_id, admin=True)
    repository = repo()
    current = repository.webhook(project_id, webhook_id)
    if current is None:
        return {'deleted': False, 'webhook_id': str(webhook_id)}
    try:
        repository.delete_webhook(current, actor_id=actor.user_id)
    except PluginConflictError as exc:
        raise Conflict('Webhook 已被其他请求修改，请重试') from exc
    return {'deleted': True, 'webhook_id': str(webhook_id)}


__all__ = (
    'create_webhook', 'delete_webhook', 'get_my_preferences', 'list_alerts', 'summarize_alerts',
    'list_webhooks', 'resolve_alert', 'update_my_preferences', 'update_webhook',
)
