"""GPU 清单同步仓储加固回归：批次校验、幂等键与伪造响应回滚。"""
from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta

import pytest

from src.plugin_sdk.data import PageDTO, RecordDTO, RecordKey
from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit


class _RecordKeySubclass(RecordKey):
    """RecordKey 子类，用于验证记录键类型必须精确匹配。"""

    __slots__ = ()


class _TextSubclass(str):
    """模拟值相同但 exact type 不同的恶意 host 文本。"""


def inventory_host() -> FakeHost:
    """构造只暴露 GpuDevice 声明式数据契约的测试宿主。"""

    fields = {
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
    }
    host = FakeHost(plugin_id="training-scheduler").declare_model(
        "GpuDevice",
        fields=fields,
        operations=("get", "list", "create", "update"),
        readable_fields=tuple(field for field in fields if field != "id"),
        writable_fields=tuple(
            field
            for field in fields
            if field not in {"id", "version", "idempotency_key"}
        ),
        filters={
            "state": ("eq",),
            "node_uuid": ("eq",),
            "accelerator_id": ("eq",),
        },
        ordering=("node_uuid", "accelerator_id", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
    )
    original_call_data = host.gateway.call_data

    def iso_record(record: RecordDTO) -> RecordDTO:
        """把记录中的时间字段转为 ISO 字符串，模拟序列化边界。"""
        fields = {
            field_name: (
                value.isoformat()
                if field_name in {"created_at", "updated_at"}
                and type(value) is datetime
                else value
            )
            for field_name, value in record.fields.items()
        }
        return RecordDTO(
            key=record.key,
            fields=fields,
            version=record.version,
            relations=record.relations,
            created=record.created,
        )

    def serialized_call_data(repository_name: str, operation: str, request: object):
        """在真实响应之上做时间字段的序列化改写。"""
        result = original_call_data(repository_name, operation, request)
        if type(result) is RecordDTO:
            return iso_record(result)
        if type(result) is PageDTO:
            return PageDTO(
                tuple(iso_record(record) for record in result.records),
                result.total,
                result.page,
                result.page_size,
            )
        return result

    host.gateway.call_data = serialized_call_data
    return host


def inventory_item(
    accelerator_id: str,
    *,
    node_uuid: str = "node-a",
    memory: int = 80 * 1024**3,
    parent: str = "",
    profile: str = "",
):
    """构造一个合法的冻结 inventory 项。"""

    from backend.scheduler.repositories import GpuInventoryItem

    return GpuInventoryItem(
        node_uuid=node_uuid,
        accelerator_id=accelerator_id,
        vendor="NVIDIA",
        model="H100",
        total_memory_bytes=memory,
        mig_enabled=bool(parent),
        accelerator_backend="",
        architecture="",
        generation="",
        sdk_family="",
        sdk_version="",
        compute_capability="",
        mig_parent_accelerator_id=parent,
        mig_profile=profile,
    )


def device_snapshot(
    accelerator_id: str,
    *,
    node_uuid: str = "node-a",
    state: str = "online",
    memory: int = 80 * 1024**3,
) -> dict[str, object]:
    """构造现有设备快照。"""

    return {
        "node_uuid": node_uuid,
        "accelerator_id": accelerator_id,
        "vendor": "NVIDIA",
        "model": "H100",
        "accelerator_backend": "",
        "architecture": "",
        "generation": "",
        "sdk_family": "",
        "sdk_version": "",
        "compute_capability": "",
        "total_memory_bytes": memory,
        "mig_enabled": False,
        "mig_parent_id": None,
        "mig_profile": None,
        "state": state,
    }


def _forge_record(
    record: RecordDTO,
    *,
    key: object | None = None,
    field: str | None = None,
    value: object = None,
    version: object | None = None,
    created: object | None = None,
) -> RecordDTO:
    """按给定篡改项重建记录，绕过冻结构造器保留原字段容器类型。"""
    fields = dict(record.fields)
    if field is not None:
        fields[field] = value
    raw_key = record.key if key is None else RecordKey(key)
    raw_version = record.version if version is None else version
    raw_created = record.created if created is None else created
    return tuple.__new__(
        RecordDTO,
        (raw_key, record.fields.__class__(fields), raw_version, record.relations, raw_created),
    )


def _raw_page(
    records: tuple[RecordDTO, ...],
    *,
    total: object,
    page: object = 1,
    page_size: object = 500,
) -> PageDTO:
    """绕过 PageDTO 构造器直接拼出指定元数据的分页信封。"""
    return tuple.__new__(PageDTO, (records, total, page, page_size))


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("node_uuid", " node-a"),
        ("accelerator_id", "gpu\n0"),
        ("accelerator_id", "gpu-\u200b0"),
        ("vendor", 7),
        ("model", "bad\ud800"),
        ("total_memory_bytes", True),
        ("total_memory_bytes", 1.5),
        ("total_memory_bytes", "1024"),
        ("mig_enabled", 1),
        ("accelerator_backend", []),
        ("mig_parent_accelerator_id", None),
    ),
)
def test_v3_gpu_inventory_item_is_frozen_and_rejects_coercion(
    field: str,
    value: object,
) -> None:
    """清单项字段拒绝非精确类型与危险字符，且实例保持不可变。"""
    from backend.scheduler.repositories import GpuInventoryItem

    values: dict[str, object] = {
        "node_uuid": "node-a",
        "accelerator_id": "gpu-0",
        "vendor": "NVIDIA",
        "model": "H100",
        "total_memory_bytes": 1024,
        "mig_enabled": False,
        "accelerator_backend": "",
        "architecture": "",
        "generation": "",
        "sdk_family": "",
        "sdk_version": "",
        "compute_capability": "",
        "mig_parent_accelerator_id": "",
        "mig_profile": "",
    }
    values[field] = value

    with pytest.raises((TypeError, ValueError)):
        GpuInventoryItem(**values)

    valid = inventory_item("gpu-valid")
    with pytest.raises(FrozenInstanceError):
        valid.model = "forged"


def test_v3_gpu_inventory_rejects_mutable_and_over_budget_batches_before_data() -> None:
    """批次必须是元组且不超过 5000 项，校验失败时不触碰数据层。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = inventory_host()
    repository = SchedulerDataRepository(host.context().data)
    item = inventory_item("gpu-0")

    with pytest.raises(TypeError, match="tuple"):
        repository.sync_gpu_inventory(node_uuid="node-a", items=[item])
    with pytest.raises(ValueError, match="5000"):
        repository.sync_gpu_inventory(
            node_uuid="node-a",
            items=tuple(item for _index in range(5_001)),
        )

    assert not [call for call in host.gateway.calls if call[0].startswith("data:")]


def test_v3_gpu_inventory_uses_bounded_collision_resistant_keys_for_max_identities() -> None:
    """超长标识下幂等键仍有界不冲突，且不泄漏原始节点与卡号。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = inventory_host()
    repository = SchedulerDataRepository(host.context().data)
    node_uuid = "n" * 64
    accelerator_id = "a" * 128

    first = repository.sync_gpu_inventory(
        node_uuid=node_uuid,
        items=(inventory_item(accelerator_id, node_uuid=node_uuid),),
    )
    replay = repository.sync_gpu_inventory(
        node_uuid=node_uuid,
        items=(inventory_item(accelerator_id, node_uuid=node_uuid),),
    )
    saved = repository.save_gpu_device(
        device_snapshot("b" * 128, node_uuid="m" * 64)
    )

    rows = host.gateway.declared_v3_models["GpuDevice"].rows
    keys = tuple(row["idempotency_key"] for row in rows)
    assert first.created == 1 and replay.created == 0
    assert replay.devices[0].id == first.devices[0].id
    assert saved.accelerator_id == "b" * 128
    assert len(keys) == len(set(keys)) == 2
    assert all(key.startswith("gpu-device:v3:") and len(key) <= 128 for key in keys)
    assert all(node_uuid not in key and accelerator_id not in key for key in keys)


@pytest.mark.parametrize("malformation", ("parent_disabled", "child_disabled"))
def test_v3_gpu_inventory_rejects_inconsistent_mig_flags_before_data(
    malformation: str,
) -> None:
    """父卡或切片卡的 MIG 开关不自洽时在访问数据层前拒绝。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = inventory_host()
    repository = SchedulerDataRepository(host.context().data)
    parent = replace(
        inventory_item("gpu-parent"),
        mig_enabled=malformation != "parent_disabled",
    )
    child = replace(
        inventory_item(
            "mig-child",
            parent="gpu-parent",
            profile="1g.10gb",
        ),
        mig_enabled=malformation != "child_disabled",
    )

    with pytest.raises(ValueError, match="MIG"):
        repository.sync_gpu_inventory(node_uuid="node-a", items=(parent, child))

    assert not [call for call in host.gateway.calls if call[0].startswith("data:")]


@pytest.mark.parametrize(
    "malformation",
    (
        "total_bool",
        "page",
        "page_size",
        "wrong_node",
        "duplicate_natural_key",
        "unstable_order",
    ),
)
def test_v3_gpu_inventory_rejects_forged_existing_page_before_writes(
    malformation: str,
    monkeypatch,
) -> None:
    """现有分页信封被篡改时在写入前拒绝，不产生任何创建或更新。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = inventory_host()
    repository = SchedulerDataRepository(host.context().data)
    repository.save_gpu_device(device_snapshot("gpu-0"))
    repository.save_gpu_device(device_snapshot("gpu-1"))
    original_call_data = host.gateway.call_data
    list_count = 0

    def forged_call_data(repository_name: str, operation: str, request: object):
        """只篡改首次 list 响应的分页元数据或记录内容。"""
        nonlocal list_count
        result = original_call_data(repository_name, operation, request)
        if repository_name != "GpuDevice" or operation != "list":
            return result
        list_count += 1
        if list_count != 1:
            return result
        assert type(result) is PageDTO and len(result.records) == 2
        records = result.records
        if malformation == "total_bool":
            return _raw_page(records, total=True)
        if malformation == "page":
            return _raw_page(records, total=2, page=2)
        if malformation == "page_size":
            return _raw_page(records, total=2, page_size=499)
        if malformation == "wrong_node":
            records = (
                _forge_record(records[0], field="node_uuid", value="node-b"),
                records[1],
            )
        elif malformation == "duplicate_natural_key":
            records = (
                records[0],
                _forge_record(
                    records[1],
                    field="accelerator_id",
                    value=records[0].fields["accelerator_id"],
                ),
            )
        else:
            records = tuple(reversed(records))
        return PageDTO(records, 2, 1, 500)

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="GPU 库存"):
        repository.sync_gpu_inventory(
            node_uuid="node-a",
            items=(inventory_item("gpu-0", memory=0),),
        )

    assert not [
        call
        for call in host.gateway.calls
        if call[0] in {"data:GpuDevice:create", "data:GpuDevice:update"}
    ]


@pytest.mark.parametrize(
    ("malformation", "field", "value"),
    (
        ("key", None, None),
        ("identity", "accelerator_id", "gpu-forged"),
        ("value", "model", "forged"),
        ("created", None, None),
        ("version", None, None),
    ),
)
def test_v3_gpu_inventory_rejects_forged_create_and_rolls_back(
    malformation: str,
    field: str | None,
    value: object,
    monkeypatch,
) -> None:
    """创建响应被篡改时整批回滚，库中不留下半成品设备。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = inventory_host()
    repository = SchedulerDataRepository(host.context().data)
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        """篡改 create 响应的键、字段值或版本标记。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name != "GpuDevice" or operation != "create":
            return result
        assert type(result) is RecordDTO
        if malformation == "key":
            return _forge_record(result, key="forged-key")
        if malformation in {"identity", "value"}:
            assert field is not None
            return _forge_record(result, field=field, value=value)
        if malformation == "created":
            return _forge_record(result, created=False)
        return _forge_record(result, version=0)

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)

    with pytest.raises(ValueError, match="GPU 库存创建"):
        repository.sync_gpu_inventory(
            node_uuid="node-a",
            items=(inventory_item("gpu-0"),),
        )

    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    assert repository.list_online_gpu_devices(node_uuid="node-a") == ()


def test_v3_gpu_inventory_second_update_forgery_rolls_back_every_write(monkeypatch) -> None:
    """批次内第二次更新失败时，前面已成功的更新也一并回滚。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = inventory_host()
    repository = SchedulerDataRepository(host.context().data)
    before_first = repository.save_gpu_device(device_snapshot("gpu-0", state="offline"))
    before_second = repository.save_gpu_device(device_snapshot("gpu-1", state="offline"))
    original_call_data = host.gateway.call_data
    update_count = 0

    def forged_call_data(repository_name: str, operation: str, request: object):
        """篡改第二次 update 响应中的状态字段。"""
        nonlocal update_count
        result = original_call_data(repository_name, operation, request)
        if repository_name != "GpuDevice" or operation != "update":
            return result
        update_count += 1
        if update_count == 2:
            return _forge_record(result, field="state", value="offline")
        return result

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="GPU 库存更新"):
        repository.sync_gpu_inventory(
            node_uuid="node-a",
            items=(inventory_item("gpu-0"), inventory_item("gpu-1")),
        )

    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    first = repository.get_gpu_device(before_first.id)
    second = repository.get_gpu_device(before_second.id)
    assert first is not None and (first.state, first.version) == ("offline", before_first.version)
    assert second is not None and (second.state, second.version) == ("offline", before_second.version)
    assert [
        call[0]
        for call in host.gateway.calls
        if call[0].startswith("data:_transaction:")
    ][:2] == ["data:_transaction:begin", "data:_transaction:rollback"]


def test_v3_gpu_inventory_empty_snapshot_retains_current_state_without_data_calls() -> None:
    """空清单快照不产生数据调用，也不下线任何现有设备。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = inventory_host()
    repository = SchedulerDataRepository(host.context().data)
    existing = repository.save_gpu_device(device_snapshot("gpu-0"))
    host.gateway.calls.clear()

    result = repository.sync_gpu_inventory(node_uuid="node-a", items=())

    assert (result.created, result.updated, result.offlined, result.devices) == (0, 0, 0, ())
    assert not [call for call in host.gateway.calls if call[0].startswith("data:")]
    assert repository.get_gpu_device(existing.id).state == "online"


def test_v3_gpu_inventory_preserves_matched_drain_parent_and_slice() -> None:
    """清单命中的排空父卡与其切片保留 drain 状态，不被改回在线。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(inventory_host().context().data)
    parent = repository.save_gpu_device(
        {**device_snapshot("gpu-parent", state="drain"), "mig_enabled": True}
    )
    child = repository.save_gpu_device({
        **device_snapshot("mig-child", state="drain"),
        "mig_enabled": True,
        "mig_parent_id": parent.id,
        "mig_profile": "1g.10gb",
    })

    result = repository.sync_gpu_inventory(
        node_uuid="node-a",
        items=(
            replace(inventory_item("gpu-parent"), mig_enabled=True, model="H200"),
            replace(
                inventory_item("mig-child", parent="gpu-parent", profile="1g.10gb"),
                model="H200",
            ),
        ),
    )

    assert result.updated == 2
    assert result.offlined == 0
    assert tuple(device.state for device in result.devices) == ("drain", "drain")
    assert repository.get_gpu_device(parent.id).state == "drain"
    assert repository.get_gpu_device(child.id).state == "drain"


def test_v3_gpu_inventory_preserves_missing_drain_parent_and_slice() -> None:
    """清单未命中的排空父卡与切片仍保留状态，只有其余在线卡下线。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(inventory_host().context().data)
    parent = repository.save_gpu_device(
        {**device_snapshot("gpu-drain", state="drain"), "mig_enabled": True}
    )
    child = repository.save_gpu_device({
        **device_snapshot("mig-drain", state="drain"),
        "mig_enabled": True,
        "mig_parent_id": parent.id,
        "mig_profile": "1g.10gb",
    })
    stale_online = repository.save_gpu_device(device_snapshot("gpu-stale"))

    result = repository.sync_gpu_inventory(
        node_uuid="node-a",
        items=(inventory_item("gpu-current"),),
    )

    assert result.offlined == 1
    assert repository.get_gpu_device(parent.id).state == "drain"
    assert repository.get_gpu_device(child.id).state == "drain"
    assert repository.get_gpu_device(stale_online.id).state == "offline"


@pytest.mark.parametrize(
    "malformation",
    ("changed_created", "regressed_updated", "naive_updated", "malformed_updated"),
)
def test_v3_gpu_inventory_rejects_forged_update_timestamps_and_rolls_back(
    malformation: str,
    monkeypatch,
) -> None:
    """更新响应的时间戳被篡改时拒绝并回滚整批写入。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = inventory_host()
    repository = SchedulerDataRepository(host.context().data)
    before = repository.save_gpu_device(device_snapshot("gpu-0"))
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        """篡改 update 响应中的创建或更新时间戳。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name != "GpuDevice" or operation != "update":
            return result
        assert type(result) is RecordDTO
        created_at = datetime.fromisoformat(result.fields["created_at"])
        if malformation == "changed_created":
            return _forge_record(
                result,
                field="created_at",
                value=(created_at + timedelta(seconds=1)).isoformat(),
            )
        if malformation == "regressed_updated":
            return _forge_record(
                result,
                field="updated_at",
                value=(created_at - timedelta(seconds=1)).isoformat(),
            )
        if malformation == "naive_updated":
            return _forge_record(
                result,
                field="updated_at",
                value="2026-01-01T00:00:00",
            )
        return _forge_record(result, field="updated_at", value="not-a-datetime")

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)

    with pytest.raises(ValueError, match="GPU 库存更新"):
        repository.sync_gpu_inventory(
            node_uuid="node-a",
            items=(replace(inventory_item("gpu-0"), model="H200"),),
        )

    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    current = repository.get_gpu_device(before.id)
    assert current is not None
    assert (current.model, current.version) == ("H100", before.version)


@pytest.mark.parametrize(
    "malformation",
    ("missing_created", "naive_created", "malformed_updated", "reversed"),
)
def test_v3_gpu_inventory_rejects_forged_create_timestamps_and_rolls_back(
    malformation: str,
    monkeypatch,
) -> None:
    """创建响应缺失或时间戳非法时拒绝并回滚，不留下在线设备。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = inventory_host()
    repository = SchedulerDataRepository(host.context().data)
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        """篡改 create 响应的创建或更新时间戳。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name != "GpuDevice" or operation != "create":
            return result
        assert type(result) is RecordDTO
        fields = dict(result.fields)
        if malformation == "missing_created":
            fields.pop("created_at")
        elif malformation == "naive_created":
            fields["created_at"] = "2026-01-01T00:00:00"
        elif malformation == "malformed_updated":
            fields["updated_at"] = "not-a-datetime"
        else:
            created_at = datetime.fromisoformat(fields["created_at"])
            fields["updated_at"] = (created_at - timedelta(seconds=1)).isoformat()
        return RecordDTO(
            result.key,
            fields,
            result.version,
            result.relations,
            result.created,
        )

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)

    with pytest.raises(ValueError, match="GPU 库存创建"):
        repository.sync_gpu_inventory(
            node_uuid="node-a",
            items=(inventory_item("gpu-0"),),
        )

    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    assert repository.list_online_gpu_devices(node_uuid="node-a") == ()


def test_v3_mark_node_offline_rejects_more_than_one_bounded_page_before_writes() -> None:
    """在线设备超过单页上限时先拒绝下线，不产生任何更新。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = inventory_host()
    repository = SchedulerDataRepository(host.context().data)
    for index in range(501):
        repository.save_gpu_device(device_snapshot(f"gpu-{index:04d}"))
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="500"):
        repository.mark_node_offline("node-a")

    assert not [call for call in host.gateway.calls if call[0] == "data:GpuDevice:update"]
    assert len(repository.list_online_gpu_devices(node_uuid="node-a")) == 501


@pytest.mark.parametrize(
    "malformation",
    (
        "total_bool",
        "page",
        "page_size",
        "wrong_node",
        "wrong_state",
        "duplicate_key",
        "unstable_order",
        "version_bool",
        "key_subclass",
        "state_subclass",
    ),
)
def test_v3_mark_node_offline_rejects_forged_current_page_before_writes(
    malformation: str,
    monkeypatch,
) -> None:
    """下线前的当前分页被篡改时拒绝，不产生任何更新。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = inventory_host()
    repository = SchedulerDataRepository(host.context().data)
    repository.save_gpu_device(device_snapshot("gpu-0"))
    repository.save_gpu_device(device_snapshot("gpu-1"))
    original_call_data = host.gateway.call_data
    list_count = 0

    def forged_call_data(repository_name: str, operation: str, request: object):
        """只篡改首次 list 响应的分页元数据或记录字段。"""
        nonlocal list_count
        result = original_call_data(repository_name, operation, request)
        if repository_name != "GpuDevice" or operation != "list":
            return result
        list_count += 1
        if list_count != 1:
            return result
        assert type(result) is PageDTO and len(result.records) == 2
        records = result.records
        if malformation == "total_bool":
            return _raw_page(records, total=True)
        if malformation == "page":
            return _raw_page(records, total=2, page=2)
        if malformation == "page_size":
            return _raw_page(records, total=2, page_size=499)
        if malformation == "wrong_node":
            records = (
                _forge_record(records[0], field="node_uuid", value="node-b"),
                records[1],
            )
        elif malformation == "wrong_state":
            records = (
                _forge_record(records[0], field="state", value="offline"),
                records[1],
            )
        elif malformation == "duplicate_key":
            records = (
                records[0],
                _forge_record(records[1], key=records[0].key.id),
            )
        elif malformation == "unstable_order":
            records = tuple(reversed(records))
        elif malformation == "version_bool":
            records = (
                _forge_record(records[0], version=True),
                records[1],
            )
        elif malformation == "key_subclass":
            first = records[0]
            records = (
                tuple.__new__(
                    RecordDTO,
                    (
                        _RecordKeySubclass(first.key.id),
                        first.fields,
                        first.version,
                        first.relations,
                        first.created,
                    ),
                ),
                records[1],
            )
        else:
            records = (
                _forge_record(records[0], field="state", value=_TextSubclass("online")),
                records[1],
            )
        return PageDTO(records, 2, 1, 500)

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="GPU 离线查询"):
        repository.mark_node_offline("node-a")

    assert not [call for call in host.gateway.calls if call[0] == "data:GpuDevice:update"]


def test_v3_mark_node_offline_second_update_forgery_rolls_back_every_write(monkeypatch) -> None:
    """下线批次内第二次更新失败时，前面已成功的下线也一并回滚。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = inventory_host()
    repository = SchedulerDataRepository(host.context().data)
    first = repository.save_gpu_device(device_snapshot("gpu-0"))
    second = repository.save_gpu_device(device_snapshot("gpu-1"))
    original_call_data = host.gateway.call_data
    update_count = 0

    def forged_call_data(repository_name: str, operation: str, request: object):
        """篡改第二次 update 响应的版本号。"""
        nonlocal update_count
        result = original_call_data(repository_name, operation, request)
        if repository_name != "GpuDevice" or operation != "update":
            return result
        update_count += 1
        if update_count == 2:
            return _forge_record(result, version=result.version - 1)
        return result

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="GPU 离线更新"):
        repository.mark_node_offline("node-a")

    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    assert repository.get_gpu_device(first.id).state == "online"
    assert repository.get_gpu_device(second.id).state == "online"
    assert [
        call[0]
        for call in host.gateway.calls
        if call[0].startswith("data:_transaction:")
    ][:2] == ["data:_transaction:begin", "data:_transaction:rollback"]
