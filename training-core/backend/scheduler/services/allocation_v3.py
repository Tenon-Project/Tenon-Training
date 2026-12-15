"""训练调度器的声明式单节点 GPU 分配用例。"""

from __future__ import annotations

from dataclasses import dataclass

from ..compute_resources import ComputeCapacityUnavailable, ComputePlacement
from ..repositories import (
    GangMemberDispatchPlanRecord,
    GangMemberPlanSpec,
    GangSetRecord,
    GpuAllocationRecord,
    GpuAllocationRequest,
    GpuAllocationSelection,
    GpuReservationConflict,
    QueueEntryRecord,
    SchedulerDataRepository,
    StaleSingleEntryDispatchCandidate,
)


class GpuCapacityUnavailable(RuntimeError):
    """当前声明式设备目录没有满足请求的同节点 GPU 组合。"""

    def __init__(self, message: str = "", *, waiting_reason: str = "资源预留冲突，等待重新调度"):
        super().__init__(message)
        self.waiting_reason = waiting_reason


# 可参与 GPU 分配的加速器运行时栈。这些后端提供 CUDA 兼容的设备寻址语义
# （CUDA_VISIBLE_DEVICES 与 ``--gpus device=N``）；专用 NPU 栈（如 rknn、cann）
# 有自己的设备寻址方式，不能当作 CUDA GPU 分配。空串表示节点未声明后端，
# 保持对旧版节点的兼容。
_GPU_ALLOCATABLE_BACKENDS = frozenset({"", "cuda", "hip", "rocm"})


def is_gpu_allocatable_backend(accelerator_backend: object) -> bool:
    """判定设备声明的运行时栈是否可参与 CUDA 语义的 GPU 分配。

    单节点分配与 gang 分配共用同一判据，避免两条路径对「什么算 GPU」给出不同
    结论。专用加速器（例如 NPU）仍会出现在资产清单里，只是不进入 GPU 资源池。
    """
    if accelerator_backend is None:
        return True
    if not isinstance(accelerator_backend, str):
        return False
    return accelerator_backend.strip().lower() in _GPU_ALLOCATABLE_BACKENDS


@dataclass(frozen=True)
class SingleNodeGpuAllocationRequest:
    job_id: str
    count: int
    vendor: str
    min_memory_bytes: int
    online_node_uuids: tuple[str, ...]
    node_uuids: tuple[str, ...] = ()
    mig_profile: str = ""
    # 'gpu'（缺省，按设备目录匹配空闲卡）| 'cpu'（不占设备，单节点执行槽）。
    kind: str = "gpu"
    model: str = ""
    compute: ComputePlacement | None = None

    def __post_init__(self) -> None:
        if self.kind not in ("gpu", "cpu"):
            raise ValueError("资源请求 kind 只支持 gpu 或 cpu")
        if self.kind == "cpu":
            if self.count != 1:
                raise ValueError("CPU 任务数量必须为 1")
            if self.vendor != "cpu":
                raise ValueError("CPU 任务 vendor 必须为 cpu")
            if self.min_memory_bytes != 0:
                raise ValueError("CPU 任务不允许申请显存")
            if self.mig_profile:
                raise ValueError("CPU 任务不允许 MIG profile")
            if self.model:
                raise ValueError("CPU 任务不允许 GPU 型号")
        if type(self.model) is not str or self.model != self.model.strip() or len(self.model) > 256:
            raise ValueError("GPU 型号无效")
        if (
            not isinstance(self.job_id, str)
            or not self.job_id
            or self.job_id != self.job_id.strip()
            or len(self.job_id) > 64
        ):
            raise ValueError("训练任务 ID 无效")
        if isinstance(self.count, bool) or not isinstance(self.count, int) or not 1 <= self.count <= 500:
            raise ValueError("GPU 数量无效")
        if (
            not isinstance(self.vendor, str)
            or not self.vendor
            or self.vendor != self.vendor.strip()
            or len(self.vendor) > 32
        ):
            raise ValueError("GPU 厂商无效")
        if (
            isinstance(self.min_memory_bytes, bool)
            or not isinstance(self.min_memory_bytes, int)
            or self.min_memory_bytes < 0
        ):
            raise ValueError("GPU 最小显存无效")
        if not isinstance(self.online_node_uuids, tuple) or not self.online_node_uuids:
            raise ValueError("在线节点集合不能为空")
        if not isinstance(self.node_uuids, tuple):
            raise TypeError("节点约束必须是 tuple")
        for node_uuid in self.online_node_uuids + self.node_uuids:
            if (
                not isinstance(node_uuid, str)
                or not node_uuid
                or node_uuid != node_uuid.strip()
                or len(node_uuid) > 64
            ):
                raise ValueError("节点标识无效")
        if len(set(self.online_node_uuids)) != len(self.online_node_uuids):
            raise ValueError("在线节点集合不能重复")
        if len(set(self.node_uuids)) != len(self.node_uuids):
            raise ValueError("节点约束不能重复")
        if (
            not isinstance(self.mig_profile, str)
            or self.mig_profile != self.mig_profile.strip()
            or len(self.mig_profile) > 32
        ):
            raise ValueError("MIG profile 无效")


@dataclass(frozen=True)
class SingleNodeGpuAllocationResult:
    node_uuid: str
    allocations: tuple[GpuAllocationRecord, ...]


@dataclass(frozen=True)
class SingleNodeQueueAllocationResult:
    entry: QueueEntryRecord
    node_uuid: str
    allocations: tuple[GpuAllocationRecord, ...]
    already_claimed: bool


@dataclass(frozen=True)
class GangGpuAllocationRequest:
    allocation: SingleNodeGpuAllocationRequest
    expected_members: int

    def __post_init__(self) -> None:
        if not isinstance(self.allocation, SingleNodeGpuAllocationRequest):
            raise TypeError("allocation 必须是 SingleNodeGpuAllocationRequest")
        if (
            isinstance(self.expected_members, bool)
            or not isinstance(self.expected_members, int)
            or not 2 <= self.expected_members <= 500
        ):
            raise ValueError("Gang 成员数量无效")


@dataclass(frozen=True)
class GangNodeGpuAllocation:
    node_uuid: str
    allocations: tuple[GpuAllocationRecord, ...]


@dataclass(frozen=True)
class GangGpuAllocationResult:
    nodes: tuple[GangNodeGpuAllocation, ...]


@dataclass(frozen=True)
class GangQueueAllocationResult:
    gang: GangSetRecord
    entry: QueueEntryRecord
    nodes: tuple[GangNodeGpuAllocation, ...]
    member_plans: tuple[GangMemberDispatchPlanRecord, ...]
    already_prepared: bool


def _eligible_gpu_allocations_by_node(
    repository: SchedulerDataRepository,
    *,
    request: SingleNodeGpuAllocationRequest,
) -> dict[str, list[GpuAllocationSelection]]:
    busy_ids = frozenset(
        slot.id
        for slot in repository.list_online_gpu_capacity_slots()
        if slot.busy
    )
    eligible_by_node: dict[str, list[GpuAllocationSelection]] = {}
    allowed_nodes = frozenset(request.online_node_uuids)
    constrained_nodes = frozenset(request.node_uuids)
    for device in repository.list_online_gpu_devices():
        if device.id in busy_ids:
            continue
        if device.node_uuid not in allowed_nodes:
            continue
        if constrained_nodes and device.node_uuid not in constrained_nodes:
            continue
        if device.vendor.casefold() != request.vendor.casefold():
            continue
        if request.model and device.model.casefold() != request.model.casefold():
            continue
        # 专用加速器栈（NPU 等）不参与 CUDA 语义的设备分配。
        if not is_gpu_allocatable_backend(device.accelerator_backend):
            continue
        if device.total_memory_bytes < request.min_memory_bytes:
            continue
        if request.mig_profile:
            if (
                not device.mig_enabled
                or device.mig_parent_id is None
                or device.mig_profile != request.mig_profile
            ):
                continue
            mig_slice_id = device.accelerator_id
        else:
            if device.mig_enabled or device.mig_parent_id is not None:
                continue
            mig_slice_id = ""
        eligible_by_node.setdefault(device.node_uuid, []).append(
            GpuAllocationSelection(
                gpu_device_id=device.id,
                mig_slice_id=mig_slice_id,
                expected_device_version=device.version,
            )
        )

    return eligible_by_node


def _select_single_node_gpu_allocations(
    repository: SchedulerDataRepository,
    *,
    request: SingleNodeGpuAllocationRequest,
) -> tuple[str, tuple[GpuAllocationSelection, ...]]:
    eligible_by_node = _eligible_gpu_allocations_by_node(repository, request=request)
    if request.compute is not None:
        compute_nodes = request.compute.available_nodes(repository.node_compute_usage())
        eligible_by_node = {node: devices for node, devices in eligible_by_node.items() if node in compute_nodes}
    for node_uuid in sorted(eligible_by_node):
        candidates = eligible_by_node[node_uuid]
        if len(candidates) < request.count:
            continue
        return node_uuid, tuple(candidates[:request.count])

    raise _capacity_shortage_reason(repository, request=request)


def _capacity_shortage_reason(
    repository: SchedulerDataRepository,
    *,
    request: SingleNodeGpuAllocationRequest,
) -> GpuCapacityUnavailable:
    """区分「没有可用池」与「池内卡被占/型号不匹配」。

    两者对用户是完全不同的动作：前者要去配 GPU 资源池，后者只需等待。
    早先统一报「没有满足请求的同节点 GPU 容量」，用户无法判断该做什么
    （实测任务会静默停在 allocating 数十分钟，没有任何提示）。
    """
    try:
        pools = repository.list_resource_pool_management_snapshots(include_disabled=False)
    except Exception:
        pools = ()
    if not pools:
        return GpuCapacityUnavailable("当前没有启用的 GPU 资源池，请先在训练设置中配置资源池", waiting_reason="没有启用的 GPU 资源池")
    online_devices = tuple(repository.list_online_gpu_devices())
    if not online_devices:
        return GpuCapacityUnavailable("没有在线 GPU 设备，请检查节点与加速器驱动状态", waiting_reason="没有在线 GPU 设备")
    busy_ids = frozenset(
        slot.id for slot in repository.list_online_gpu_capacity_slots() if slot.busy
    )
    idle = [device for device in online_devices if device.id not in busy_ids]
    if not idle:
        return GpuCapacityUnavailable(
            f"GPU 全部被占用（{len(online_devices)} 张均在使用），请等待资源释放",
            waiting_reason="GPU 正在使用中，等待资源释放",
        )
    return GpuCapacityUnavailable(
        f"没有满足请求的 GPU（请求 {request.count} 张 "
        f"{request.vendor}，当前空闲 {len(idle)} 张但型号或单节点数量不匹配）",
        waiting_reason=f"单个节点上没有满足要求的 {request.count} 张 {request.model or request.vendor} GPU",
    )


def reserve_gang_gpu_allocation(
    repository: SchedulerDataRepository,
    *,
    request: GangGpuAllocationRequest,
) -> GangGpuAllocationResult:
    """在多个不同在线节点选择 GPU，并一次性原子预留所有 gang 成员。"""
    if not isinstance(request, GangGpuAllocationRequest):
        raise TypeError("request 必须是 GangGpuAllocationRequest")
    replay = _replayed_gang_gpu_allocation(repository, request=request)
    if replay is not None:
        return replay
    selected_by_node = _select_gang_gpu_allocations(repository, request=request)
    return _reserve_selected_gang_gpu_allocations(
        repository,
        request=request,
        selected_by_node=selected_by_node,
    )


def _select_gang_gpu_allocations(
    repository: SchedulerDataRepository,
    *,
    request: GangGpuAllocationRequest,
) -> tuple[tuple[str, tuple[GpuAllocationSelection, ...]], ...]:
    eligible_by_node = _eligible_gpu_allocations_by_node(
        repository,
        request=request.allocation,
    )
    selected_by_node: list[tuple[str, tuple[GpuAllocationSelection, ...]]] = []
    for node_uuid in sorted(eligible_by_node):
        candidates = eligible_by_node[node_uuid]
        if len(candidates) < request.allocation.count:
            continue
        selected_by_node.append((node_uuid, tuple(candidates[:request.allocation.count])))
        if len(selected_by_node) == request.expected_members:
            break
    if len(selected_by_node) != request.expected_members:
        raise GpuCapacityUnavailable("没有满足请求的多节点 GPU 容量")
    return tuple(selected_by_node)


def _reserve_selected_gang_gpu_allocations(
    repository: SchedulerDataRepository,
    *,
    request: GangGpuAllocationRequest,
    selected_by_node: tuple[tuple[str, tuple[GpuAllocationSelection, ...]], ...],
) -> GangGpuAllocationResult:
    selections = tuple(
        selection
        for _node_uuid, node_selections in selected_by_node
        for selection in node_selections
    )
    try:
        allocations = repository.reserve_gpu_allocations(
            job_id=request.allocation.job_id,
            requests=tuple(
                GpuAllocationRequest(
                    gpu_device_id=selection.gpu_device_id,
                    mig_slice_id=selection.mig_slice_id,
                )
                for selection in selections
            ),
        )
    except ValueError as exc:
        raise GpuCapacityUnavailable("GPU 预留冲突，请重试调度") from exc
    allocations_by_pair = {
        (allocation.gpu_device_id, allocation.mig_slice_id): allocation
        for allocation in allocations
    }
    return GangGpuAllocationResult(
        nodes=tuple(
            GangNodeGpuAllocation(
                node_uuid=node_uuid,
                allocations=tuple(
                    allocations_by_pair[(selection.gpu_device_id, selection.mig_slice_id)]
                    for selection in node_selections
                ),
            )
            for node_uuid, node_selections in selected_by_node
        ),
    )


def _replayed_gang_gpu_selections(
    repository: SchedulerDataRepository,
    *,
    request: GangGpuAllocationRequest,
    runner_kind: str,
    runner_plugin_id: str,
) -> tuple[tuple[str, tuple[GpuAllocationSelection, ...]], ...] | None:
    replay = _replayed_gang_gpu_allocation(repository, request=request)
    if replay is None:
        return None
    entry = repository.get_queue_entry_by_job(request.allocation.job_id)
    if entry is None or entry.gang_id is None:
        raise GpuCapacityUnavailable("Gang GPU 预留缺少已绑定队列计划")
    plans = repository.list_gang_member_dispatch_plans(entry.gang_id)
    if len(plans) != request.expected_members:
        raise GpuCapacityUnavailable("Gang GPU 预留的成员计划数量不一致")
    allocations_by_id = {
        allocation.id: allocation
        for node in replay.nodes
        for allocation in node.allocations
    }
    planned_allocation_ids = tuple(
        allocation_id
        for plan in plans
        for allocation_id in plan.allocation_ids
    )
    if (
        len(planned_allocation_ids) != len(allocations_by_id)
        or len(planned_allocation_ids) != len(set(planned_allocation_ids))
        or frozenset(planned_allocation_ids) != frozenset(allocations_by_id)
        or any(
            plan.runner_kind != runner_kind
            or plan.runner_plugin_id != runner_plugin_id
            for plan in plans
        )
    ):
        raise GpuCapacityUnavailable("Gang GPU 预留与持久成员计划不一致")
    devices_by_id = {
        device.id: device
        for device in repository.list_online_gpu_devices()
    }
    return tuple(
        (
            plan.node_uuid,
            tuple(
                GpuAllocationSelection(
                    gpu_device_id=allocation.gpu_device_id,
                    mig_slice_id=allocation.mig_slice_id,
                    expected_device_version=devices_by_id[allocation.gpu_device_id].version,
                )
                for allocation in (
                    allocations_by_id[allocation_id]
                    for allocation_id in plan.allocation_ids
                )
            ),
        )
        for plan in plans
    )


def prepare_gang_gpu_dispatch(
    repository: SchedulerDataRepository,
    *,
    entry_id: str,
    rendezvous_master_port: int,
    request: GangGpuAllocationRequest,
    runner_kind: str,
    runner_plugin_id: str,
) -> GangQueueAllocationResult:
    """原子准备 GangSet、队列和 GPU；rendezvous 缓存写入由提交后消费者执行。"""
    if not isinstance(request, GangGpuAllocationRequest):
        raise TypeError("request 必须是 GangGpuAllocationRequest")
    if not isinstance(entry_id, str) or not entry_id or entry_id != entry_id.strip():
        raise ValueError("队列条目 ID 无效")
    selected_by_node = _replayed_gang_gpu_selections(
        repository,
        request=request,
        runner_kind=runner_kind,
        runner_plugin_id=runner_plugin_id,
    )
    if selected_by_node is None:
        selected_by_node = _select_gang_gpu_allocations(repository, request=request)
    member_specs = tuple(
        GangMemberPlanSpec(
            rank=rank,
            node_uuid=node_uuid,
            selections=node_selections,
            runner_kind=runner_kind,
            runner_plugin_id=runner_plugin_id,
        )
        for rank, (node_uuid, node_selections) in enumerate(selected_by_node)
    )
    try:
        prepared = repository.prepare_gang_dispatch_and_reserve_gpu_allocations(
            entry_id=entry_id,
            job_id=request.allocation.job_id,
            expected_members=request.expected_members,
            rendezvous_master_port=rendezvous_master_port,
            member_specs=member_specs,
        )
    except ValueError as exc:
        raise GpuCapacityUnavailable("Gang GPU 预留冲突，请重试调度") from exc
    allocations_by_pair = {
        (allocation.gpu_device_id, allocation.mig_slice_id): allocation
        for allocation in prepared.allocations
    }
    return GangQueueAllocationResult(
        gang=prepared.gang,
        entry=prepared.entry,
        nodes=tuple(
            GangNodeGpuAllocation(
                node_uuid=node_uuid,
                allocations=tuple(
                    allocations_by_pair[(selection.gpu_device_id, selection.mig_slice_id)]
                    for selection in node_selections
                ),
            )
            for node_uuid, node_selections in selected_by_node
        ),
        member_plans=prepared.member_plans,
        already_prepared=prepared.already_prepared,
    )


def _replayed_gang_gpu_allocation(
    repository: SchedulerDataRepository,
    *,
    request: GangGpuAllocationRequest,
) -> GangGpuAllocationResult | None:
    allocation_request = request.allocation
    allocations = tuple(
        allocation
        for allocation in repository.list_job_gpu_allocations(allocation_request.job_id)
        if allocation.state in {"reserved", "active"}
    )
    if len(allocations) != allocation_request.count * request.expected_members:
        return None
    devices_by_id = {
        device.id: device
        for device in repository.list_online_gpu_devices()
    }
    allowed_nodes = frozenset(allocation_request.online_node_uuids)
    constrained_nodes = frozenset(allocation_request.node_uuids)
    allocations_by_node: dict[str, list[GpuAllocationRecord]] = {}
    for allocation in allocations:
        device = devices_by_id.get(allocation.gpu_device_id)
        if device is None:
            return None
        if device.node_uuid not in allowed_nodes:
            return None
        if constrained_nodes and device.node_uuid not in constrained_nodes:
            return None
        if device.vendor.casefold() != allocation_request.vendor.casefold():
            return None
        if allocation_request.model and device.model.casefold() != allocation_request.model.casefold():
            return None
        if device.total_memory_bytes < allocation_request.min_memory_bytes:
            return None
        if allocation_request.mig_profile:
            if (
                not device.mig_enabled
                or device.mig_parent_id is None
                or device.mig_profile != allocation_request.mig_profile
                or allocation.mig_slice_id != device.accelerator_id
            ):
                return None
        elif (
            device.mig_enabled
            or device.mig_parent_id is not None
            or allocation.mig_slice_id
        ):
            return None
        allocations_by_node.setdefault(device.node_uuid, []).append(allocation)
    if len(allocations_by_node) != request.expected_members:
        return None
    if any(len(items) != allocation_request.count for items in allocations_by_node.values()):
        return None
    return GangGpuAllocationResult(
        nodes=tuple(
            GangNodeGpuAllocation(
                node_uuid=node_uuid,
                allocations=tuple(sorted(items, key=lambda item: item.id)),
            )
            for node_uuid, items in sorted(allocations_by_node.items())
        ),
    )


def _select_single_node_cpu_node(
    request: SingleNodeGpuAllocationRequest,
    *,
    available: frozenset[str] | None = None,
) -> str:
    """为 CPU 任务确定性选定一个候选节点。

    CPU 任务不占 GPU 设备，节点候选集即「在线 ∩ 节点约束」（资源池过滤已在
    authoritative job 解析阶段完成）。按节点 UUID 排序取首项，保证 allocating
    重放（不落任何分配记录）能确定性还原同一节点。
    """
    for node_uuid in sorted(request.online_node_uuids):
        if request.node_uuids and node_uuid not in request.node_uuids:
            continue
        if available is not None and node_uuid not in available:
            continue
        return node_uuid
    raise GpuCapacityUnavailable("没有可调度 CPU 任务的在线节点", waiting_reason="没有可用的在线 CPU 节点")


def _replayed_single_node_cpu_claim(
    repository: SchedulerDataRepository,
    *,
    entry_id: str,
    request: SingleNodeGpuAllocationRequest,
) -> str | None:
    """重放处于 allocating 的 CPU 任务领取：零 GPU 分配是唯一合法形态。"""
    entry = repository.get_queue_entry_by_job(request.job_id)
    if entry is None or entry.id != entry_id or entry.state != "allocating":
        return None
    if any(
        allocation.state in {"reserved", "active"}
        for allocation in repository.list_job_gpu_allocations(request.job_id)
    ):
        return None
    if request.compute is not None:
        reserved = repository.reserved_compute_nodes(request.job_id)
        if len(reserved) != 1 or reserved[0] not in dict(request.compute.nodes):
            return None
        return reserved[0]
    return _select_single_node_cpu_node(request)


def _claim_and_reserve_single_node_cpu_slot(
    repository: SchedulerDataRepository,
    *,
    entry_id: str,
    request: SingleNodeGpuAllocationRequest,
    expected_entry_state: str | None,
    expected_entry_version: int | None,
) -> SingleNodeQueueAllocationResult:
    """CPU 任务领取：等待项原子推进为 allocating，且不创建任何 GPU 分配。"""
    replay_allocations: tuple[GpuAllocationRecord, ...] | None = None
    if expected_entry_state == "allocating":
        node_uuid = _replayed_single_node_cpu_claim(
            repository,
            entry_id=entry_id,
            request=request,
        )
        if node_uuid is None:
            repository.assert_single_entry_dispatch_candidate(
                entry_id=entry_id,
                job_id=request.job_id,
                expected_state=expected_entry_state,
                expected_version=expected_entry_version,
            )
            raise StaleSingleEntryDispatchCandidate("allocating replay CPU 领取已变化")
        replay_allocations = ()
    elif expected_entry_state != "waiting":
        node_uuid = _replayed_single_node_cpu_claim(
            repository,
            entry_id=entry_id,
            request=request,
        )
        if node_uuid is not None:
            replay_allocations = ()
    else:
        node_uuid = None
    if node_uuid is None:
        available = request.compute.available_nodes(repository.node_compute_usage()) if request.compute else None
        node_uuid = _select_single_node_cpu_node(request, available=available)
    try:
        claim = repository.claim_queue_entry_and_reserve_gpu_allocations(
            entry_id=entry_id,
            job_id=request.job_id,
            selections=(),
            node_uuid=node_uuid,
            expected_entry_state=expected_entry_state,
            expected_entry_version=expected_entry_version,
            expected_replay_allocations=replay_allocations,
            compute=request.compute.for_nodes((node_uuid,)) if request.compute else None,
        )
    except (GpuReservationConflict, ComputeCapacityUnavailable) as exc:
        raise GpuCapacityUnavailable("队列领取冲突，请重试调度") from exc
    return SingleNodeQueueAllocationResult(
        entry=claim.entry,
        node_uuid=node_uuid,
        allocations=claim.allocations,
        already_claimed=claim.already_claimed,
    )


def reserve_single_node_gpu_allocation(
    repository: SchedulerDataRepository,
    *,
    request: SingleNodeGpuAllocationRequest,
) -> SingleNodeGpuAllocationResult:
    """选择同一在线节点的空闲 GPU，并由仓储在一个数据事务内创建预留。"""
    if not isinstance(request, SingleNodeGpuAllocationRequest):
        raise TypeError("request 必须是 SingleNodeGpuAllocationRequest")
    node_uuid, selections = _select_single_node_gpu_allocations(repository, request=request)
    try:
        allocations = repository.reserve_gpu_allocations(
            job_id=request.job_id,
            requests=tuple(
                GpuAllocationRequest(
                    gpu_device_id=selection.gpu_device_id,
                    mig_slice_id=selection.mig_slice_id,
                )
                for selection in selections
            ),
        )
    except ValueError as exc:
        raise GpuCapacityUnavailable("GPU 预留冲突，请重试调度") from exc
    return SingleNodeGpuAllocationResult(node_uuid=node_uuid, allocations=allocations)


def _replayed_single_node_queue_selection(
    repository: SchedulerDataRepository,
    *,
    entry_id: str,
    request: SingleNodeGpuAllocationRequest,
) -> tuple[
    str,
    tuple[GpuAllocationSelection, ...],
    tuple[GpuAllocationRecord, ...],
] | None:
    entry = repository.get_queue_entry_by_job(request.job_id)
    if entry is None or entry.id != entry_id or entry.state != "allocating":
        return None
    allocations = tuple(
        allocation
        for allocation in repository.list_job_gpu_allocations(request.job_id)
        if allocation.state in {"reserved", "active"}
    )
    if len(allocations) != request.count:
        return None
    devices_by_id = {
        device.id: device
        for device in repository.list_online_gpu_devices()
    }
    nodes: set[str] = set()
    selections: list[GpuAllocationSelection] = []
    allowed_nodes = frozenset(request.online_node_uuids)
    constrained_nodes = frozenset(request.node_uuids)
    for allocation in allocations:
        device = devices_by_id.get(allocation.gpu_device_id)
        if device is None:
            return None
        if device.node_uuid not in allowed_nodes:
            return None
        if constrained_nodes and device.node_uuid not in constrained_nodes:
            return None
        if device.vendor.casefold() != request.vendor.casefold():
            return None
        if request.model and device.model.casefold() != request.model.casefold():
            return None
        if device.total_memory_bytes < request.min_memory_bytes:
            return None
        if request.mig_profile:
            if (
                not device.mig_enabled
                or device.mig_parent_id is None
                or device.mig_profile != request.mig_profile
                or allocation.mig_slice_id != device.accelerator_id
            ):
                return None
        elif (
            device.mig_enabled
            or device.mig_parent_id is not None
            or allocation.mig_slice_id
        ):
            return None
        nodes.add(device.node_uuid)
        selections.append(GpuAllocationSelection(
            gpu_device_id=device.id,
            mig_slice_id=allocation.mig_slice_id,
            expected_device_version=device.version,
        ))
    if len(nodes) != 1:
        return None
    return next(iter(nodes)), tuple(selections), allocations


def claim_and_reserve_single_node_gpu_allocation(
    repository: SchedulerDataRepository,
    *,
    entry_id: str,
    request: SingleNodeGpuAllocationRequest,
    expected_entry_state: str | None = None,
    expected_entry_version: int | None = None,
) -> SingleNodeQueueAllocationResult:
    """在同一数据事务内领取等待队列项并预留经版本校验的 GPU。"""
    if not isinstance(request, SingleNodeGpuAllocationRequest):
        raise TypeError("request 必须是 SingleNodeGpuAllocationRequest")
    if not isinstance(entry_id, str) or not entry_id or entry_id != entry_id.strip():
        raise ValueError("队列条目 ID 无效")
    if (expected_entry_state is None) != (expected_entry_version is None):
        raise ValueError("候选 state/version 必须同时提供")
    if expected_entry_state is not None:
        if (
            type(expected_entry_state) is not str
            or expected_entry_state not in {"waiting", "allocating"}
            or type(expected_entry_version) is not int
            or expected_entry_version < 1
        ):
            raise ValueError("候选 state/version 无效")
    if request.kind == "cpu":
        return _claim_and_reserve_single_node_cpu_slot(
            repository,
            entry_id=entry_id,
            request=request,
            expected_entry_state=expected_entry_state,
            expected_entry_version=expected_entry_version,
        )
    replay_allocations: tuple[GpuAllocationRecord, ...] | None = None
    if expected_entry_state == "allocating":
        replay = _replayed_single_node_queue_selection(
            repository,
            entry_id=entry_id,
            request=request,
        )
        if replay is None:
            repository.assert_single_entry_dispatch_candidate(
                entry_id=entry_id,
                job_id=request.job_id,
                expected_state=expected_entry_state,
                expected_version=expected_entry_version,
            )
            raise StaleSingleEntryDispatchCandidate(
                "allocating replay allocation 已变化"
            )
        node_uuid, selections, replay_allocations = replay
    elif expected_entry_state == "waiting":
        try:
            node_uuid, selections = _select_single_node_gpu_allocations(
                repository,
                request=request,
            )
        except GpuCapacityUnavailable:
            repository.assert_single_entry_dispatch_candidate(
                entry_id=entry_id,
                job_id=request.job_id,
                expected_state=expected_entry_state,
                expected_version=expected_entry_version,
            )
            raise
    else:
        replay = _replayed_single_node_queue_selection(
            repository,
            entry_id=entry_id,
            request=request,
        )
        if replay is None:
            node_uuid, selections = _select_single_node_gpu_allocations(
                repository,
                request=request,
            )
        else:
            node_uuid, selections, _legacy_replay_allocations = replay
    try:
        claim = repository.claim_queue_entry_and_reserve_gpu_allocations(
            entry_id=entry_id,
            job_id=request.job_id,
            selections=selections,
            expected_entry_state=expected_entry_state,
            expected_entry_version=expected_entry_version,
            expected_replay_allocations=replay_allocations,
            compute=request.compute.for_nodes((node_uuid,)) if request.compute else None,
        )
    except (GpuReservationConflict, ComputeCapacityUnavailable) as exc:
        raise GpuCapacityUnavailable("GPU 预留冲突，请重试调度") from exc
    return SingleNodeQueueAllocationResult(
        entry=claim.entry,
        node_uuid=node_uuid,
        allocations=claim.allocations,
        already_claimed=claim.already_claimed,
    )


__all__ = (
    "GpuCapacityUnavailable",
    "GangGpuAllocationRequest",
    "GangGpuAllocationResult",
    "GangQueueAllocationResult",
    "GangNodeGpuAllocation",
    "SingleNodeGpuAllocationRequest",
    "SingleNodeGpuAllocationResult",
    "SingleNodeQueueAllocationResult",
    "claim_and_reserve_single_node_gpu_allocation",
    "prepare_gang_gpu_dispatch",
    "reserve_single_node_gpu_allocation",
)
