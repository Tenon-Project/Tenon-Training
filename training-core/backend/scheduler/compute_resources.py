"""节点 CPU/内存计算资源预留的声明式数据访问与容量判定。"""

from dataclasses import dataclass

from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, DataSort, UpdateRecord
from src.plugin_sdk.errors import PluginConflictError


@dataclass(frozen=True)
class ComputeResources:
    """计算资源量：CPU 核数与内存字节数。"""

    cpu_count: int
    memory_bytes: int
    storage_bytes: int = 0
    storage_free_bytes: int | None = None

    def fits(self, available: "ComputeResources") -> bool:
        """判断自身是否不超过给定可用容量。"""
        return self.cpu_count <= available.cpu_count and self.memory_bytes <= available.memory_bytes and self.storage_bytes <= available.storage_bytes

    def after(self, used: "ComputeResources") -> "ComputeResources":
        """返回扣除已用资源后的剩余容量。"""
        remaining = max(0, self.storage_bytes - used.storage_bytes)
        if self.storage_free_bytes is not None:
            remaining = min(remaining, self.storage_free_bytes)
        return ComputeResources(self.cpu_count - used.cpu_count, self.memory_bytes - used.memory_bytes, remaining)


@dataclass(frozen=True)
class ComputePlacement:
    """计算放置决策：请求规格与候选节点及其容量。"""

    request: ComputeResources
    nodes: tuple[tuple[str, ComputeResources], ...]

    def for_nodes(self, node_ids: tuple[str, ...]) -> "ComputePlacement":
        """收缩到指定节点集合；任一节点不在候选内抛容量不可用。"""
        limits = dict(self.nodes)
        if any(node_id not in limits for node_id in node_ids):
            raise ComputeCapacityUnavailable("指定节点不满足 CPU 或内存规格")
        return ComputePlacement(self.request, tuple((node_id, limits[node_id]) for node_id in node_ids))

    def available_nodes(self, usage: dict[str, ComputeResources]) -> frozenset[str]:
        """返回扣除当前占用后仍能容纳请求规格的节点 id 集合。"""
        return frozenset(
            node_id
            for node_id, capacity in self.nodes
            if self.request.fits(capacity.after(usage.get(node_id, ComputeResources(0, 0))))
        )


class ComputeCapacityUnavailable(ValueError):
    """计算容量不可用：规格无效、超限或并发冲突。"""

    pass


def compute_reservations(data, *filters):
    """遍历任务计算资源预留，包括已释放的记录。"""
    repository = data.repository("NodeComputeReservation")
    page_number = 1
    while True:
        page = repository.list(DataQuery(
            filters=filters,
            ordering=(DataSort("id"),),
            page=page_number,
            page_size=500,
        ))
        yield from page.records
        if page_number * 500 >= page.total or not page.records:
            return
        page_number += 1


def active_reservations(data, *filters):
    """遍历活动（active=True）的计算资源预留。"""
    return compute_reservations(data, DataFilter("active", "eq", True), *filters)


def compute_usage(data, *filters) -> dict[str, ComputeResources]:
    """按节点聚合活动预留，返回节点 id 到已用计算量的映射。"""
    usage: dict[str, ComputeResources] = {}
    for row in active_reservations(data, *filters):
        fields = row.fields
        node_id = str(fields["node_uuid"])
        used = usage.get(node_id, ComputeResources(0, 0))
        usage[node_id] = ComputeResources(
            used.cpu_count + int(fields["cpu_count"]),
            used.memory_bytes + int(fields["memory_bytes"]),
            used.storage_bytes + int(fields.get("storage_bytes", 0)),
        )
    return usage


def _lock_node(transaction, node_id: str) -> None:
    """获取或创建节点计算守护行并 CAS 提升版本，实现节点级串行化。"""
    guards = transaction.repository("NodeComputeGuard")
    for attempt in range(3):
        row = guards.list(DataQuery(
            filters=(DataFilter("node_uuid", "eq", node_id),), page_size=1,
        )).records
        try:
            guard = row[0] if row else guards.create(
                CreateRecord({"node_uuid": node_id}), idempotency_key=f"node-compute:{node_id}",
            )
            guards.update(guard.key, UpdateRecord({"node_uuid": node_id}), expected_version=guard.version)
            return
        except PluginConflictError as exc:
            if attempt == 2:
                raise ComputeCapacityUnavailable("节点资源预留发生并发冲突") from exc


def reserve_compute(
    transaction,
    job_id: str,
    placement: ComputePlacement,
    *,
    replay: bool,
) -> None:
    """为任务在放置节点上预留 CPU/内存；replay 模式校验既有预留一致性。"""
    reservations = transaction.repository("NodeComputeReservation")
    requested = placement.request
    for node_id, capacity in sorted(placement.nodes):
        existing = reservations.list(DataQuery(
            filters=(DataFilter("job_id", "eq", job_id), DataFilter("node_uuid", "eq", node_id)),
            page_size=1,
        )).records
        if replay:
            if not existing or (
                not existing[0].fields["active"]
                or existing[0].fields["cpu_count"] != requested.cpu_count
                or existing[0].fields["memory_bytes"] != requested.memory_bytes
                or existing[0].fields.get("storage_bytes", 0) != requested.storage_bytes
            ):
                raise ComputeCapacityUnavailable("任务的节点资源预留与重放请求不匹配")
            continue
        _lock_node(transaction, node_id)
        usage = compute_usage(transaction, DataFilter("node_uuid", "eq", node_id))
        used = usage.get(node_id, ComputeResources(0, 0))
        if not requested.fits(capacity.after(used)):
            raise ComputeCapacityUnavailable("节点没有足够的 CPU、内存或可用存储空间")
        values = {"cpu_count": requested.cpu_count, "memory_bytes": requested.memory_bytes, "storage_bytes": requested.storage_bytes, "active": True}
        if existing:
            reservations.update(existing[0].key, UpdateRecord(values), expected_version=existing[0].version)
        else:
            reservations.create(
                CreateRecord({"job_id": job_id, "node_uuid": node_id, **values}),
                idempotency_key=f"compute-reservation:{job_id}:{node_id}",
            )


def release_compute(transaction, job_id: str) -> int:
    """释放任务全部活动预留（置 active=False），返回释放数量。"""
    records = tuple(active_reservations(transaction, DataFilter("job_id", "eq", job_id)))
    repository = transaction.repository("NodeComputeReservation")
    for row in sorted(records, key=lambda row: row.fields["node_uuid"]):
        _lock_node(transaction, str(row.fields["node_uuid"]))
        repository.update(row.key, UpdateRecord({"active": False}), expected_version=row.version)
    return len(records)
