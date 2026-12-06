"""Resource pool consistency contract tests.

Strict requirements (user choices in design):
  - UserResourcePool.total_gpu_hours_per_month nullable (null = unlimited)
  - NO ``reset_day_of_month`` field on UserResourcePool (user chose "no auto reset")
  - Project.budget_source_user_id present (immutability enforced at service
    layer; here we just assert the field exists)
  - Project.agent_auto_approve_threshold_gpu_hours nullable (null = always approval)
"""
from __future__ import annotations

from typing import Dict

import pytest

from training_core_manifest_utils import effective_manifest


@pytest.fixture(scope='module')
def models_by_name() -> Dict[str, dict]:
    manifest = effective_manifest()
    return {m['name']: m for m in manifest.get('database_models') or []}


def test_user_pool_present(models_by_name):
    assert 'UserResourcePool' in models_by_name


def test_user_pool_user_id_unique(models_by_name):
    fields = models_by_name['UserResourcePool']['fields']
    assert fields['user_id'].get('unique') is True, (
        '每用户最多一行（OneToOne 语义）'
    )


def test_user_pool_nullable_total_means_unlimited(models_by_name):
    fields = models_by_name['UserResourcePool']['fields']
    assert 'total_gpu_hours_per_month' in fields
    f = fields['total_gpu_hours_per_month']
    assert f.get('null') is True, (
        '运营参数 §14.2: 默认无上限，total_gpu_hours_per_month 必须 nullable'
    )


def test_user_pool_has_no_auto_reset_field(models_by_name):
    """User chose NO automatic reset; admin manually adjusts.

    The deprecated `reset_day_of_month` field MUST NOT be present.
    """
    fields = models_by_name['UserResourcePool']['fields']
    assert 'reset_day_of_month' not in fields, (
        '用户已选 §14.8 不自动重置；不应有 reset_day_of_month 字段'
    )


def test_user_pool_tracks_used_and_reserved(models_by_name):
    fields = models_by_name['UserResourcePool']['fields']
    assert 'used_this_cycle' in fields
    assert 'reserved_this_cycle' in fields
    # last_reset_at retained as a manual-adjust audit timestamp.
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
    fields = models_by_name['Project']['fields']
    assert 'budget_source_user_id' in fields, (
        '项目预算源用户必须显式记录；服务层强制不可变（IMMUTABLE）'
    )
    # Document constraint at the source-of-truth level too.
    from backend.models import PROJECT_IMMUTABLE_FIELDS
    assert 'budget_source_user_id' in PROJECT_IMMUTABLE_FIELDS


def test_project_pool_fields_present(models_by_name):
    fields = models_by_name['Project']['fields']
    for fname in (
        'pool_total_gpu_hours',
        'pool_used_gpu_hours',
        'pool_reserved_gpu_hours',
    ):
        assert fname in fields, f'缺少项目池字段: {fname}'


def test_project_agent_threshold_nullable(models_by_name):
    """Null threshold means full-approval."""
    fields = models_by_name['Project']['fields']
    assert 'agent_auto_approve_threshold_gpu_hours' in fields
    f = fields['agent_auto_approve_threshold_gpu_hours']
    assert f.get('null') is True, (
        '阈值为 null 表示 Agent 全部走审批；必须 nullable'
    )


def test_project_archived_flag_present(models_by_name):
    fields = models_by_name['Project']['fields']
    assert 'archived' in fields
    assert fields['archived'].get('default') is False


def test_project_member_role_and_uniqueness(models_by_name):
    from backend.models import ProjectRole

    fields = models_by_name['ProjectMember']['fields']
    assert 'role' in fields
    assert fields['role'].get('default') in ProjectRole.ALL
    # unique (project, user)
    ut = models_by_name['ProjectMember'].get('unique_together') or []
    flat = [tuple(entry) for entry in ut]
    assert ('project_id', 'user_id') in flat


# Manifest declares the user-facing project admin permission so service
# layer can gate pool updates.
def test_project_admin_permission_declared():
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
