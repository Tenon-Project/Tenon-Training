"""Project、ProjectMember 与资源池调整服务。

资源池调整采用 fail-closed 策略：管理员不能把项目或用户额度降低到
``used + reserved`` 以下，以免破坏在飞任务的预算结算一致性。历史数据中
已经存在的 ``over_committed`` 仍由结算与修复流程清理。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Iterable, Optional

from src.plugin_sdk import Log

from ..dtos import ActorContext
from ..exceptions import (
    IDORError,
    ValidationError,
)
from . import _common as _C
from . import project_operations as _operations


def _require_actor(actor: ActorContext) -> None:
    """校验操作者为已认证的具名用户，匿名或缺失时抛 IDOR。"""
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权操作')


# 用户资源池管理：审计与告警辅助
# 阈值：剩余额度低于总额度的此比例时标记「即将耗尽」（near_exhausted）。
_NEAR_EXHAUST_RATIO = Decimal('0.1')
_USER_POOL_UNCHANGED = object()
_USER_POOL_RUNNER_KINDS = frozenset({'', 'docker', 'venv'})


def _normalize_optional_decimal_limit(value: Optional[Decimal] | object, field_name: str) -> Optional[Decimal] | object:
    """规范化用户资源池的可选十进制限制。"""
    if value is _USER_POOL_UNCHANGED:
        return value
    if value is None:
        return None
    result = _C.to_decimal(value)
    if result < 0:
        raise ValidationError(f'{field_name} 不能为负')
    return result


def _normalize_optional_int_limit(value: Optional[int] | object, field_name: str) -> Optional[int] | object:
    """规范化用户资源池的可选整数限制。"""
    if value is _USER_POOL_UNCHANGED:
        return value
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f'{field_name} 必须是整数或 null')
    if value < 0:
        raise ValidationError(f'{field_name} 不能为负')
    return value


def _normalize_optional_text_limit(
    value: Optional[str] | object,
    field_name: str,
    *,
    max_length: int,
) -> str | object:
    """规范化用户资源池的可选文本限制。"""
    if value is _USER_POOL_UNCHANGED:
        return value
    if value is None:
        return ''
    if not isinstance(value, str):
        raise ValidationError(f'{field_name} 必须是字符串或 null')
    result = value.strip()
    if len(result) > max_length:
        raise ValidationError(f'{field_name} 长度不能超过 {max_length}')
    return result


def _serialize_user_pool_limits(row: object) -> dict[str, object]:
    """序列化用户资源池中非 GPU 小时类资源限制。"""
    cpu_cores_limit = row.cpu_cores_limit
    memory_gb_limit = row.memory_gb_limit
    storage_gb_limit = row.storage_gb_limit
    return {
        'cpu_cores_limit': int(cpu_cores_limit) if cpu_cores_limit is not None else None,
        'cpu_model': str(row.cpu_model or ''),
        'memory_gb_limit': (
            str(_C.to_decimal(memory_gb_limit)) if memory_gb_limit is not None else None
        ),
        'storage_gb_limit': (
            str(_C.to_decimal(storage_gb_limit)) if storage_gb_limit is not None else None
        ),
        'runner_kind_limit': str(row.runner_kind_limit or ''),
        'gpu_cards_limit': row.gpu_cards_limit,
        'runtime_instances_limit': row.runtime_instances_limit,
        'training_concurrency_limit': row.training_concurrency_limit,
        'workspace_concurrency_limit': row.workspace_concurrency_limit,
        'gpu_quotas': list(row.gpu_quotas_json),
        'runtime_instance_quotas': list(row.runtime_instance_quotas_json),
        'storage_quotas': list(row.storage_quotas_json),
    }


def _empty_user_pool_limits() -> dict[str, object]:
    """返回未建池用户的资源限制默认值。"""
    return {
        'cpu_cores_limit': None,
        'cpu_model': '',
        'memory_gb_limit': None,
        'storage_gb_limit': None,
        'runner_kind_limit': '',
        'gpu_cards_limit': None,
        'runtime_instances_limit': None,
        'training_concurrency_limit': None,
        'workspace_concurrency_limit': None,
        'gpu_quotas': [],
        'runtime_instance_quotas': [],
        'storage_quotas': [],
    }


def _constraint_decimal(source: dict[str, object], keys: tuple[str, ...]) -> Optional[Decimal]:
    """从提交约束中读取可选十进制资源请求。"""
    for key in keys:
        if key not in source or source[key] in (None, ''):
            continue
        try:
            return Decimal(str(source[key]))
        except (InvalidOperation, ValueError) as exc:
            raise ValidationError(f'node_constraint.{key} 必须是数字') from exc
    return None


def _constraint_text(source: dict[str, object], keys: tuple[str, ...]) -> str:
    """从提交约束中读取可选文本资源请求。"""
    for key in keys:
        if key in source and source[key] not in (None, ''):
            return str(source[key]).strip()
    return ''


def enforce_user_pool_resource_limits(
    user_pool: object,
    *,
    node_constraint: dict[str, object],
    runner_kind: str,
) -> None:
    """按用户资源池预设限制校验提交规格。

    当前任务规格已支持 runner 类型与开放式 ``node_constraint``。CPU、内存、
    存储和处理器型号在提交方显式传入相应约束时即时校验；未传约束时不做
    推断，避免把 GPU 显存等字段误当成系统资源限制。
    """
    runner_limit = str(user_pool.runner_kind_limit or '').strip().lower()
    current_runner = str(runner_kind or 'docker').strip().lower()
    if runner_limit and current_runner and current_runner != runner_limit:
        raise ValidationError(f'用户资源池仅允许 runner={runner_limit}，当前为 {current_runner}')

    cpu_limit = user_pool.cpu_cores_limit
    compute = node_constraint.get('compute')
    constraints = dict(node_constraint)
    if type(compute) is dict:
        constraints.update(compute)
    requested_cpu = _constraint_decimal(constraints, ('cpu_cores', 'min_cpu_cores', 'cores', 'cpu_count'))
    if cpu_limit is not None and requested_cpu is not None and requested_cpu > Decimal(str(cpu_limit)):
        raise ValidationError(f'CPU 核数请求 {requested_cpu} 超出用户资源池限制 {cpu_limit}')

    memory_limit = user_pool.memory_gb_limit
    requested_memory = _constraint_decimal(constraints, ('memory_gib', 'memory_gb', 'min_memory_gb', 'ram_gb', 'min_ram_gb'))
    if memory_limit is not None and requested_memory is not None and requested_memory > _C.to_decimal(memory_limit):
        raise ValidationError(f'内存请求 {requested_memory} GB 超出用户资源池限制 {_C.to_decimal(memory_limit)} GB')

    storage_limit = user_pool.storage_gb_limit
    requested_storage = _constraint_decimal(node_constraint, ('storage_gb', 'min_storage_gb', 'disk_gb', 'min_disk_gb'))
    if storage_limit is not None and requested_storage is not None and requested_storage > _C.to_decimal(storage_limit):
        raise ValidationError(f'存储请求 {requested_storage} GB 超出用户资源池限制 {_C.to_decimal(storage_limit)} GB')

    cpu_model_limit = str(user_pool.cpu_model or '').strip().lower()
    requested_cpu_model = _constraint_text(constraints, ('cpu_model', 'processor_model')).lower()
    from ..cpu_identity import cpu_pool_constraints_match
    if not cpu_pool_constraints_match(cpu_model_limit, requested_cpu_model, constraints.get("cpu_architecture")):
        raise ValidationError(f'处理器型号请求 {requested_cpu_model} 不符合用户资源池限制 {cpu_model_limit}')


def _emit_pool_audit(action: str, actor: ActorContext, content: str) -> None:
    """写入已注册的项目或用户资源池审计动作。

    项目资源池和额度属于 TrainingProjects，用户池重置属于 TrainingPools。
    这些调用在业务提交之后：旁路写入失败须记录完整异常，不伪造审计、
    也不能向调用方误报已提交的业务操作失败。
    """
    from .. import _require_plugin

    module = {
        'training.project.resource_pool.update': 'TrainingProjects',
        'training.project.pool.update': 'TrainingProjects',
        'training.user_pool.cycle_reset': 'TrainingPools',
    }[action]
    try:
        _require_plugin().write_audit(int(actor.user_id), action, module, content)
    except Exception as exc:
        Log.exception(f'[training-core] 写入资源池审计失败 action={action} module={module}: {exc}')


def _username_for_user_id(user_id: int) -> str:
    """返回用户展示名；无效或不可见用户返回空串。"""
    return _C.user_display_name(user_id)


def _username_map(user_ids: Iterable[int]) -> dict[int, str]:
    """批量解析用户 ID 到展示名的映射（去重、升序）。"""
    result: dict[int, str] = {}
    for user_id in sorted({int(uid) for uid in user_ids if uid is not None}):
        result[user_id] = _username_for_user_id(user_id)
    return result


def _pool_quota_status(total: Optional[Decimal], used: Decimal, reserved: Decimal) -> dict:
    """计算用户池额度状态标志。

    返回:
      - remaining: Decimal|None（None=无限额度）
      - over_quota: bool — 已超额（used+reserved > total）
      - near_exhausted: bool — 剩余 < 10% total 且未超额
      - usage_ratio: str — (used+reserved)/total，无限额度为 '0'
    """
    committed = _C.to_decimal(used) + _C.to_decimal(reserved)
    if total is None:
        return {
            'remaining': None,
            'over_quota': False,
            'near_exhausted': False,
            'usage_ratio': '0',
        }
    total_d = _C.to_decimal(total)
    remaining = total_d - committed
    over_quota = remaining < 0
    usage_ratio = (committed / total_d) if total_d > 0 else Decimal('1')
    near_exhausted = (not over_quota) and remaining < (total_d * _NEAR_EXHAUST_RATIO)
    return {
        'remaining': remaining,
        'over_quota': over_quota,
        'near_exhausted': near_exhausted,
        'usage_ratio': f'{usage_ratio:.4f}',
    }


create_project = _operations.create_project


update_project_meta = _operations.update_project_meta


update_project_pool = _operations.update_project_pool


preview_project_pool_update = _operations.preview_project_pool_update


transfer_budget_source = _operations.transfer_budget_source


add_member = _operations.add_member


list_members = _operations.list_members


project_access_summary = _operations.project_access_summary


list_member_candidates = _operations.list_member_candidates


update_member_role = _operations.update_member_role


remove_member = _operations.remove_member


list_projects_for_user = _operations.list_projects_for_user
list_projects_page = _operations.list_projects_page
project_list_summaries = _operations.project_list_summaries


project_resource_pool_options = _operations.project_resource_pool_options
update_project_resource_pool = _operations.update_project_resource_pool
update_project_resource_settings = _operations.update_project_resource_settings


get_project_for_user = _operations.get_project_for_user


project_delete_preview = _operations.project_delete_preview
delete_project = _operations.delete_project


update_user_pool = _operations.update_user_pool
list_user_pools = _operations.list_user_pools
get_user_pool_status = _operations.get_user_pool_status
reset_user_pool_cycle = _operations.reset_user_pool_cycle
auto_reset_expired_user_pools = _operations.auto_reset_expired_user_pools
list_user_pool_reset_records = _operations.list_user_pool_reset_records


__all__ = (
    'create_project',
    'update_project_meta',
    'update_project_pool',
    'preview_project_pool_update',
    'add_member',
    'remove_member',
    'update_user_pool',
    'reset_user_pool_cycle',
    'auto_reset_expired_user_pools',
    'list_user_pools',
    'get_user_pool_status',
    'list_user_pool_reset_records',
    'list_projects_for_user',
    'list_projects_page',
    'project_list_summaries',
    'project_resource_pool_options',
    'update_project_resource_pool',
    'update_project_resource_settings',
    'get_project_for_user',
    'project_delete_preview',
    'delete_project',
)
