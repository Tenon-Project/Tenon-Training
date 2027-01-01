"""管理面仓储回归：优先级调整、资源池独占与批量状态的篡改回滚。"""
from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import datetime, timezone

import pytest

from src.plugin_sdk.data import CreateRecord, PageDTO, RecordDTO, RecordKey
from src.plugin_sdk.errors import PluginConflictError

from test_v3_plugin_api_facade import _device, _host


pytestmark = pytest.mark.unit


def _forge_record(record: RecordDTO, *, field: str, value: object) -> RecordDTO:
    """在指定字段上注入篡改值后重建记录。"""
    fields = dict(record.fields)
    fields[field] = value
    return RecordDTO(
        key=record.key,
        fields=fields,
        version=record.version,
        relations=record.relations,
        created=record.created,
    )


def test_v3_priority_adjustment_returns_frozen_transaction_result() -> None:
    """优先级调整在事务内执行并返回不可变结果对象。"""
    from backend.scheduler.repositories import QueuePriorityAdjustmentResult, SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    repository.enqueue_queue_entry(job_id="job-priority-result", priority=3)
    host.gateway.calls.clear()

    result = repository.adjust_queue_entry_priority(
        job_id="job-priority-result",
        priority=9,
    )

    assert isinstance(result, QueuePriorityAdjustmentResult)
    assert result.previous_priority == 3
    assert result.entry.priority == 9
    with pytest.raises(FrozenInstanceError):
        result.previous_priority = 4
    names = [name for name, _args, _kwargs in host.gateway.calls]
    assert names[:2] == ["data:_transaction:begin", "data:QueueEntry:list"]
    assert names[-1] == "data:_transaction:commit"


def test_v3_priority_adjustment_allows_same_value_cas() -> None:
    """优先级设为同值仍走 CAS 写入并递增版本。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_host().context().data)
    before = repository.enqueue_queue_entry(job_id="job-priority-same", priority=3)

    result = repository.adjust_queue_entry_priority(
        job_id="job-priority-same",
        priority=3,
    )

    assert result.previous_priority == result.entry.priority == 3
    assert result.entry.version == before.version + 1


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("job_id", "forged-job"),
        ("state", "done"),
        ("attempts", 9),
        ("last_error", "forged"),
        ("gang_id", "forged-gang"),
    ),
)
def test_v3_priority_adjustment_rejects_tampered_update_and_rolls_back(
    field: str,
    value: object,
    monkeypatch,
) -> None:
    """更新响应字段被篡改时拒绝并回滚，原优先级不变。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    before = repository.enqueue_queue_entry(job_id="job-priority-tamper", priority=3)
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        """在 update 响应上注入指定字段篡改。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name == "QueueEntry" and operation == "update":
            assert type(result) is RecordDTO
            return _forge_record(result, field=field, value=value)
        return result

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)

    with pytest.raises(ValueError, match="优先级"):
        repository.adjust_queue_entry_priority(job_id="job-priority-tamper", priority=10)

    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    current = repository.get_queue_entry_by_job("job-priority-tamper")
    assert current is not None
    assert (current.priority, current.version) == (3, before.version)


def test_v3_priority_adjustment_concurrent_version_change_rolls_back(monkeypatch) -> None:
    """更新期间并发版本变化触发 CAS 冲突并回滚。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    before = repository.enqueue_queue_entry(job_id="job-priority-race", priority=3)
    original_call_data = host.gateway.call_data

    def racing_call_data(repository_name: str, operation: str, request: object):
        """在 update 前把行版本前移，制造并发竞争。"""
        if repository_name == "QueueEntry" and operation == "update":
            row = next(
                item
                for item in host.gateway.declared_v3_models["QueueEntry"].rows
                if item["job_id"] == "job-priority-race"
            )
            row["version"] += 1
        return original_call_data(repository_name, operation, request)

    monkeypatch.setattr(host.gateway, "call_data", racing_call_data)

    with pytest.raises(PluginConflictError):
        repository.adjust_queue_entry_priority(job_id="job-priority-race", priority=10)

    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    current = repository.get_queue_entry_by_job("job-priority-race")
    assert current is not None
    assert (current.priority, current.version) == (3, before.version)


@pytest.mark.parametrize("malformation", ("page", "device_relation"))
def test_v3_management_allocation_query_rejects_tampered_page_or_device_relation(
    malformation: str,
    monkeypatch,
) -> None:
    """分配分页元数据或设备关系被篡改时拒绝返回。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    device = repository.save_gpu_device(_device())
    repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id=device.id, mig_slice_id="")
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        """篡改分配 list 响应的总数或设备关系主键。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name != "GpuAllocation" or operation != "list":
            return result
        assert type(result) is PageDTO and result.records
        if malformation == "page":
            return PageDTO(result.records, result.total + 1, result.page, result.page_size)
        record = result.records[0]
        device_record = record.relations["device"]
        assert type(device_record) is RecordDTO
        forged_device = RecordDTO(
            key=RecordKey("forged-device"),
            fields=device_record.fields,
            version=device_record.version,
            created=device_record.created,
        )
        return PageDTO(
            (
                RecordDTO(
                    key=record.key,
                    fields=record.fields,
                    version=record.version,
                    relations={"device": forged_device},
                    created=record.created,
                ),
            ),
            result.total,
            result.page,
            result.page_size,
        )

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)

    with pytest.raises(ValueError, match="分配"):
        repository.list_active_gpu_allocation_page(node_uuid="node-a", limit=20, offset=0)


def test_v3_management_pool_snapshot_rejects_tampered_member_relation(monkeypatch) -> None:
    """成员关系分页总数被篡改时快照与容量查询均拒绝。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    repository.upsert_resource_pool_with_members(
        slug="primary",
        name="Primary",
        node_members=(("node-a", ""),),
        device_members=(),
        created_by_user_id=7,
    )
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        """把资源池 list 响应里的节点成员关系总数加一。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name != "GpuResourcePool" or operation != "list":
            return result
        assert type(result) is PageDTO and result.records
        record = result.records[0]
        relation = record.relations["node_members"]
        assert type(relation) is PageDTO
        forged_relation = PageDTO(
            relation.records,
            relation.total + 1,
            relation.page,
            relation.page_size,
        )
        forged = RecordDTO(
            key=record.key,
            fields=record.fields,
            version=record.version,
            relations={**dict(record.relations), "node_members": forged_relation},
            created=record.created,
        )
        return PageDTO((forged,), result.total, result.page, result.page_size)

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)

    with pytest.raises(ValueError, match="资源池"):
        repository.list_resource_pool_management_snapshots(include_disabled=True)
    with pytest.raises(ValueError, match="资源池"):
        repository.list_resource_pool_capacities(include_disabled=True)


@pytest.mark.parametrize("member_kind", ("node", "device"))
@pytest.mark.parametrize(
    "malformation",
    ("invalid_key", "version_mismatch", "unordered", "duplicate_id"),
)
def test_v3_management_pool_relation_uses_strict_shared_member_decoder(
    member_kind: str,
    malformation: str,
    monkeypatch,
) -> None:
    """成员关系分页经共享解码器严格校验，非法键或乱序被拒绝。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    repository.upsert_resource_pool_with_members(
        slug="decoder",
        name="Decoder",
        node_members=(("node-a", "a"), ("node-b", "b")),
        device_members=(("node-a", "gpu-0", "a"), ("node-b", "gpu-1", "b")),
        created_by_user_id=7,
    )
    relation_name = "node_members" if member_kind == "node" else "device_members"
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        """在成员关系分页上注入非法键、版本错位、乱序或重复主键。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name != "GpuResourcePool" or operation != "list" or not result.records:
            return result
        pool_record = result.records[0]
        relation = pool_record.relations[relation_name]
        assert type(relation) is PageDTO and len(relation.records) == 2
        records = list(relation.records)
        if malformation == "invalid_key":
            current = records[0]
            records[0] = RecordDTO(
                key=RecordKey(-1),
                fields=current.fields,
                version=current.version,
                created=current.created,
            )
        elif malformation == "version_mismatch":
            records[0] = _forge_record(
                records[0],
                field="version",
                value=records[0].version + 1,
            )
        elif malformation == "unordered":
            records.reverse()
        else:
            current = records[1]
            records[1] = RecordDTO(
                key=records[0].key,
                fields=current.fields,
                version=current.version,
                created=current.created,
            )
        forged_relation = PageDTO(
            tuple(records),
            relation.total,
            relation.page,
            relation.page_size,
        )
        forged_pool = RecordDTO(
            key=pool_record.key,
            fields=pool_record.fields,
            version=pool_record.version,
            relations={**dict(pool_record.relations), relation_name: forged_relation},
            created=pool_record.created,
        )
        return PageDTO((forged_pool,), result.total, result.page, result.page_size)

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)

    with pytest.raises(ValueError, match="资源池"):
        repository.list_resource_pool_management_snapshots(include_disabled=True)


def test_v3_pool_member_decoder_preserves_int_and_string_record_key_types(monkeypatch) -> None:
    """成员解码保留主键原始类型，不把整数键统一成字符串。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    snapshot = repository.upsert_resource_pool_with_members(
        slug="key-types",
        name="Key types",
        node_members=(("node-a", "a"), ("node-b", "b")),
        device_members=(),
        created_by_user_id=7,
    )
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        """把成员记录主键替换为整数与字符串两种形态。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name != "GpuResourcePoolNode" or operation != "list":
            return result
        assert type(result) is PageDTO and len(result.records) == 2
        records = tuple(
            RecordDTO(
                key=RecordKey(key),
                fields=record.fields,
                version=record.version,
                created=record.created,
            )
            for key, record in zip((1, "1"), result.records, strict=True)
        )
        return PageDTO(records, result.total, result.page, result.page_size)

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)
    members = repository._strict_pool_member_records(
        repository._repository("GpuResourcePoolNode"),
        pool_id=snapshot.pool.id,
        member_kind="node",
    )

    assert tuple(member.id for member in members) == (1, "1")


@pytest.mark.parametrize("member_key", (7, "member-created"))
def test_v3_pool_member_create_accepts_exact_sdk_record_key_types(
    member_key: int | str,
    monkeypatch,
) -> None:
    """成员创建接受 SDK 允许的精确实例主键类型。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        """把成员创建响应的主键替换为参数化类型。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name == "GpuResourcePoolNode" and operation == "create":
            return RecordDTO(
                key=RecordKey(member_key),
                fields=result.fields,
                version=result.version,
                created=result.created,
            )
        return result

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)

    snapshot = repository.upsert_resource_pool_with_members(
        slug=f"create-key-{type(member_key).__name__}",
        name="Create key",
        node_members=(("node-a", ""),),
        device_members=(),
        created_by_user_id=7,
    )

    assert snapshot.node_members == (("node-a", ""),)


@pytest.mark.parametrize("tamper_target", ("pool_update", "second_member_create"))
def test_v3_management_pool_upsert_rejects_tampered_write_and_rolls_back(
    tamper_target: str,
    monkeypatch,
) -> None:
    """资源池更新或成员创建响应被篡改时整笔回滚到变更前状态。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    repository.upsert_resource_pool_with_members(
        slug="primary",
        name="Before",
        node_members=(("node-old", ""),),
        device_members=(),
        created_by_user_id=7,
    )
    original_call_data = host.gateway.call_data
    member_creates = 0

    def forged_call_data(repository_name: str, operation: str, request: object):
        """按参数化目标篡改资源池更新或第二次成员创建响应。"""
        nonlocal member_creates
        result = original_call_data(repository_name, operation, request)
        if tamper_target == "pool_update" and repository_name == "GpuResourcePool" and operation == "update":
            assert type(result) is RecordDTO
            return _forge_record(result, field="name", value="forged")
        if repository_name == "GpuResourcePoolNode" and operation == "create":
            member_creates += 1
            if tamper_target == "second_member_create" and member_creates == 2:
                assert type(result) is RecordDTO
                return _forge_record(result, field="node_uuid", value="forged-node")
        return result

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="资源池"):
        repository.upsert_resource_pool_with_members(
            slug="primary",
            name="After",
            node_members=(("node-a", ""), ("node-b", "")),
            device_members=(),
            created_by_user_id=7,
        )

    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    snapshot = repository.list_resource_pool_management_snapshots(include_disabled=True)[0]
    assert snapshot.pool.name == "Before"
    assert snapshot.node_members == (("node-old", ""),)
    assert [name for name, _args, _kwargs in host.gateway.calls if name.startswith("data:_transaction:")][:2] == [
        "data:_transaction:begin",
        "data:_transaction:rollback",
    ]


def _two_resource_pools(repository):
    """创建两个各含一个节点与一张卡成员的资源池并返回快照。"""
    first = repository.upsert_resource_pool_with_members(
        slug="first",
        name="First",
        node_members=(("node-a", "first-node"),),
        device_members=(("node-a", "gpu-0", "first-device"),),
        created_by_user_id=7,
    )
    second = repository.upsert_resource_pool_with_members(
        slug="second",
        name="Second",
        node_members=(("node-b", "second-node"),),
        device_members=(("node-b", "gpu-1", "second-device"),),
        created_by_user_id=8,
    )
    return first, second


@pytest.mark.parametrize("operation", ("nodes", "devices", "capacity", "delete"))
def test_v3_pool_member_owner_tamper_fails_closed_before_delete(
    operation: str,
    monkeypatch,
) -> None:
    """成员归属被改成别的资源池时相关操作一律失败关闭。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    first, second = _two_resource_pools(repository)
    target_repository = (
        "GpuResourcePoolDevice" if operation == "devices" else "GpuResourcePoolNode"
    )
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, data_operation: str, request: object):
        """把成员记录的归属资源池改成第二个池。"""
        result = original_call_data(repository_name, data_operation, request)
        if repository_name != target_repository or data_operation != "list":
            return result
        assert type(result) is PageDTO
        if not result.records:
            return result
        record = result.records[0]
        forged = _forge_record(record, field="pool", value=second.pool.id)
        return PageDTO((forged, *result.records[1:]), result.total, result.page, result.page_size)

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="资源池"):
        if operation == "nodes":
            repository.list_resource_pool_nodes(first.pool.id)
        elif operation == "devices":
            repository.list_resource_pool_devices(first.pool.id)
        elif operation == "capacity":
            repository.list_resource_pool_capacities(slug="first")
        else:
            repository.delete_resource_pool_by_slug("first")

    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    assert repository.get_resource_pool_by_slug("first") is not None
    assert repository.get_resource_pool_by_slug("second") is not None
    assert repository.list_resource_pool_nodes(first.pool.id) == (("node-a", "first-node"),)


def test_v3_pool_delete_rejects_tampered_member_page_and_rolls_back(monkeypatch) -> None:
    """成员分页总数被篡改时删除被拒绝，资源池与成员完整保留。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    first, _second = _two_resource_pools(repository)
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        """把成员分页响应的总数加一。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name == "GpuResourcePoolNode" and operation == "list" and result.records:
            return PageDTO(result.records, result.total + 1, result.page, result.page_size)
        return result

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)

    with pytest.raises(ValueError, match="资源池"):
        repository.delete_resource_pool_by_slug("first")

    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    assert repository.get_resource_pool_by_slug("first") is not None
    assert repository.list_resource_pool_nodes(first.pool.id) == (("node-a", "first-node"),)


def test_v3_pool_get_by_slug_rejects_wrong_slug_projection(monkeypatch) -> None:
    """按 slug 查询返回的记录 slug 不匹配时拒绝。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    _two_resource_pools(repository)
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        """把返回记录的 slug 改成另一个资源池的 slug。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name == "GpuResourcePool" and operation == "list" and result.records:
            forged = _forge_record(result.records[0], field="slug", value="second")
            return PageDTO((forged,), result.total, result.page, result.page_size)
        return result

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)

    with pytest.raises(ValueError, match="资源池"):
        repository.get_resource_pool_by_slug("first")


@pytest.mark.parametrize("slug", ("资源池", "é", "a.b", "with space"))
def test_v3_repository_resource_pool_slug_is_ascii_before_data_access(slug: str) -> None:
    """资源池 slug 必须为 ASCII，非法字符在访问数据层前被拒绝。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="slug"):
        repository.save_resource_pool(slug=slug, name="Invalid")

    assert not [name for name, _args, _kwargs in host.gateway.calls if name.startswith("data:")]


@pytest.mark.parametrize("tamper_target", ("device_page", "allocation_page", "second_update"))
def test_v3_management_gpu_batch_state_rejects_tampered_host_and_rolls_back(
    tamper_target: str,
    monkeypatch,
) -> None:
    """批量改卡状态时任一分页或更新响应被篡改都整批回滚。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    first = repository.save_gpu_device(_device(accelerator_id="gpu-0"))
    second = repository.save_gpu_device(_device(accelerator_id="gpu-1"))
    repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id=first.id, mig_slice_id="")
    original_call_data = host.gateway.call_data
    updates = 0

    def forged_call_data(repository_name: str, operation: str, request: object):
        """按参数化目标篡改设备/分配分页总数或第二次更新状态。"""
        nonlocal updates
        result = original_call_data(repository_name, operation, request)
        if repository_name == "GpuDevice" and operation == "list":
            assert type(result) is PageDTO
            if tamper_target == "device_page":
                return PageDTO(result.records, result.total + 1, result.page, result.page_size)
        if (
            repository_name == "GpuAllocation"
            and operation == "list"
            and tamper_target == "allocation_page"
        ):
            assert type(result) is PageDTO
            return PageDTO(result.records, result.total + 1, result.page, result.page_size)
        if repository_name == "GpuDevice" and operation == "update":
            updates += 1
            if tamper_target == "second_update" and updates == 2:
                assert type(result) is RecordDTO
                return _forge_record(result, field="state", value="online")
        return result

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)

    with pytest.raises(ValueError, match="GPU"):
        repository.set_gpu_devices_state(node_uuid="node-a", accelerator_id=None, state="drain")

    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    assert repository.get_gpu_device(first.id).state == "online"
    assert repository.get_gpu_device(second.id).state == "online"


def _seed_allocation_rows(
    host,
    *,
    device_id: str,
    count: int,
    state: str,
) -> None:
    """按幂等键批量写入指定状态的 GPU 分配行。"""
    allocations = host.context().data.repository("GpuAllocation")
    released_at = datetime(2026, 7, 16, tzinfo=timezone.utc) if state == "released" else None
    for index in range(count):
        allocations.create(
            CreateRecord({
                "gpu_device": device_id,
                "job_id": f"seed-job-{state}-{index}",
                "state": state,
                "mig_slice_id": f"slice-{index}",
                "released_at": released_at,
            }),
            idempotency_key=f"seed:{state}:{device_id}:{index}",
        )


def test_v3_gpu_state_ignores_more_than_500_released_history_and_uses_active_query() -> None:
    """改卡状态只查活跃分配，超量已释放历史不影响结果。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    device = repository.save_gpu_device(_device())
    _seed_allocation_rows(host, device_id=device.id, count=501, state="released")
    host.gateway.calls.clear()

    result = repository.set_gpu_devices_state(
        node_uuid="node-a",
        accelerator_id=None,
        state="drain",
    )

    assert result.changes[0].active_job_ids == ()
    device_lists = [
        args[0]
        for name, args, _kwargs in host.gateway.calls
        if name == "data:GpuDevice:list"
    ]
    allocation_lists = [
        args[0]
        for name, args, _kwargs in host.gateway.calls
        if name == "data:GpuAllocation:list"
    ]
    assert len(device_lists) == 1 and device_lists[0].include == ()
    assert len(allocation_lists) == 1
    assert {(item.field, item.operator) for item in allocation_lists[0].filters} == {
        ("gpu_device", "in"),
        ("state", "in"),
    }


def test_v3_gpu_state_rejects_more_than_500_active_allocations_without_updates() -> None:
    """活跃分配超过单页上限时先拒绝，不产生任何状态更新。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    device = repository.save_gpu_device(_device())
    _seed_allocation_rows(host, device_id=device.id, count=501, state="active")
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="GPU.*分配|分配.*500"):
        repository.set_gpu_devices_state(
            node_uuid="node-a",
            accelerator_id=None,
            state="drain",
        )

    assert repository.get_gpu_device(device.id).state == "online"
    assert "data:GpuDevice:update" not in [
        name for name, _args, _kwargs in host.gateway.calls
    ]


@pytest.mark.parametrize("tamper", ("duplicate", "cross_device", "unordered"))
def test_v3_gpu_state_rejects_tampered_active_allocation_batch_before_updates(
    tamper: str,
    monkeypatch,
) -> None:
    """活跃分配批次重复、越界或乱序时在更新前拒绝。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    first = repository.save_gpu_device(_device(accelerator_id="gpu-0"))
    second = repository.save_gpu_device(_device(accelerator_id="gpu-1"))
    _seed_allocation_rows(host, device_id=first.id, count=1, state="active")
    _seed_allocation_rows(host, device_id=second.id, count=1, state="active")
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        """在活跃分配分页上注入重复、越界卡号或乱序。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name != "GpuAllocation" or operation != "list":
            return result
        assert type(result) is PageDTO and len(result.records) == 2
        if tamper == "duplicate":
            return PageDTO(
                (result.records[0], result.records[0]),
                2,
                result.page,
                result.page_size,
            )
        if tamper == "cross_device":
            forged = _forge_record(
                result.records[0],
                field="gpu_device",
                value="outside-selected-set",
            )
            return PageDTO(
                (forged, result.records[1]),
                result.total,
                result.page,
                result.page_size,
            )
        return PageDTO(
            tuple(reversed(result.records)),
            result.total,
            result.page,
            result.page_size,
        )

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="GPU.*分配|分配.*无效"):
        repository.set_gpu_devices_state(
            node_uuid="node-a",
            accelerator_id=None,
            state="drain",
        )

    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    assert repository.get_gpu_device(first.id).state == "online"
    assert repository.get_gpu_device(second.id).state == "online"
    assert "data:GpuDevice:update" not in [
        name for name, _args, _kwargs in host.gateway.calls
    ]


@pytest.mark.parametrize(
    "node_uuid",
    (True, 7, " node-a", "node-a ", "node\n", "\ud800", "x" * 129),
)
def test_v3_allocation_page_rejects_non_exact_node_uuid_before_data_access(
    node_uuid: object,
) -> None:
    """分配分页的 node_uuid 必须精确匹配，非法值不触达数据层。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="node_uuid"):
        repository.list_active_gpu_allocation_page(
            node_uuid=node_uuid,
            limit=20,
            offset=0,
        )

    assert not [name for name, _args, _kwargs in host.gateway.calls if name.startswith("data:")]


def test_v3_allocation_pages_and_pool_capacity_include_rows_beyond_500() -> None:
    """跨池分配超过一页时，按完整快照计算容量和分页总数。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    for index in range(500):
        device = repository.save_gpu_device(_device(node_uuid="node-a", accelerator_id=f"gpu-{index}"))
        repository.reserve_gpu_allocation(job_id=f"job-a-{index}", gpu_device_id=device.id, mig_slice_id="")
    host.freeze_time(host.gateway.fixed_time + 1)
    for index in range(2):
        device = repository.save_gpu_device(_device(node_uuid="node-b", accelerator_id=f"gpu-{index}"))
        repository.reserve_gpu_allocation(job_id=f"job-b-{index}", gpu_device_id=device.id, mig_slice_id="")
        host.freeze_time(host.gateway.fixed_time + 1)
    repository.save_gpu_device(_device(node_uuid="node-b", accelerator_id="gpu-free"))
    repository.upsert_resource_pool_with_members(
        slug="later",
        name="Later",
        node_members=(("node-b", ""),),
        device_members=(),
        created_by_user_id=7,
    )

    all_page = repository.list_active_gpu_allocation_page(node_uuid=None, limit=2, offset=500)
    assert all_page.total == 502
    assert [item.allocation.job_id for item in all_page.items] == ["job-b-0", "job-b-1"]
    node_page = repository.list_active_gpu_allocation_page(node_uuid="node-b", limit=1, offset=1)
    assert node_page.total == 2
    assert [item.allocation.job_id for item in node_page.items] == ["job-b-1"]
    pool_page = repository.list_resource_pool_allocation_page(slug="later", limit=1, offset=1)
    assert pool_page.total == 2
    assert [item.allocation.job_id for item in pool_page.items] == ["job-b-1"]
    capacity = repository.list_resource_pool_management_snapshots()
    assert len(capacity) == 1
    assert capacity[0].total_capacity == 3
    assert capacity[0].idle_capacity == 1


@pytest.mark.parametrize(
    ("slug", "limit", "offset"),
    (
        (True, 20, 0),
        (7, 20, 0),
        ("资源池", 20, 0),
        ("é", 20, 0),
        ("a.b", 20, 0),
        ("with space", 20, 0),
        ("primary", True, 0),
        ("primary", 0, 0),
        ("primary", 501, 0),
        ("primary", 1.0, 0),
        ("primary", 20, True),
        ("primary", 20, -1),
        ("primary", 20, 1_000_001),
        ("primary", 20, 1.0),
    ),
)
def test_v3_resource_pool_allocation_inputs_fail_before_data_access(
    slug: object,
    limit: object,
    offset: object,
) -> None:
    """资源池分配分页的 slug、限量与偏移非法时在数据层前失败。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="资源池|slug|limit|offset|分页"):
        repository.list_resource_pool_allocation_page(
            slug=slug,  # type: ignore[arg-type]
            limit=limit,  # type: ignore[arg-type]
            offset=offset,  # type: ignore[arg-type]
        )

    assert not [name for name, _args, _kwargs in host.gateway.calls if name.startswith("data:")]


@pytest.mark.parametrize("tamper_target", ("second_allocation", "queue_update"))
def test_v3_management_requeue_rejects_tampered_write_and_rolls_back(
    tamper_target: str,
    monkeypatch,
) -> None:
    """重新入队时任一分配或队列更新被篡改都回滚到原状态。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    first = repository.save_gpu_device(_device(accelerator_id="gpu-0"))
    second = repository.save_gpu_device(_device(accelerator_id="gpu-1"))
    entry = repository.enqueue_queue_entry(job_id="job-requeue", priority=1)
    repository.claim_queue_entry(entry.id)
    repository.reserve_gpu_allocation(job_id="job-requeue", gpu_device_id=first.id, mig_slice_id="")
    repository.reserve_gpu_allocation(job_id="job-requeue", gpu_device_id=second.id, mig_slice_id="")
    original_call_data = host.gateway.call_data
    allocation_updates = 0

    def forged_call_data(repository_name: str, operation: str, request: object):
        """按参数化目标篡改第二次分配更新或队列更新响应。"""
        nonlocal allocation_updates
        result = original_call_data(repository_name, operation, request)
        if repository_name == "GpuAllocation" and operation == "update":
            allocation_updates += 1
            if tamper_target == "second_allocation" and allocation_updates == 2:
                assert type(result) is RecordDTO
                return _forge_record(result, field="job_id", value="forged-job")
        if tamper_target == "queue_update" and repository_name == "QueueEntry" and operation == "update":
            assert type(result) is RecordDTO
            return RecordDTO(
                key=RecordKey("forged-entry"),
                fields=result.fields,
                version=result.version,
                created=result.created,
            )
        return result

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)

    with pytest.raises(ValueError, match="队列|分配"):
        repository.requeue_queue_entry(job_id="job-requeue")

    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    current = repository.get_queue_entry_by_job("job-requeue")
    assert current is not None and current.state == "allocating"
    assert tuple(item.state for item in repository.list_job_gpu_allocations("job-requeue")) == (
        "reserved",
        "reserved",
    )


def test_v3_management_pool_upsert_enforces_cross_pool_member_exclusivity() -> None:
    """资源池成员跨池独占：单卡与整节点声明互斥且错误不泄漏他池信息。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    repository.save_gpu_device(_device(node_uuid="node-a", accelerator_id="gpu-0"))
    repository.save_gpu_device(_device(node_uuid="node-a", accelerator_id="gpu-1"))
    repository.save_gpu_device(_device(node_uuid="node-b", accelerator_id="gpu-0"))

    # 池一独占 node-a 上的单卡 gpu-0（即使停用也算占用）。
    repository.upsert_resource_pool_with_members(
        slug="pool-p4",
        name="Tesla P4",
        enabled=False,
        node_members=(),
        device_members=(("node-a", "gpu-0", ""),),
        created_by_user_id=7,
    )

    # 同一 node-a 上互不重叠的 gpu-1 允许划入池二。
    repository.upsert_resource_pool_with_members(
        slug="pool-v100",
        name="Tesla V100",
        enabled=True,
        node_members=(),
        device_members=(("node-a", "gpu-1", ""),),
        created_by_user_id=7,
    )

    # 单卡跨池重复声明被拒绝，且错误信息不泄漏其它池名。
    with pytest.raises(ValueError, match="已分配至其他资源池") as dup_gpu_exc:
        repository.upsert_resource_pool_with_members(
            slug="pool-dup-gpu",
            name="Dup GPU",
            node_members=(),
            device_members=(("node-a", "gpu-0", ""),),
            created_by_user_id=7,
        )
    assert "Tesla P4" not in str(dup_gpu_exc.value)
    assert "pool-p4" not in str(dup_gpu_exc.value)

    # 节点上已有卡属于其它池时，整节点声明被拒绝。
    with pytest.raises(ValueError, match="已有 GPU 分配至其他资源池") as whole_exc:
        repository.upsert_resource_pool_with_members(
            slug="pool-whole-conflict",
            name="Whole Conflict",
            node_members=(("node-a", ""),),
            device_members=(),
            created_by_user_id=7,
        )
    assert "Tesla P4" not in str(whole_exc.value)
    assert "node-a" not in str(whole_exc.value)

    # 池三整节点声明 node-b。
    repository.upsert_resource_pool_with_members(
        slug="pool-node-b",
        name="Node B Pool",
        node_members=(("node-b", ""),),
        device_members=(),
        created_by_user_id=7,
    )

    # 其它池声明 node-b 整节点或 node-b 上任意卡（含大小写与连字符变体）都被拒绝。
    with pytest.raises(ValueError, match="已有 GPU 分配至其他资源池"):
        repository.upsert_resource_pool_with_members(
            slug="pool-node-b-dup",
            name="Node B Dup",
            node_members=(("NODEB", ""),),
            device_members=(),
            created_by_user_id=7,
        )
    with pytest.raises(ValueError, match="已分配至其他资源池"):
        repository.upsert_resource_pool_with_members(
            slug="pool-node-b-gpu",
            name="Node B GPU",
            node_members=(),
            device_members=(("NODE-B", "gpu-0", ""),),
            created_by_user_id=7,
        )

    # 整体替换成员同样强制跨池独占（含首尾空白变体）。
    pool_c = repository.save_resource_pool(
        slug="pool-c",
        name="Pool C",
        description="",
        enabled=True,
        accelerator_backend="cuda",
        vendor="nvidia",
        architecture="ampere",
        generation="ampere",
        sdk_family="cuda",
        min_sdk_version="12.2",
        min_compute_capability="8.0",
        created_by_user_id=7,
    )
    with pytest.raises(ValueError, match="已有 GPU 分配至其他资源池"):
        repository.replace_resource_pool_members(
            pool_c,
            node_members=((" node-b ", ""),),
            device_members=(),
            idempotency_key="replace-conflict-node",
        )
    with pytest.raises(ValueError, match="已分配至其他资源池"):
        repository.replace_resource_pool_members(
            pool_c,
            node_members=(),
            device_members=((" node-a ", " gpu-0 ", ""),),
            idempotency_key="replace-conflict-gpu",
        )

    # 用自身既有成员更新既有池不会自相冲突。
    updated = repository.upsert_resource_pool_with_members(
        slug="pool-p4",
        name="Tesla P4 Updated",
        enabled=True,
        node_members=(),
        device_members=(("node-a", "gpu-0", ""),),
        created_by_user_id=7,
    )
    assert updated.pool.name == "Tesla P4 Updated"
    assert updated.device_members == (("node-a", "gpu-0", ""),)

    # 同一池内跨大小写与连字符变体的重复成员也被拒绝。
    with pytest.raises(ValueError, match="节点成员无效或重复"):
        repository.upsert_resource_pool_with_members(
            slug="pool-intra-node-dup",
            name="Intra Node Dup",
            node_members=(("node-c", ""), ("NODE-C", "")),
            device_members=(),
            created_by_user_id=7,
        )
    with pytest.raises(ValueError, match="设备成员重复"):
        repository.upsert_resource_pool_with_members(
            slug="pool-intra-dev-dup",
            name="Intra Dev Dup",
            node_members=(),
            device_members=(("node-c", "gpu-0", ""), ("NODEC", "gpu-0", "")),
            created_by_user_id=7,
        )


def test_v3_management_pool_upsert_serializes_concurrent_node_guard_conflicts(monkeypatch) -> None:
    """节点算力守卫并发冲突时池成员变更报并发冲突而非静默覆盖。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from src.plugin_sdk.errors import PluginConflictError

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    repository.save_gpu_device(_device(node_uuid="node-a", accelerator_id="gpu-0"))
    original_call_data = host.gateway.call_data

    def conflict_on_guard_update(repository_name: str, operation: str, request: object):
        """在节点守卫更新时注入版本冲突。"""
        if repository_name == "NodeComputeGuard" and operation == "update":
            raise PluginConflictError("concurrent guard version mismatch")
        return original_call_data(repository_name, operation, request)

    monkeypatch.setattr(host.gateway, "call_data", conflict_on_guard_update)

    with pytest.raises(ValueError, match="并发冲突"):
        repository.upsert_resource_pool_with_members(
            slug="pool-race",
            name="Race Pool",
            node_members=(("node-a", ""),),
            device_members=(),
            created_by_user_id=7,
        )


@pytest.mark.parametrize(
    ('field', 'value'),
    [('total_memory_bytes', '8192'), ('mig_enabled', 'false')],
)
def test_gpu_inventory_single_read_keeps_strict_online_device_validation(field, value, monkeypatch):
    """The reduced inventory round trips must not skip prior management DTO checks."""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    repository.save_gpu_device(_device())
    original_call = host.gateway.call_data
    calls = 0

    def corrupt(repository_name, operation, request):
        nonlocal calls
        response = original_call(repository_name, operation, request)
        if repository_name == 'GpuDevice' and operation == 'list':
            calls += 1
            return PageDTO(
                (_forge_record(response.records[0], field=field, value=value),),
                response.total, response.page, response.page_size,
            )
        return response

    monkeypatch.setattr(host.gateway, 'call_data', corrupt)
    with pytest.raises(ValueError, match='资源池 GPU 能力快照无效'):
        repository.list_gpu_devices(strict_online=True)
    assert calls == 1
