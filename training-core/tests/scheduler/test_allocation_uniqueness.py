"""Allocation uniqueness regression tests.

These lock in the partial unique index that prevents double-allocating a GPU
slice. The index is enforced at the database level (Postgres/SQLite partial
unique), so the tests intentionally trigger ``IntegrityError`` rather than
relying on application-level guards.

Model lookup goes through the host dynamic registry
(``PluginModelRegistry.get('training-core', ...)``) because the scheduler
subpackage models are registered under the merged ``training-core`` plugin
identity (2026-12 并入 training-core).
"""
from __future__ import annotations

import uuid

import pytest
from django.db import IntegrityError, transaction

from src.apps.plugin.core.database import PluginModelRegistry


def _gpu_device_model():
    model = PluginModelRegistry.get('training-core', 'GpuDevice')
    assert model is not None
    return model


def _gpu_allocation_model():
    model = PluginModelRegistry.get('training-core', 'GpuAllocation')
    assert model is not None
    return model


def _queue_entry_model():
    model = PluginModelRegistry.get('training-core', 'QueueEntry')
    assert model is not None
    return model


def _new_device(node_uuid: str = 'node-1', accelerator_id: str = 'gpu-0'):
    return _gpu_device_model().objects.create(
        node_uuid=node_uuid,
        accelerator_id=accelerator_id,
        vendor='nvidia',
        model='A100-80GB',
        total_memory_bytes=80 * 1024**3,
    )


def _new_alloc(device, *, state: str, mig_slice_id: str = '', job_id=None):
    return _gpu_allocation_model().objects.create(
        gpu_device=device,
        job_id=job_id or uuid.uuid4(),
        state=state,
        mig_slice_id=mig_slice_id,
    )


@pytest.mark.django_db
def test_unique_active_allocation_per_slice():
    """Two concurrent 'active' allocations on the same (device, slice=NULL)
    must collide. Whole-card allocation has mig_slice_id NULL, so this is
    the primary safety property."""
    device = _new_device()
    _new_alloc(device, state='active')

    with pytest.raises(IntegrityError):
        with transaction.atomic():
            _new_alloc(device, state='active')


@pytest.mark.django_db
def test_reserved_then_active_on_same_slice_collides():
    """The partial index covers BOTH 'reserved' and 'active' states — a job
    in the middle of being scheduled must still block a second reservation."""
    device = _new_device()
    _new_alloc(device, state='reserved')

    with pytest.raises(IntegrityError):
        with transaction.atomic():
            _new_alloc(device, state='active')


@pytest.mark.django_db
def test_released_allocations_dont_block_new():
    """Released rows fall outside the partial index condition, so the slot
    is free again. This is the property that lets a GPU be re-used across
    jobs."""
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
    """MIG slice ids partition the constraint — two different slice ids on
    the same physical device are independent allocations (the schema must
    allow that)."""
    device = _new_device()
    a = _new_alloc(device, state='active', mig_slice_id='MIG-1g.10gb-0')
    b = _new_alloc(device, state='active', mig_slice_id='MIG-1g.10gb-1')
    assert a.id != b.id


@pytest.mark.django_db
def test_inventory_unique_per_node_accelerator():
    """Inventory invariant: (node_uuid, accelerator_id) is the natural key.
    A second insert with the same pair must fail."""
    _new_device(node_uuid='node-A', accelerator_id='gpu-7')
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            _new_device(node_uuid='node-A', accelerator_id='gpu-7')


@pytest.mark.django_db
def test_inventory_same_accelerator_id_on_different_nodes_ok():
    """``accelerator_id`` (e.g. ``gpu-0``) is only unique within a node."""
    a = _new_device(node_uuid='node-A', accelerator_id='gpu-0')
    b = _new_device(node_uuid='node-B', accelerator_id='gpu-0')
    assert a.id != b.id


@pytest.mark.django_db
def test_queue_entry_unique_per_job():
    QueueEntry = _queue_entry_model()
    job_id = uuid.uuid4()
    QueueEntry.objects.create(job_id=job_id, priority=10)
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            QueueEntry.objects.create(job_id=job_id, priority=20)


@pytest.mark.django_db
def test_optimistic_lock_field_present():
    """The ``version`` column is the optimistic-lock seam the allocator uses.
    It must exist so writers can compare-and-swap without an additional schema
    migration later."""
    GpuAllocation = _gpu_allocation_model()
    field = GpuAllocation._meta.get_field('version')
    assert field.get_internal_type() == 'IntegerField'
    assert field.default == 0
