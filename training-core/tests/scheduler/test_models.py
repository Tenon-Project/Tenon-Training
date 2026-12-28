"""模型形状测试——防止后续字段变动悄悄破坏调度器实现或 MIG/gang 能力。

调度器子包 2026-12 并入 training-core：模型按宿主动态注册表登记在
``training-core`` 名下，app label 为 ``training_core``。
"""
from __future__ import annotations

import pytest

from src.apps.plugin.core.database import PluginModelRegistry


def _model(name: str):
    """按名称取回已注册模型，未登记时断言失败。"""
    model = PluginModelRegistry.get('training-core', name)
    assert model is not None, f'{name} 未在 training-core 注册表登记'
    return model


def test_models_use_correct_app_label():
    """每个调度器模型都属于合并后的 ``training_core`` app label，跨插件代码只用这一个规范标签。"""
    for model_name in (
        'GpuDevice', 'GpuAllocation', 'QueueEntry', 'GangSet',
        'JobAllocationGuard',
    ):
        model = _model(model_name)
        assert model._meta.app_label == 'training_core', (
            f'{model_name} has app_label {model._meta.app_label!r}'
        )


def test_models_use_namespaced_db_tables():
    """所有表都在 ``plugin_training_core_`` 前缀下，保持动态注册表中的插件命名空间。"""
    expected = {
        'GpuDevice': 'plugin_training_core_gpu_device',
        'GpuAllocation': 'plugin_training_core_gpu_allocation',
        'QueueEntry': 'plugin_training_core_queue_entry',
        'GangSet': 'plugin_training_core_gang_set',
        'JobAllocationGuard': 'plugin_training_core_job_allocation_guard',
    }
    for model_name, table in expected.items():
        assert _model(model_name)._meta.db_table == table


def test_gpu_device_mig_parent_self_reference():
    """``mig_parent_id`` 必须自引用 GpuDevice，清单依赖父到子遍历来枚举切片。"""
    GpuDevice = _model('GpuDevice')
    field = GpuDevice._meta.get_field('mig_parent_id')
    assert field.remote_field.model is GpuDevice
    assert field.null is True


def test_gang_set_secret_field_stores_redacted_value():
    """真实会合密钥存于 Redis；DB 列默认必须是字面量 ``[REDACTED]`` 哨兵值。"""
    GangSet = _model('GangSet')
    field = GangSet._meta.get_field('rendezvous_secret_redacted')
    assert field.default == '[REDACTED]'
    assert field.max_length == 32


def test_gpu_allocation_job_id_is_bare_uuid_field():
    """跨表隔离：调度器模型不得对 TrainingJob 建外键，job_id 是裸 UUIDField。"""
    GpuAllocation = _model('GpuAllocation')
    field = GpuAllocation._meta.get_field('job_id')
    assert field.get_internal_type() == 'UUIDField'
    assert field.remote_field is None


def test_queue_entry_job_id_is_bare_uuid_field():
    """队列条目的 job_id 是唯一的裸 UUID 字段。"""
    QueueEntry = _model('QueueEntry')
    field = QueueEntry._meta.get_field('job_id')
    assert field.get_internal_type() == 'UUIDField'
    assert field.remote_field is None
    assert field.unique is True


def test_job_allocation_guard_has_unique_job_and_idempotency_identity():
    """分配守卫对 job_id 与幂等键都施加唯一约束，且版本号默认为 1。"""
    JobAllocationGuard = _model('JobAllocationGuard')
    job_field = JobAllocationGuard._meta.get_field('job_id')
    key_field = JobAllocationGuard._meta.get_field('idempotency_key')
    assert job_field.get_internal_type() == 'UUIDField'
    assert job_field.remote_field is None
    assert job_field.unique is True
    assert key_field.unique is True
    assert JobAllocationGuard._meta.get_field('version').default == 1


def test_gang_set_root_job_id_is_bare_uuid_field():
    """Gang 集合的 root_job_id 是裸 UUID 字段，不建外键。"""
    GangSet = _model('GangSet')
    field = GangSet._meta.get_field('root_job_id')
    assert field.get_internal_type() == 'UUIDField'
    assert field.remote_field is None


def test_queue_entry_dispatch_index_present():
    """调度热路径为 ``WHERE state=? ORDER BY priority DESC, submitted_at``，复合索引必须存在。"""
    QueueEntry = _model('QueueEntry')
    index_names = {idx.name for idx in QueueEntry._meta.indexes}
    assert 'tc_queue_dispatch_idx' in index_names


def test_dynamic_queue_entry_model_matches_runtime_projection_fields():
    """动态 QueueEntry 模型必须包含调度服务读写的队列投影字段。"""
    fields = {field.name for field in _model('QueueEntry')._meta.fields}
    assert 'state_changed_at' in fields
    assert 'workload_kind' not in fields


def test_gpu_allocation_partial_unique_constraint_present():
    """部分唯一约束是防重复分配的基础守卫，此处只验模型层存在性，SQL 强制由 test_allocation_uniqueness 覆盖。"""
    GpuAllocation = _model('GpuAllocation')
    constraint_names = {c.name for c in GpuAllocation._meta.constraints}
    assert 'tc_alloc_uniq_active_per_slice' in constraint_names


@pytest.mark.django_db
def test_gpu_device_defaults_to_online_state():
    """新发现的设备默认为 online，offline/drain 需要显式状态迁移。"""
    GpuDevice = _model('GpuDevice')
    device = GpuDevice.objects.create(
        node_uuid='nd', accelerator_id='gpu-0', vendor='nvidia',
        model='H100', total_memory_bytes=80 * 1024**3,
    )
    assert device.state == 'online'
    assert device.mig_enabled is False
    assert device.mig_parent_id is None
