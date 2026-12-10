"""Model shape tests — guards against future field churn that would silently
break the scheduler implementation or MIG/gang features.

调度器子包 2026-12 并入 training-core：模型按宿主动态注册表登记在
``training-core`` 名下，app label 为 ``training_core``。
"""
from __future__ import annotations

import pytest

from src.apps.plugin.core.database import PluginModelRegistry


def _model(name: str):
    model = PluginModelRegistry.get('training-core', name)
    assert model is not None, f'{name} 未在 training-core 注册表登记'
    return model


def test_models_use_correct_app_label():
    """Every scheduler model belongs to the ``training_core`` Django app
    label (merged plugin identity), so cross-plugin code uses one canonical
    label."""
    for model_name in (
        'GpuDevice', 'GpuAllocation', 'QueueEntry', 'GangSet',
        'JobAllocationGuard',
    ):
        model = _model(model_name)
        assert model._meta.app_label == 'training_core', (
            f'{model_name} has app_label {model._meta.app_label!r}'
        )


def test_models_use_namespaced_db_tables():
    """All tables live under the ``plugin_training_core_`` prefix to
    keep plugin schemas namespaced in the dynamic model registry."""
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
    """``mig_parent_id`` must self-reference ``GpuDevice``; the inventory
    relies on walking parent → children to enumerate slices."""
    GpuDevice = _model('GpuDevice')
    field = GpuDevice._meta.get_field('mig_parent_id')
    assert field.remote_field.model is GpuDevice
    assert field.null is True


def test_gang_set_secret_field_stores_redacted_value():
    """The actual rendezvous secret lives in Redis; the DB column must default
    to the literal ``[REDACTED]`` sentinel so a leaked DB snapshot or audit
    row cannot expose it."""
    GangSet = _model('GangSet')
    field = GangSet._meta.get_field('rendezvous_secret_redacted')
    assert field.default == '[REDACTED]'
    assert field.max_length == 32


def test_gpu_allocation_job_id_is_bare_uuid_field():
    """Cross-table DB isolation: the scheduler models must NOT have a
    ForeignKey to ``TrainingJob``. ``job_id`` is a bare UUIDField."""
    GpuAllocation = _model('GpuAllocation')
    field = GpuAllocation._meta.get_field('job_id')
    assert field.get_internal_type() == 'UUIDField'
    assert field.remote_field is None


def test_queue_entry_job_id_is_bare_uuid_field():
    QueueEntry = _model('QueueEntry')
    field = QueueEntry._meta.get_field('job_id')
    assert field.get_internal_type() == 'UUIDField'
    assert field.remote_field is None
    assert field.unique is True


def test_job_allocation_guard_has_unique_job_and_idempotency_identity():
    JobAllocationGuard = _model('JobAllocationGuard')
    job_field = JobAllocationGuard._meta.get_field('job_id')
    key_field = JobAllocationGuard._meta.get_field('idempotency_key')
    assert job_field.get_internal_type() == 'UUIDField'
    assert job_field.remote_field is None
    assert job_field.unique is True
    assert key_field.unique is True
    assert JobAllocationGuard._meta.get_field('version').default == 1


def test_gang_set_root_job_id_is_bare_uuid_field():
    GangSet = _model('GangSet')
    field = GangSet._meta.get_field('root_job_id')
    assert field.get_internal_type() == 'UUIDField'
    assert field.remote_field is None


def test_queue_entry_dispatch_index_present():
    """The scheduler's hot path is
    ``WHERE state=? ORDER BY priority DESC, submitted_at``. The composite
    index must exist or the tick budget (< 500ms p95) will break under load.
    """
    QueueEntry = _model('QueueEntry')
    index_names = {idx.name for idx in QueueEntry._meta.indexes}
    assert 'tc_queue_dispatch_idx' in index_names


def test_dynamic_queue_entry_model_matches_runtime_projection_fields():
    """动态 QueueEntry 模型必须包含调度服务读写的队列投影字段。"""
    fields = {field.name for field in _model('QueueEntry')._meta.fields}
    assert 'state_changed_at' in fields
    assert 'workload_kind' not in fields


def test_gpu_allocation_partial_unique_constraint_present():
    """The partial unique constraint is the foundational double-allocation
    guard. Its presence is checked here at the model level; the actual SQL
    enforcement is covered in ``test_allocation_uniqueness``."""
    GpuAllocation = _model('GpuAllocation')
    constraint_names = {c.name for c in GpuAllocation._meta.constraints}
    assert 'tc_alloc_uniq_active_per_slice' in constraint_names


@pytest.mark.django_db
def test_gpu_device_defaults_to_online_state():
    """Newly-discovered devices come up ``online``; offline/drain require an
    explicit state transition."""
    GpuDevice = _model('GpuDevice')
    device = GpuDevice.objects.create(
        node_uuid='nd', accelerator_id='gpu-0', vendor='nvidia',
        model='H100', total_memory_bytes=80 * 1024**3,
    )
    assert device.state == 'online'
    assert device.mig_enabled is False
    assert device.mig_parent_id is None
