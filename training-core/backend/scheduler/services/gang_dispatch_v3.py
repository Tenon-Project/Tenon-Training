"""纯 SDK V3 的 gang（多节点分布式）调度准备用例。"""
from __future__ import annotations

from .pool_scope import PoolScope

from collections.abc import Callable
from dataclasses import dataclass

from src.plugin_sdk.workload import ALLOWED_RUNNER_KINDS

from ..compute_resources import ComputeCapacityUnavailable, ComputePlacement
from ..repositories import (
    GangMemberPlanSpec,
    GangQueueAllocationPreparation,
    GpuAllocationSelection,
    SchedulerDataRepository,
)
from .allocation_v3 import is_gpu_allocatable_backend


def _identity(value: object, *, field_name: str, maximum: int = 128) -> str:
    """严格校验标识文本：非空、无空白与控制字符、长度受限且可 UTF-8 编码。"""
    if (
        type(value) is not str
        or value != value.strip()
        or not value
        or len(value) > maximum
        or any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise ValueError(f"{field_name} 无效")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} 必须是有效 UTF-8") from exc
    return value


@dataclass(frozen=True)
class GangDispatchRequest:
    """gang 派发请求：成员数、每节点 GPU 规格、资源池与算力约束。"""

    entry_id: str
    job_id: str
    expected_members: int
    gpus_per_member: int
    gpu_vendor: str
    min_gpu_memory_bytes: int
    runner_kind: str
    rendezvous_master_port: int
    online_node_uuids: tuple[str, ...]
    node_uuids: tuple[str, ...] = ()
    gpu_model: str = ""
    gpu_counts: tuple[tuple[str, int], ...] = ()
    compute: ComputePlacement | None = None
    scope: PoolScope | None = None

    def __post_init__(self) -> None:
        """校验成员数、GPU 规格、节点集合的包含与排序关系，并限制 GPU 总数上限。"""
        _identity(self.entry_id, field_name="entry_id")
        _identity(self.job_id, field_name="job_id")
        if type(self.expected_members) is not int or not 2 <= self.expected_members <= 500:
            raise ValueError("expected_members 必须在 2 到 500 之间")
        if type(self.gpus_per_member) is not int or not 1 <= self.gpus_per_member <= 500:
            raise ValueError("gpus_per_member 必须在 1 到 500 之间")
        _identity(self.gpu_vendor, field_name="gpu_vendor", maximum=32)
        if type(self.gpu_model) is not str or self.gpu_model != self.gpu_model.strip() or len(self.gpu_model) > 256:
            raise ValueError("GPU 型号无效")
        if type(self.min_gpu_memory_bytes) is not int or not 0 <= self.min_gpu_memory_bytes <= 2**63 - 1:
            raise ValueError("min_gpu_memory_bytes 无效")
        if type(self.runner_kind) is not str or self.runner_kind not in ALLOWED_RUNNER_KINDS:
            raise ValueError("runner_kind 无效")
        if type(self.rendezvous_master_port) is not int or not 1 <= self.rendezvous_master_port <= 65_535:
            raise ValueError("rendezvous_master_port 无效")
        if type(self.online_node_uuids) is not tuple or not self.online_node_uuids:
            raise TypeError("online_node_uuids 必须是非空 tuple")
        online = tuple(_identity(node, field_name="online_node_uuid", maximum=64) for node in self.online_node_uuids)
        if online != tuple(sorted(set(online))):
            raise ValueError("online_node_uuids 必须唯一且有序")
        if type(self.node_uuids) is not tuple:
            raise TypeError("node_uuids 必须是 tuple")
        constrained = tuple(_identity(node, field_name="node_uuid", maximum=64) for node in self.node_uuids)
        if constrained != tuple(sorted(set(constrained))) or set(constrained) - set(online):
            raise ValueError("node_uuids 必须是在线节点的唯一有序子集")
        if constrained and len(constrained) < self.expected_members:
            raise ValueError("节点约束少于 gang 成员数")
        if self.gpu_counts:
            counts = dict(self.gpu_counts)
            if (
                len(counts) != len(self.gpu_counts)
                or len(counts) != self.expected_members
                or set(counts) != set(constrained)
                or any(type(count) is not int or not 1 <= count <= 500 for count in counts.values())
            ):
                raise ValueError("每节点 GPU 数量无效")
            total = sum(counts.values())
        else:
            total = self.expected_members * self.gpus_per_member
        if total > 5_000:
            raise ValueError("gang GPU 总数超过事务上限")


@dataclass(frozen=True)
class GangDispatchOutcome:
    """gang 派发准备结果：状态、准备快照与目标 runner 插件 ID。"""

    status: str
    preparation: GangQueueAllocationPreparation | None
    runner_plugin_id: str

    def __post_init__(self) -> None:
        """校验状态取值合法，并要求准备成功时携带 preparation、失败时不携带。"""
        if self.status not in {"prepared", "replayed", "no_capacity", "no_runner"}:
            raise ValueError("gang dispatch status 无效")
        if self.status in {"prepared", "replayed"}:
            if type(self.preparation) is not GangQueueAllocationPreparation:
                raise TypeError("gang preparation 类型无效")
            _identity(self.runner_plugin_id, field_name="runner_plugin_id")
        elif self.preparation is not None:
            raise ValueError("未准备 gang 不得携带 preparation")
        elif self.status == "no_runner" and self.runner_plugin_id:
            raise ValueError("no_runner 不得携带 runner plugin")


def prepare_gang_dispatch(
    repository: SchedulerDataRepository,
    *,
    request: GangDispatchRequest,
    resolve_runner: Callable[[str], str | None],
) -> GangDispatchOutcome:
    """挑选稳定的整卡 GPU 并提交完整的本地 gang 投影。

    Args:
        repository: 调度器声明式数据仓储，必须是精确的 SchedulerDataRepository。
        request: 已通过严格校验的 gang 派发请求。
        resolve_runner: 按 runner 类型解析 runner 插件 ID 的回调，返回 None 表示无可用 runner。

    Returns:
        派发准备结果：prepared 表示新准备，replayed 表示命中已有准备，
        no_capacity/no_runner 表示容量或 runner 不可用。

    Raises:
        TypeError: repository、request 或 resolve_runner 类型不符。
        LookupError: gang 队列条目不存在或身份不匹配。
        ValueError: 重放路径的节点、卡数、runner、设备或资源池与持久化计划不匹配。
    """
    if type(repository) is not SchedulerDataRepository:
        raise TypeError("repository 必须是精确 SchedulerDataRepository")
    if type(request) is not GangDispatchRequest:
        raise TypeError("request 必须是精确 GangDispatchRequest")
    if not callable(resolve_runner):
        raise TypeError("resolve_runner 必须可调用")
    runner_plugin_id = resolve_runner(request.runner_kind)
    if runner_plugin_id is None:
        return GangDispatchOutcome("no_runner", None, "")
    runner_id = _identity(runner_plugin_id, field_name="runner_plugin_id")
    gpu_counts = dict(request.gpu_counts)
    allowed_nodes = set(request.node_uuids or request.online_node_uuids)

    current_entry = repository.get_queue_entry_by_job(request.job_id)
    if current_entry is None or current_entry.id != request.entry_id:
        raise LookupError("gang 队列条目不存在或身份不匹配")
    if current_entry.gang_id is not None:
        plans = repository.list_gang_member_dispatch_plans(current_entry.gang_id)
        allocations = {
            allocation.id: allocation
            for allocation in repository.list_job_gpu_allocations(request.job_id)
            if allocation.state in {"reserved", "active"}
        }
        if len(plans) != request.expected_members:
            raise ValueError("gang 重放成员计划数量不匹配")
        member_specs: list[GangMemberPlanSpec] = []
        for plan in plans:
            if (
                plan.node_uuid not in allowed_nodes
                or len(plan.allocation_ids) != gpu_counts.get(plan.node_uuid, request.gpus_per_member)
            ):
                raise ValueError("gang 重放节点或卡数与持久化计划不匹配")
            if plan.runner_kind != request.runner_kind or plan.runner_plugin_id != runner_id:
                raise ValueError("gang 重放 runner 与持久化计划不匹配")
            selections: list[GpuAllocationSelection] = []
            for allocation_id in plan.allocation_ids:
                allocation = allocations.get(allocation_id)
                if allocation is None:
                    raise ValueError("gang 重放分配不存在或已释放")
                device = repository.get_gpu_device(allocation.gpu_device_id)
                if device is None or device.node_uuid != plan.node_uuid:
                    raise ValueError("gang 重放设备不存在或节点不匹配")
                if request.scope is not None and not request.scope.allows(device.node_uuid, device.accelerator_id):
                    raise ValueError("gang 重放设备不属于项目资源池")
                if request.gpu_model and device.model.casefold() != request.gpu_model.casefold():
                    raise ValueError("gang 重放 GPU 型号不匹配")
                selections.append(GpuAllocationSelection(
                    device.id,
                    allocation.mig_slice_id,
                    device.version,
                ))
            member_specs.append(GangMemberPlanSpec(
                rank=plan.rank,
                node_uuid=plan.node_uuid,
                selections=tuple(selections),
                runner_kind=plan.runner_kind,
                runner_plugin_id=plan.runner_plugin_id,
            ))
        preparation = repository.prepare_gang_dispatch_and_reserve_gpu_allocations(
            entry_id=request.entry_id,
            job_id=request.job_id,
            expected_members=request.expected_members,
            rendezvous_master_port=request.rendezvous_master_port,
            member_specs=tuple(member_specs),
            compute=request.compute.for_nodes(tuple(plan.node_uuid for plan in plans)) if request.compute else None,
        )
        if not preparation.already_prepared:
            raise ValueError("gang 重放未被仓储识别为已准备")
        return GangDispatchOutcome("replayed", preparation, runner_id)

    active = repository.list_active_gpu_allocations(limit=5_000)
    if request.compute is not None:
        allowed_nodes.intersection_update(request.compute.available_nodes(repository.node_compute_usage()))
    busy_devices = {allocation.gpu_device_id for allocation in active}
    devices = repository.list_online_gpu_devices(limit=5_000)
    by_node: dict[str, list] = {}
    for device in devices:
        if (
            device.node_uuid not in allowed_nodes
            or (request.scope is not None and not request.scope.allows(device.node_uuid, device.accelerator_id))
            or device.id in busy_devices
            or device.vendor.lower() != request.gpu_vendor.lower()
            or (request.gpu_model and device.model.casefold() != request.gpu_model.casefold())
            # 专用加速器栈（NPU 等）不参与 CUDA 语义的设备分配。
            or not is_gpu_allocatable_backend(device.accelerator_backend)
            or device.total_memory_bytes < request.min_gpu_memory_bytes
            or device.mig_enabled
            or device.mig_parent_id is not None
        ):
            continue
        by_node.setdefault(device.node_uuid, []).append(device)
    selected_nodes = tuple(
        node_uuid
        for node_uuid in sorted(by_node)
        if len(by_node[node_uuid]) >= gpu_counts.get(node_uuid, request.gpus_per_member)
    )[:request.expected_members]
    if len(selected_nodes) != request.expected_members:
        return GangDispatchOutcome("no_capacity", None, runner_id)
    member_specs = tuple(
        GangMemberPlanSpec(
            rank=rank,
            node_uuid=node_uuid,
            selections=tuple(
                GpuAllocationSelection(device.id, "", device.version)
                for device in sorted(
                    by_node[node_uuid],
                    key=lambda item: (item.accelerator_id, item.id),
                )[:gpu_counts.get(node_uuid, request.gpus_per_member)]
            ),
            runner_kind=request.runner_kind,
            runner_plugin_id=runner_id,
        )
        for rank, node_uuid in enumerate(selected_nodes)
    )
    try:
        preparation = repository.prepare_gang_dispatch_and_reserve_gpu_allocations(
            entry_id=request.entry_id,
            job_id=request.job_id,
            expected_members=request.expected_members,
            rendezvous_master_port=request.rendezvous_master_port,
            member_specs=member_specs,
            compute=request.compute.for_nodes(selected_nodes) if request.compute else None,
        )
    except ComputeCapacityUnavailable:
        return GangDispatchOutcome("no_capacity", None, runner_id)
    return GangDispatchOutcome(
        "replayed" if preparation.already_prepared else "prepared",
        preparation,
        runner_id,
    )


__all__ = (
    "GangDispatchOutcome",
    "GangDispatchRequest",
    "prepare_gang_dispatch",
)
