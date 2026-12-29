"""调度器域 Agent 工具适配器。

只读工具（队列快照 / GPU 资源池 / 节点 GPU 库存）与审批门控的管理写操作
（重新入队 / 取消队列条目 / 调整优先级）都在 core 进程内直调调度器服务函数。

信任边界：
- 工具级授权由宿主 Agent 工具门完成（只读要求 ``plugin.training-core.training.scheduler.read``，
  写操作要求调度管理员权限且必须经过审批）；
- 数据面授权由调度器自带逻辑执行：队列按项目成员关系过滤、库存按可见节点
  裁剪、管理写操作要求管理员权限。这里仅在进程内补齐调度器本地权限码，
  与 HTTP facade 的前缀→本地码投影是同一策略。
"""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
from collections.abc import Mapping
from typing import Protocol

from src.plugin_sdk import Log
from src.plugin_sdk.runtime import get_context

from ...dtos import OBSERVER_INTERNAL_IDENTITY
from ...scheduler.guard_execution import QUEUE_GUARD_ACTIONS, QueueGuardExecution, read_queue_guard_result
from ...uuid_identifiers import canonical_uuid_text
from ..operations import SCHEDULER_ADMIN_PERMISSION

READ_PERMISSION = 'training.scheduler.read'
ADMIN_PERMISSION = 'training.scheduler.admin'

class SchedulerPermissionChecker(Protocol):
    """调度器管理写操作所需的宿主权限校验能力。"""

    def host_check_user_permission(self, user_id: int, permission_code: str) -> bool:
        """校验宿主侧用户是否持有指定权限码。"""
        ...


def _jsonable(value: object) -> object:
    """把 DTO / 容器递归转换为宿主 Agent 可序列化的纯 JSON 结构。

    Args:
        value: 任意 DTO、映射、序列或标量。

    Returns:
        仅含 ``None``/bool/int/float/str/dict/list 的等价结构；无法识别的对象退化为 ``str``。
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if is_dataclass(value) and not isinstance(value, type):
        return _jsonable(asdict(value))
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(item) for item in value]
    return str(value)


def _scheduler_actor(actor_context: object, *, permission: str) -> dict[str, object]:
    """把 Agent actor_context 收敛为调度器可接受的受信 actor。

    Args:
        actor_context: 宿主透传的冻结上下文，允许是非映射对象。
        permission: 写入 actor 权限集合的本地权限码。

    Returns:
        含 ``user_id``/``is_superuser``/``permissions`` 的 actor 字典。

    Raises:
        PermissionError: ``user_id`` 非正整数或 ``is_superuser`` 非布尔值。
    """
    source = actor_context if isinstance(actor_context, Mapping) else {}
    user_id = source.get('user_id')
    if type(user_id) is not int or user_id <= 0:
        raise PermissionError('agent actor_context user_id 无效')
    is_superuser = source.get('is_superuser', False)
    if type(is_superuser) is not bool:
        raise PermissionError('agent actor_context is_superuser 无效')
    actor: dict[str, object] = {
        'user_id': user_id,
        'is_superuser': is_superuser,
        'permissions': (permission,),
        'service_caller_plugin_id': OBSERVER_INTERNAL_IDENTITY,
    }
    username = source.get('username')
    if isinstance(username, str) and username:
        actor['username'] = username
    return actor


def _require_scheduler_admin(
    plugin: SchedulerPermissionChecker, actor_context: object,
) -> dict[str, object] | None:
    """调度管理写操作的请求人与重放者都必须真实持有调度管理员权限。

    宿主 Agent 工具门会按 ``required_permission`` 在请求时拦截；这里在请求与
    guard 重放两处再做一次纵深校验，避免只有审批、没有管理员身份的执行。
    校验通过返回 None，否则返回错误结构。

    Args:
        plugin: 提供宿主权限校验能力的插件实例。
        actor_context: 宿主透传的冻结上下文。

    Returns:
        校验通过返回 ``None``；否则返回含 ``error`` 码的失败结构。
    """
    source = actor_context if isinstance(actor_context, Mapping) else {}
    user_id = source.get('user_id')
    if type(user_id) is not int or user_id <= 0:
        return {'success': False, 'error': 'invalid_actor_context'}
    try:
        granted = plugin.host_check_user_permission(user_id, SCHEDULER_ADMIN_PERMISSION)
    except Exception as exc:
        Log.warning(f'[training-core/agent-optimizer] 调度管理员校验失败: {exc}')
        return {'success': False, 'error': 'scheduler_admin_check_failed'}
    if granted is not True:
        return {'success': False, 'error': 'scheduler_admin_required'}
    return None


def execute_scheduler_read(
    operation_id: str,
    args: dict[str, object],
    actor_context: object,
) -> dict[str, object]:
    """执行调度器域只读工具。

    Args:
        operation_id: 只读操作 ID，如 ``training.list_queue``。
        args: 来自 Agent 工具调用的参数。
        actor_context: 宿主透传的冻结上下文。

    Returns:
        ``{'success': True, ...}`` 的结果结构，或含 ``error`` 码的失败结构。
    """
    try:
        actor = _scheduler_actor(actor_context, permission=READ_PERMISSION)
        if operation_id == 'training.list_queue':
            from ...scheduler.services.plugin_apis_v3 import api_queue_detailed_snapshot

            return {
                'success': True,
                'queue': _jsonable(api_queue_detailed_snapshot(actor)),
            }
        if operation_id == 'training.list_gpu_pools':
            from ...scheduler.services.plugin_apis_v3 import api_resource_pool_list

            return {
                'success': True,
                'gpu_pools': _jsonable(api_resource_pool_list(actor)),
            }
        if operation_id == 'training.get_gpu_inventory':
            from ...scheduler.services.plugin_apis_v3 import api_gpu_inventory

            return {
                'success': True,
                'gpu_inventory': _jsonable(api_gpu_inventory(actor)),
            }
        return {'success': False, 'error': f'unknown scheduler read operation: {operation_id}'}
    except Exception as exc:
        Log.warning(f'[training-core/agent-optimizer] {operation_id} failed: {exc}')
        return {'success': False, 'error': 'scheduler_error', 'detail': str(exc)[:300]}


def execute_approved_scheduler_operation(
    plugin: SchedulerPermissionChecker,
    operation: str,
    args: dict[str, object],
    actor_context: object,
    *,
    execution: QueueGuardExecution | None = None,
) -> dict[str, object]:
    """审批通过后重放调度器管理写操作（重放前再次校验管理员身份）。

    Args:
        plugin: 提供宿主权限校验能力的插件实例。
        operation: 已审批的管理操作 ID，须落在 ``QUEUE_GUARD_ACTIONS`` 中。
        args: 工具调用参数，``job_id`` 必填。
        actor_context: 宿主透传的冻结上下文。
        execution: guard 执行记录，用于幂等复用已有结果。

    Returns:
        含 ``success`` 与操作结果的结构；缺 ``job_id``、操作未知、
        优先级越界或管理员校验失败时返回对应 ``error`` 码。
    """
    job_id = canonical_uuid_text(str(args.get('job_id') or ''))
    if not job_id:
        return {'success': False, 'error': 'missing_job_id'}
    action = QUEUE_GUARD_ACTIONS.get(operation)
    if action is None:
        return {'success': False, 'error': f'unknown approved operation: {operation}'}
    if execution is not None:
        result = read_queue_guard_result(get_context().data, execution, action=action, job_id=job_id)
        if result is not None:
            return {'success': True, 'operation': operation, 'result': result}
    denied = _require_scheduler_admin(plugin, actor_context)
    if denied is not None:
        return denied
    actor = _scheduler_actor(actor_context, permission=ADMIN_PERMISSION)
    actor['is_superuser'] = False
    from ...scheduler.services.plugin_apis_v3 import (
        api_queue_adjust_priority,
        api_queue_cancel,
        api_queue_requeue,
    )

    kwargs = {"execution": execution} if execution is not None else {}
    if operation == 'training.requeue_job':
        result = api_queue_requeue(actor, job_id=job_id, **kwargs)
    elif operation == 'training.cancel_job':
        result = api_queue_cancel(actor, job_id=job_id, **kwargs)
    else:
        priority = args.get('priority')
        if type(priority) is not int or not -1000 <= priority <= 1000:
            return {'success': False, 'error': 'invalid_priority'}
        result = api_queue_adjust_priority(actor, job_id=job_id, priority=priority, **kwargs)
    return {'success': True, 'operation': operation, 'result': _jsonable(result)}


__all__ = (
    'ADMIN_PERMISSION',
    'READ_PERMISSION',
    'execute_approved_scheduler_operation',
    'execute_scheduler_read',
)
