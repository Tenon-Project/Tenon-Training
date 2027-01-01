"""GPU 设备与调度仓储回归：设备清单、队列、分配、Gang、端口租约与资源池。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from uuid import uuid4

import pytest

from src.plugin_sdk.data import RecordDTO, RecordKey
from src.plugin_sdk.errors import PluginConflictError, PluginQuotaError
from src.plugin_sdk.testing import FakeHost
from compute_test_helpers import compute_test_host


pytestmark = pytest.mark.unit


def _device_host() -> FakeHost:
    """构造声明 GpuDevice 模型的测试宿主。"""
    return compute_test_host().declare_model(
        "GpuDevice",
        fields={
            "id": "uuid",
            "node_uuid": "str",
            "accelerator_id": "str",
            "vendor": "str",
            "model": "str",
            "accelerator_backend": "str",
            "architecture": "str",
            "generation": "str",
            "sdk_family": "str",
            "sdk_version": "str",
            "compute_capability": "str",
            "total_memory_bytes": "int",
            "mig_enabled": "bool",
            "mig_parent_id": "str",
            "mig_profile": "str",
            "state": "str",
            "version": "int",
            "idempotency_key": "str",
            "created_at": "datetime",
            "updated_at": "datetime",
        },
        operations=("get", "list", "create", "update"),
        readable_fields=(
            "node_uuid", "accelerator_id", "vendor", "model", "accelerator_backend",
            "architecture", "generation", "sdk_family", "sdk_version", "compute_capability",
            "total_memory_bytes", "mig_enabled", "mig_parent_id", "mig_profile", "state",
            "version", "idempotency_key", "created_at", "updated_at",
        ),
        writable_fields=(
            "node_uuid", "accelerator_id", "vendor", "model", "accelerator_backend",
            "architecture", "generation", "sdk_family", "sdk_version", "compute_capability",
            "total_memory_bytes", "mig_enabled", "mig_parent_id", "mig_profile", "state",
        ),
        filters={"node_uuid": ("eq",), "accelerator_id": ("eq",), "state": ("eq",)},
        ordering=("node_uuid", "accelerator_id", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
    )


def _device(*, state: str = "online", total_memory_bytes: int = 80 * 1024**3) -> dict[str, object]:
    """构造一块 node-a 上 gpu-0 的设备快照。"""
    return {
        "node_uuid": "node-a",
        "accelerator_id": "gpu-0",
        "vendor": "nvidia",
        "model": "H100",
        "accelerator_backend": "cuda",
        "architecture": "hopper",
        "generation": "h100",
        "sdk_family": "cuda",
        "sdk_version": "12.4",
        "compute_capability": "9.0",
        "total_memory_bytes": total_memory_bytes,
        "mig_enabled": False,
        "mig_parent_id": None,
        "mig_profile": None,
        "state": state,
    }


def _queue_host(host: FakeHost | None = None) -> FakeHost:
    """在宿主上追加声明作业分配守卫与队列条目模型。"""
    current_host = host or compute_test_host()
    current_host.declare_model(
        "JobAllocationGuard",
        fields={"id": "uuid", "job_id": "str", "version": "int", "idempotency_key": "str", "created_at": "datetime", "updated_at": "datetime"},
        operations=("list", "create", "update"),
        readable_fields=("job_id", "version", "idempotency_key", "created_at", "updated_at"),
        writable_fields=("job_id",),
        filters={"job_id": ("eq",)},
        ordering=("job_id", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
    )
    return current_host.declare_model(
        "QueueEntry",
        fields={
            "id": "uuid",
            "job_id": "str",
            "priority": "int",
            "submitted_at": "datetime",
            "state": "str",
            "attempts": "int",
            "last_error": "str",
            "state_changed_at": "datetime",
            "gang_id": "str",
            "version": "int",
            "idempotency_key": "str",
        },
        operations=("get", "list", "create", "update"),
        readable_fields=(
            "job_id", "priority", "submitted_at", "state", "attempts", "last_error", "state_changed_at",
            "gang_id", "version", "idempotency_key",
        ),
        writable_fields=("job_id", "priority", "submitted_at", "state", "attempts", "last_error", "state_changed_at", "gang_id"),
        filters={"job_id": ("eq",), "state": ("eq", "in")},
        ordering=("priority", "submitted_at", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
    )


def _allocation_host(host: FakeHost | None = None) -> FakeHost:
    """在宿主上追加声明 GPU 分配模型。"""
    return (host or compute_test_host()).declare_model(
        "GpuAllocation",
        fields={
            "id": "uuid",
            "gpu_device": "str",
            "job_id": "str",
            "state": "str",
            "mig_slice_id": "str",
            "released_at": "datetime",
            "version": "int",
            "idempotency_key": "str",
        },
        operations=("get", "list", "create", "update"),
        readable_fields=("gpu_device", "job_id", "state", "mig_slice_id", "released_at", "version", "idempotency_key"),
        writable_fields=("gpu_device", "job_id", "state", "mig_slice_id", "released_at"),
        filters={"gpu_device": ("eq", "in"), "job_id": ("eq",), "state": ("eq", "in")},
        ordering=("id",),
        scope="plugin",
        idempotency_field="idempotency_key",
    )


def _gang_host(host: FakeHost | None = None) -> FakeHost:
    """在宿主上追加声明 Gang 集合模型。"""
    return (host or compute_test_host()).declare_model(
        "GangSet",
        fields={
            "id": "uuid",
            "root_job_id": "str",
            "expected_members": "int",
            "members_ready": "int",
            "members_completed": "int",
            "rendezvous_master_addr": "str",
            "rendezvous_master_port": "int",
            "rendezvous_secret_redacted": "str",
            "state": "str",
            "version": "int",
            "idempotency_key": "str",
            "created_at": "datetime",
            "updated_at": "datetime",
        },
        operations=("get", "list", "create", "update"),
        readable_fields=(
            "root_job_id", "expected_members", "members_ready", "members_completed",
            "rendezvous_master_addr", "rendezvous_master_port", "rendezvous_secret_redacted",
            "state", "version", "idempotency_key",
            "created_at", "updated_at",
        ),
        writable_fields=(
            "root_job_id", "expected_members", "members_ready", "members_completed",
            "rendezvous_master_addr", "rendezvous_master_port", "rendezvous_secret_redacted", "state",
        ),
        filters={"root_job_id": ("eq",), "state": ("eq",)},
        ordering=("id",),
        scope="plugin",
        idempotency_field="idempotency_key",
    )


def _gang_member_fact_host(host: FakeHost | None = None) -> FakeHost:
    """在宿主上追加声明 Gang 成员状态事实模型。"""
    return _gang_host(host).declare_model(
        "GangMemberStateFact",
        fields={
            "id": "uuid",
            "gang_id": "str",
            "member_id": "str",
            "phase": "str",
            "version": "int",
            "idempotency_key": "str",
            "created_at": "datetime",
        },
        operations=("list", "create"),
        readable_fields=(
            "gang_id",
            "member_id",
            "phase",
            "version",
            "idempotency_key",
            "created_at",
        ),
        writable_fields=("gang_id", "member_id", "phase"),
        filters={
            "gang_id": ("eq",),
            "member_id": ("eq",),
            "phase": ("eq",),
        },
        ordering=("gang_id", "phase", "member_id", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
    )


def _rendezvous_port_lease_host(host: FakeHost | None = None) -> FakeHost:
    """在宿主上追加声明会合端口租约模型。"""
    return (host or compute_test_host()).declare_model(
        "GangRendezvousPortLease",
        fields={
            "id": "uuid",
            "port": "int",
            "owner_job_id": "str",
            "active_owner_job_id": "str",
            "gang_id": "str",
            "lease_id": "str",
            "generation": "int",
            "state": "str",
            "expires_at": "datetime",
            "released_at": "datetime",
            "version": "int",
            "idempotency_key": "str",
            "created_at": "datetime",
            "updated_at": "datetime",
        },
        operations=("list", "create", "update"),
        readable_fields=(
            "port",
            "owner_job_id",
            "active_owner_job_id",
            "gang_id",
            "lease_id",
            "generation",
            "state",
            "expires_at",
            "released_at",
            "version",
            "idempotency_key",
            "created_at",
            "updated_at",
        ),
        writable_fields=(
            "port",
            "owner_job_id",
            "active_owner_job_id",
            "gang_id",
            "lease_id",
            "generation",
            "state",
            "expires_at",
            "released_at",
        ),
        filters={
            "port": ("eq",),
            "owner_job_id": ("eq",),
            "active_owner_job_id": ("eq", "is_null"),
            "gang_id": ("eq", "is_null"),
            "lease_id": ("eq",),
            "state": ("eq",),
            "expires_at": ("lte", "gt"),
        },
        ordering=("port", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
    )


def _gang_cleanup_host() -> FakeHost:
    """构造带队列反向关系的 Gang 清理测试宿主。"""
    from test_v3_queue_orphan_reconciliation import _host

    host = _gang_host(_allocation_host(_queue_host(_host())))
    return host.declare_relation(
        "GangSet",
        name="queue_entries",
        target="QueueEntry",
        direction="reverse",
        local_field="id",
        remote_field="gang_id",
        cardinality="many",
        max_page_size=500,
    )


def _resource_pool_host(host: FakeHost | None = None) -> FakeHost:
    """在宿主上追加声明资源池及其节点、设备成员模型与反向关系。"""
    host = (host or compute_test_host()).declare_model(
        "GpuResourcePool",
        fields={
            "cpu_architecture": "str",
            "id": "uuid",
            "slug": "str", "name": "str", "description": "str", "enabled": "bool",
            "accelerator_backend": "str", "vendor": "str", "architecture": "str", "generation": "str",
            "sdk_family": "str", "min_sdk_version": "str", "min_compute_capability": "str",
            "created_by_user_id": "int", "version": "int", "idempotency_key": "str",
        },
        operations=("get", "list", "create", "update", "delete"),
        readable_fields=(
            "cpu_architecture", "slug", "name", "description", "enabled", "accelerator_backend", "vendor", "architecture",
            "generation", "sdk_family", "min_sdk_version", "min_compute_capability", "created_by_user_id",
            "version", "idempotency_key",
        ),
        writable_fields=(
            "cpu_architecture", "slug", "name", "description", "enabled", "accelerator_backend", "vendor", "architecture",
            "generation", "sdk_family", "min_sdk_version", "min_compute_capability", "created_by_user_id",
        ),
        filters={"slug": ("eq",), "enabled": ("eq",)},
        ordering=("slug", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
    )
    host.declare_model(
        "GpuResourcePoolNode",
        fields={"include_gpus": "bool", "pool": "str", "node_uuid": "str", "note": "str", "version": "int", "idempotency_key": "str"},
        operations=("list", "create", "delete"),
        readable_fields=("include_gpus", "pool", "node_uuid", "note", "version", "idempotency_key"),
        writable_fields=("include_gpus", "pool", "node_uuid", "note"),
        filters={"pool": ("eq",)}, ordering=("node_uuid", "id"), scope="plugin", idempotency_field="idempotency_key",
    )
    host.declare_model(
        "GpuResourcePoolDevice",
        fields={"pool": "str", "node_uuid": "str", "accelerator_id": "str", "note": "str", "version": "int", "idempotency_key": "str"},
        operations=("list", "create", "delete"),
        readable_fields=("pool", "node_uuid", "accelerator_id", "note", "version", "idempotency_key"),
        writable_fields=("pool", "node_uuid", "accelerator_id", "note"),
        filters={"pool": ("eq",)}, ordering=("node_uuid", "accelerator_id", "id"), scope="plugin", idempotency_field="idempotency_key",
    )
    return host.declare_relation(
        "GpuResourcePool", name="node_members", target="GpuResourcePoolNode",
        direction="reverse", local_field="id", remote_field="pool",
        cardinality="many", max_page_size=500,
    ).declare_relation(
        "GpuResourcePool", name="device_members", target="GpuResourcePoolDevice",
        direction="reverse", local_field="id", remote_field="pool",
        cardinality="many", max_page_size=500,
    )


def _capacity_host() -> FakeHost:
    """构造带设备分配反向关系的容量统计测试宿主。"""
    host = _resource_pool_host(_allocation_host(_queue_host(_device_host())))
    return host.declare_relation(
        "GpuDevice",
        name="allocations",
        target="GpuAllocation",
        direction="reverse",
        local_field="id",
        remote_field="gpu_device",
        cardinality="many",
        max_page_size=10,
    )


def _rendezvous_cache_host() -> FakeHost:
    """构造声明会合密钥、端口占用与成员就绪三个缓存命名空间的宿主。"""
    return compute_test_host().declare_cache_namespace(
        "gang_secret",
        operations=("get", "set", "delete"),
        key_fields=(("gang_id", "str"),),
        default_ttl_seconds=3600,
        max_ttl_seconds=7 * 24 * 3600,
        max_value_bytes=256,
        recovery="recreate_on_gang_dispatch",
    ).declare_cache_namespace(
        "port_claim",
        operations=("add", "delete"),
        key_fields=(("port", "int"),),
        default_ttl_seconds=7200,
        max_ttl_seconds=7 * 24 * 3600,
        max_value_bytes=8,
        recovery="expire_or_release_on_completion",
    ).declare_cache_namespace(
        "member_ready",
        operations=("add",),
        key_fields=(("gang_id", "str"), ("member_id", "str")),
        default_ttl_seconds=24 * 3600,
        max_ttl_seconds=24 * 3600,
        max_value_bytes=8,
        recovery="replay_runner_state_event",
    )


def test_v3_device_repository_upserts_natural_key_with_cas_and_declared_listing():
    """设备按自然键 upsert，版本随 CAS 递增且列表按声明排序。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_device_host().context().data)
    first = repository.save_gpu_device(_device())
    updated = repository.save_gpu_device(_device(total_memory_bytes=94 * 1024**3))

    assert updated.id == first.id
    assert updated.version == first.version + 1
    assert updated.total_memory_bytes == 94 * 1024**3
    assert tuple(item.id for item in repository.list_online_gpu_devices(node_uuid="node-a")) == (first.id,)


def test_v3_device_repository_marks_only_the_target_node_offline():
    """节点下线只影响该节点的卡，其它节点保持在线。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _device_host()
    repository = SchedulerDataRepository(host.context().data)
    first = repository.save_gpu_device(_device())
    second = repository.save_gpu_device({**_device(), "node_uuid": "node-b", "accelerator_id": "gpu-1"})

    changed = repository.mark_node_offline("node-a")

    assert changed == 1
    assert repository.get_gpu_device(first.id).state == "offline"
    assert repository.get_gpu_device(second.id).state == "online"
    assert repository.list_online_gpu_devices(node_uuid="node-a") == ()


def test_v3_gpu_inventory_sync_is_atomic_and_preserves_mig_parentage():
    """清单同步原子落库，MIG 切片指向同批父卡且缺席卡下线。"""
    from backend.scheduler.repositories import GpuInventoryItem, SchedulerDataRepository

    repository = SchedulerDataRepository(_device_host().context().data)
    stale = repository.save_gpu_device({**_device(), "accelerator_id": "stale"})
    result = repository.sync_gpu_inventory(
        node_uuid="node-a",
        items=(
            GpuInventoryItem(
                node_uuid="node-a",
                accelerator_id="gpu-0",
                vendor="nvidia",
                model="H100",
                total_memory_bytes=80 * 1024**3,
                mig_enabled=True,
                accelerator_backend="cuda",
                architecture="hopper",
                generation="h100",
                sdk_family="cuda",
                sdk_version="12.4",
                compute_capability="9.0",
            ),
            GpuInventoryItem(
                node_uuid="node-a",
                accelerator_id="mig-0-1",
                vendor="nvidia",
                model="H100",
                total_memory_bytes=10 * 1024**3,
                mig_enabled=True,
                mig_parent_accelerator_id="gpu-0",
                mig_profile="1g.10gb",
                accelerator_backend="cuda",
                architecture="hopper",
                generation="h100",
                sdk_family="cuda",
                sdk_version="12.4",
                compute_capability="9.0",
            ),
        ),
    )

    assert result.created == 2
    assert result.updated == 0
    assert result.offlined == 1
    parent, child = result.devices
    assert child.mig_parent_id == parent.id
    assert repository.get_gpu_device(stale.id).state == "offline"


def test_v3_gpu_inventory_sync_ignores_empty_snapshot_and_rejects_unknown_mig_parent():
    """空清单不下线任何卡，切片父卡不在同批时被拒绝。"""
    from backend.scheduler.repositories import GpuInventoryItem, SchedulerDataRepository

    repository = SchedulerDataRepository(_device_host().context().data)
    existing = repository.save_gpu_device(_device())

    empty = repository.sync_gpu_inventory(node_uuid="node-a", items=())

    assert empty.offlined == 0
    assert repository.get_gpu_device(existing.id).state == "online"
    with pytest.raises(ValueError, match="父设备"):
        repository.sync_gpu_inventory(
            node_uuid="node-a",
            items=(
                GpuInventoryItem(
                    node_uuid="node-a",
                    accelerator_id="gpu-valid",
                    vendor="nvidia",
                    model="H100",
                    total_memory_bytes=80 * 1024**3,
                    mig_enabled=True,
                    accelerator_backend="cuda",
                    architecture="hopper",
                    generation="h100",
                    sdk_family="cuda",
                    sdk_version="12.4",
                    compute_capability="9.0",
                ),
                GpuInventoryItem(
                    node_uuid="node-a",
                    accelerator_id="mig-orphan",
                    vendor="nvidia",
                    model="H100",
                    total_memory_bytes=10 * 1024**3,
                    mig_enabled=True,
                    mig_parent_accelerator_id="not-in-snapshot",
                    mig_profile="1g.10gb",
                    accelerator_backend="cuda",
                    architecture="hopper",
                    generation="h100",
                    sdk_family="cuda",
                    sdk_version="12.4",
                    compute_capability="9.0",
                ),
            ),
        )
    assert repository.get_gpu_device(existing.id).state == "online"
    assert repository.list_online_gpu_devices(node_uuid="node-a") == (existing,)


def test_v3_device_repository_lists_all_declared_pages_and_sets_only_allowed_state():
    """设备列表遍历全部声明分页，状态只接受白名单取值。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_device_host().context().data)
    first = None
    for index in range(501):
        saved = repository.save_gpu_device({**_device(), "accelerator_id": f"gpu-{index}"})
        if index == 0:
            first = saved

    assert len(repository.list_online_gpu_devices()) == 501
    assert first is not None
    changed = repository.set_gpu_device_state(first.id, state="drain")

    assert changed.state == "drain"
    assert len(repository.list_online_gpu_devices()) == 500
    with pytest.raises(ValueError, match="状态不合法"):
        repository.set_gpu_device_state(first.id, state="removed")


def test_v3_queue_repository_enqueues_once_and_claims_by_technical_version():
    """队列按幂等键只入队一次，领取按技术版本推进状态。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_queue_host().context().data)
    first = repository.enqueue_queue_entry(job_id="job-a", priority=10)
    replayed = repository.enqueue_queue_entry(job_id="job-a", priority=10)
    claimed = repository.claim_queue_entry(first.id)

    assert first.created is True
    assert replayed.id == first.id
    assert replayed.created is False
    assert claimed.state == "allocating"
    assert claimed.version == first.version + 1


def test_v3_queue_repository_preserves_submission_order_for_equal_priority():
    """同优先级按提交时间先后出队。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_queue_host().context().data)
    first = repository.enqueue_queue_entry(job_id="job-a", priority=10)
    second = repository.enqueue_queue_entry(job_id="job-b", priority=10)

    assert first.submitted_at < second.submitted_at
    assert tuple(entry.job_id for entry in repository.list_queue_entries(states=("waiting",))) == (
        "job-a", "job-b",
    )


def test_v3_queue_entry_parses_iso_submission_time_from_host_dto():
    """队列记录把宿主 DTO 的 ISO 时间解析为带时区的 datetime。"""
    from backend.scheduler.repositories import QueueEntryRecord

    record = RecordDTO(
        key=RecordKey("entry-1"),
        fields={
            "job_id": "job-a",
            "priority": 10,
            "submitted_at": "2025-01-01T00:00:00Z",
            "state": "waiting",
            "attempts": 0,
            "last_error": "",
            "gang_id": None,
        },
        version=1,
    )

    assert QueueEntryRecord.from_dto(record).submitted_at == datetime(2025, 1, 1, tzinfo=timezone.utc)


def test_v3_submission_queue_upsert_backfills_priority_without_recreating_projection():
    """重复提交只回填优先级，不重建队列投影行。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_queue_host().context().data)
    created = repository.upsert_submitted_queue_entry(job_id="job-a", priority=10)
    replayed = repository.upsert_submitted_queue_entry(job_id="job-a", priority=20)

    assert created.created is True
    assert replayed.created is False
    assert replayed.id == created.id
    assert replayed.priority == 20
    assert replayed.state == "waiting"
    assert replayed.submitted_at == created.submitted_at


def test_v3_queue_repository_uses_explicit_cas_state_operations():
    """队列各状态迁移走显式 CAS 操作，结束后禁止再改优先级。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_allocation_host(_queue_host()).context().data)
    first = repository.enqueue_queue_entry(job_id="job-a", priority=10)
    repository.enqueue_queue_entry(job_id="job-b", priority=20)
    adjusted = repository.adjust_queue_entry_priority(job_id="job-a", priority=30)
    claimed = repository.claim_queue_entry(adjusted.entry.id)
    requeued = repository.requeue_queue_entry(job_id="job-a")
    second_claim = repository.claim_queue_entry(requeued.entry.id)
    dispatched = repository.mark_queue_entry_dispatched(second_claim.id)
    done = repository.mark_queue_entry_done(job_id="job-a")

    assert adjusted.previous_priority == 10
    assert adjusted.entry.priority == 30
    assert claimed.state == "allocating"
    assert requeued.entry.state == "waiting"
    assert requeued.entry.attempts == 0
    assert requeued.released_allocations == 0
    assert dispatched.state == "dispatched"
    assert done.state == "done"
    assert tuple(entry.job_id for entry in repository.list_queue_entries(states=("waiting",))) == ("job-b",)
    with pytest.raises(ValueError, match="已结束"):
        repository.adjust_queue_entry_priority(job_id="job-a", priority=5)
    assert first.id == repository.get_queue_entry_by_job("job-a").id


def test_v3_queue_failure_requeues_and_releases_gpu_in_one_data_transaction():
    """失败记录在一笔事务内重新入队并释放已占 GPU。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_allocation_host(_queue_host()).context().data)
    entry = repository.enqueue_queue_entry(job_id="job-a", priority=10)
    repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id="gpu-a", mig_slice_id="")
    dispatched = repository.mark_queue_entry_dispatched(repository.claim_queue_entry(entry.id).id)
    failed = repository.record_queue_entry_failure(
        dispatched.id,
        error_message="runner acknowledgement timed out",
    )

    assert failed.entry.state == "waiting"
    assert failed.entry.attempts == 2
    assert failed.entry.last_error == "runner acknowledgement timed out"
    assert failed.released_allocations == 1
    assert repository.list_job_gpu_allocations("job-a")[0].state == "released"


@pytest.mark.parametrize(
    "operation",
    ("mark_done", "complete", "failure"),
)
def test_v3_caller_controlled_last_error_rejects_reserved_cancel_prefix_before_data(
    operation: str,
) -> None:
    """调用方传入的保留取消前缀错误串在访问数据层前被拒绝。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _allocation_host(_queue_host())
    repository = SchedulerDataRepository(host.context().data)
    entry = repository.enqueue_queue_entry(job_id=f"job-reserved-{operation}", priority=1)
    host.gateway.calls.clear()
    marker = "__scheduler_cancel_intent_v1__:forged"

    with pytest.raises(ValueError, match="保留|取消"):
        if operation == "mark_done":
            repository.mark_queue_entry_done(job_id=entry.job_id, last_error=marker)
        elif operation == "complete":
            repository.complete_terminal_queue_entry(job_id=entry.job_id, last_error=marker)
        else:
            repository.record_queue_entry_failure(entry.id, error_message=marker)

    assert not [
        name for name, _args, _kwargs in host.gateway.calls if name.startswith("data:")
    ]


def test_v3_queue_cancellation_releases_undispatched_allocations_in_one_transaction():
    """未派发作业取消时同事务释放全部预留分配，重放不再释放。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _allocation_host(_queue_host())
    repository = SchedulerDataRepository(host.context().data)
    repository.enqueue_queue_entry(job_id="job-a", priority=10)
    repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id="gpu-a", mig_slice_id="")
    repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id="gpu-b", mig_slice_id="slice-1")

    cancelled = repository.cancel_queue_entry(job_id="job-a")
    replayed = repository.cancel_queue_entry(job_id="job-a")

    assert cancelled.previous_state == "waiting"
    assert cancelled.entry.state == "done"
    assert cancelled.released_allocations == 2
    assert cancelled.request_runner_cancellation_after_commit is False
    assert cancelled.settle_budget_after_commit is True
    assert tuple(item.state for item in repository.list_job_gpu_allocations("job-a")) == (
        "released", "released",
    )
    assert replayed.already_done is True
    assert replayed.released_allocations == 0
    assert replayed.settle_budget_after_commit is True


def test_v3_queue_cancellation_of_dispatched_job_defers_runner_request_without_releasing_gpu():
    """已派发作业取消只登记提交后的 runner 取消意图，不释放 GPU。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _allocation_host(_queue_host())
    repository = SchedulerDataRepository(host.context().data)
    entry = repository.enqueue_queue_entry(job_id="job-a", priority=10)
    repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id="gpu-a", mig_slice_id="")
    repository.mark_queue_entry_dispatched(repository.claim_queue_entry(entry.id).id)

    requested = repository.cancel_queue_entry(job_id="job-a")
    replayed = repository.cancel_queue_entry(job_id="job-a")

    assert requested.previous_state == "dispatched"
    assert requested.entry.state == "dispatched"
    assert requested.released_allocations == 0
    assert requested.request_runner_cancellation_after_commit is True
    assert requested.settle_budget_after_commit is False
    assert repository.list_job_gpu_allocations("job-a")[0].state == "reserved"
    assert replayed.request_runner_cancellation_after_commit is True


def test_v3_queue_requeue_rejects_dispatched_job_with_active_gpu_allocation():
    """仍有活跃 GPU 分配时禁止把已派发作业重新入队。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _allocation_host(_queue_host())
    repository = SchedulerDataRepository(host.context().data)
    entry = repository.enqueue_queue_entry(job_id="job-a", priority=10)
    repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id="gpu-a", mig_slice_id="")
    repository.mark_queue_entry_dispatched(repository.claim_queue_entry(entry.id).id)

    with pytest.raises(ValueError, match="活跃 GPU 分配"):
        repository.requeue_queue_entry(job_id="job-a")

    assert repository.get_queue_entry_by_job("job-a").state == "dispatched"


def test_v3_allocation_leak_recovery_releases_only_the_terminal_jobs_allocations_and_queue():
    """泄漏回收只处理指定终态作业的分配与队列，不波及其它作业。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _allocation_host(_queue_host())
    repository = SchedulerDataRepository(host.context().data)
    entry_a = repository.enqueue_queue_entry(job_id="job-a", priority=10)
    entry_b = repository.enqueue_queue_entry(job_id="job-b", priority=20)
    repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id="gpu-a", mig_slice_id="")
    repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id="gpu-b", mig_slice_id="slice-1")
    repository.reserve_gpu_allocation(job_id="job-b", gpu_device_id="gpu-c", mig_slice_id="")
    repository.mark_queue_entry_dispatched(repository.claim_queue_entry(entry_a.id).id)
    repository.mark_queue_entry_dispatched(repository.claim_queue_entry(entry_b.id).id)

    recovered = repository.recover_terminal_job_allocation_leak(job_id="job-a")
    replayed = repository.recover_terminal_job_allocation_leak(job_id="job-a")

    assert recovered.released_allocations == 2
    assert recovered.queue_completed is True
    assert recovered.entry is not None
    assert recovered.entry.state == "done"
    assert recovered.entry.last_error == "allocation_leak_recovered"
    assert tuple(item.state for item in repository.list_job_gpu_allocations("job-a")) == (
        "released", "released",
    )
    assert repository.get_queue_entry_by_job("job-b").state == "dispatched"
    assert repository.list_job_gpu_allocations("job-b")[0].state == "reserved"
    assert replayed.released_allocations == 0
    assert replayed.queue_completed is False
    assert replayed.already_recovered is True


def test_v3_terminal_queue_completion_releases_gpu_and_returns_one_settlement_intent():
    """终态完成释放 GPU 并只给出一次结算意图，重放不再结算。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_allocation_host(_queue_host()).context().data)
    entry = repository.enqueue_queue_entry(job_id="job-a", priority=10)
    repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id="gpu-a", mig_slice_id="")
    repository.mark_queue_entry_dispatched(repository.claim_queue_entry(entry.id).id)

    completed = repository.complete_terminal_queue_entry(job_id="job-a")
    replayed = repository.complete_terminal_queue_entry(job_id="job-a")

    assert completed.entry.state == "done"
    assert completed.released_allocations == 1
    assert completed.settle_budget_after_commit is True
    assert repository.list_job_gpu_allocations("job-a")[0].state == "released"
    assert replayed.released_allocations == 0
    assert replayed.settle_budget_after_commit is False
    assert replayed.already_done is True


def test_v3_queue_marks_waiting_entry_blocked_when_no_runner_is_available():
    """无可用 runner 时把等待条目直接标记为终结并记录原因。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_queue_host().context().data)
    entry = repository.enqueue_queue_entry(job_id="job-a", priority=10)

    blocked = repository.mark_queue_entry_blocked_no_runner(entry.id, runner_kind="docker")
    replayed = repository.mark_queue_entry_blocked_no_runner(entry.id, runner_kind="docker")

    assert blocked.state == "done"
    assert blocked.attempts == 1
    assert blocked.last_error == "no_runner:docker"
    assert replayed == blocked


def test_v3_allocation_repository_rejects_overlapping_slice_and_releases_with_cas():
    """整卡被占用时拒绝重叠预留，释放后可被其它作业占用。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_allocation_host(_queue_host()).context().data)
    first = repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id="gpu-a", mig_slice_id="")

    with pytest.raises(ValueError, match="已被占用"):
        repository.reserve_gpu_allocation(job_id="job-b", gpu_device_id="gpu-a", mig_slice_id="")

    released = repository.release_job_gpu_allocations("job-a")
    second = repository.reserve_gpu_allocation(job_id="job-b", gpu_device_id="gpu-a", mig_slice_id="")

    assert released == 1
    assert first.state == "reserved"
    assert second.job_id == "job-b"


def test_v3_batch_gpu_reservation_is_atomic_and_replays_the_same_claim_set():
    """批量预留原子生效，重放返回同一组分配且部分冲突时整体不落库。"""
    from backend.scheduler.repositories import GpuAllocationRequest, SchedulerDataRepository

    repository = SchedulerDataRepository(_allocation_host(_queue_host()).context().data)
    requested = (
        GpuAllocationRequest(gpu_device_id="gpu-a", mig_slice_id=""),
        GpuAllocationRequest(gpu_device_id="gpu-b", mig_slice_id="slice-1"),
    )
    first = repository.reserve_gpu_allocations(job_id="job-a", requests=requested)
    replayed = repository.reserve_gpu_allocations(job_id="job-a", requests=requested)

    with pytest.raises(ValueError, match="已被占用"):
        repository.reserve_gpu_allocations(
            job_id="job-b",
            requests=(
                GpuAllocationRequest(gpu_device_id="gpu-c", mig_slice_id=""),
                GpuAllocationRequest(gpu_device_id="gpu-b", mig_slice_id="slice-1"),
            ),
        )

    assert tuple(item.gpu_device_id for item in first) == ("gpu-a", "gpu-b")
    assert tuple(item.id for item in replayed) == tuple(item.id for item in first)
    assert repository.list_job_gpu_allocations("job-b") == ()
    assert repository.reserve_gpu_allocation(job_id="job-c", gpu_device_id="gpu-c", mig_slice_id="").job_id == "job-c"


def test_v3_gpu_reservation_treats_whole_device_and_mig_slice_as_mutually_exclusive():
    """整卡与 MIG 切片占用互斥，双向都拒绝重叠预留。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_allocation_host(_queue_host()).context().data)
    repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id="gpu-a", mig_slice_id="")

    with pytest.raises(ValueError, match="已被占用"):
        repository.reserve_gpu_allocation(job_id="job-b", gpu_device_id="gpu-a", mig_slice_id="slice-1")

    repository.release_job_gpu_allocations("job-a")
    repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id="gpu-a", mig_slice_id="slice-1")
    with pytest.raises(ValueError, match="已被占用"):
        repository.reserve_gpu_allocation(job_id="job-b", gpu_device_id="gpu-a", mig_slice_id="")


def test_v3_allocation_repository_releases_all_pages_under_sdk_limit():
    """释放遍历全部分页，超量分配也能一次全部释放。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_allocation_host(_queue_host()).context().data)
    for index in range(501):
        repository.reserve_gpu_allocation(
            job_id="job-a",
            gpu_device_id=f"gpu-{index}",
            mig_slice_id="",
        )

    assert repository.release_job_gpu_allocations("job-a") == 501


def test_v3_allocation_repository_activates_and_lists_only_the_named_job():
    """激活只作用于指定作业，列表也只返回该作业的分配。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_allocation_host(_queue_host()).context().data)
    repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id="gpu-a", mig_slice_id="")
    repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id="gpu-b", mig_slice_id="slice-1")
    repository.reserve_gpu_allocation(job_id="job-b", gpu_device_id="gpu-c", mig_slice_id="")

    assert repository.activate_job_gpu_allocations("job-a") == 2
    assert tuple(record.state for record in repository.list_job_gpu_allocations("job-a")) == ("active", "active")
    assert tuple(record.job_id for record in repository.list_job_gpu_allocations("job-b")) == ("job-b",)
    assert repository.activate_job_gpu_allocations("job-a") == 0


def test_v3_resource_pool_capacity_batches_active_allocations_without_counting_released_rows():
    """资源池容量按成员批量统计活跃分配，已释放行不计数。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_capacity_host().context().data)
    first = repository.save_gpu_device({**_device(), "accelerator_id": "gpu-0"})
    second = repository.save_gpu_device({**_device(), "accelerator_id": "gpu-1"})
    third = repository.save_gpu_device({
        **_device(),
        "accelerator_id": "gpu-2",
        "node_uuid": "node-b",
    })
    repository.save_gpu_device({**_device(state="drain"), "accelerator_id": "gpu-3"})
    repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id=second.id, mig_slice_id="")
    repository.reserve_gpu_allocation(job_id="job-b", gpu_device_id=third.id, mig_slice_id="")
    repository.release_job_gpu_allocations("job-b")
    pool = repository.save_resource_pool(slug="accelerated", name="Accelerated")
    repository.replace_resource_pool_members(
        pool,
        node_members=(("node-a", ""),),
        device_members=(("node-b", "gpu-2", "shared"),),
        idempotency_key="pool-members:accelerated:v1",
    )

    capacity = repository.list_resource_pool_capacities()

    assert first.id != second.id
    assert len(capacity) == 1
    assert capacity[0].slug == "accelerated"
    assert capacity[0].total_capacity == 3
    assert capacity[0].active_allocations == 1
    assert capacity[0].idle_capacity == 2


def test_capacity_batches_members_and_preserves_disabled_and_empty_pools(monkeypatch):
    """容量统计一次拉取成员关系，停用池按开关过滤且超额时降级。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _capacity_host()
    repository = SchedulerDataRepository(host.context().data)
    repository.save_gpu_device(_device())
    for i in range(10):
        pool = repository.save_resource_pool(slug=f"pool-{i}", name=f"Pool {i}", enabled=i != 9)
        if i == 2:
            repository.replace_resource_pool_members(
                pool, node_members=(("node-a", ""),), device_members=(),
                idempotency_key="pool-members:pool-2:v1",
            )
    host.gateway.calls.clear()
    rows = repository.list_resource_pool_capacities()
    assert [item.slug for item in rows] == [f"pool-{i}" for i in range(9)]
    assert [item.total_capacity for item in rows] == [int(i == 2) for i in range(9)]
    calls = [name for name, *_ in host.gateway.calls if name.startswith("data:GpuResourcePool")]
    assert len(calls) == 1
    assert len(repository.list_resource_pool_capacities(include_disabled=True)) == 10
    assert repository.list_resource_pool_capacities(slug="pool-9")[0].enabled is False
    original = host.gateway.call_data

    def quota(model, operation, request):
        """关联展开超额时抛配额错误。"""
        if model == "GpuResourcePool" and operation == "list" and request.include:
            raise PluginQuotaError("关联展开超额")
        return original(model, operation, request)

    monkeypatch.setattr(host.gateway, "call_data", quota)
    assert repository.list_resource_pool_capacities() == rows


def test_v3_gpu_allocation_detail_uses_declared_reverse_relation():
    """设备详情经声明的反向关系列出活跃分配，释放后清空。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_capacity_host().context().data)
    device = repository.save_gpu_device({**_device(), "accelerator_id": "gpu-0"})
    repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id=device.id, mig_slice_id="")

    active = repository.list_active_gpu_allocations_for_device(device.id)
    repository.release_job_gpu_allocations("job-a")

    assert tuple(item.job_id for item in active) == ("job-a",)
    assert repository.list_active_gpu_allocations_for_device(device.id) == ()


def test_v3_cluster_capacity_groups_frozen_slots_by_node_and_vendor():
    """集群容量按节点与厂商分组统计，排空卡不计入可用。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_capacity_host().context().data)
    first = repository.save_gpu_device({**_device(), "accelerator_id": "gpu-0"})
    repository.save_gpu_device({**_device(), "accelerator_id": "gpu-1"})
    repository.save_gpu_device({
        **_device(),
        "node_uuid": "node-b",
        "accelerator_id": "gpu-0",
        "vendor": "amd",
    })
    repository.save_gpu_device({**_device(state="drain"), "accelerator_id": "gpu-2"})
    repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id=first.id, mig_slice_id="")

    capacity = repository.cluster_capacity_snapshot()

    assert capacity.total_gpus_by_vendor == (("amd", 1), ("nvidia", 2))
    assert capacity.free_gpus_by_vendor == (("amd", 1), ("nvidia", 1))
    assert capacity.by_node[0].node_uuid == "node-a"
    assert capacity.by_node[0].total_by_vendor == (("nvidia", 2),)
    assert capacity.by_node[0].free_by_vendor == (("nvidia", 1),)
    assert [item.model for item in capacity.by_node[0].devices] == ["H100", "H100"]
    assert [item.busy for item in capacity.by_node[0].devices] == [False, True]
    assert capacity.by_node[1].node_uuid == "node-b"
    assert capacity.by_node[1].total_by_vendor == (("amd", 1),)


def test_v3_gang_repository_counts_members_with_cas_and_aborts_idempotently():
    """成员就绪与完成计数走 CAS，重放不重复计数，中止可幂等重放。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _gang_member_fact_host()
    repository = SchedulerDataRepository(host.context().data)
    gang = repository.create_gang_set(
        root_job_id=str(uuid4()),
        expected_members=2,
        rendezvous_master_port=29400,
    )
    dispatched = repository.mark_gang_dispatched(gang.id, rendezvous_master_addr="10.0.0.10")
    first_ready = repository.mark_gang_member_ready(dispatched.id, "member-a")
    host.gateway.v3_cache_values.clear()
    replayed_ready = repository.mark_gang_member_ready(dispatched.id, "member-a")
    ready = repository.mark_gang_member_ready(dispatched.id, "member-b")
    first_completed = repository.mark_gang_member_completed(dispatched.id, "member-a")
    replayed_completed = repository.mark_gang_member_completed(dispatched.id, "member-a")
    completed = repository.mark_gang_member_completed(dispatched.id, "member-b")
    aborted = repository.abort_gang(completed.gang.id)
    replayed_abort = repository.abort_gang(aborted.id)

    assert dispatched.state == "dispatched"
    assert dispatched.rendezvous_master_addr == "10.0.0.10"
    assert first_ready.gang.state == "dispatched"
    assert first_ready.replayed is False
    assert replayed_ready.replayed is True
    assert replayed_ready.gang.version == first_ready.gang.version
    assert ready.gang.state == "ready"
    assert first_completed.gang.state == "ready"
    assert replayed_completed.replayed is True
    assert replayed_completed.gang.version == first_completed.gang.version
    assert completed.gang.state == "completed"
    assert aborted.state == "aborted"
    assert replayed_abort.version == aborted.version
    assert len(host.gateway.declared_v3_models["GangMemberStateFact"].rows) == 4


def test_v3_gang_member_fact_rolls_back_when_counter_cas_fails():
    """成员计数写失败时整笔回滚，事实行与计数都不留痕。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _gang_member_fact_host()
    repository = SchedulerDataRepository(host.context().data)
    gang = repository.create_gang_set(
        root_job_id=str(uuid4()),
        expected_members=2,
        rendezvous_master_port=29401,
    )
    dispatched = repository.mark_gang_dispatched(
        gang.id,
        rendezvous_master_addr="10.0.0.11",
    )
    original_call_data = host.gateway.call_data

    def call_data(model: str, operation: str, request: object):
        """在 Gang 计数更新时注入写失败。"""
        if (model, operation) == ("GangSet", "update"):
            raise RuntimeError("gang counter write failed")
        return original_call_data(model, operation, request)

    host.gateway.call_data = call_data

    with pytest.raises(RuntimeError, match="gang counter write failed"):
        repository.mark_gang_member_ready(dispatched.id, "member-a")

    assert host.gateway.declared_v3_models["GangMemberStateFact"].rows == []
    gang_row = host.gateway.declared_v3_models["GangSet"].rows[0]
    assert gang_row["members_ready"] == 0
    assert gang_row["state"] == "dispatched"
    assert [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name.startswith("data:")
    ][-1] == "data:_transaction:rollback"


def test_v3_gang_member_fact_retries_the_complete_transaction_after_cas_conflict():
    """CAS 冲突后整笔事务重跑，只留一条事实行与一次回滚。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _gang_member_fact_host()
    repository = SchedulerDataRepository(host.context().data)
    gang = repository.create_gang_set(
        root_job_id=str(uuid4()),
        expected_members=2,
        rendezvous_master_port=29402,
    )
    dispatched = repository.mark_gang_dispatched(
        gang.id,
        rendezvous_master_addr="10.0.0.12",
    )
    original_call_data = host.gateway.call_data
    update_attempts = 0

    def call_data(model: str, operation: str, request: object):
        """首次 Gang 计数更新注入 CAS 冲突，之后放行。"""
        nonlocal update_attempts
        if (model, operation) == ("GangSet", "update"):
            update_attempts += 1
            if update_attempts == 1:
                raise PluginConflictError("concurrent member committed first")
        return original_call_data(model, operation, request)

    host.gateway.call_data = call_data

    result = repository.mark_gang_member_ready(dispatched.id, "member-a")

    assert update_attempts == 2
    assert result.applied is True
    assert result.replayed is False
    assert result.gang.members_ready == 1
    assert len(host.gateway.declared_v3_models["GangMemberStateFact"].rows) == 1
    assert sum(
        name == "data:_transaction:rollback"
        for name, _args, _kwargs in host.gateway.calls
    ) == 1


def test_v3_gang_member_fact_replay_refreshes_the_committed_gang_snapshot():
    """成员就绪重放不重复计数，但会刷新已提交的 Gang 快照。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _gang_member_fact_host()
    repository = SchedulerDataRepository(host.context().data)
    gang = repository.create_gang_set(
        root_job_id=str(uuid4()),
        expected_members=2,
        rendezvous_master_port=29403,
    )
    dispatched = repository.mark_gang_dispatched(
        gang.id,
        rendezvous_master_addr="10.0.0.13",
    )
    repository.mark_gang_member_ready(dispatched.id, "member-a")
    start = len(host.gateway.calls)

    replayed = repository.mark_gang_member_ready(dispatched.id, "member-a")
    replay_calls = host.gateway.calls[start:]

    assert replayed.replayed is True
    assert replayed.gang.members_ready == 1
    assert sum(
        name == "data:GangSet:get"
        for name, _args, _kwargs in replay_calls
    ) == 2


@pytest.mark.parametrize("attack", ("extra_field", "boolean_version"))
def test_v3_gang_member_fact_rejects_malformed_host_dtos_and_rolls_back(attack: str):
    """宿主 DTO 多出字段或版本为布尔时拒绝并回滚。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _gang_member_fact_host()
    repository = SchedulerDataRepository(host.context().data)
    gang = repository.create_gang_set(
        root_job_id=str(uuid4()),
        expected_members=2,
        rendezvous_master_port=29404,
    )
    dispatched = repository.mark_gang_dispatched(
        gang.id,
        rendezvous_master_addr="10.0.0.14",
    )
    original_call_data = host.gateway.call_data

    def call_data(model: str, operation: str, request: object):
        """按攻击类型在事实创建或 Gang 读取响应上注入篡改。"""
        result = original_call_data(model, operation, request)
        if attack == "extra_field" and (model, operation) == ("GangMemberStateFact", "create"):
            return result._replace(fields={**dict(result.fields), "unexpected": "forged"})
        if attack == "boolean_version" and (model, operation) == ("GangSet", "get"):
            return result._replace(
                fields={**dict(result.fields), "version": True},
                version=True,
            )
        return result

    host.gateway.call_data = call_data

    with pytest.raises(ValueError, match="响应无效"):
        repository.mark_gang_member_ready(dispatched.id, "member-a")

    assert host.gateway.declared_v3_models["GangMemberStateFact"].rows == []
    gang_row = host.gateway.declared_v3_models["GangSet"].rows[0]
    assert gang_row["members_ready"] == 0
    assert gang_row["state"] == "dispatched"


def _rendezvous_owner_offset(owner_job_id: str) -> int:
    """按作业号哈希算出稳定的端口偏移，便于构造同端口竞争。"""
    return int(sha256(owner_job_id.encode("utf-8")).hexdigest()[:8], 16) % 100


def test_v3_rendezvous_port_lease_claim_bind_release_and_replay_are_persistent():
    """端口租约的申领、绑定、释放及其重放全部持久化且不新增行。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _rendezvous_port_lease_host(_gang_host())
    repository = SchedulerDataRepository(host.context().data)
    now = datetime.fromtimestamp(host.gateway.fixed_time, tz=timezone.utc)
    owner_job_id = str(uuid4())

    claimed = repository.claim_gang_rendezvous_port(
        owner_job_id=owner_job_id,
        now=now,
        expires_at=now + timedelta(hours=2),
    )
    host.gateway.v3_cache_values.clear()
    replayed = repository.claim_gang_rendezvous_port(
        owner_job_id=owner_job_id,
        now=now + timedelta(minutes=1),
        expires_at=now + timedelta(hours=3),
    )
    gang = repository.create_gang_set(
        root_job_id=owner_job_id,
        expected_members=2,
        rendezvous_master_port=claimed.lease.port,
    )
    bound = repository.bind_gang_rendezvous_port(
        lease_id=claimed.lease.lease_id,
        generation=claimed.lease.generation,
        gang_id=gang.id,
        now=now + timedelta(minutes=2),
    )
    bound_replay = repository.bind_gang_rendezvous_port(
        lease_id=claimed.lease.lease_id,
        generation=claimed.lease.generation,
        gang_id=gang.id,
        now=now + timedelta(minutes=3),
    )
    released = repository.release_gang_rendezvous_port(
        owner_job_id=owner_job_id,
        lease_id=claimed.lease.lease_id,
        generation=claimed.lease.generation,
        released_at=now + timedelta(hours=1),
    )
    release_replay = repository.release_gang_rendezvous_port(
        owner_job_id=owner_job_id,
        lease_id=claimed.lease.lease_id,
        generation=claimed.lease.generation,
        released_at=now + timedelta(hours=1),
    )

    assert claimed.replayed is False and claimed.reclaimed is False
    assert replayed.replayed is True
    assert replayed.lease.id == claimed.lease.id
    assert replayed.lease.port == claimed.lease.port
    assert replayed.lease.owner_job_id == claimed.lease.owner_job_id
    assert replayed.lease.lease_id == claimed.lease.lease_id
    assert replayed.lease.generation == claimed.lease.generation
    assert bound.gang_id == gang.id
    assert bound_replay == bound
    assert released.released is True and released.lease is not None
    assert released.lease.state == "released"
    assert release_replay.replayed is True and release_replay.released is False
    assert len(host.gateway.declared_v3_models["GangRendezvousPortLease"].rows) == 1


def test_v3_rendezvous_port_lease_late_release_cannot_delete_reassigned_owner():
    """迟到的释放不能删除已被新owner接管的同端口租约。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _rendezvous_port_lease_host()
    repository = SchedulerDataRepository(host.context().data)
    now = datetime.fromtimestamp(host.gateway.fixed_time, tz=timezone.utc)
    first_owner = str(uuid4())
    offset = _rendezvous_owner_offset(first_owner)
    second_owner = str(uuid4())
    while _rendezvous_owner_offset(second_owner) != offset:
        second_owner = str(uuid4())

    first = repository.claim_gang_rendezvous_port(
        owner_job_id=first_owner,
        now=now,
        expires_at=now + timedelta(hours=2),
    )
    repository.release_gang_rendezvous_port(
        owner_job_id=first_owner,
        lease_id=first.lease.lease_id,
        generation=first.lease.generation,
        released_at=now + timedelta(minutes=30),
    )
    second = repository.claim_gang_rendezvous_port(
        owner_job_id=second_owner,
        now=now + timedelta(minutes=31),
        expires_at=now + timedelta(hours=3),
    )
    late_release = repository.release_gang_rendezvous_port(
        owner_job_id=first_owner,
        lease_id=first.lease.lease_id,
        generation=first.lease.generation,
        released_at=now + timedelta(minutes=32),
    )

    assert second.lease.port == first.lease.port
    assert second.lease.generation == first.lease.generation + 1
    assert second.lease.lease_id != first.lease.lease_id
    assert second.lease.owner_job_id == second_owner
    assert late_release.stale is True and late_release.lease is None
    row = host.gateway.declared_v3_models["GangRendezvousPortLease"].rows[0]
    assert row["state"] == "active"
    assert row["owner_job_id"] == second_owner
    assert row["lease_id"] == second.lease.lease_id


def test_v3_rendezvous_port_release_by_gang_is_fenced_and_replay_safe():
    """按 gang 释放端口带围栏校验，重放安全不重复释放。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _rendezvous_port_lease_host(_gang_host())
    repository = SchedulerDataRepository(host.context().data)
    now = datetime.fromtimestamp(host.gateway.fixed_time, tz=timezone.utc)
    owner = str(uuid4())
    claimed = repository.claim_gang_rendezvous_port(
        owner_job_id=owner,
        now=now,
        expires_at=now + timedelta(hours=2),
    )
    gang = repository.create_gang_set(
        root_job_id=owner,
        expected_members=2,
        rendezvous_master_port=claimed.lease.port,
    )
    repository.bind_gang_rendezvous_port(
        lease_id=claimed.lease.lease_id,
        generation=claimed.lease.generation,
        gang_id=gang.id,
        now=now + timedelta(minutes=1),
    )

    released = repository.release_gang_rendezvous_port_for_gang(
        gang_id=gang.id,
        released_at=now + timedelta(minutes=2),
    )
    replayed = repository.release_gang_rendezvous_port_for_gang(
        gang_id=gang.id,
        released_at=now + timedelta(minutes=3),
    )

    assert released.released is True and released.lease is not None
    assert released.lease.gang_id == gang.id
    assert released.lease.active_owner_job_id is None
    assert replayed.replayed is True and replayed.released is False
    assert replayed.lease == released.lease


def test_v3_rendezvous_port_bind_and_release_retry_cas_conflicts_idempotently():
    """绑定与释放遇 CAS 冲突后重试成功，各自只回滚一次。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _rendezvous_port_lease_host(_gang_host())
    repository = SchedulerDataRepository(host.context().data)
    now = datetime.fromtimestamp(host.gateway.fixed_time, tz=timezone.utc)
    owner = str(uuid4())
    claimed = repository.claim_gang_rendezvous_port(
        owner_job_id=owner,
        now=now,
        expires_at=now + timedelta(hours=2),
    )
    gang = repository.create_gang_set(
        root_job_id=owner,
        expected_members=2,
        rendezvous_master_port=claimed.lease.port,
    )
    original_call_data = host.gateway.call_data
    remaining_failures = 1

    def call_data(model: str, operation: str, request: object):
        """对租约更新注入一次 CAS 冲突后放行。"""
        nonlocal remaining_failures
        if (
            remaining_failures
            and (model, operation) == ("GangRendezvousPortLease", "update")
        ):
            remaining_failures -= 1
            raise PluginConflictError("injected rendezvous CAS conflict")
        return original_call_data(model, operation, request)

    host.gateway.call_data = call_data
    bound = repository.bind_gang_rendezvous_port(
        lease_id=claimed.lease.lease_id,
        generation=claimed.lease.generation,
        gang_id=gang.id,
        now=now + timedelta(minutes=1),
    )
    remaining_failures = 1
    released = repository.release_gang_rendezvous_port(
        owner_job_id=owner,
        lease_id=claimed.lease.lease_id,
        generation=claimed.lease.generation,
        released_at=now + timedelta(hours=1),
    )

    assert bound.gang_id == gang.id
    assert released.released is True
    assert remaining_failures == 0
    assert sum(
        name == "data:_transaction:rollback"
        for name, _args, _kwargs in host.gateway.calls
    ) == 2


def test_v3_rendezvous_port_rejects_expired_bind_before_dispatch():
    """租约过期后拒绝绑定 gang，租约本身保持原状。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _rendezvous_port_lease_host(_gang_host())
    repository = SchedulerDataRepository(host.context().data)
    now = datetime.fromtimestamp(host.gateway.fixed_time, tz=timezone.utc)
    owner = str(uuid4())
    claimed = repository.claim_gang_rendezvous_port(
        owner_job_id=owner,
        now=now,
        expires_at=now + timedelta(hours=1),
    )
    gang = repository.create_gang_set(
        root_job_id=owner,
        expected_members=2,
        rendezvous_master_port=claimed.lease.port,
    )

    with pytest.raises(ValueError, match="租约已失效"):
        repository.bind_gang_rendezvous_port(
            lease_id=claimed.lease.lease_id,
            generation=claimed.lease.generation,
            gang_id=gang.id,
            now=now + timedelta(hours=1),
        )

    row = host.gateway.declared_v3_models["GangRendezvousPortLease"].rows[0]
    assert row["gang_id"] is None
    assert row["state"] == "active"


def test_v3_rendezvous_port_rejects_stale_update_version_and_rolls_back():
    """释放响应版本停留在旧值时判定不一致并回滚。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _rendezvous_port_lease_host()
    repository = SchedulerDataRepository(host.context().data)
    now = datetime.fromtimestamp(host.gateway.fixed_time, tz=timezone.utc)
    owner = str(uuid4())
    claimed = repository.claim_gang_rendezvous_port(
        owner_job_id=owner,
        now=now,
        expires_at=now + timedelta(hours=2),
    )
    original_call_data = host.gateway.call_data

    def call_data(model: str, operation: str, request: object):
        """把释放响应版本回退为申领时的旧版本。"""
        result = original_call_data(model, operation, request)
        if (model, operation) == ("GangRendezvousPortLease", "update"):
            return result._replace(
                fields={**dict(result.fields), "version": claimed.lease.version},
                version=claimed.lease.version,
            )
        return result

    host.gateway.call_data = call_data

    with pytest.raises(ValueError, match="释放响应不一致"):
        repository.release_gang_rendezvous_port(
            owner_job_id=owner,
            lease_id=claimed.lease.lease_id,
            generation=claimed.lease.generation,
            released_at=now + timedelta(hours=1),
        )

    row = host.gateway.declared_v3_models["GangRendezvousPortLease"].rows[0]
    assert row["state"] == "active"
    assert row["active_owner_job_id"] == owner
    assert row["version"] == claimed.lease.version


def test_v3_rendezvous_port_reconcile_expires_and_reclaims_without_cache():
    """对账使过期租约失效，同端口可被回收复用且代号递增。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _rendezvous_port_lease_host()
    repository = SchedulerDataRepository(host.context().data)
    now = datetime.fromtimestamp(host.gateway.fixed_time, tz=timezone.utc)
    owner = str(uuid4())
    first = repository.claim_gang_rendezvous_port(
        owner_job_id=owner,
        now=now,
        expires_at=now + timedelta(hours=1),
    )
    host.gateway.v3_cache_values.clear()

    reconciled = repository.reconcile_expired_gang_rendezvous_ports(
        now=now + timedelta(hours=1),
    )
    reclaimed = repository.claim_gang_rendezvous_port(
        owner_job_id=owner,
        now=now + timedelta(hours=1, seconds=1),
        expires_at=now + timedelta(hours=2),
    )

    assert tuple(item.lease_id for item in reconciled) == (first.lease.lease_id,)
    assert reconciled[0].state == "released"
    assert reclaimed.reclaimed is True
    assert reclaimed.lease.port == first.lease.port
    assert reclaimed.lease.generation == first.lease.generation + 1


def test_v3_gang_dispatch_preparation_binds_queue_and_gang_in_one_transaction():
    """Gang 派发准备在同事务内绑定队列条目与 Gang，重放不重复计数。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _gang_host(_queue_host())
    repository = SchedulerDataRepository(host.context().data)
    entry = repository.enqueue_queue_entry(job_id="job-a", priority=10)

    prepared = repository.prepare_gang_dispatch(
        entry_id=entry.id,
        expected_members=2,
        rendezvous_master_port=29400,
    )
    replayed = repository.prepare_gang_dispatch(
        entry_id=entry.id,
        expected_members=2,
        rendezvous_master_port=29400,
    )

    assert prepared.entry.state == "allocating"
    assert prepared.entry.gang_id == prepared.gang.id
    assert prepared.entry.attempts == 1
    assert replayed.gang.id == prepared.gang.id
    assert replayed.entry.id == prepared.entry.id
    assert replayed.entry.attempts == prepared.entry.attempts


def test_v3_gang_abort_uses_declared_reverse_members_and_releases_them_atomically():
    """Gang 中止经声明的反向关系原子释放全部成员队列与分配。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_gang_cleanup_host().context().data)
    entry = repository.enqueue_queue_entry(job_id="job-a", priority=10)
    prepared = repository.prepare_gang_dispatch(
        entry_id=entry.id,
        expected_members=2,
        rendezvous_master_port=29400,
    )
    repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id="gpu-a", mig_slice_id="")

    aborted = repository.abort_gang_and_release_members(prepared.gang.id)
    replayed = repository.abort_gang_and_release_members(prepared.gang.id)

    assert aborted.gang.state == "aborted"
    assert tuple(member.job_id for member in aborted.members) == ("job-a",)
    assert aborted.members[0].state == "done"
    assert aborted.members[0].last_error == "gang_cancelled"
    assert aborted.released_allocations == 1
    assert aborted.release_rendezvous_after_commit is True
    assert repository.list_job_gpu_allocations("job-a")[0].state == "released"
    assert replayed.released_allocations == 0
    assert replayed.release_rendezvous_after_commit is False
    assert replayed.already_aborted is True


def test_v3_gang_aware_cancellation_returns_only_post_commit_member_intents():
    """Gang 感知取消只返回提交后的成员意图，重放不重复。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.cancellation_v3 import (
        JobCancellationRequest,
        request_job_or_gang_cancellation,
    )

    repository = SchedulerDataRepository(_gang_cleanup_host().context().data)
    entry = repository.enqueue_queue_entry(job_id="job-a", priority=10)
    prepared = repository.prepare_gang_dispatch(
        entry_id=entry.id,
        expected_members=2,
        rendezvous_master_port=29400,
    )
    repository.reserve_gpu_allocation(
        job_id="job-a",
        gpu_device_id="gpu-a",
        mig_slice_id="",
    )

    result = request_job_or_gang_cancellation(
        repository,
        request=JobCancellationRequest("job-a"),
    )
    replay = request_job_or_gang_cancellation(
        repository,
        request=JobCancellationRequest("job-a"),
    )

    assert result.single is None
    assert result.gang is not None and result.gang.gang.id == prepared.gang.id
    assert result.runner_job_ids_after_commit == ("job-a",)
    assert result.release_rendezvous_after_commit is True
    assert result.gang.released_allocations == 1
    assert replay.gang is not None and replay.gang.already_aborted is True
    assert replay.runner_job_ids_after_commit == ()
    assert replay.release_rendezvous_after_commit is False


def test_v3_resource_pool_repository_replaces_only_its_own_members():
    """整体替换成员只影响目标资源池，同幂等键重放不产生新成员。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_resource_pool_host().context().data)
    first = repository.save_resource_pool(slug="high", name="High")
    second = repository.save_resource_pool(slug="low", name="Low")
    repository.replace_resource_pool_members(
        first,
        node_members=(("node-a", "primary"),),
        device_members=(("node-a", "gpu-0", "primary"),),
        idempotency_key="pool-high-v1",
    )
    repository.replace_resource_pool_members(
        first,
        node_members=(("node-a", "primary"),),
        device_members=(("node-a", "gpu-0", "primary"),),
        idempotency_key="pool-high-v1",
    )
    repository.replace_resource_pool_members(
        second,
        node_members=(("node-b", "secondary"),),
        device_members=(("node-b", "gpu-1", "secondary"),),
        idempotency_key="pool-low-v1",
    )
    repository.replace_resource_pool_members(
        first,
        node_members=(("node-c", "replacement"),),
        device_members=(),
        idempotency_key="pool-high-v2",
    )

    assert repository.list_resource_pool_nodes(first.id) == (("node-c", "replacement"),)
    assert repository.list_resource_pool_nodes(second.id) == (("node-b", "secondary"),)


def test_v3_resource_pool_repository_lists_and_deletes_only_the_named_pool():
    """按 slug 查询、列表与删除只作用于指定资源池。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_resource_pool_host().context().data)
    enabled = repository.save_resource_pool(
        slug="enabled",
        name="Enabled",
        description="shared production GPUs",
        enabled=True,
        vendor="nvidia",
    )
    disabled = repository.save_resource_pool(slug="disabled", name="Disabled", enabled=False)
    repository.replace_resource_pool_members(
        enabled,
        node_members=(("node-a", ""),),
        device_members=(("node-a", "gpu-0", "reserved"),),
        idempotency_key="pool-enabled-v1",
    )
    repository.replace_resource_pool_members(
        disabled,
        node_members=(("node-b", ""),),
        device_members=(("node-b", "gpu-1", ""),),
        idempotency_key="pool-disabled-v1",
    )

    fetched = repository.get_resource_pool_by_slug("enabled")
    assert fetched is not None
    assert fetched.id == enabled.id
    assert fetched.description == "shared production GPUs"
    assert fetched.vendor == "nvidia"
    assert tuple(pool.slug for pool in repository.list_resource_pools()) == ("enabled",)
    assert tuple(pool.slug for pool in repository.list_resource_pools(include_disabled=True)) == (
        "disabled", "enabled",
    )
    assert repository.list_resource_pool_devices(enabled.id) == (("node-a", "gpu-0", "reserved"),)

    assert repository.delete_resource_pool_by_slug("enabled") is True
    assert repository.get_resource_pool_by_slug("enabled") is None
    assert repository.list_resource_pool_nodes(enabled.id) == ()
    assert repository.list_resource_pool_nodes(disabled.id) == (("node-b", ""),)
    assert repository.delete_resource_pool_by_slug("enabled") is False


def test_v3_rendezvous_cache_uses_declared_secret_port_and_member_namespaces():
    """会合缓存按声明的密钥、端口与成员命名空间读写并遵守 TTL 上限。"""
    from backend.scheduler.rendezvous_cache import RendezvousNamespaceStore

    host = _rendezvous_cache_host()
    store = RendezvousNamespaceStore(host.context().cache)
    secret = "ab" * 16

    store.store_gang_secret("gang-a", secret, ttl_seconds=3600)
    assert store.get_gang_secret("gang-a") == secret
    assert store.claim_port(29500, ttl_seconds=7200) is True
    assert store.claim_port(29500, ttl_seconds=7200) is False
    store.release_port(29500)
    assert store.claim_port(29500, ttl_seconds=7200) is True
    assert store.claim_member_ready("gang-a", "runner-a") is True
    assert store.claim_member_ready("gang-a", "runner-a") is False
    assert store.claim_member_ready("gang-a", "runner-b") is True
    with pytest.raises(ValueError, match="TTL"):
        store.claim_member_ready("gang-a", "runner-c", ttl_seconds=24 * 3600 + 1)

    host.freeze_time(host.gateway.fixed_time + 3600)
    assert store.get_gang_secret("gang-a") is None
    with pytest.raises(ValueError, match="rendezvous secret"):
        store.store_gang_secret("gang-a", "not-a-hex-secret")


def test_v3_rendezvous_cache_allocates_next_declared_port_without_process_local_state():
    """端口分配按声明区间递增复用，不依赖进程内状态。"""
    from backend.scheduler.rendezvous_cache import RendezvousNamespaceStore

    host = _rendezvous_cache_host()
    store = RendezvousNamespaceStore(host.context().cache)

    first = store.allocate_port()
    second = store.allocate_port()
    store.release_port(first)
    replayed = store.allocate_port()

    assert (first, second, replayed) == (29500, 29501, 29500)
    host.freeze_time(host.gateway.fixed_time + 7200)
    assert store.allocate_port() == 29500


@pytest.mark.unit

def test_late_submission_and_priority_updates_cannot_change_allocating_dispatch_version():
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_queue_host().context().data)
    waiting = repository.upsert_submitted_queue_entry(job_id="job-preissue", priority=0)
    aged = repository.adjust_queue_entry_priority(job_id=waiting.job_id, priority=5)
    claimed = repository.claim_queue_entry(aged.entry.id)
    replay = repository.upsert_submitted_queue_entry(job_id=claimed.job_id, priority=0)
    assert replay.version == claimed.version and replay.priority == 5
    assert replay.state == "allocating"
    same = repository.adjust_queue_entry_priority(job_id=claimed.job_id, priority=5)
    assert same.entry.version == claimed.version
    with pytest.raises(ValueError, match="已分配"):
        repository.adjust_queue_entry_priority(job_id=claimed.job_id, priority=6)
    assert repository.get_queue_entry_by_job(claimed.job_id).version == claimed.version
