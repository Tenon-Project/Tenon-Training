"""GPU 分配唯一性回归测试。

这些用例锁定防止同一 GPU 切片被重复分配的部分唯一索引。该索引在数据库层
（Postgres/SQLite 部分唯一索引）强制执行，因此测试有意触发 ``IntegrityError``，
而不是依赖应用层守卫。

模型查找经由宿主动态注册表（``PluginModelRegistry.get('training-core', ...)``），
因为调度器子包模型注册在合并后的 ``training-core`` 插件身份下（2026-12 并入
training-core）。
"""
from __future__ import annotations

import uuid

import pytest
from django.db import IntegrityError, transaction

from src.apps.plugin.core.database import PluginModelRegistry


def _gpu_device_model():
    """取得已注册的 GpuDevice 模型，未注册时断言失败。"""
    model = PluginModelRegistry.get('training-core', 'GpuDevice')
    assert model is not None
    return model


def _gpu_allocation_model():
    """取得已注册的 GpuAllocation 模型，未注册时断言失败。"""
    model = PluginModelRegistry.get('training-core', 'GpuAllocation')
    assert model is not None
    return model


def _queue_entry_model():
    """取得已注册的 QueueEntry 模型，未注册时断言失败。"""
    model = PluginModelRegistry.get('training-core', 'QueueEntry')
    assert model is not None
    return model


def _new_device(node_uuid: str = 'node-1', accelerator_id: str = 'gpu-0'):
    """在指定节点上登记一块 80GB A100 设备。"""
    return _gpu_device_model().objects.create(
        node_uuid=node_uuid,
        accelerator_id=accelerator_id,
        vendor='nvidia',
        model='A100-80GB',
        total_memory_bytes=80 * 1024**3,
    )


def _new_alloc(device, *, state: str, mig_slice_id: str = '', job_id=None):
    """为指定设备创建一条分配记录。"""
    return _gpu_allocation_model().objects.create(
        gpu_device=device,
        job_id=job_id or uuid.uuid4(),
        state=state,
        mig_slice_id=mig_slice_id,
    )


@pytest.mark.django_db
def test_unique_active_allocation_per_slice():
    """同一设备上两条 active 分配（切片为 NULL）必须冲突。

    整卡分配的 mig_slice_id 为 NULL，因此这是最核心的安全属性。
    """
    device = _new_device()
    _new_alloc(device, state='active')

    with pytest.raises(IntegrityError):
        with transaction.atomic():
            _new_alloc(device, state='active')


@pytest.mark.django_db
def test_reserved_then_active_on_same_slice_collides():
    """部分索引同时覆盖 reserved 与 active——调度中途的任务仍会挡住第二次预留。"""
    device = _new_device()
    _new_alloc(device, state='reserved')

    with pytest.raises(IntegrityError):
        with transaction.atomic():
            _new_alloc(device, state='active')


@pytest.mark.django_db
def test_released_allocations_dont_block_new():
    """released 行落在部分索引条件之外，槽位重新可用，GPU 得以跨任务复用。"""
    from django.utils import timezone

    device = _new_device()
    first = _new_alloc(device, state='active')

    first.state = 'released'
    first.released_at = timezone.now()
    first.save()

    second = _new_alloc(device, state='active')
    assert second.id != first.id


@pytest.mark.django_db
def test_different_slices_can_coexist():
    """MIG 切片号分割约束——同一物理设备上两个不同切片是相互独立的分配。"""
    device = _new_device()
    a = _new_alloc(device, state='active', mig_slice_id='MIG-1g.10gb-0')
    b = _new_alloc(device, state='active', mig_slice_id='MIG-1g.10gb-1')
    assert a.id != b.id


@pytest.mark.django_db
def test_inventory_unique_per_node_accelerator():
    """清单不变量：(node_uuid, accelerator_id) 是自然键，重复插入必须失败。"""
    _new_device(node_uuid='node-A', accelerator_id='gpu-7')
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            _new_device(node_uuid='node-A', accelerator_id='gpu-7')


@pytest.mark.django_db
def test_inventory_same_accelerator_id_on_different_nodes_ok():
    """accelerator_id（如 gpu-0）只在节点内唯一。"""
    a = _new_device(node_uuid='node-A', accelerator_id='gpu-0')
    b = _new_device(node_uuid='node-B', accelerator_id='gpu-0')
    assert a.id != b.id


@pytest.mark.django_db
def test_queue_entry_unique_per_job():
    """同一 job_id 只能有一条队列条目。"""
    QueueEntry = _queue_entry_model()
    job_id = uuid.uuid4()
    QueueEntry.objects.create(job_id=job_id, priority=10)
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            QueueEntry.objects.create(job_id=job_id, priority=20)


@pytest.mark.django_db
def test_optimistic_lock_field_present():
    """version 列是分配器使用的乐观锁接缝，必须存在以支持比较并交换。"""
    GpuAllocation = _gpu_allocation_model()
    field = GpuAllocation._meta.get_field('version')
    assert field.get_internal_type() == 'IntegerField'
    assert field.default == 0
