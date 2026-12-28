"""统一认证装饰器。

为 training-scheduler 的 plugin_api 提供声明式认证入口，
确保新增端点无法绕过认证。

使用方式：

    @require_scheduler_read
    def api_my_query(actor_context, ...):
        ...

    @require_scheduler_admin
    def api_my_admin_action(actor_context, ...):
        ...
"""
from __future__ import annotations

import functools
from typing import Any, Callable, Mapping

from src.plugin_sdk import PluginPermissionError


def _actor_permissions(actor_context: Mapping[str, Any] | None) -> set[str]:
    """从 actor_context 字典中提取权限集合。"""
    actor = dict(actor_context or {})
    raw_permissions = (
        actor.get('permissions')
        or actor.get('permission_codes')
        or actor.get('perms')
        or ()
    )
    return {str(p) for p in raw_permissions}


def require_scheduler_read(func: Callable) -> Callable:
    """scheduler plugin_api 读取权限装饰器。

    要求 actor 拥有 ``training.scheduler.read`` 或 ``training.scheduler.admin``
    权限，或者是超级用户。否则抛出 ``PluginPermissionError``（SDK 类型化错误，
    跨插件边界后被映射为稳定的权限拒绝语义，不泄露实现细节）。

    装饰的函数第一个位置参数必须为 ``actor_context``。
    """
    @functools.wraps(func)
    def wrapper(actor_context: Mapping[str, Any] | None = None, *args, **kwargs):
        """校验读取权限后透传调用；不满足条件时抛出权限错误。"""
        actor = dict(actor_context or {})
        permissions = _actor_permissions(actor)
        if actor.get('is_superuser') or 'training.scheduler.read' in permissions or 'training.scheduler.admin' in permissions:
            return func(actor_context, *args, **kwargs)
        raise PluginPermissionError('training.scheduler.read permission required')
    wrapper._scheduler_auth = 'read'
    return wrapper


def require_scheduler_capacity_read(func: Callable) -> Callable:
    """仅允许读取调度容量快照，不授予队列和资源池详情权限。"""
    @functools.wraps(func)
    def wrapper(actor_context: Mapping[str, Any] | None = None, *args, **kwargs):
        """校验容量读取权限后透传调用；不满足条件时抛出权限错误。"""
        actor = dict(actor_context or {})
        permissions = _actor_permissions(actor)
        allowed = {
            'training.scheduler.capacity.read',
            'training.scheduler.read',
            'training.scheduler.admin',
        }
        if actor.get('is_superuser') or permissions.intersection(allowed):
            return func(actor_context, *args, **kwargs)
        raise PluginPermissionError('training.scheduler.capacity.read permission required')
    wrapper._scheduler_auth = 'capacity_read'
    return wrapper


def require_scheduler_admin(func: Callable) -> Callable:
    """scheduler plugin_api 管理权限装饰器。

    要求 actor 拥有 ``training.scheduler.admin`` 权限，或者是超级用户。
    否则抛出 ``PluginPermissionError``（SDK 类型化错误，跨插件边界后被映射为
    稳定的权限拒绝语义，不泄露实现细节）。

    装饰的函数第一个位置参数必须为 ``actor_context``。
    """
    @functools.wraps(func)
    def wrapper(actor_context: Mapping[str, Any] | None = None, *args, **kwargs):
        """校验管理权限后透传调用；不满足条件时抛出权限错误。"""
        actor = dict(actor_context or {})
        permissions = _actor_permissions(actor)
        if actor.get('is_superuser') or 'training.scheduler.admin' in permissions:
            return func(actor_context, *args, **kwargs)
        raise PluginPermissionError('training.scheduler.admin permission required')
    wrapper._scheduler_auth = 'admin'
    return wrapper


def require_scheduler_project_assignment_read(func: Callable) -> Callable:
    """允许 Core 在已完成项目管理员校验后读取可绑定资源池摘要。"""
    @functools.wraps(func)
    def wrapper(actor_context: Mapping[str, Any] | None = None, *args, **kwargs):
        """校验项目绑定摘要读取权限后透传调用；不满足条件时抛出权限错误。"""
        actor = dict(actor_context or {})
        permissions = _actor_permissions(actor)
        allowed = {
            'training.scheduler.project_assignment',
            'training.scheduler.admin',
        }
        if actor.get('is_superuser') or permissions.intersection(allowed):
            return func(actor_context, *args, **kwargs)
        raise PluginPermissionError('training.scheduler.project_assignment permission required')
    wrapper._scheduler_auth = 'project_assignment_read'
    return wrapper


def declare_scheduler_project_assignment_read(func: Callable) -> Callable:
    """标记已由方法内部执行项目绑定摘要权限校验的 facade 方法。

    ``SchedulerPluginApiV3`` 是有状态对象，直接套用请求函数装饰器会把
    ``self`` 误当成 actor。该声明只保留可审计的权限元数据；运行时校验
    仍由方法调用 ``_require_project_assignment_read`` 完成。
    """
    func._scheduler_auth = 'project_assignment_read'
    return func


__all__ = (
    'require_scheduler_read',
    'require_scheduler_capacity_read',
    'require_scheduler_admin',
    'require_scheduler_project_assignment_read',
    'declare_scheduler_project_assignment_read',
    '_actor_permissions',
)
