"""维护窗口排空回归：幂等请求、按版本恢复与伪造结果回滚。"""
from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest

from src.plugin_sdk.data import CreateRecord, RecordDTO, RecordKey, UpdateRecord
from src.plugin_sdk.testing import FakeHost
from src.plugin_sdk.runtime import bind_context


def _host() -> FakeHost:
    """构造声明 GpuDevice、GpuAllocation 与维护排空租约模型的测试宿主。"""
    host = FakeHost(plugin_id="training-scheduler")
    host.declare_model(
        "GpuDevice",
        fields={
            "id": "uuid", "node_uuid": "str", "accelerator_id": "str",
            "vendor": "str", "model": "str", "accelerator_backend": "str",
            "architecture": "str", "generation": "str", "sdk_family": "str",
            "sdk_version": "str", "compute_capability": "str",
            "total_memory_bytes": "int", "mig_enabled": "bool",
            "mig_parent_id": "uuid", "mig_profile": "str", "state": "str",
            "version": "int", "idempotency_key": "str",
            "created_at": "datetime", "updated_at": "datetime",
        },
        operations=("get", "list", "create", "update"),
        readable_fields=(
            "node_uuid", "accelerator_id", "vendor", "model",
            "accelerator_backend", "architecture", "generation", "sdk_family",
            "sdk_version", "compute_capability", "total_memory_bytes", "mig_enabled",
            "mig_parent_id", "mig_profile", "state", "version", "idempotency_key",
            "created_at", "updated_at",
        ),
        writable_fields=(
            "node_uuid", "accelerator_id", "vendor", "model",
            "accelerator_backend", "architecture", "generation", "sdk_family",
            "sdk_version", "compute_capability", "total_memory_bytes", "mig_enabled",
            "mig_parent_id", "mig_profile", "state",
        ),
        filters={"node_uuid": ("eq",), "state": ("eq", "in")},
        ordering=("accelerator_id", "id"),
        version_field="version",
        idempotency_field="idempotency_key",
        defaults={
            "accelerator_backend": "", "architecture": "", "generation": "",
            "sdk_family": "", "sdk_version": "", "compute_capability": "",
            "mig_enabled": False, "mig_parent_id": None, "mig_profile": None,
            "state": "online", "version": 1, "idempotency_key": None,
        },
        auto_now_add_fields=("created_at",),
        auto_now_fields=("updated_at",),
    )
    host.declare_model(
        "GpuAllocation",
        fields={
            "id": "uuid", "gpu_device": "uuid", "job_id": "uuid",
            "state": "str", "mig_slice_id": "str", "reserved_at": "datetime",
            "released_at": "datetime", "version": "int", "idempotency_key": "str",
        },
        operations=("list", "create", "update"),
        readable_fields=(
            "gpu_device", "job_id", "state", "mig_slice_id", "reserved_at",
            "released_at", "version", "idempotency_key",
        ),
        writable_fields=(
            "gpu_device", "job_id", "state", "mig_slice_id", "released_at",
        ),
        filters={"gpu_device": ("in",), "state": ("in",)},
        ordering=("id",),
        version_field="version",
        idempotency_field="idempotency_key",
        defaults={
            "state": "reserved", "mig_slice_id": "", "released_at": None,
            "version": 0, "idempotency_key": None,
        },
        auto_now_add_fields=("reserved_at",),
    )
    host.declare_model(
        "MaintenanceDrainLease",
        fields={
            "id": "uuid", "window_id": "uuid", "node_uuid": "str",
            "device_snapshots": "json", "status": "str",
            "active_allocations": "int", "restored_count": "int",
            "skipped_count": "int", "version": "int", "idempotency_key": "str",
            "created_at": "datetime", "updated_at": "datetime",
        },
        operations=("list", "create", "update"),
        readable_fields=(
            "window_id", "node_uuid", "device_snapshots", "status",
            "active_allocations", "restored_count", "skipped_count", "version",
            "idempotency_key", "created_at", "updated_at",
        ),
        writable_fields=(
            "window_id", "node_uuid", "device_snapshots", "status",
            "active_allocations", "restored_count", "skipped_count",
        ),
        filters={"window_id": ("eq",)},
        ordering=("id",),
        version_field="version",
        idempotency_field="idempotency_key",
        defaults={
            "device_snapshots": [], "status": "draining", "active_allocations": 0,
            "restored_count": 0, "skipped_count": 0, "version": 1,
            "idempotency_key": None,
        },
        auto_now_add_fields=("created_at",),
        auto_now_fields=("updated_at",),
    )
    return host


def _device(host: FakeHost, accelerator_id: str, *, state: str = "online"):
    """在维护节点上按幂等键创建一台指定状态的设备。"""
    return host.context().data.repository("GpuDevice").create(
        CreateRecord({
            "node_uuid": "node-maintenance", "accelerator_id": accelerator_id,
            "vendor": "NVIDIA", "model": "A100", "accelerator_backend": "cuda",
            "architecture": "ampere", "generation": "a100", "sdk_family": "cuda",
            "sdk_version": "12.4", "compute_capability": "8.0",
            "total_memory_bytes": 80 * 1024**3, "mig_enabled": False,
            "mig_parent_id": None, "mig_profile": None, "state": state,
        }),
        idempotency_key=f"device:{accelerator_id}",
    )


def test_v3_maintenance_drain_is_idempotent_and_restores_only_owned_versions() -> None:
    """排空请求幂等，恢复时只回写本窗口持有的版本，外部改动保持不动。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    first = _device(host, "gpu-0")
    second = _device(host, "gpu-1")
    offline = _device(host, "gpu-2", state="offline")
    allocation = host.context().data.repository("GpuAllocation").create(
        CreateRecord({
            "gpu_device": first.key.id, "job_id": str(uuid4()), "state": "active",
            "mig_slice_id": "", "released_at": None,
        }),
        idempotency_key="allocation:active",
    )
    repository = SchedulerDataRepository(host.context().data)
    window_id = str(uuid4())

    requested = repository.request_maintenance_drain(
        window_id=window_id,
        node_uuid="node-maintenance",
    )
    replayed = repository.request_maintenance_drain(
        window_id=window_id,
        node_uuid="node-maintenance",
    )

    assert requested.active_workloads == 1 and requested.changed_devices == 2
    assert replayed == requested
    drained_first = repository.get_gpu_device(first.key.id)
    drained_second = repository.get_gpu_device(second.key.id)
    assert drained_first is not None and drained_first.state == "drain"
    assert drained_second is not None and drained_second.state == "drain"
    assert repository.get_gpu_device(offline.key.id).state == "offline"

    host.context().data.repository("GpuAllocation").update(
        RecordKey(allocation.key.id),
        UpdateRecord({"state": "released", "released_at": datetime.now(timezone.utc)}),
        expected_version=allocation.version,
    )
    host.context().data.repository("GpuDevice").update(
        RecordKey(second.key.id),
        UpdateRecord({"state": "offline"}),
        expected_version=drained_second.version,
    )
    status = repository.maintenance_drain_status(
        window_id=window_id,
        node_uuid="node-maintenance",
    )
    restored = repository.restore_maintenance_drain(
        window_id=window_id,
        node_uuid="node-maintenance",
    )

    assert status is not None and status.drained is True
    assert restored.restored == 1 and restored.skipped == 1
    assert repository.get_gpu_device(first.key.id).state == "online"
    assert repository.get_gpu_device(second.key.id).state == "offline"
    assert repository.restore_maintenance_drain(
        window_id=window_id,
        node_uuid="node-maintenance",
    ) == restored


def test_v3_maintenance_handlers_reject_unknown_fields_without_data_calls() -> None:
    """排空请求含未知字段时直接判非法，不产生任何数据调用。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.maintenance_drain_v3 import MaintenanceDrainV3

    host = _host()
    service = MaintenanceDrainV3(SchedulerDataRepository(host.context().data))
    before = tuple(host.gateway.calls)

    result = service.handle_request({
        "window_id": str(uuid4()), "node_uuid": "node-maintenance",
        "reason": "patch", "task_strategy": "drain", "phase": "request",
        "unexpected": True,
    })

    assert result == {"ok": False, "error": "invalid_maintenance_payload"}
    assert tuple(host.gateway.calls) == before


def test_v3_maintenance_restore_without_lease_is_safe_noop() -> None:
    """没有排空租约时恢复操作是安全空操作。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_host().context().data)

    result = repository.restore_maintenance_drain(
        window_id=str(uuid4()),
        node_uuid="node-maintenance",
    )

    assert result.restored == 0 and result.skipped == 0


def test_v3_maintenance_drain_rejects_forged_second_device_and_rolls_back(monkeypatch) -> None:
    """第二台设备更新结果被伪造时整体回滚，不留排空租约与状态改动。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    first = _device(host, "gpu-0")
    second = _device(host, "gpu-1")
    repository = SchedulerDataRepository(host.context().data)
    original_call_data = host.gateway.call_data
    update_count = 0

    def forged_call_data(repository_name: str, operation: str, request: object):
        """在第二次 GpuDevice 更新时把状态伪造成 online。"""
        nonlocal update_count
        result = original_call_data(repository_name, operation, request)
        if repository_name == "GpuDevice" and operation == "update":
            update_count += 1
            if update_count == 2:
                assert type(result) is RecordDTO
                return RecordDTO(
                    key=result.key,
                    fields={**dict(result.fields), "state": "online"},
                    version=result.version,
                    relations=result.relations,
                    created=result.created,
                )
        return result

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)

    with pytest.raises(ValueError, match="GPU 更新结果"):
        repository.request_maintenance_drain(
            window_id=str(uuid4()),
            node_uuid="node-maintenance",
        )

    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    assert repository.get_gpu_device(first.key.id).state == "online"
    assert repository.get_gpu_device(second.key.id).state == "online"
    assert host.gateway.declared_v3_models["MaintenanceDrainLease"].rows == []


def test_v3_maintenance_module_handler_uses_bound_data_context() -> None:
    """模块级排空 handler 使用绑定的数据上下文完成排空。"""
    from backend.scheduler.services.maintenance_drain_v3 import handle_drain_request

    host = _host()
    device = _device(host, "gpu-0")
    payload = {
        "window_id": str(uuid4()),
        "node_uuid": "node-maintenance",
        "reason": "patch",
        "task_strategy": "drain",
        "phase": "request",
    }

    with bind_context(host.context()):
        result = handle_drain_request(payload)

    assert result == {
        "ok": True,
        "drained": True,
        "active_workloads": 0,
        "changed_devices": 1,
    }
    from backend.scheduler.repositories import SchedulerDataRepository
    assert SchedulerDataRepository(host.context().data).get_gpu_device(device.key.id).state == "drain"
