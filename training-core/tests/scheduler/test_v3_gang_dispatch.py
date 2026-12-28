"""V3 Gang 派发回归：原子准备、重放、容量等待与资源池过滤。"""
from __future__ import annotations

import pytest

from test_v3_queue_orphan_reconciliation import _device_snapshot, _repository


pytestmark = pytest.mark.unit


def test_v3_gang_dispatch_prepares_all_members_atomically_and_replays() -> None:
    """两成员各两卡一次性原子准备，重放返回相同 dispatch_id 且不重复占卡。"""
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


def test_capacity_wait_ignores_idle_cards_outside_the_request():
    """容量等待只考虑请求范围内的卡，池外空闲卡不影响等待判定。"""
    from backend.scheduler.services.allocation_v3 import (
        GpuCapacityUnavailable, SingleNodeGpuAllocationRequest, reserve_single_node_gpu_allocation,
    )
    from backend.scheduler.services.pool_scope import PoolScope

    _, repository = _repository()
    repository.save_gpu_device(_device_snapshot(node_uuid="node-a", accelerator_id="gpu-0"))
    request = SingleNodeGpuAllocationRequest(
        job_id="busy", count=1, vendor="nvidia", min_memory_bytes=0, online_node_uuids=("node-a", "node-b"),
        node_uuids=("node-a",), scope=PoolScope(frozenset({"nodeb"}), frozenset({("nodea", "gpu-0")})),
    )
    reserve_single_node_gpu_allocation(repository, request=request)
    from dataclasses import replace
    waiting = replace(request, job_id="waiting")
    for node in (None, "node-a", "node-b"):
        if node:
            repository.save_gpu_device(_device_snapshot(node_uuid=node, accelerator_id="gpu-1"))
        with pytest.raises(GpuCapacityUnavailable) as error:
            reserve_single_node_gpu_allocation(repository, request=waiting)
        assert error.value.waiting_reason == "GPU 正在使用中，等待资源释放"
    with pytest.raises(GpuCapacityUnavailable) as mismatch:
        reserve_single_node_gpu_allocation(repository, request=replace(waiting, model="P4"))
    assert "P4" in mismatch.value.waiting_reason


def test_pool_filters_same_model_devices_for_single_and_gang_dispatch():
    """资源池设备白名单同时约束单卡与 gang 派发，池外同型号卡不被选中。"""
    from dataclasses import replace
    from backend.scheduler.services.allocation_v3 import SingleNodeGpuAllocationRequest, reserve_single_node_gpu_allocation
    from backend.scheduler.services.gang_dispatch_v3 import GangDispatchRequest, prepare_gang_dispatch
    from backend.scheduler.services.pool_scope import PoolScope

    _, repository = _repository()
    nodes = ("node-a", "node-b")
    for node in nodes:
        for gpu in ("gpu-0", "gpu-1"):
            repository.save_gpu_device(_device_snapshot(node_uuid=node, accelerator_id=gpu))
    scope = PoolScope(frozenset(), frozenset({("nodea", "gpu-1"), ("nodeb", "gpu-1")}))
    entry = repository.enqueue_queue_entry(job_id="pool-gang", priority=10)
    request = GangDispatchRequest(
        entry_id=entry.id, job_id=entry.job_id, expected_members=2, gpus_per_member=1,
        gpu_vendor="nvidia", min_gpu_memory_bytes=0, runner_kind="docker",
        rendezvous_master_port=29500, online_node_uuids=nodes, node_uuids=nodes, scope=scope,
    )
    def prepare(req):
        """用固定 runner 解析器执行一次 gang 派发准备。"""
        return prepare_gang_dispatch(repository, request=req, resolve_runner=lambda _: "training-runner-docker")

    result = prepare(request)
    assert result.status == "prepared"
    assert [repository.get_gpu_device(a.gpu_device_id).accelerator_id for a in result.preparation.allocations] == ["gpu-1"] * 2
    with pytest.raises(ValueError, match="资源池"):
        prepare(replace(request, scope=PoolScope(frozenset(), frozenset())))
    repository.save_gpu_device(_device_snapshot(node_uuid="node-a", accelerator_id="gpu-2"))
    single = reserve_single_node_gpu_allocation(repository, request=SingleNodeGpuAllocationRequest(
        job_id="pool-single", count=1, vendor="nvidia", min_memory_bytes=0,
        online_node_uuids=nodes, scope=PoolScope(frozenset(), frozenset({("nodea", "gpu-2")})),
    ))
    assert repository.get_gpu_device(single.allocations[0].gpu_device_id).accelerator_id == "gpu-2"


def test_v3_gang_dispatch_no_runner_performs_no_data_access() -> None:
    """找不到对应 Runner 插件时直接返回，不产生任何数据访问。"""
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
    """Gang 派发锁定指定型号，并按节点分别满足不同的卡数需求。"""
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
    """可用节点数不足成员数时返回无容量，队列保持 waiting 且不占卡。"""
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
