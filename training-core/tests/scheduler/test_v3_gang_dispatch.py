from __future__ import annotations

import pytest

from test_v3_queue_orphan_reconciliation import _device_snapshot, _repository


pytestmark = pytest.mark.unit


def test_v3_gang_dispatch_prepares_all_members_atomically_and_replays() -> None:
    from backend.scheduler.services.gang_dispatch_v3 import GangDispatchRequest, prepare_gang_dispatch

    _host, repository = _repository()
    entry = repository.enqueue_queue_entry(job_id="gang-job", priority=10)
    for node_uuid, accelerator_id in (
        ("node-a", "gpu-a1"),
        ("node-a", "gpu-a0"),
        ("node-b", "gpu-b1"),
        ("node-b", "gpu-b0"),
    ):
        repository.save_gpu_device(_device_snapshot(
            node_uuid=node_uuid,
            accelerator_id=accelerator_id,
        ))
    request = GangDispatchRequest(
        entry_id=entry.id,
        job_id="gang-job",
        expected_members=2,
        gpus_per_member=2,
        gpu_vendor="nvidia",
        min_gpu_memory_bytes=1,
        runner_kind="docker",
        rendezvous_master_port=29500,
        online_node_uuids=("node-a", "node-b"),
    )

    prepared = prepare_gang_dispatch(
        repository,
        request=request,
        resolve_runner=lambda kind: "training-runner-docker" if kind == "docker" else None,
    )
    replayed = prepare_gang_dispatch(
        repository,
        request=request,
        resolve_runner=lambda _kind: "training-runner-docker",
    )

    assert prepared.status == "prepared"
    assert prepared.preparation is not None
    assert tuple(plan.node_uuid for plan in prepared.preparation.member_plans) == (
        "node-a", "node-b",
    )
    assert tuple(len(plan.allocation_ids) for plan in prepared.preparation.member_plans) == (2, 2)
    assert len(prepared.preparation.allocations) == 4
    assert replayed.status == "replayed"
    assert replayed.preparation is not None
    assert tuple(plan.dispatch_id for plan in replayed.preparation.member_plans) == tuple(
        plan.dispatch_id for plan in prepared.preparation.member_plans
    )
    assert len(repository.list_active_gpu_allocations()) == 4


def test_v3_gang_dispatch_no_runner_performs_no_data_access() -> None:
    from backend.scheduler.services.gang_dispatch_v3 import GangDispatchRequest, prepare_gang_dispatch

    host, repository = _repository()
    entry = repository.enqueue_queue_entry(job_id="gang-no-runner", priority=10)
    host.gateway.calls.clear()
    request = GangDispatchRequest(
        entry_id=entry.id,
        job_id="gang-no-runner",
        expected_members=2,
        gpus_per_member=1,
        gpu_vendor="nvidia",
        min_gpu_memory_bytes=0,
        runner_kind="docker",
        rendezvous_master_port=29500,
        online_node_uuids=("node-a", "node-b"),
    )

    outcome = prepare_gang_dispatch(
        repository,
        request=request,
        resolve_runner=lambda _kind: None,
    )

    assert outcome.status == "no_runner"
    assert not [name for name, _args, _kwargs in host.gateway.calls if name.startswith("data:")]


def test_gang_pins_model_and_different_gpu_counts_per_node() -> None:
    from backend.scheduler.services.gang_dispatch_v3 import GangDispatchRequest, prepare_gang_dispatch

    _, repository = _repository()
    entry = repository.enqueue_queue_entry(job_id="gang-model", priority=10)
    for node, accelerator, model in [
        ("node-a", "gpu-0", "A100"),
        ("node-a", "gpu-1", "H100"),
        ("node-b", "gpu-0", "H100"),
        ("node-b", "gpu-1", "H100"),
        ("node-c", "gpu-0", "H100"),
    ]:
        repository.save_gpu_device({
            **_device_snapshot(node_uuid=node, accelerator_id=accelerator),
            "model": model,
        })

    request = GangDispatchRequest(
        entry_id=entry.id, job_id=entry.job_id, expected_members=2, gpus_per_member=1,
        gpu_vendor="nvidia", gpu_model="h100", min_gpu_memory_bytes=0, runner_kind="docker",
        rendezvous_master_port=29500, online_node_uuids=("node-a", "node-b", "node-c"),
        node_uuids=("node-a", "node-b"), gpu_counts=(("node-a", 1), ("node-b", 2)),
    )
    resolve = lambda _: "training-runner-docker"
    for expected in ("prepared", "replayed"):
        outcome = prepare_gang_dispatch(repository, request=request, resolve_runner=resolve)
        assert outcome.status == expected
        assert [(plan.node_uuid, len(plan.allocation_ids)) for plan in outcome.preparation.member_plans] == [
            ("node-a", 1), ("node-b", 2),
        ]
        assert all(repository.get_gpu_device(item.gpu_device_id).model == "H100"
                   for item in outcome.preparation.allocations)


def test_v3_gang_dispatch_insufficient_distinct_nodes_leaves_queue_waiting() -> None:
    from backend.scheduler.services.gang_dispatch_v3 import GangDispatchRequest, prepare_gang_dispatch

    _host, repository = _repository()
    entry = repository.enqueue_queue_entry(job_id="gang-no-capacity", priority=10)
    repository.save_gpu_device(_device_snapshot(node_uuid="node-a", accelerator_id="gpu-a"))
    request = GangDispatchRequest(
        entry_id=entry.id,
        job_id="gang-no-capacity",
        expected_members=2,
        gpus_per_member=1,
        gpu_vendor="nvidia",
        min_gpu_memory_bytes=0,
        runner_kind="docker",
        rendezvous_master_port=29500,
        online_node_uuids=("node-a", "node-b"),
    )

    outcome = prepare_gang_dispatch(
        repository,
        request=request,
        resolve_runner=lambda _kind: "training-runner-docker",
    )

    assert outcome.status == "no_capacity"
    current = repository.get_queue_entry_by_job("gang-no-capacity")
    assert current is not None and current.state == "waiting" and current.gang_id is None
    assert repository.list_active_gpu_allocations() == ()
