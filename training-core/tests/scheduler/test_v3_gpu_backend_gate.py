"""GPU 分配候选的运行时栈门控测试。

专用加速器（NPU 等）出现在节点资产清单里，但使用自己的设备寻址方式，不能被
当作 CUDA GPU 分配并注入 ``CUDA_VISIBLE_DEVICES``。判据只看设备自声明的
``accelerator_backend``，不含任何厂商硬编码。
"""
from __future__ import annotations

import pytest

from test_v3_queue_orphan_reconciliation import _device_snapshot, _repository


pytestmark = pytest.mark.unit


def _request(entry_id: str, *, vendor: str = "nvidia"):
    """构造用于 gang 派发准备的两成员 GPU 请求。"""
    from backend.scheduler.services.gang_dispatch_v3 import GangDispatchRequest

    return GangDispatchRequest(
        entry_id=entry_id,
        job_id="gang-job",
        expected_members=2,
        gpus_per_member=1,
        gpu_vendor=vendor,
        min_gpu_memory_bytes=1,
        runner_kind="docker",
        rendezvous_master_port=29500,
        online_node_uuids=("node-a", "node-b"),
    )


def _prepare(repository, entry_id: str, *, vendor: str = "nvidia"):
    """对指定队列条目执行 gang 派发准备。"""
    from backend.scheduler.services.gang_dispatch_v3 import prepare_gang_dispatch

    return prepare_gang_dispatch(
        repository,
        request=_request(entry_id, vendor=vendor),
        resolve_runner=lambda _kind: "training-runner-docker",
    )


def _save_device(repository, accelerator_id: str, *, node_uuid: str = "node-a",
                 **overrides: object) -> None:
    """按快照模板写入一台设备，overrides 覆盖指定字段。"""
    snapshot = _device_snapshot(node_uuid=node_uuid, accelerator_id=accelerator_id)
    snapshot.update(overrides)
    repository.save_gpu_device(snapshot)


def _save_two_node_devices(repository, **overrides: object) -> None:
    """两个节点各一台设备，满足 gang 的最少成员数。"""
    _save_device(repository, "acc-a", node_uuid="node-a", **overrides)
    _save_device(repository, "acc-b", node_uuid="node-b", **overrides)


@pytest.mark.parametrize("backend", ["", "cuda", "hip", "rocm"])
def test_cuda_compatible_backends_remain_allocatable(backend: str) -> None:
    """CUDA 兼容栈与未声明后端（旧节点）都必须保持可分配。"""
    _host_obj, repository = _repository()
    entry = repository.enqueue_queue_entry(job_id="gang-job", priority=10)
    _save_two_node_devices(repository, accelerator_backend=backend)

    assert _prepare(repository, entry.id).status == "prepared"


@pytest.mark.parametrize("backend", ["rknn", "cann", "RKNN"])
def test_dedicated_npu_backends_are_not_allocated_as_gpu(backend: str) -> None:
    """专用 NPU 栈不得进入 GPU 候选，否则会派发到无 CUDA 的设备上。"""
    _host_obj, repository = _repository()
    entry = repository.enqueue_queue_entry(job_id="gang-job", priority=10)
    _save_two_node_devices(repository, accelerator_backend=backend)

    assert _prepare(repository, entry.id).status == "no_capacity"


def test_npu_backend_is_excluded_even_when_vendor_matches() -> None:
    """厂商匹配不足以放行：设备后端是专用栈时仍然不可分配。"""
    _host_obj, repository = _repository()
    entry = repository.enqueue_queue_entry(job_id="gang-job", priority=10)
    _save_two_node_devices(
        repository, vendor="rockchip", accelerator_backend="rknn",
    )

    assert _prepare(repository, entry.id, vendor="rockchip").status == "no_capacity"


def test_non_string_backend_is_rejected() -> None:
    """后端字段类型异常时不放行，避免畸形数据绕过门控。"""
    from backend.scheduler.services.allocation_v3 import is_gpu_allocatable_backend

    assert is_gpu_allocatable_backend(123) is False
    assert is_gpu_allocatable_backend(None) is True


def test_backend_matching_is_case_and_space_insensitive() -> None:
    """后端标识大小写与空白不应影响判定。"""
    from backend.scheduler.services.allocation_v3 import is_gpu_allocatable_backend

    assert is_gpu_allocatable_backend(" CUDA ") is True
    assert is_gpu_allocatable_backend("RoCm") is True
    assert is_gpu_allocatable_backend(" rknn ") is False