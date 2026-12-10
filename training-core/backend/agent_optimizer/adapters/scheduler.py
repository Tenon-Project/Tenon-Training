"""调度器域 Agent 工具适配器。

只读工具（队列快照 / GPU 资源池 / 节点 GPU 库存）与审批门控的管理写操作
（重新入队 / 取消队列条目 / 调整优先级）都在 core 进程内直调调度器服务函数。

信任边界：
- 工具级授权由宿主 Agent 工具门完成（只读要求 ``plugin.training-core.training.scheduler.read``，
  写操作要求 ``training.agent.iterate`` 且必须经人工审批）；
- 数据面授权由调度器自带逻辑执行：队列按项目成员关系过滤、库存按可见节点
  裁剪、管理写操作要求管理员权限。这里仅在进程内补齐调度器本地权限码，
  与 HTTP facade 的前缀→本地码投影是同一策略。
"""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
from typing import Any, Mapping

from src.plugin_sdk import Log

from ...dtos import OBSERVER_INTERNAL_IDENTITY

READ_PERMISSION = 'training.scheduler.read'
ADMIN_PERMISSION = 'training.scheduler.admin'


def _jsonable(value: Any) -> Any:
    """把 DTO / 容器转换为宿主 Agent 可序列化的纯 JSON 结构。"""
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
    """把 Agent actor_context 收敛为调度器可接受的受信 actor。"""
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


def execute_scheduler_read(operation_id: str, args: dict, actor_context: object) -> dict:
    """执行调度器域只读工具。"""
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
    operation: str,
    args: dict,
    actor_context: object,
) -> dict:
    """审批通过后重放调度器管理写操作。"""
    actor = _scheduler_actor(actor_context, permission=ADMIN_PERMISSION)
    from ...scheduler.services.plugin_apis_v3 import (
        api_queue_adjust_priority,
        api_queue_cancel,
        api_queue_requeue,
    )

    job_id = str(args.get('job_id') or '')
    if not job_id:
        return {'success': False, 'error': 'missing_job_id'}
    if operation == 'training.requeue_job':
        result = api_queue_requeue(actor, job_id=job_id)
    elif operation == 'training.cancel_job':
        result = api_queue_cancel(actor, job_id=job_id)
    elif operation == 'training.adjust_job_priority':
        priority = args.get('priority')
        if type(priority) is not int or not -1000 <= priority <= 1000:
            return {'success': False, 'error': 'invalid_priority'}
        result = api_queue_adjust_priority(actor, job_id=job_id, priority=priority)
    else:
        return {'success': False, 'error': f'unknown approved operation: {operation}'}
    return {'success': True, 'operation': operation, 'result': _jsonable(result)}


__all__ = (
    'ADMIN_PERMISSION',
    'READ_PERMISSION',
    'execute_approved_scheduler_operation',
    'execute_scheduler_read',
)
