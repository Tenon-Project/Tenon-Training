from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.plugin_sdk.data import DataTransaction, RecordDTO
from src.plugin_sdk.system.nodes import NodeDetail, NodeSummary
from src.plugin_sdk.testing import FakeHost
from compute_test_helpers import compute_test_host


pytestmark = pytest.mark.unit


@pytest.mark.parametrize("count", (0, 499, 500, 501, 5_000))
def test_complete_visible_nodes_preserves_acl_page_contract(count):
    from backend.scheduler.services.plugin_apis_v3 import _read_complete_visible_nodes
    from src.plugin_sdk.system.nodes import NodeListResponse

    visible = tuple(NodeSummary(f"node-{i}", f"Node {i}", "online") for i in range(count))
    calls = []
    def list_visible(*, page, page_size, online_only):
        calls.append((page, page_size, online_only))
        return NodeListResponse(visible[(page - 1) * page_size:page * page_size], count)

    assert _read_complete_visible_nodes(list_visible) == visible
    assert calls == [(page, 500, False) for page in range(1, max(1, (count + 499) // 500) + 1)]


@pytest.mark.parametrize("failure", ("overflow", "drift", "duplicate", "short"))
def test_complete_visible_nodes_rejects_incomplete_snapshot(failure):
    from backend.scheduler.services.plugin_apis_v3 import _read_complete_visible_nodes
    from src.plugin_sdk import PluginValidationError
    from src.plugin_sdk.system.nodes import NodeListResponse

    nodes = tuple(NodeSummary(f"node-{i}", f"Node {i}", "online") for i in range(501))
    def list_visible(*, page, page_size, online_only):
        assert page_size == 500 and online_only is False
        if failure == "overflow":
            return NodeListResponse(nodes[:500], 5_001)
        if page == 1:
            return NodeListResponse(nodes[:500], 501)
        if failure == "drift":
            return NodeListResponse(nodes[500:], 502)
        if failure == "duplicate":
            return NodeListResponse(nodes[:1], 501)
        return NodeListResponse((), 501)

    with pytest.raises(PluginValidationError):
        _read_complete_visible_nodes(list_visible)


def _host() -> FakeHost:
    device_fields = {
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
    }
    queue_fields = {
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
    }
    allocation_fields = {
        "id": "uuid",
        "gpu_device": "str",
        "job_id": "str",
        "state": "str",
        "mig_slice_id": "str",
        "reserved_at": "datetime",
        "released_at": "datetime",
        "version": "int",
        "idempotency_key": "str",
    }
    host = (
        compute_test_host()
        .declare_model(
            "GpuDevice",
            fields=device_fields,
            operations=("get", "list", "create", "update"),
            readable_fields=tuple(field for field in device_fields if field != "id"),
            writable_fields=tuple(
                field
                for field in device_fields
                if field not in {"id", "version", "idempotency_key"}
            ),
            filters={"node_uuid": ("eq",), "accelerator_id": ("eq",), "state": ("eq", "in")},
            ordering=("node_uuid", "accelerator_id", "id"),
            scope="plugin",
            idempotency_field="idempotency_key",
        )
        .declare_model(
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
        .declare_model(
            "QueueEntry",
            fields=queue_fields,
            operations=("get", "list", "create", "update"),
            readable_fields=tuple(field for field in queue_fields if field != "id"),
            writable_fields=(
                "job_id",
                "priority",
                "submitted_at",
                "state",
                "attempts",
                "last_error",
                "state_changed_at",
                "gang_id",
            ),
            filters={"job_id": ("eq",), "state": ("eq", "in")},
            ordering=("priority", "submitted_at", "id"),
            scope="plugin",
            idempotency_field="idempotency_key",
        )
        .declare_model(
            "GpuAllocation",
            fields=allocation_fields,
            operations=("get", "list", "create", "update"),
            readable_fields=tuple(field for field in allocation_fields if field != "id"),
            writable_fields=(
                "gpu_device",
                "job_id",
                "state",
                "mig_slice_id",
                "reserved_at",
                "released_at",
            ),
            filters={
                "gpu_device": ("eq", "in"),
                "job_id": ("eq",),
                "state": ("eq", "in"),
            },
            ordering=("reserved_at", "id"),
            scope="plugin",
            idempotency_field="idempotency_key",
        )
    )
    host.declare_model(
        "GpuResourcePool",
        fields={
            "cpu_architecture": "str",
            "id": "uuid",
            "slug": "str",
            "name": "str",
            "description": "str",
            "enabled": "bool",
            "accelerator_backend": "str",
            "vendor": "str",
            "architecture": "str",
            "generation": "str",
            "sdk_family": "str",
            "min_sdk_version": "str",
            "min_compute_capability": "str",
            "created_by_user_id": "int",
            "version": "int",
            "idempotency_key": "str",
        },
        operations=("get", "list", "create", "update", "delete"),
        readable_fields=(
            "cpu_architecture", "slug", "name", "description", "enabled", "accelerator_backend", "vendor",
            "architecture", "generation", "sdk_family", "min_sdk_version",
            "min_compute_capability", "created_by_user_id", "version", "idempotency_key",
        ),
        writable_fields=(
            "cpu_architecture", "slug", "name", "description", "enabled", "accelerator_backend", "vendor",
            "architecture", "generation", "sdk_family", "min_sdk_version",
            "min_compute_capability", "created_by_user_id",
        ),
        filters={"slug": ("eq",), "enabled": ("eq",)},
        ordering=("slug", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
    )
    host.declare_model(
        "GpuResourcePoolNode",
        fields={
            "include_gpus": "bool",
            "id": "uuid", "pool": "str", "node_uuid": "str", "note": "str",
            "version": "int", "idempotency_key": "str",
        },
        operations=("list", "create", "delete"),
        readable_fields=("include_gpus", "pool", "node_uuid", "note", "version", "idempotency_key"),
        writable_fields=("include_gpus", "pool", "node_uuid", "note"),
        filters={"pool": ("eq",)},
        ordering=("node_uuid", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
    )
    host.declare_model(
        "GpuResourcePoolDevice",
        fields={
            "id": "uuid", "pool": "str", "node_uuid": "str", "accelerator_id": "str",
            "note": "str", "version": "int", "idempotency_key": "str",
        },
        operations=("list", "create", "delete"),
        readable_fields=(
            "pool", "node_uuid", "accelerator_id", "note", "version", "idempotency_key",
        ),
        writable_fields=("pool", "node_uuid", "accelerator_id", "note"),
        filters={"pool": ("eq",)},
        ordering=("node_uuid", "accelerator_id", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
    )
    host.declare_relation(
        "GpuAllocation",
        name="device",
        target="GpuDevice",
        direction="forward",
        local_field="gpu_device",
        remote_field="id",
        cardinality="one",
        max_page_size=1,
    )
    host.declare_relation(
        "GpuDevice",
        name="allocations",
        target="GpuAllocation",
        direction="reverse",
        local_field="id",
        remote_field="gpu_device",
        cardinality="many",
        max_page_size=500,
    )
    host.declare_relation(
        "GpuResourcePool",
        name="node_members",
        target="GpuResourcePoolNode",
        direction="reverse",
        local_field="id",
        remote_field="pool",
        cardinality="many",
        max_page_size=500,
    )
    host.declare_relation(
        "GpuResourcePool",
        name="device_members",
        target="GpuResourcePoolDevice",
        direction="reverse",
        local_field="id",
        remote_field="pool",
        cardinality="many",
        max_page_size=500,
    )
    original_call_data = host.gateway.call_data

    def call_data_with_auto_reserved_at(repository_name: str, operation: str, request: object):
        result = original_call_data(repository_name, operation, request)
        if repository_name != "GpuAllocation" or operation != "create":
            return result
        assert type(result) is RecordDTO
        row = next(
            item
            for item in host.gateway.declared_v3_models["GpuAllocation"].rows
            if item["id"] == result.key.id
        )
        row["reserved_at"] = datetime.fromtimestamp(host.gateway.fixed_time, tz=timezone.utc)
        return RecordDTO(
            key=result.key,
            fields={**dict(result.fields), "reserved_at": row["reserved_at"]},
            version=result.version,
            relations=result.relations,
            created=result.created,
        )

    host.gateway.call_data = call_data_with_auto_reserved_at
    return host


def _device(*, node_uuid: str = "node-a", accelerator_id: str = "gpu-0", state: str = "online") -> dict[str, object]:
    return {
        "node_uuid": node_uuid,
        "accelerator_id": accelerator_id,
        "vendor": "nvidia",
        "model": "H100",
        "accelerator_backend": "cuda",
        "architecture": "hopper",
        "generation": "h100",
        "sdk_family": "cuda",
        "sdk_version": "12.4",
        "compute_capability": "9.0",
        "total_memory_bytes": 80 * 1024**3,
        "mig_enabled": False,
        "mig_parent_id": None,
        "mig_profile": None,
        "state": state,
    }


def _admin() -> dict[str, object]:
    return {
        "user_id": 7,
        "permissions": ("training.scheduler.admin",),
        "is_superuser": False,
    }


def _reader() -> dict[str, object]:
    return {
        "user_id": 8,
        "permissions": ("training.scheduler.read",),
        "is_superuser": False,
    }


def _visible_nodes(*node_ids: str) -> tuple[NodeSummary, ...]:
    return tuple(
        NodeSummary(node_id=node_id, name=node_id, status="online")
        for node_id in node_ids
    )


def _service_actor(*, user_id: int = 7, username: str = ""):
    from backend.dtos import SchedulerServiceActor

    return SchedulerServiceActor(user_id=user_id, username=username)


@pytest.mark.parametrize("size", [10, 50, 300, 1000])
def test_queue_metadata_is_batched(size):
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    for index in range(size):
        repository.enqueue_queue_entry(job_id=f"00000000-1111-4111-8111-{index:012d}", priority=10)
    calls = []

    def read(name, **kwargs):
        calls.append(name)
        return {}

    api = SchedulerPluginApiV3(repository, call_training_core=read,
                               filter_visible_job_ids=lambda actor, ids: ids)
    assert api.list_queue(_reader())["total"] == size
    assert calls.count("training.job.get") == 0
    assert 0 < len(calls) <= (size + 99) // 100
    for page_size in (20, 50):
        calls.clear()
        page = api.list_queue(_reader(), page=2, page_size=page_size, state="waiting")
        assert page["total"] == page["counts_by_state"]["waiting"] == size
        assert len(page["items"]) == max(0, min(size - page_size, page_size))
        if page["items"]:
            assert page["items"][0]["queue_position"] == page_size + 1
            assert calls == ["training.queue.metadata"]
        else:
            assert not calls


def test_v3_api_filters_queue_by_trusted_visible_job_ids() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="job-visible", priority=10)
    repository.enqueue_queue_entry(job_id="job-hidden", priority=20)
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda _name, **_kwargs: None,
        filter_visible_job_ids=lambda _actor, _job_ids: ("job-visible",),
    )

    snapshot = api.list_queue(_reader())

    assert snapshot["total"] == 1
    assert snapshot["counts_by_state"] == {
        "waiting": 1,
        "allocating": 0,
        "ready": 0,
        "dispatched": 0,
    }
    assert snapshot["items"][0]["job_id"] == "job-visible"
    assert snapshot["items"][0]["queue_position"] == 2


def test_v3_queue_snapshot_includes_job_display_name() -> None:
    """队列读模型应带回任务名，避免界面退回入口命令或「未命名训练任务」。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="66a00000-1111-4111-8111-111111111111", priority=10)

    def call_training_core(name: str, **kwargs: object) -> dict[str, object]:
        assert name == "training.queue.metadata"
        key = "66a00000-1111-4111-8111-111111111111"
        assert kwargs["job_states"] == {key: "waiting"}
        return {key: {"id": key, "name": "行人车辆目标检测训练任务", "entrypoint": "python train.py"}}

    api = SchedulerPluginApiV3(
        repository,
        call_training_core=call_training_core,
        filter_visible_job_ids=lambda _actor, job_ids: job_ids,
    )

    snapshot = api.list_queue({**_reader(), "permissions": (*_reader()["permissions"], "plugin.training-core.job.read")})

    assert snapshot["items"][0]["job_name"] == "行人车辆目标检测训练任务"
    assert snapshot["items"][0]["entrypoint"] == "python train.py"


def test_v3_live_visibility_checks_existing_jobs_for_superuser() -> None:
    from backend.scheduler.services.plugin_apis_v3 import _training_core_visible_job_ids

    calls: list[tuple[str, dict[str, object]]] = []

    def call_training_core(name: str, **kwargs: object) -> list[str]:
        calls.append((name, dict(kwargs)))
        return ["job-live"]

    actor = {
        "user_id": 1,
        "is_superuser": True,
        "permissions": ("training.scheduler.read",),
    }

    visible = _training_core_visible_job_ids(
        call_training_core,
        actor,
        ("job-live", "job-orphan"),
    )

    assert visible == ("job-live",)
    # 转发给 training-core 的身份载荷只含身份字段：permissions 是本插件做
    # 权限判断用的本地事实，下游严格校验会拒绝额外键。
    assert calls == [(
        "training.job.filter_visible",
        {
            "actor_context": {
                "user_id": 1,
                "is_superuser": True,
            },
            "job_ids": ["job-live", "job-orphan"],
        },
    )]


def test_v3_api_includes_non_sensitive_job_context_from_training_core() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="66a00000-2222-4222-8222-222222222222", priority=10)

    calls: list[tuple[str, dict[str, object]]] = []

    def call_training_core(name: str, **kwargs: object) -> dict[str, object] | None:
        calls.append((name, dict(kwargs)))
        if name == "training.queue.metadata":
            return {"66a00000-2222-4222-8222-222222222222": {
                "id": "66a00000-2222-4222-8222-222222222222",
                "entrypoint": "  train.py  ",
                "project_id": "project-visible",
                "project_name": "图像分类平台",
                "experiment_id": "experiment-visible",
                "experiment_name": "baseline-v2",
                "gpu_request_json": {"count": 2, "vendor": "nvidia", "model": "Tesla V100", "min_memory_gb": 40, "secret": "drop"},
            }}
        return None

    api = SchedulerPluginApiV3(
        repository,
        call_training_core=call_training_core,
        filter_visible_job_ids=lambda _actor, _job_ids: ("66a00000-2222-4222-8222-222222222222",),
    )

    snapshot = api.list_queue({**_reader(), "permissions": (*_reader()["permissions"], "plugin.training-core.job.read")})

    assert snapshot["items"][0]["entrypoint"] == "train.py"
    assert snapshot["items"][0]["project_name"] == "图像分类平台"
    assert snapshot["items"][0]["experiment_name"] == "baseline-v2"
    assert snapshot["items"][0]["gpu_request"] == {"count": 2, "vendor": "nvidia", "model": "Tesla V100", "min_memory_gb": 40}
    assert [name for name, _kwargs in calls] == ["training.queue.metadata"]
    # 身份载荷在下游边界上被收敛为纯身份字段（不含本地 permissions）。
    assert all(
        kwargs["actor_context"] == {
            "user_id": _reader()["user_id"],
            "is_superuser": _reader()["is_superuser"],
        }
        for _name, kwargs in calls
    )


def test_v3_api_adjusts_queue_priority_through_declared_repository() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    repository.enqueue_queue_entry(job_id="job-priority", priority=1)
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda _name, **_kwargs: None,
    )
    host.gateway.calls.clear()

    result = api.adjust_queue_priority(_admin(), job_id="job-priority", priority=12)

    assert result == {
        "job_id": "job-priority",
        "previous_priority": 1,
        "new_priority": 12,
    }
    assert repository.get_queue_entry_by_job("job-priority").priority == 12
    assert [name for name, _args, _kwargs in host.gateway.calls][:2] == [
        "data:_transaction:begin",
        "data:QueueEntry:list",
    ]


def test_v3_api_syncs_training_core_state_in_the_queue_transaction() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    created = repository.enqueue_queue_entry(job_id="job-requeue", priority=1)
    repository.claim_queue_entry(created.id)
    calls: list[tuple[str, dict[str, object], str]] = []

    def call_training_core(name: str, **kwargs: object) -> None:
        transaction = kwargs.pop("transaction")
        assert type(transaction) is DataTransaction
        assert transaction.repository("QueueEntry") is not None
        current = repository.get_queue_entry_by_job("job-requeue")
        calls.append((name, dict(kwargs), current.state))

    api = SchedulerPluginApiV3(repository, call_training_core=call_training_core)

    result = api.requeue_queue_entry(_admin(), job_id="job-requeue")

    assert result == {
        "job_id": "job-requeue",
        "previous_state": "allocating",
        "new_state": "waiting",
        "released_allocations": 0,
        "training_core_state_sync_scheduled": True,
    }
    assert calls == [
        (
            "training.job.update_state",
            {
                "actor_context": _service_actor(),
                "job_id": "job-requeue",
                "new_state": "queued",
                "runner_exec_handle": "",
                "runner_kind": "",
                "assigned_node_uuids": (),
                "assigned_gpu_alloc_ids": (),
            },
            "waiting",
        )
    ]


def test_v3_api_exposes_distinct_basic_and_detailed_queue_contracts() -> None:
    from backend.scheduler.dtos import QueueSnapshotDTO
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="job-waiting", priority=10)
    done = repository.enqueue_queue_entry(job_id="job-done", priority=1)
    repository.mark_queue_entry_done(job_id=done.job_id)
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda _name, **_kwargs: None,
        filter_visible_job_ids=lambda _actor, job_ids: job_ids,
    )

    basic = api.queue_snapshot(_reader())
    detailed = api.list_queue(_reader())

    assert isinstance(basic, QueueSnapshotDTO)
    assert tuple(item.job_id for item in basic.waiting) == ("job-waiting",)
    assert basic.counts_by_state == {
        "waiting": 1,
        "allocating": 0,
        "ready": 0,
        "dispatched": 0,
    }
    assert detailed["items"][0]["estimated_wait_seconds"] == 60


@pytest.mark.parametrize(
    "visible",
    [
        ("job-a", "job-a"),
        ("job-a", "job-unknown"),
        ("job-a", 7),
        ["job-a"],
    ],
)
def test_v3_api_visibility_resolver_fails_closed_on_malformed_duplicate_or_unknown_ids(
    visible: object,
) -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="job-a", priority=1)
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda _name, **_kwargs: None,
        filter_visible_job_ids=lambda _actor, _job_ids: visible,
    )

    from src.plugin_sdk.errors import PluginUnavailableError
    with pytest.raises(PluginUnavailableError):
        api.list_queue(_reader())


@pytest.mark.parametrize(
    "actor",
    (
        None,
        ["training.scheduler.read"],
        {"user_id": True, "permissions": ("training.scheduler.read",)},
        {"user_id": 7, "permissions": "training.scheduler.read"},
        {"user_id": 7, "permissions": ("training.scheduler.read",), "username": "bad\nname"},
        {"user_id": 7, "permissions": ("training.scheduler.read",), "username": "\ud800"},
    ),
)
def test_v3_api_rejects_malformed_actor_before_queue_data_access(actor: object) -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3
    from src.plugin_sdk import PluginPermissionError

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda _name, **_kwargs: None,
    )
    host.gateway.calls.clear()

    with pytest.raises(PluginPermissionError):
        api.list_queue(actor)

    assert not [name for name, _args, _kwargs in host.gateway.calls if name.startswith("data:")]


def test_v3_api_visibility_resolver_cannot_mutate_the_original_actor() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="job-a", priority=1)
    actor = _reader()

    def resolver(resolver_actor: dict[str, object], job_ids: tuple[str, ...]) -> tuple[str, ...]:
        resolver_actor["user_id"] = 999
        resolver_actor["permissions"] = ("training.scheduler.admin",)
        return job_ids

    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda _name, **_kwargs: None,
        filter_visible_job_ids=resolver,
    )

    assert api.list_queue(actor)["total"] == 1
    assert actor == _reader()


def test_v3_api_visibility_resolver_receives_only_actor_whitelist_primitives() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="job-a", priority=1)
    nested = {"roles": ["owner"]}
    actor = {
        **_reader(),
        "username": "reader",
        "nested": nested,
        "request": object(),
    }

    def resolver(resolver_actor: dict[str, object], job_ids: tuple[str, ...]) -> tuple[str, ...]:
        assert resolver_actor == {
            "user_id": 8,
            "permissions": ("training.scheduler.read",),
            "is_superuser": False,
            "username": "reader",
        }
        return job_ids

    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda _name, **_kwargs: None,
        filter_visible_job_ids=resolver,
    )

    assert api.list_queue(actor)["total"] == 1
    assert nested == {"roles": ["owner"]}


def test_v3_api_requeue_releases_non_dispatched_allocations_atomically() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    device = repository.save_gpu_device(_device())
    entry = repository.enqueue_queue_entry(job_id="job-requeue-active", priority=1)
    repository.claim_queue_entry(entry.id)
    repository.reserve_gpu_allocation(
        job_id="job-requeue-active",
        gpu_device_id=device.id,
        mig_slice_id="",
    )
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda _name, **_kwargs: None,
    )

    result = api.requeue_queue_entry(_admin(), job_id="job-requeue-active")

    assert result == {
        "job_id": "job-requeue-active",
        "previous_state": "allocating",
        "new_state": "waiting",
        "released_allocations": 1,
        "training_core_state_sync_scheduled": True,
    }
    assert repository.list_job_gpu_allocations("job-requeue-active")[0].state == "released"


def test_v3_api_cancel_done_replay_preserves_v1_shape_and_emits_no_callback() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="job-done", priority=1)
    repository.mark_queue_entry_done(job_id="job-done")
    calls: list[str] = []
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda name, **_kwargs: calls.append(name),
    )

    assert api.cancel_queue_entry(_admin(), job_id="job-done") == {
        "job_id": "job-done",
        "already_done": True,
        "released_allocations": 0,
        "training_core_action": "none",
    }
    assert calls == []


@pytest.mark.parametrize("operation", ("adjust_priority", "requeue", "cancel"))
def test_v3_api_queue_management_unknown_job_raises_not_found(operation: str) -> None:
    """未知队列条目抛 PluginNotFoundError，跨插件边界后保持 404 语义。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3
    from src.plugin_sdk import PluginNotFoundError

    repository = SchedulerDataRepository(_host().context().data)
    calls: list[str] = []
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda name, **_kwargs: calls.append(name),
    )

    if operation == "adjust_priority":
        with pytest.raises(PluginNotFoundError, match="队列条目不存在"):
            api.adjust_queue_priority(_admin(), job_id="job-missing", priority=5)
    elif operation == "requeue":
        with pytest.raises(PluginNotFoundError, match="队列条目不存在"):
            api.requeue_queue_entry(_admin(), job_id="job-missing")
    else:
        with pytest.raises(PluginNotFoundError, match="队列条目不存在"):
            api.cancel_queue_entry(_admin(), job_id="job-missing")

    assert calls == []


@pytest.mark.parametrize("operation", ("adjust_priority", "requeue", "cancel"))
def test_v3_api_queue_management_invalid_job_id_raises_validation_error(operation: str) -> None:
    """非法入参抛 PluginValidationError，跨插件边界后保持 400 语义。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3
    from src.plugin_sdk import PluginValidationError

    repository = SchedulerDataRepository(_host().context().data)
    calls: list[str] = []
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda name, **_kwargs: calls.append(name),
    )

    if operation == "adjust_priority":
        with pytest.raises(PluginValidationError, match="job_id 无效"):
            api.adjust_queue_priority(_admin(), job_id="  job-padded", priority=5)
    elif operation == "requeue":
        with pytest.raises(PluginValidationError, match="job_id 无效"):
            api.requeue_queue_entry(_admin(), job_id="  job-padded")
    else:
        with pytest.raises(PluginValidationError, match="job_id 无效"):
            api.cancel_queue_entry(_admin(), job_id="  job-padded")

    assert calls == []


def test_v3_api_requeues_done_entry_raises_conflict() -> None:
    """已结束条目重入队属于状态机拒绝，抛 PluginConflictError 而不是未分类异常。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3
    from src.plugin_sdk import PluginConflictError

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="job-done-requeue", priority=1)
    repository.mark_queue_entry_done(job_id="job-done-requeue")
    calls: list[str] = []
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda name, **_kwargs: calls.append(name),
    )

    with pytest.raises(PluginConflictError, match="队列条目已结束"):
        api.requeue_queue_entry(_admin(), job_id="job-done-requeue")

    # 状态机拒绝后不向 training-core 发起状态同步，条目保持已结束
    assert calls == []
    assert repository.get_queue_entry_by_job("job-done-requeue").state == "done"


def test_v3_api_queue_writes_record_audit_with_actor_and_result() -> None:
    """用户发起的队列写操作成功后必须记录审计，覆盖 scheduler 与 core facade 两条入口。"""
    import json

    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="job-audit", priority=1)
    audits: list[tuple[int | None, str, str, str]] = []
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda name, **_kwargs: None,
        write_audit=lambda user_id, action, module, content: audits.append(
            (user_id, action, module, content),
        ),
    )

    api.adjust_queue_priority(_admin(), job_id="job-audit", priority=9)
    api.requeue_queue_entry(_admin(), job_id="job-audit")
    api.cancel_queue_entry(_admin(), job_id="job-audit")

    assert tuple(record[1] for record in audits) == (
        "scheduler.queue.adjust_priority",
        "scheduler.queue.requeue",
        "scheduler.queue.cancel",
    )
    for user_id, _action, module, content in audits:
        assert user_id == 7
        assert module == "TrainingScheduler"
        payload = json.loads(content)
        assert payload["resource"] == "queue_entry"
        assert payload["job_id"] == "job-audit"
    adjust, requeue, cancel = (json.loads(record[3]) for record in audits)
    assert adjust["previous_priority"] == 1
    assert adjust["new_priority"] == 9
    assert requeue["previous_state"] == "waiting"
    assert requeue["new_state"] == "waiting"
    assert cancel["new_state"] == "done"


def test_v3_api_queue_write_failures_do_not_record_audit() -> None:
    """队列写操作失败（不存在 / 状态机拒绝）不得留下审计记录。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3
    from src.plugin_sdk import PluginConflictError, PluginNotFoundError

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="job-audit-fail", priority=1)
    repository.mark_queue_entry_done(job_id="job-audit-fail")
    audits: list[tuple[int | None, str, str, str]] = []
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda name, **_kwargs: None,
        write_audit=lambda user_id, action, module, content: audits.append(
            (user_id, action, module, content),
        ),
    )

    with pytest.raises(PluginNotFoundError, match="队列条目不存在"):
        api.adjust_queue_priority(_admin(), job_id="job-missing", priority=5)
    with pytest.raises(PluginConflictError, match="队列条目已结束"):
        api.requeue_queue_entry(_admin(), job_id="job-audit-fail")
    with pytest.raises(PluginConflictError):
        api.adjust_queue_priority(_admin(), job_id="job-audit-fail", priority=5)

    assert audits == []


def test_v3_api_requeues_dispatched_entry_with_active_allocation_raises_conflict() -> None:
    """已派发且仍有活跃 GPU 分配的条目不能直接重入队，抛 PluginConflictError。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3
    from src.plugin_sdk import PluginConflictError

    repository = SchedulerDataRepository(_host().context().data)
    device = repository.save_gpu_device(_device())
    entry = repository.enqueue_queue_entry(job_id="job-dispatched-alloc", priority=1)
    repository.claim_queue_entry(entry.id)
    repository.reserve_gpu_allocation(
        job_id="job-dispatched-alloc",
        gpu_device_id=device.id,
        mig_slice_id="",
    )
    repository.mark_queue_entry_dispatched(entry.id)
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda name, **_kwargs: None,
    )

    with pytest.raises(PluginConflictError, match="仍有活跃 GPU 分配"):
        api.requeue_queue_entry(_admin(), job_id="job-dispatched-alloc")

    # 拒绝后分配未被释放，条目保持 dispatched
    assert repository.list_job_gpu_allocations("job-dispatched-alloc")[0].state == "reserved"
    assert repository.get_queue_entry_by_job("job-dispatched-alloc").state == "dispatched"


def test_v3_api_adjusts_done_entry_priority_raises_conflict() -> None:
    """已结束条目调整优先级抛 PluginConflictError，保持 409 语义。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3
    from src.plugin_sdk import PluginConflictError

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="job-done-priority", priority=1)
    repository.mark_queue_entry_done(job_id="job-done-priority")
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda name, **_kwargs: None,
    )

    with pytest.raises(PluginConflictError, match="队列条目已结束"):
        api.adjust_queue_priority(_admin(), job_id="job-done-priority", priority=5)

    assert repository.get_queue_entry_by_job("job-done-priority").state == "done"
    assert repository.get_queue_entry_by_job("job-done-priority").priority == 1


def test_v3_api_adjusts_out_of_range_priority_raises_validation_error() -> None:
    """越界优先级是入参错误，抛 PluginValidationError 且不触达仓储。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3
    from src.plugin_sdk import PluginValidationError

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="job-range", priority=1)
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda name, **_kwargs: None,
    )

    with pytest.raises(PluginValidationError, match="priority 无效"):
        api.adjust_queue_priority(_admin(), job_id="job-range", priority=1_001)

    assert repository.get_queue_entry_by_job("job-range").priority == 1


@pytest.mark.parametrize("operation", ("requeue", "cancel"))
def test_v3_api_callback_failure_rolls_back_requeue_and_preserves_cancel_intent(
    operation: str,
) -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    entry = repository.enqueue_queue_entry(job_id=f"job-{operation}-callback", priority=1)
    if operation == "requeue":
        repository.claim_queue_entry(entry.id)
        device = repository.save_gpu_device(_device())
        repository.reserve_gpu_allocation(
            job_id=entry.job_id, gpu_device_id=device.id, mig_slice_id="",
        )

    def fail_callback(_name: str, **_kwargs: object) -> None:
        raise RuntimeError("training-core unavailable")

    api = SchedulerPluginApiV3(repository, call_training_core=fail_callback)

    with pytest.raises(RuntimeError, match="unavailable"):
        if operation == "requeue":
            api.requeue_queue_entry(_admin(), job_id=f"job-{operation}-callback")
        else:
            api.cancel_queue_entry(_admin(), job_id=f"job-{operation}-callback")

    committed = repository.get_queue_entry_by_job(f"job-{operation}-callback")
    assert committed is not None
    assert committed.state == ("allocating" if operation == "requeue" else "done")
    if operation == "requeue":
        assert repository.list_job_gpu_allocations(entry.job_id)[0].state == "reserved"


def test_v3_api_retries_pending_budget_settlement_after_callback_failure() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="job-settle-retry", priority=1)
    calls: list[tuple[str, dict[str, object]]] = []

    def flaky_callback(name: str, **kwargs: object) -> None:
        calls.append((name, dict(kwargs)))
        if len(calls) == 1:
            raise RuntimeError("settlement unavailable")

    api = SchedulerPluginApiV3(repository, call_training_core=flaky_callback)

    with pytest.raises(RuntimeError, match="settlement unavailable"):
        api.cancel_queue_entry(_admin(), job_id="job-settle-retry")

    second = api.cancel_queue_entry(_admin(), job_id="job-settle-retry")
    third = api.cancel_queue_entry(_admin(), job_id="job-settle-retry")

    assert second == third == {
        "job_id": "job-settle-retry",
        "already_done": True,
        "released_allocations": 0,
        "training_core_action": "settle_cancelled",
    }
    assert [name for name, _kwargs in calls] == [
        "training.budget.settle",
        "training.budget.settle",
        "training.budget.settle",
    ]
    assert {
        kwargs["idempotency_token"] for _name, kwargs in calls
    } == {"queue-cancel:job-settle-retry"}


def test_v3_api_retries_pending_runner_cancel_after_callback_failure() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    device = repository.save_gpu_device(_device())
    entry = repository.enqueue_queue_entry(job_id="job-runner-retry", priority=1)
    claimed = repository.claim_queue_entry(entry.id)
    repository.reserve_gpu_allocation(
        job_id="job-runner-retry",
        gpu_device_id=device.id,
        mig_slice_id="",
    )
    repository.mark_queue_entry_dispatched(claimed.id)
    calls: list[str] = []

    def flaky_callback(name: str, **_kwargs: object) -> None:
        calls.append(name)
        if len(calls) == 1:
            raise RuntimeError("runner cancel unavailable")

    api = SchedulerPluginApiV3(repository, call_training_core=flaky_callback)

    with pytest.raises(RuntimeError, match="runner cancel unavailable"):
        api.cancel_queue_entry(_admin(), job_id="job-runner-retry")

    second = api.cancel_queue_entry(_admin(), job_id="job-runner-retry")
    third = api.cancel_queue_entry(_admin(), job_id="job-runner-retry")

    assert second == third == {
        "job_id": "job-runner-retry",
        "previous_state": "dispatched",
        "new_state": "dispatched",
        "released_allocations": 0,
        "training_core_action": "cancel_requested",
    }
    assert calls == ["training.job.cancel", "training.job.cancel", "training.job.cancel"]


@pytest.mark.parametrize(
    ("operation", "expected_api"),
    (
        ("requeue", "training.job.update_state"),
        ("runner_cancel", "training.job.cancel"),
        ("settle", "training.budget.settle"),
    ),
)
def test_v3_machine_calls_construct_scheduler_service_actor_and_ignore_forged_fields(
    operation: str,
    expected_api: str,
) -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    job_id = f"job-service-{operation}"
    entry = repository.enqueue_queue_entry(job_id=job_id, priority=1)
    if operation == "requeue":
        repository.claim_queue_entry(entry.id)
    elif operation == "runner_cancel":
        device = repository.save_gpu_device(_device())
        claimed = repository.claim_queue_entry(entry.id)
        repository.reserve_gpu_allocation(
            job_id=job_id,
            gpu_device_id=device.id,
            mig_slice_id="",
        )
        repository.mark_queue_entry_dispatched(claimed.id)
    calls: list[tuple[str, dict[str, object]]] = []
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda name, **kwargs: calls.append((name, dict(kwargs))),
    )
    forged_actor = {
        "user_id": 7,
        "username": "scheduler-admin",
        "permissions": ("training.scheduler.admin",),
        "is_superuser": True,
        "service_caller_plugin_id": "evil-plugin",
        "_is_service": True,
    }

    if operation == "requeue":
        api.requeue_queue_entry(forged_actor, job_id=job_id)
    else:
        api.cancel_queue_entry(forged_actor, job_id=job_id)

    assert calls and calls[0][0] == expected_api
    assert calls[0][1]["actor_context"] == _service_actor(
        user_id=7,
        username="scheduler-admin",
    )


def test_v3_api_other_done_entry_never_replays_cancel_delivery() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="job-other-done", priority=1)
    repository.mark_queue_entry_done(job_id="job-other-done", last_error="terminal failure")
    calls: list[str] = []
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda name, **_kwargs: calls.append(name),
    )

    assert api.cancel_queue_entry(_admin(), job_id="job-other-done") == {
        "job_id": "job-other-done",
        "already_done": True,
        "released_allocations": 0,
        "training_core_action": "none",
    }
    assert calls == []


def test_v3_api_lists_allocation_with_fixed_device_projection() -> None:
    from backend.scheduler.dtos import GpuAllocationDTO
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    device = repository.save_gpu_device(_device())
    repository.reserve_gpu_allocation(job_id="job-alloc", gpu_device_id=device.id, mig_slice_id="")
    api = SchedulerPluginApiV3(repository, call_training_core=lambda _name, **_kwargs: None)

    items = api.list_allocations(_reader(), node_uuid="node-a", limit=20, offset=0)

    assert len(items) == 1
    assert isinstance(items[0], GpuAllocationDTO)
    assert items[0].job_id == "job-alloc"
    assert items[0].node_uuid == "node-a"
    assert items[0].accelerator_id == "gpu-0"
    assert items[0].vendor == "nvidia"


def test_v3_api_preserves_capacity_read_permission_and_dto_shape() -> None:
    from backend.scheduler.dtos import ClusterCapacityDTO
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3
    from src.plugin_sdk import PluginPermissionError

    repository = SchedulerDataRepository(_host().context().data)
    repository.save_gpu_device(_device())
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda _name, **_kwargs: None,
        list_visible_nodes=lambda: (NodeSummary(node_id="node-a", name="GPU-A", status="online", cpu_model="AMD EPYC 7543", architecture="x86_64"),),
    )
    capacity_actor = {
        "user_id": 9,
        "permissions": ("training.scheduler.capacity.read",),
    }

    snapshot = api.cluster_capacity(capacity_actor)

    assert isinstance(snapshot, ClusterCapacityDTO)
    assert snapshot.total_gpus_by_vendor == {"nvidia": 1}
    assert snapshot.by_node[0].node_name == "GPU-A"
    assert snapshot.by_node[0].cpu_model == ""
    assert snapshot.by_node[0].cpu_architecture == ""
    scoped = api.cluster_capacity(capacity_actor, project_scoped=True)
    assert scoped.by_node[0].cpu_model == "AMD EPYC 7543"
    assert scoped.by_node[0].cpu_architecture == "x86_64"
    assert snapshot.by_node[0].devices[0].model == "H100"
    assert snapshot.by_node[0].devices[0].memory_gb == 80
    assert snapshot.by_node[0].devices[0].busy is False
    with pytest.raises(PluginPermissionError, match="capacity.read"):
        api.cluster_capacity({"user_id": 10, "permissions": ()})


def test_v3_api_capacity_matches_node_uuid_format_for_display_name() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    node_uuid = "0905712e9eff480d9e3af43cd716208c"
    repository = SchedulerDataRepository(_host().context().data)
    repository.save_gpu_device(_device(node_uuid=node_uuid))
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda _name, **_kwargs: None,
        list_visible_nodes=lambda: (
            NodeSummary(
                node_id="0905712e-9eff-480d-9e3a-f43cd716208c",
                name="预览-edge-01",
                status="online",
            ),
        ),
    )

    snapshot = api.cluster_capacity({
        "user_id": 9,
        "permissions": ("training.scheduler.capacity.read",),
    })

    assert snapshot.by_node[0].node_name == "预览-edge-01"


def test_v3_api_capacity_treats_empty_pool_slug_as_unscoped() -> None:
    """项目未配置默认资源池时，空 slug 必须回落到全局容量。

    调用方把「项目默认资源池未配置」表示成空串；若按空 slug 过滤资源池，
    所有节点都会被排除，前端显示「可用 GPU 0/0 / 可用 CPU 节点 0」，
    普通用户因此无法提交任何任务。
    """

    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    repository.save_gpu_device(_device())
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda _name, **_kwargs: None,
        list_visible_nodes=lambda: _visible_nodes("node-a", "node-b"),
        count_nodes=lambda _node_ids: 2,
    )
    actor = {
        "user_id": 9,
        "permissions": ("training.scheduler.capacity.read",),
    }

    unscoped = api.cluster_capacity(actor, project_pool_slug="")
    unknown_pool = api.cluster_capacity(actor, project_pool_slug="not-configured")

    assert unscoped.total_gpus_by_vendor == {"nvidia": 1}
    assert unscoped.cpu_nodes == 2
    # 明确指定了不存在的资源池仍须收敛到零容量，不能被当成未限定。
    assert unknown_pool.total_gpus_by_vendor == {}
    assert unknown_pool.cpu_nodes == 0


def test_v3_api_capacity_counts_cpu_nodes_regardless_of_node_directory_visibility() -> None:
    """未被授予任何节点组访问策略的普通用户也必须看到可调度 CPU 容量。

    ``cpu_nodes`` 与 GPU 容量必须同口径：GPU 取自调度器自有设备投影（全集群），
    CPU 也必须是全集群在线节点数，不能退化成「调用者可见节点数」，否则普通
    用户会看到 GPU 1/1 但 CPU 0，提交按钮永远禁用。
    """

    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    repository.save_gpu_device(_device())
    counted: list[tuple[str, ...]] = []

    def count_nodes(node_ids: tuple[str, ...]) -> int:
        counted.append(tuple(node_ids))
        return 2

    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda _name, **_kwargs: None,
        # 节点目录对这名用户完全不可见。
        list_visible_nodes=lambda: (),
        count_nodes=count_nodes,
    )

    snapshot = api.cluster_capacity({
        "user_id": 9,
        "permissions": ("training.scheduler.capacity.read",),
    })

    assert snapshot.total_gpus_by_vendor == {"nvidia": 1}
    assert snapshot.cpu_nodes == 2
    assert counted == [()]


def test_v3_api_project_capacity_keeps_pool_members_behind_visibility() -> None:
    """项目池内的节点若对调用者不可见，既不出现在容量里也不计入 CPU 数量。"""

    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    repository.save_gpu_device(_device(node_uuid="node-a"))
    repository.save_gpu_device(_device(node_uuid="node-b", accelerator_id="gpu-1"))
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda _name, **_kwargs: None,
        list_visible_nodes=lambda: _visible_nodes("node-a", "node-b"),
        count_nodes=lambda _node_ids: 1,
    )
    api.upsert_resource_pool(_admin(), slug="main", name="Main", node_uuids=("node-a",))

    # 读侧可见节点目录为空：池成员一律被排除，不能用数量旁路可见性边界。
    reader_api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda _name, **_kwargs: None,
        list_visible_nodes=lambda: (),
        count_nodes=lambda _node_ids: 1,
    )
    snapshot = reader_api.cluster_capacity(_reader(), project_pool_slug="main")

    assert snapshot.total_gpus_by_vendor == {}
    assert snapshot.cpu_nodes == 0
    assert snapshot.by_node == ()


def test_v3_api_capacity_reports_zero_cpu_nodes_when_count_port_absent() -> None:
    """没有注入计数端口时保守返回 0，不得凭可见节点推断容量。"""

    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda _name, **_kwargs: None,
        list_visible_nodes=lambda: _visible_nodes("node-a", "node-b"),
    )

    snapshot = api.cluster_capacity({
        "user_id": 9,
        "permissions": ("training.scheduler.capacity.read",),
    })

    assert snapshot.cpu_nodes == 0


def test_v3_api_gpu_inventory_combines_visible_devices_allocations_pools_and_heartbeat() -> None:
    from backend.scheduler.dtos import GpuInventoryDTO
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3
    from src.plugin_sdk import PluginPermissionError

    repository = SchedulerDataRepository(_host().context().data)
    repository.save_gpu_device(_device(accelerator_id="gpu-0"))
    second = repository.save_gpu_device(_device(accelerator_id="gpu-1"))
    repository.save_gpu_device(_device(node_uuid="hidden-node", accelerator_id="gpu-hidden"))
    repository.reserve_gpu_allocation(job_id="job-running", gpu_device_id=second.id, mig_slice_id="")
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda _name, **_kwargs: None,
        list_visible_nodes=lambda: (NodeSummary(node_id="node-a", name="GPU-A", status="online"),),
        get_node_detail=lambda node_id: NodeDetail(
            node_id=node_id,
            name="GPU-A",
            status="online",
            last_heartbeat="2026-09-08T00:00:00+00:00",
        ),
    )
    api.upsert_resource_pool(_admin(), slug="main", name="Main Pool", node_uuids=("node-a",))

    snapshot = api.gpu_inventory(_reader())

    assert isinstance(snapshot, GpuInventoryDTO)
    assert snapshot.summary.node_count == 1
    assert snapshot.summary.gpu_total == 2
    assert snapshot.summary.gpu_idle == 1
    assert snapshot.summary.schedulable_node_count == 1
    assert snapshot.nodes[0].resource_pools == ("Main Pool",)
    assert snapshot.nodes[0].last_heartbeat == "2026-09-08T00:00:00+00:00"
    assert snapshot.nodes[0].devices[0].total_count == 2
    assert snapshot.nodes[0].devices[0].idle_count == 1

    with pytest.raises((PermissionError, PluginPermissionError), match="training.scheduler.read"):
        api.gpu_inventory({"user_id": 10, "permissions": ()})


def test_v3_api_gpu_inventory_drops_heartbeat_from_another_node() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    api = SchedulerPluginApiV3(
        SchedulerDataRepository(_host().context().data),
        call_training_core=lambda _name, **_kwargs: None,
        list_visible_nodes=lambda: (NodeSummary(node_id="node-a", name="GPU-A", status="online"),),
        get_node_detail=lambda _node_id: NodeDetail(
            node_id="foreign-node", name="Other node", status="online",
            last_heartbeat="2026-10-15T00:00:00+00:00",
        ),
    )
    assert api.gpu_inventory(_reader()).nodes[0].last_heartbeat is None


def test_v3_api_upserts_lists_and_deletes_resource_pool_with_capability_snapshot() -> None:
    from backend.scheduler.dtos import ResourcePoolDTO
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    repository.save_gpu_device(_device())
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda _name, **_kwargs: None,
        list_visible_nodes=lambda: _visible_nodes("node-a"),
    )

    created = api.upsert_resource_pool(
        _admin(),
        slug="primary",
        name="Primary",
        description="main pool",
        enabled=True,
        node_uuids=("node-a",),
        devices=(),
    )
    listed = api.list_resource_pools(_reader(), include_disabled=False)

    assert isinstance(created, ResourcePoolDTO)
    assert created.accelerator_backend == "cuda"
    assert created.sdk_versions == ("12.4",)
    assert created.compute_capabilities == ("9.0",)
    assert created.max_gpus_per_node == 1
    assert created.node_uuids == ("node-a",)
    assert listed == (created,)
    assert api.delete_resource_pool(_admin(), slug="primary") is True
    assert api.delete_resource_pool(_admin(), slug="primary") is False


def test_v3_api_assignment_options_are_minimal_and_filter_disabled_pools() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3
    from src.plugin_sdk import PluginPermissionError

    repository = SchedulerDataRepository(_host().context().data)
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda _name, **_kwargs: None,
        list_visible_nodes=lambda: _visible_nodes("node-a", "node-b"),
    )
    repository.save_gpu_device(_device(node_uuid="node-a"))
    repository.save_gpu_device(_device(node_uuid="node-b", accelerator_id="gpu-1"))
    api.upsert_resource_pool(_admin(), slug="enabled", name="Preset V12", node_uuids=("node-a",))
    api.upsert_resource_pool(
        _admin(), slug="disabled", name="Retired", enabled=False, node_uuids=("node-b",),
    )

    from backend.scheduler.dtos import ResourcePoolAssignmentOptionDTO

    options = api.list_resource_pool_assignment_options(
        {
            "user_id": 8,
            "permissions": ("training.scheduler.project_assignment",),
            "is_superuser": False,
        },
        include_disabled=False,
    )

    assert options == (
        ResourcePoolAssignmentOptionDTO(
            slug="enabled",
            has_gpu_members=True,
            name="Preset V12",
            enabled=True,
            accelerator_backend="cuda",
            vendor="nvidia",
        ),
    )
    assert not hasattr(options[0], "node_uuids")

    with pytest.raises(PluginPermissionError, match="project_assignment"):
        api.list_resource_pool_assignment_options(_reader(), include_disabled=False)


def test_v3_api_pool_update_preserves_original_creator_across_admins() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    repository.save_gpu_device(_device())
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda _name, **_kwargs: None,
        list_visible_nodes=lambda: _visible_nodes("node-a"),
    )
    api.upsert_resource_pool(
        _admin(),
        slug="creator",
        name="Before",
        node_uuids=("node-a",),
    )
    other_admin = {"user_id": 11, "permissions": ("training.scheduler.admin",)}

    api.upsert_resource_pool(
        other_admin,
        slug="creator",
        name="After",
        node_uuids=("node-a",),
    )

    snapshot = repository.list_resource_pool_management_snapshots(include_disabled=True)[0]
    assert snapshot.pool.created_by_user_id == 7


@pytest.mark.parametrize("slug", ("资源池", "é", "a.b", "with space"))
def test_v3_api_resource_pool_slug_is_strict_ascii(slug: str) -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    api = SchedulerPluginApiV3(repository, call_training_core=lambda _name, **_kwargs: None)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="slug"):
        api.upsert_resource_pool(
            _admin(),
            slug=slug,
            name="Invalid",
            node_uuids=("node-a",),
        )

    assert not [name for name, _args, _kwargs in host.gateway.calls if name.startswith("data:")]


def test_v3_api_resource_pool_capacity_and_allocation_membership_use_union() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3
    from src.plugin_sdk import PluginPermissionError

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    first = repository.save_gpu_device(_device(accelerator_id="gpu-0"))
    second = repository.save_gpu_device(_device(node_uuid="node-b", accelerator_id="gpu-1"))
    repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id=first.id, mig_slice_id="")
    host.freeze_time(host.gateway.fixed_time + 1)
    repository.reserve_gpu_allocation(job_id="job-b", gpu_device_id=second.id, mig_slice_id="")
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda _name, **_kwargs: None,
        list_visible_nodes=lambda: _visible_nodes("node-a", "node-b"),
    )
    api.upsert_resource_pool(
        _admin(),
        slug="mixed",
        name="Mixed",
        node_uuids=("node-a",),
        devices=({"node_uuid": "node-b", "accelerator_id": "gpu-1", "note": "shared"},),
    )

    host.gateway.calls.clear()
    capacity = api.resource_pool_capacity(_reader(), slug="mixed")
    calls = [name for name, *_ in host.gateway.calls if name.startswith("data:GpuResourcePool")]
    assert calls == ["data:GpuResourcePool:list"]
    assert api.resource_pool_capacity(_reader()) == {"items": [capacity], "total": 1}
    restricted = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda _name, **_kwargs: None,
        list_visible_nodes=lambda: _visible_nodes("node-a"),
    )
    assert restricted.resource_pool_capacity(_reader()) == {"items": [], "total": 0}
    with pytest.raises(PluginPermissionError):
        restricted.resource_pool_capacity(_reader(), slug="mixed")
    allocations = api.list_resource_pool_allocations(
        _reader(),
        slug="mixed",
        limit=1,
        offset=1,
    )

    assert capacity == {
        "slug": "mixed",
        "has_gpu_members": True, "cpu_architecture": "",
        "free_cpu_count": 0, "total_cpu_count": 0,
        "free_memory_bytes": 0, "total_memory_bytes": 0,
        "free_storage_bytes": 0, "total_storage_bytes": 0,
        "name": "Mixed",
        "enabled": True,
        "total_capacity": 2,
        "idle_capacity": 0,
        "active_allocations": 2,
    }
    assert allocations["total"] == 2
    assert len(allocations["items"]) == 1
    assert allocations["items"][0]["job_id"] == "job-b"


def test_v3_api_gpu_state_change_publishes_frozen_post_commit_projection() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    device = repository.save_gpu_device(_device())
    repository.reserve_gpu_allocation(job_id="job-running", gpu_device_id=device.id, mig_slice_id="")
    callback_states: list[str] = []
    events: list[tuple[str, dict[str, object]]] = []

    def call_training_core(name: str, **kwargs: object) -> dict[str, object]:
        assert name == "training.queue.projects"
        callback_states.append(repository.get_gpu_device(device.id).state)
        assert kwargs == {"job_ids": ("job-running",)}
        return {"job-running": "project-a"}

    api = SchedulerPluginApiV3(
        repository,
        call_training_core=call_training_core,
        list_visible_nodes=lambda: _visible_nodes("node-a"),
        publish_event=lambda name, payload: events.append((name, dict(payload))),
    )

    result = api.set_gpu_device_state(
        _admin(),
        node_uuid="node-a",
        accelerator_id="gpu-0",
        state="drain",
    )

    assert result == {
        "node_uuid": "node-a",
        "accelerator_id": "gpu-0",
        "state": "drain",
        "affected": 1,
    }
    assert callback_states == ["drain"]
    assert events == [
        (
            "training.scheduler.gpu_device.state_changed",
            {
                "node_uuid": "node-a",
                "accelerator_id": "gpu-0",
                "gpu_device_id": device.id,
                "previous_state": "online",
                "state": "drain",
                "job_id": "job-running",
                "scope": "device",
                "project_id": "project-a",
            },
        )
    ]


def test_v3_api_settles_cancel_only_after_declared_transaction_commits() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="job-cancel", priority=1)
    calls: list[tuple[str, dict[str, object], str]] = []

    def call_training_core(name: str, **kwargs: object) -> None:
        current = repository.get_queue_entry_by_job("job-cancel")
        calls.append((name, dict(kwargs), current.state))

    api = SchedulerPluginApiV3(repository, call_training_core=call_training_core)

    result = api.cancel_queue_entry(_admin(), job_id="job-cancel")

    assert result == {
        "job_id": "job-cancel",
        "previous_state": "waiting",
        "new_state": "done",
        "released_allocations": 0,
        "training_core_action": "settle_cancelled",
    }
    assert calls == [
        (
            "training.budget.settle",
            {
                    "actor_context": _service_actor(),
                "job_id": "job-cancel",
                "actual_gpu_hours": "0",
                "outcome": "cancelled",
                "idempotency_token": "queue-cancel:job-cancel",
            },
            "done",
        )
    ]


def test_v3_api_upsert_resource_pool_rejects_cross_pool_overlap_without_leaking_hidden_pool_name() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    repository.save_gpu_device(_device(node_uuid="node-a", accelerator_id="gpu-0"))
    repository.save_gpu_device(_device(node_uuid="node-a", accelerator_id="gpu-1"))
    repository.save_gpu_device(_device(node_uuid="node-secret", accelerator_id="gpu-secret"))

    # A pool spanning node-a (gpu-0) and node-secret (invisible to the restricted admin below).
    repository.upsert_resource_pool_with_members(
        slug="secret-pool",
        name="Top Secret Pool",
        node_members=(),
        device_members=(
            ("node-a", "gpu-0", ""),
            ("node-secret", "gpu-secret", ""),
        ),
        created_by_user_id=1,
    )

    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda _name, **_kwargs: None,
        list_visible_nodes=lambda: _visible_nodes("node-a"),
    )

    # Restricted admin can claim the unassigned gpu-1 on node-a.
    created = api.upsert_resource_pool(
        _admin(),
        slug="public-pool",
        name="Public Pool",
        devices=({"node_uuid": "node-a", "accelerator_id": "gpu-1"},),
    )
    assert created.slug == "public-pool"

    # Attempting to claim gpu-0 or whole node-a fails without leaking "Top Secret Pool" or "secret-pool".
    with pytest.raises(ValueError, match="已分配至其他资源池") as gpu_exc:
        api.upsert_resource_pool(
            _admin(),
            slug="conflict-gpu",
            name="Conflict GPU",
            devices=({"node_uuid": "node-a", "accelerator_id": "gpu-0"},),
        )
    assert "Top Secret Pool" not in str(gpu_exc.value)
    assert "secret-pool" not in str(gpu_exc.value)

    with pytest.raises(ValueError, match="已有 GPU 分配至其他资源池") as node_exc:
        api.upsert_resource_pool(
            _admin(),
            slug="conflict-node",
            name="Conflict Node",
            node_uuids=("node-a",),
        )
    assert "Top Secret Pool" not in str(node_exc.value)
    assert "secret-pool" not in str(node_exc.value)


@pytest.mark.parametrize('released', [True, False, None, "true"])
def test_queue_preserves_reliable_exit_finalizing_without_rewriting_protocol_state(released) -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    repository = SchedulerDataRepository(_host().context().data)
    completed_compute = repository.enqueue_queue_entry(job_id="cifar-process-exited", priority=10)
    repository.claim_queue_entry(completed_compute.id)
    repository.mark_queue_entry_dispatched(completed_compute.id)
    next_job = repository.enqueue_queue_entry(job_id="banking-next", priority=9)
    repository.claim_queue_entry(next_job.id)

    def current_job(_name, **kwargs):
        assert set(kwargs["job_states"]) == {"cifar-process-exited", "banking-next"}
        return {"cifar-process-exited": {"id": "cifar-process-exited",
                    'execution_phase': 'finalizing', 'compute_released': released,
                    'gpu_request_json': {'kind': 'gpu', 'count': 1, 'vendor': 'nvidia', 'model': 'Tesla P4', 'min_memory_gb': 0},
                    'artifact_internal': 'not exposed'},
                "banking-next": {"id": "banking-next", 'execution_phase': 'initializing'}}

    api = SchedulerPluginApiV3(repository, call_training_core=current_job,
        filter_visible_job_ids=lambda _actor, job_ids: job_ids)
    snapshot = api.list_queue(_reader())
    first = next(item for item in snapshot['items'] if item['job_id'] == 'cifar-process-exited')
    second = next(item for item in snapshot['items'] if item['job_id'] == 'banking-next')
    assert first['state'] == 'dispatched' and first['execution_phase'] == 'finalizing'
    assert first['gpu_request']['model'] == 'Tesla P4'
    assert '初始化' not in first['unscheduled_reason']
    assert ('计算资源已释放' in first['unscheduled_reason']) is (released is True)
    if type(released) is bool:
        assert first['compute_released'] is released
    else:
        assert 'compute_released' not in first
    assert 'artifact_internal' not in first
    assert second['state'] == 'allocating' and second['execution_phase'] == 'initializing'
    assert snapshot['counts_by_state']['dispatched'] == 1
    assert repository.get_queue_entry_by_job('cifar-process-exited').state == 'dispatched'


@pytest.mark.parametrize('role,member,returned_id,expected', [
    ('superuser', True, 'same', True), ('member', True, 'same', True),
    ('scheduler_admin_only', True, 'same', False), ('member', True, 'different', False),
    ('member', True, 'missing', False), ('member', False, 'same', False),
])
def test_queue_job_detail_capability_requires_matching_authorized_job(role, member, returned_id, expected):
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3
    from uuid import uuid4
    job_id = str(uuid4())
    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id=job_id, priority=10)
    actor = _admin() if role == 'scheduler_admin_only' else _reader()
    if role == 'superuser':
        actor['is_superuser'] = True
    elif role == 'member':
        actor['permissions'] = (*actor['permissions'], 'plugin.training-core.job.read')
    calls = []
    def core_read(name, **kwargs):
        calls.extend(kwargs['job_states'])
        return {} if returned_id == 'missing' else {job_id: {'id': job_id if returned_id == 'same' else str(uuid4()), 'name': 'job'}}
    api = SchedulerPluginApiV3(repository, call_training_core=core_read,
        filter_visible_job_ids=lambda _actor, ids: ids if member else ())
    snapshot = api.list_queue(actor)
    if not member:
        assert snapshot['items'] == [] and calls == []
    else:
        assert snapshot['items'][0]['can_open_job_detail'] is expected


def test_cpu_only_pool_shares_hardware_but_never_grants_gpu():
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3
    from backend.scheduler.services.pool_scope import project_pool_scope

    host = _host()
    repo = SchedulerDataRepository(host.context().data)
    api = SchedulerPluginApiV3(repo, call_training_core=lambda *a, **kw: None,
        list_visible_nodes=lambda: (NodeSummary("node-a", "A", "online", architecture="amd64", cpu_count=8,
                                                storage_total_bytes=80, storage_free_bytes=60),
                                    NodeSummary("node-b", "B", "online", architecture="arm64")))
    repo.save_gpu_device(_device(node_uuid="node-a"))
    gpu = api.upsert_resource_pool(_admin(), slug="gpu", name="GPU", node_uuids=["node-a"])
    assert gpu.has_gpu_members and gpu.cpu_architecture == "x86_64"
    pool = api.upsert_resource_pool(_admin(), slug="cpu", name="CPU", cpu_node_uuids=["node-a"])
    assert not pool.has_gpu_members and pool.cpu_architecture == "x86_64"
    assert pool.free_storage_bytes == 60 and pool.total_cpu_count == 8
    scope = project_pool_scope(repo, ("cpu",))
    assert "nodea" in scope.nodes and not scope.allows("node-a", "gpu-0")
    assert project_pool_scope(repo, ("gpu", "cpu")).allows("node-a", "gpu-0")
    with pytest.raises(ValueError, match="重复"):
        api.upsert_resource_pool(_admin(), slug="gpu", name="GPU", node_uuids=["node-a"], cpu_node_uuids=["node-a"])
    with pytest.raises(ValueError, match="其他"):
        api.upsert_resource_pool(_admin(), slug="other", name="Other", node_uuids=["node-a"])
    with pytest.raises(ValueError, match="CPU 架构"):
        api.upsert_resource_pool(_admin(), slug="cpu", name="CPU", cpu_node_uuids=["node-a", "node-b"])
    with pytest.raises(ValueError, match="其他"):
        api.upsert_resource_pool(_admin(), slug="second", name="Second", cpu_node_uuids=["node-a"])
