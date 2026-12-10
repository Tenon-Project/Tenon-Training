"""统一认证装饰器。

为 training-core 的 HTTP 视图和 plugin_api 提供声明式认证入口，
确保新增端点无法绕过认证。

使用方式：

    @auth_required
    def my_view(request, ...):
        actor = request._actor  # 已认证的 ActorContext
        ...

    @actor_required
    def api_my_query(actor_context, ...):
        actor = actor_context  # 已通过 _coerce_actor + _assert_actor_authorized
        is_service = actor_context._is_service  # 是否为 service actor
        ...

    @caller_required('training-scheduler', 'training-runner-docker', 'training-runner-venv')
    def api_update_state(job_id, new_state, ...):
        caller = _current_caller_plugin_id()  # 已验证的调用方
        ...
"""
from __future__ import annotations

import functools
from typing import Callable, Tuple

from src.plugin_sdk.http import HttpRequest, JsonResponse
from src.plugin_sdk.runtime import get_caller_plugin_id

from ..dtos import ActorContext
from ..exceptions import (
    CrossPluginAuthzError,
    IDORError,
    TrainingCoreError,
    UnauthenticatedError,
)


def auth_required(view_func: Callable) -> Callable:
    """HTTP 视图统一认证装饰器。

    在视图函数执行前完成：
    1. 从 request 提取并验证 ActorContext（拒绝匿名）
    2. 将已认证的 actor 挂载到 ``request._actor``
    3. 捕获 TrainingCoreError 转换为错误响应

    使用此装饰器后，视图函数无需手动调用 ``H.require_actor(request)``
    和 ``try/except TrainingCoreError``。

    被装饰的视图通过 ``request._actor`` 获取已认证的 actor。
    """
    @functools.wraps(view_func)
    def wrapper(request: HttpRequest, *args, **kwargs):
        from ..api._helpers import require_actor, from_exception
        try:
            request._actor = require_actor(request)
            return view_func(request, *args, **kwargs)
        except TrainingCoreError as exc:
            return from_exception(exc)
    # 标记已认证，供静态检查和运行时审计使用
    wrapper._auth_required = True
    return wrapper


def _trusted_actor(user_id: int) -> ActorContext:
    """从宿主最终用户与当前资料共同解析人类身份。"""
    from src.plugin_sdk.runtime import get_actor_user_id
    from src.plugin_sdk.system.users import CurrentUserProfile

    trusted_actor = get_actor_user_id(default=None)
    if type(trusted_actor) is not int or trusted_actor != user_id:
        raise IDORError('最终用户身份不匹配')
    from .. import _get_plugin

    plugin = _get_plugin()
    if plugin is None:
        raise IDORError('无法核对最终用户身份')
    try:
        profile = plugin.ctx.users.get_current_profile()
    except Exception:
        raise IDORError('无法核对最终用户身份') from None
    if (type(profile) is not CurrentUserProfile or type(profile.user_id) is not int
        or profile.user_id != user_id or type(profile.username) is not str
        or type(profile.is_superuser) is not bool):
        raise IDORError('宿主用户资料不匹配')
    return ActorContext(user_id=user_id, username=profile.username, is_superuser=profile.is_superuser)


def _coerce_actor(value: object, *, allow_anonymous: bool = False) -> ActorContext:
    """跨调用身份只信任宿主；无调用上下文的本插件DTO用于内部组合。

    映射载荷必须**恰好**包含已知身份字段：``role``、``_is_service`` 之类的
    额外键可能是提权尝试，必须拒绝而不是静默忽略。调用方若需要附带其它
    信息，应放在独立的业务参数里，而不是塞进身份载荷。
    """
    from src.plugin_sdk.runtime import get_actor_user_id

    if value is None and allow_anonymous:
        return ActorContext(user_id=0)
    typed = type(value) is ActorContext
    if typed:
        user_id, username, claimed_superuser, service = (
            value.user_id, value.username, value.is_superuser, value.service_caller_plugin_id)
    elif type(value) is dict and not set(value) - {'user_id', 'username', 'is_superuser', 'service_caller_plugin_id'}:
        user_id, username, claimed_superuser, service = (
            value.get('user_id', 0), value.get('username', ''), value.get('is_superuser', False),
            value.get('service_caller_plugin_id', ''))
    else:
        raise IDORError('身份载荷无效')
    if (type(user_id) is not int or user_id < 0 or type(username) is not str
        or type(claimed_superuser) is not bool or type(service) is not str):
        raise IDORError('身份字段无效')
    actor = ActorContext(user_id=user_id, username=username, is_superuser=False, service_caller_plugin_id=service)
    if service:
        if not _is_authorized_service_actor(actor):
            raise IDORError('服务调用方身份不匹配')
        return actor
    if user_id < 1:
        if allow_anonymous and not claimed_superuser:
            return ActorContext(user_id=0)
        raise IDORError('未授权')
    # 本插件内部的精确 DTO 组合（无跨插件 caller、无最终用户）保留原有语义。
    if typed and not _current_caller_plugin_id() and get_actor_user_id(default=None) is None:
        return ActorContext(user_id=user_id, username=username, is_superuser=claimed_superuser)
    return _trusted_actor(user_id)


def background_actor(user_id: int) -> ActorContext:
    """为后台 Worker 核对它所代表的业务用户。

    只有明确知道"代表哪个业务用户"的 Worker 才可以调用本函数（例如 CVAT
    导入任务的 ``created_by_user_id``）。与 ``_coerce_actor`` 的区别是：
    后者面对的是**外部载荷**，必须拒绝任何自报身份；本函数面对的是**已由
    本插件数据库记录确定**的用户 id，仍需向宿主核实该用户真实存在。

    该路径不授予超级用户权限，也不继承服务身份，后续项目成员校验照常执行。
    """
    from .. import _get_plugin

    if type(user_id) is not int or user_id < 1:
        raise IDORError('业务用户身份无效')
    plugin = _get_plugin()
    if plugin is None:
        raise IDORError('无法核对业务用户身份')
    try:
        status = plugin.ctx.users.get_account_status(user_id=user_id)
    except Exception:
        raise IDORError('无法核对业务用户身份') from None
    from src.plugin_sdk.system.users import UserAccountStatusResponse
    if type(status) is not UserAccountStatusResponse or type(status.user_id) is not int or status.user_id != user_id:
        raise IDORError('业务用户身份不匹配')
    if status.is_active is not True:
        raise IDORError('业务用户已停用')
    # ``UserAccountStatusResponse`` 只提供 user_id / is_active / email，没有
    # 用户名；业务身份此处不伪造展示名，留空由下游按需补全。
    return ActorContext(
        user_id=user_id,
        username='',
        is_superuser=False,
    )


def _is_authorized_service_actor(actor: ActorContext, *, allow_observer: bool = True) -> bool:
    """校验 service-actor 身份。

    - 跨插件直调必须由可信 plugin invocation 上下文给出 caller_plugin_id，
      且与 actor 自报的 service_caller_plugin_id 一致；
    - 仅 training-scheduler / training-runner-* 可以走完整服务身份；
    - 当 ``allow_observer`` 为 True（默认）时，已注册的 observer 插件
      也可获得只读 service 身份；
    - 调度器/优化器并入 core 后，内进程直调（调用方为 core 本身或无调用
      上下文）以受信内部身份授权：调度器身份保留完整服务语义，优化器
      身份遵循 observer 只读语义（受 ``allow_observer`` 约束）。
    """
    from ..dtos import (
        is_core_internal_service_identity,
        is_observer_caller,
        is_runner_caller,
        is_scheduler_caller,
        OBSERVER_INTERNAL_IDENTITY,
    )

    if not actor.is_service_actor:
        return False
    trusted_caller = _current_caller_plugin_id()
    claimed = actor.service_caller_plugin_id
    if trusted_caller and trusted_caller != claimed:
        if not is_core_internal_service_identity(trusted_caller, claimed):
            return False
        return claimed != OBSERVER_INTERNAL_IDENTITY or allow_observer
    if not trusted_caller:
        # worker 线程等纯内进程直调没有跨插件调用上下文：仅接受受信内部身份。
        if not is_core_internal_service_identity('', claimed):
            return False
        return claimed != OBSERVER_INTERNAL_IDENTITY or allow_observer
    if is_scheduler_caller(trusted_caller) or is_runner_caller(trusted_caller):
        return True
    if allow_observer and is_observer_caller(trusted_caller):
        return True
    return False


def _current_caller_plugin_id() -> str:
    return get_caller_plugin_id()


def _assert_actor_authorized(actor: ActorContext, *, allow_observer: bool = True) -> bool:
    """统一认证断言：拒绝非 ActorContext 和匿名用户，识别 service actor。

    返回 True 表示是 service actor（可绕过项目成员检查），
    返回 False 表示是普通已认证用户（需后续 IDOR 检查）。
    """
    if not isinstance(actor, ActorContext):
        raise IDORError('未授权')
    if _is_authorized_service_actor(actor, allow_observer=allow_observer):
        return True
    if actor.is_service_actor:
        raise IDORError('服务调用方未获授权')
    if actor.is_anonymous:
        raise IDORError('未授权')
    return False


def actor_required(
    *,
    allow_observer: bool = True,
    allow_anonymous: bool = False,
) -> Callable:
    """plugin_api 统一认证装饰器。

    装饰的函数第一个位置参数为 ``actor_context``（dict 或 ActorContext），
    装饰器自动完成：
    1. ``_coerce_actor`` 将 dict 转换为 ActorContext
    2. ``_assert_actor_authorized`` 验证身份（拒绝匿名，识别 service actor）
    3. 将认证结果挂载到 actor 的 ``_is_service`` 属性

    参数：
        allow_observer: 是否允许 observer service actor（默认 True，适用于只读路径）
        allow_anonymous: 是否允许匿名访问（默认 False）

    装饰后函数签名不变，第一个参数仍为 actor（已认证的 ActorContext），
    通过 ``actor._is_service`` 判断是否为 service actor。
    """
    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        def wrapper(actor_context, *args, **kwargs):
            import dataclasses
            actor = _coerce_actor(actor_context, allow_anonymous=allow_anonymous)
            if allow_anonymous:
                is_service = False
            else:
                is_service = _assert_actor_authorized(actor, allow_observer=allow_observer)
            # 将 is_service 信息附到 actor 上，供后续 IDOR 检查使用
            actor = dataclasses.replace(actor, _is_service=is_service)
            return func(actor, *args, **kwargs)
        wrapper._actor_required = True
        wrapper._allow_observer = allow_observer
        wrapper._allow_anonymous = allow_anonymous
        return wrapper
    return decorator


def caller_required(*allowed_callers: str) -> Callable:
    """plugin_api 调用方身份认证装饰器。

    用于 machine-to-machine 调用（如 update_state、settle），
    验证调用方 plugin_id 是否在允许列表中。

    装饰器从 invocation context 获取可信的 caller_plugin_id 并验证，
    不要求被装饰函数接收 caller_plugin_id 参数。
    被装饰函数可通过 ``_current_caller_plugin_id()`` 获取已验证的 caller。

    调度器/优化器并入 core 后的内进程直调（调用方为 core 本身或无调用
    上下文）：第一参数 actor 携带的受信内部身份在允许列表内时同样放行。
    """
    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            trusted_caller = _current_caller_plugin_id()
            if trusted_caller in allowed_callers:
                return func(*args, **kwargs)
            from ..dtos import is_core_internal_service_identity

            claimed = _claimed_service_identity(args, kwargs)
            if (
                claimed
                and claimed in allowed_callers
                and is_core_internal_service_identity(trusted_caller, claimed)
            ):
                return func(*args, **kwargs)
            raise CrossPluginAuthzError(
                caller_plugin_id=trusted_caller,
                required=f'调用方须为 {", ".join(allowed_callers)} 之一',
            )
        wrapper._caller_required = True
        wrapper._allowed_callers = allowed_callers
        return wrapper
    return decorator


def _claimed_service_identity(args: tuple, kwargs: dict) -> str:
    """提取 actor 参数声明的服务身份；未知类型一律返回空串。

    actor 可能是第一位置参数（``api_settle``），也可能经 ``actor_context``
    关键字传入（``api_job_update_state``）：按 关键字 actor → 关键字
    actor_context → 第一位置参数 的顺序取第一个可识别的身份载荷。
    """
    from ..dtos import ActorContext

    for value in (
        kwargs.get('actor'),
        kwargs.get('actor_context'),
        args[0] if args else None,
    ):
        if type(value) is dict:
            service = value.get('service_caller_plugin_id', '')
            return str(service) if type(service) is str else ''
        if type(value) is ActorContext:
            return str(value.service_caller_plugin_id)
    return ''


def effective_service_caller(actor_context: object) -> str:
    """返回当前调用的受信 caller 身份。

    跨插件直调返回 invocation context 的 caller；合并后无调用上下文的
    内进程直调返回 actor 声明的受信内部身份（声明无效或调用方不受信时
    返回空串）。用于状态机语义归属（如 update_state 的 caller_plugin_id）。
    """
    from ..dtos import is_core_internal_service_identity

    caller = _current_caller_plugin_id()
    if caller:
        return caller
    claimed = _claimed_service_identity((), {'actor_context': actor_context})
    if claimed and is_core_internal_service_identity('', claimed):
        return claimed
    return ''


def is_scheduler_service_call(actor) -> bool:
    """是否调度器服务调用（含合并后的内进程内部身份）。"""
    from ..dtos import ActorContext, is_core_internal_service_identity, SCHEDULER_INTERNAL_IDENTITY, SCHEDULER_PLUGIN_ID

    caller = _current_caller_plugin_id()
    if caller == SCHEDULER_PLUGIN_ID:
        return True
    if type(actor) is not ActorContext:
        return False
    claimed = str(actor.service_caller_plugin_id or '')
    return (
        claimed == SCHEDULER_INTERNAL_IDENTITY
        and is_core_internal_service_identity(caller, claimed)
    )


__all__ = (
    'auth_required',
    'actor_required',
    'caller_required',
    'effective_service_caller',
    'is_scheduler_service_call',
    '_coerce_actor',
    '_assert_actor_authorized',
    '_is_authorized_service_actor',
    '_current_caller_plugin_id',
)
