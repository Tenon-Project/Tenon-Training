from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import datetime, timezone

import pytest

from src.plugin_sdk.data import CreateRecord, PageDTO, RecordDTO, RecordKey
from src.plugin_sdk.errors import PluginConflictError

from test_v3_plugin_api_facade import _device, _host


pytestmark = pytest.mark.unit


def _forge_record(record: RecordDTO, *, field: str, value: object) -> RecordDTO:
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
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    before = repository.enqueue_queue_entry(job_id="job-priority-tamper", priority=3)
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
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
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    before = repository.enqueue_queue_entry(job_id="job-priority-race", priority=3)
    original_call_data = host.gateway.call_data

    def racing_call_data(repository_name: str, operation: str, request: object):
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
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    device = repository.save_gpu_device(_device())
    repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id=device.id, mig_slice_id="")
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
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
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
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
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    first, second = _two_resource_pools(repository)
    target_repository = (
        "GpuResourcePoolDevice" if operation == "devices" else "GpuResourcePoolNode"
    )
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, data_operation: str, request: object):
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
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    first, _second = _two_resource_pools(repository)
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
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
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    _two_resource_pools(repository)
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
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
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    first = repository.save_gpu_device(_device(accelerator_id="gpu-0"))
    second = repository.save_gpu_device(_device(accelerator_id="gpu-1"))
    repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id=first.id, mig_slice_id="")
    original_call_data = host.gateway.call_data
    updates = 0

    def forged_call_data(repository_name: str, operation: str, request: object):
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
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    first = repository.save_gpu_device(_device(accelerator_id="gpu-0"))
    second = repository.save_gpu_device(_device(accelerator_id="gpu-1"))
    _seed_allocation_rows(host, device_id=first.id, count=1, state="active")
    _seed_allocation_rows(host, device_id=second.id, count=1, state="active")
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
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
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    repository.save_gpu_device(_device(node_uuid="node-a", accelerator_id="gpu-0"))
    repository.save_gpu_device(_device(node_uuid="node-a", accelerator_id="gpu-1"))
    repository.save_gpu_device(_device(node_uuid="node-b", accelerator_id="gpu-0"))

    # Pool 1 owns single GPU gpu-0 on node-a (even if disabled, it reserves the GPU).
    repository.upsert_resource_pool_with_members(
        slug="pool-p4",
        name="Tesla P4",
        enabled=False,
        node_members=(),
        device_members=(("node-a", "gpu-0", ""),),
        created_by_user_id=7,
    )

    # Disjoint GPU gpu-1 on the same node-a is allowed in Pool 2.
    repository.upsert_resource_pool_with_members(
        slug="pool-v100",
        name="Tesla V100",
        enabled=True,
        node_members=(),
        device_members=(("node-a", "gpu-1", ""),),
        created_by_user_id=7,
    )

    # Duplicate single GPU across pools is rejected without leaking other pool names.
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

    # Whole-node claim on a node whose GPU is already in another pool is rejected.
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

    # Pool 3 claims whole-node node-b.
    repository.upsert_resource_pool_with_members(
        slug="pool-node-b",
        name="Node B Pool",
        node_members=(("node-b", ""),),
        device_members=(),
        created_by_user_id=7,
    )

    # Another pool claiming whole-node node-b or any GPU on node-b (including case/hyphen variants) is rejected.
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

    # replace_resource_pool_members also enforces cross-pool exclusivity (including whitespace variants).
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

    # Updating an existing pool with its own members succeeds without self-conflict.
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

    # Intra-pool duplicates across case/hyphen variants are also rejected.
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
    from backend.scheduler.repositories import SchedulerDataRepository
    from src.plugin_sdk.errors import PluginConflictError

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    repository.save_gpu_device(_device(node_uuid="node-a", accelerator_id="gpu-0"))
    original_call_data = host.gateway.call_data

    def conflict_on_guard_update(repository_name: str, operation: str, request: object):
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
