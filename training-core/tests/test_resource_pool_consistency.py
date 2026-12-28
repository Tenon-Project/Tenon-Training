"""资源池一致性契约测试。

设计阶段确认的严格约束：
  - UserResourcePool.total_gpu_hours_per_month 可为空（null = 无上限）
  - UserResourcePool 不得存在 ``reset_day_of_month`` 字段（用户选择"不自动重置"）
  - Project.budget_source_user_id 必须存在（不可变性在服务层强制，此处只断言字段存在）
  - Project.agent_auto_approve_threshold_gpu_hours 可为空（null = 一律审批）
"""
from __future__ import annotations

from typing import Dict

import pytest

from training_core_manifest_utils import effective_manifest


@pytest.fixture(scope='module')
def models_by_name() -> Dict[str, dict]:
    """按名称索引插件 manifest 声明的数据库模型。

    Args:
        无（模块级 fixture，作用于整个测试模块）。

    Returns:
        模型名到 manifest 模型定义字典的映射。
    """
    manifest = effective_manifest()
    return {m['name']: m for m in manifest.get('database_models') or []}


def test_user_pool_present(models_by_name):
    """验证 manifest 声明了 UserResourcePool 模型。"""
    assert 'UserResourcePool' in models_by_name


def test_user_pool_user_id_unique(models_by_name):
    """验证 user_id 唯一约束（OneToOne 语义，每用户最多一行资源池）。"""
    fields = models_by_name['UserResourcePool']['fields']
    assert fields['user_id'].get('unique') is True, (
        '每用户最多一行（OneToOne 语义）'
    )


def test_user_pool_nullable_total_means_unlimited(models_by_name):
    """验证月度 GPU 小时上限字段可为空，表示无上限。"""
    fields = models_by_name['UserResourcePool']['fields']
    assert 'total_gpu_hours_per_month' in fields
    f = fields['total_gpu_hours_per_month']
    assert f.get('null') is True, (
        '运营参数 §14.2: 默认无上限，total_gpu_hours_per_month 必须 nullable'
    )


def test_user_pool_has_no_auto_reset_field(models_by_name):
    """验证用户已选择不自动重置；已废弃的 reset_day_of_month 字段不得存在，由管理员手动调整。"""
    fields = models_by_name['UserResourcePool']['fields']
    assert 'reset_day_of_month' not in fields, (
        '用户已选 §14.8 不自动重置；不应有 reset_day_of_month 字段'
    )


def test_user_pool_tracks_used_and_reserved(models_by_name):
    """验证用户池声明本周期已用/预留字段，last_reset_at 保留为手动调整的审计时间戳。"""
    fields = models_by_name['UserResourcePool']['fields']
    assert 'used_this_cycle' in fields
    assert 'reserved_this_cycle' in fields
    # last_reset_at 保留为手动调整的审计时间戳。
    assert 'last_reset_at' in fields
    assert fields['last_reset_at'].get('null') is True


def test_user_pool_declares_resource_limit_fields(models_by_name):
    """用户池必须能表达 CPU、内存、存储与 runner 预设限制。"""
    fields = models_by_name['UserResourcePool']['fields']
    assert fields['cpu_cores_limit'].get('type') == 'int'
    assert fields['cpu_cores_limit'].get('null') is True
    assert fields['cpu_model'].get('type') == 'str'
    assert fields['memory_gb_limit'].get('type') == 'decimal'
    assert fields['memory_gb_limit'].get('null') is True
    assert fields['storage_gb_limit'].get('type') == 'decimal'
    assert fields['storage_gb_limit'].get('null') is True
    assert fields['runner_kind_limit'].get('type') == 'str'


def test_project_budget_source_user_id_field_exists(models_by_name):
    """验证项目预算源用户字段存在，且被服务层声明为不可变字段。"""
    fields = models_by_name['Project']['fields']
    assert 'budget_source_user_id' in fields, (
        '项目预算源用户必须显式记录；服务层强制不可变（IMMUTABLE）'
    )
    # 在权威来源层面也确认该约束。
    from backend.models import PROJECT_IMMUTABLE_FIELDS
    assert 'budget_source_user_id' in PROJECT_IMMUTABLE_FIELDS


def test_project_pool_fields_present(models_by_name):
    """验证项目池声明了总量/已用/预留三个 GPU 小时字段。"""
    fields = models_by_name['Project']['fields']
    for fname in (
        'pool_total_gpu_hours',
        'pool_used_gpu_hours',
        'pool_reserved_gpu_hours',
    ):
        assert fname in fields, f'缺少项目池字段: {fname}'


def test_project_agent_threshold_nullable(models_by_name):
    """验证 Agent 自动审批阈值字段可为空，null 表示全部走审批。"""
    fields = models_by_name['Project']['fields']
    assert 'agent_auto_approve_threshold_gpu_hours' in fields
    f = fields['agent_auto_approve_threshold_gpu_hours']
    assert f.get('null') is True, (
        '阈值为 null 表示 Agent 全部走审批；必须 nullable'
    )


def test_project_archived_flag_present(models_by_name):
    """验证项目声明 archived 归档标记字段且默认为 False。"""
    fields = models_by_name['Project']['fields']
    assert 'archived' in fields
    assert fields['archived'].get('default') is False


def test_project_member_role_and_uniqueness(models_by_name):
    """验证项目成员声明 role 字段（默认值合法）且 (project, user) 联合唯一。"""
    from backend.models import ProjectRole

    fields = models_by_name['ProjectMember']['fields']
    assert 'role' in fields
    assert fields['role'].get('default') in ProjectRole.ALL
    # (project, user) 联合唯一
    ut = models_by_name['ProjectMember'].get('unique_together') or []
    flat = [tuple(entry) for entry in ut]
    assert ('project_id', 'user_id') in flat


# manifest 声明面向用户的项目管理权限，服务层据此门控资源池更新。
def test_project_admin_permission_declared():
    """验证 manifest 声明了 project.admin 权限项。"""
    manifest = effective_manifest()
    declared = {item['permission'] for item in (manifest.get('permission_items') or [])}
    assert 'project.admin' in declared


# GPU 小时字段必须是 decimal 类型
#
# 防回归：这些字段只能声明为 `decimal`，不能是 `str`/`char`。存成字符串后
# `pool_remaining_gpu_hours__gte='9.5'` 会退化为字典序比较（于是 `'10.0' < '9.5'`），
# 调度器据此会挑错任务。类型映射见 apps/plugin/core/database.py 的 FIELD_TYPES['decimal']。

GPU_HOUR_DECIMAL_FIELDS = {
    'UserResourcePool': (
        'total_gpu_hours_per_month',
        'used_this_cycle',
        'reserved_this_cycle',
    ),
    'Project': (
        'pool_total_gpu_hours',
        'pool_used_gpu_hours',
        'pool_reserved_gpu_hours',
        'agent_auto_approve_threshold_gpu_hours',
    ),
    'TrainingJob': (
        'estimated_gpu_hours',
        'reserved_gpu_hours',
        'actual_gpu_hours',
    ),
    'TrainingJobMetric': (
        'value',
    ),
}


@pytest.mark.parametrize(
    'model_name,field_name',
    [
        (model, field)
        for model, fields in GPU_HOUR_DECIMAL_FIELDS.items()
        for field in fields
    ],
)
def test_gpu_hour_fields_use_decimal_not_string(models_by_name, model_name, field_name):
    """验证各模型 GPU 小时字段声明为 decimal 类型且精度满足要求，防止字符串存储引发字典序比较。"""
    fields = models_by_name[model_name]['fields']
    assert field_name in fields, f'{model_name}.{field_name} missing'
    field = fields[field_name]
    assert field.get('type') == 'decimal', (
        f'{model_name}.{field_name} must be `decimal` for correct numeric '
        f'__gte/__lte/order_by semantics; got {field.get("type")!r}. '
        f'String storage causes lexicographic comparison '
        f'(e.g. "10.0" < "9.5"), which breaks scheduler ordering.'
    )
    assert int(field.get('max_digits', 0)) >= 18, (
        f'{model_name}.{field_name} max_digits must be >= 18 for GPU-hour precision'
    )
    assert int(field.get('decimal_places', 0)) >= 6, (
        f'{model_name}.{field_name} decimal_places must be >= 6 for GPU-hour precision'
    )
