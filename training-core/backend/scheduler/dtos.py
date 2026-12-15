"""Frozen dataclass DTOs returned by ``scheduler.*`` plugin APIs.

Per AGENTS.md cross-plugin invariant: every plugin API must return immutable
DTOs, never ORM models. Callers (UI, agent-optimizer, training-core for
sanity check) consume these as opaque snapshots.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True)
class GpuAllocationDTO:
    allocation_id: str
    job_id: str
    node_uuid: str
    gpu_device_id: str
    accelerator_id: str
    vendor: str
    mig_slice_id: str
    state: str
    reserved_at_ts: int
    released_at_ts: int | None


@dataclass(frozen=True)
class QueueEntryDTO:
    entry_id: str
    job_id: str
    priority: int
    state: str
    attempts: int
    submitted_at_ts: int
    last_error: str


@dataclass(frozen=True)
class QueueSnapshotDTO:
    waiting: tuple[QueueEntryDTO, ...]
    allocating: tuple[QueueEntryDTO, ...]
    ready: tuple[QueueEntryDTO, ...]
    dispatched: tuple[QueueEntryDTO, ...]
    counts_by_state: Mapping[str, int]


@dataclass(frozen=True)
class NodeCapacityDTO:
    node_uuid: str
    total_by_vendor: Mapping[str, int]
    free_by_vendor: Mapping[str, int]
    node_name: str = ""
    devices: tuple["NodeCapacityDeviceDTO", ...] = ()
    cpu_model: str = ""
    cpu_count: int = 0
    memory_bytes: int = 0
    free_cpu_count: int = 0
    free_memory_bytes: int = 0


@dataclass(frozen=True)
class NodeCapacityDeviceDTO:
    """节点 GPU 库存的脱敏展示快照。"""

    vendor: str
    model: str
    memory_gb: float
    busy: bool


@dataclass(frozen=True)
class ClusterCapacityDTO:
    total_gpus_by_vendor: Mapping[str, int]
    free_gpus_by_vendor: Mapping[str, int]
    by_node: tuple[NodeCapacityDTO, ...]
    # 可调度 CPU 任务的在线节点数：CPU 任务不占 GPU 设备，按节点计数。
    cpu_nodes: int = 0


@dataclass(frozen=True)
class GpuInventoryDeviceDTO:
    """按厂商、型号和显存聚合的 GPU 库存。"""

    vendor: str
    model: str
    memory_gb: float
    total_count: int
    idle_count: int


@dataclass(frozen=True)
class GpuInventoryNodeDTO:
    """GPU 节点管理页使用的脱敏节点库存快照。"""

    node_id: str
    name: str
    status: str
    devices: tuple[GpuInventoryDeviceDTO, ...]
    total_gpus: int
    idle_gpus: int
    schedulable: bool
    scheduling_reason: str
    resource_pools: tuple[str, ...]
    last_heartbeat: str | None


@dataclass(frozen=True)
class GpuInventorySummaryDTO:
    node_count: int
    gpu_total: int
    gpu_idle: int
    schedulable_node_count: int


@dataclass(frozen=True)
class GpuInventoryDTO:
    nodes: tuple[GpuInventoryNodeDTO, ...]
    summary: GpuInventorySummaryDTO
    last_sync_at: str


@dataclass(frozen=True)
class ResourcePoolDeviceDTO:
    node_uuid: str
    accelerator_id: str


@dataclass(frozen=True)
class SchedulerNodeOptionDTO:
    """供调度管理 UI 选择的节点显示快照。

    ``node_id`` 只作为前端选择值传回调度器；页面始终以 ``name`` 展示，
    避免要求管理员输入或辨认内部 UUID。
    """

    node_id: str
    name: str
    status: str


@dataclass(frozen=True)
class SchedulerGpuDeviceOptionDTO:
    """供调度管理 UI 选择及展示的 GPU 库存快照。"""

    node_id: str
    accelerator_id: str
    vendor: str
    model: str
    total_memory_bytes: int
    state: str


@dataclass(frozen=True)
class GpuDeviceSpecDTO:
    """服务侧设备规格最小摘要，不暴露节点与设备身份。

    供 HPO 模板缺省 vendor 补全按派发分配边界（项目资源池 ∩ 在线设备）
    读取；worker tick 等无最终用户身份的上下文可经服务身份调用。
    """

    vendor: str
    model: str
    memory_gb: float


@dataclass(frozen=True)
class ResourcePoolDTO:
    pool_id: str
    slug: str
    name: str
    description: str
    enabled: bool
    accelerator_backend: str
    vendor: str
    architecture: str
    generation: str
    sdk_family: str
    min_sdk_version: str
    min_compute_capability: str
    sdk_versions: tuple[str, ...]
    compute_capabilities: tuple[str, ...]
    max_gpus_per_node: int
    node_uuids: tuple[str, ...]
    devices: tuple[ResourcePoolDeviceDTO, ...]


@dataclass(frozen=True)
class ResourcePoolAssignmentOptionDTO:
    """项目管理员可绑定的资源池摘要，不暴露节点/GPU 成员。"""

    slug: str
    name: str
    enabled: bool
    accelerator_backend: str
    vendor: str


__all__ = [
    'GpuAllocationDTO',
    'QueueEntryDTO',
    'QueueSnapshotDTO',
    'NodeCapacityDTO',
    'NodeCapacityDeviceDTO',
    'ClusterCapacityDTO',
    'GpuInventoryDeviceDTO',
    'GpuInventoryNodeDTO',
    'GpuInventorySummaryDTO',
    'GpuInventoryDTO',
    'ResourcePoolDeviceDTO',
    'SchedulerNodeOptionDTO',
    'SchedulerGpuDeviceOptionDTO',
    'ResourcePoolDTO',
    'ResourcePoolAssignmentOptionDTO',
]
