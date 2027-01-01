"""资源池调度范围：把池内整机节点与设备级授权归一为统一的匹配视图。"""
from dataclasses import dataclass

from ..repositories import SchedulerDataRepository


def node_key(value: str) -> str:
    """归一化节点标识：去空白、转小写并去掉连字符。"""
    return value.strip().lower().replace("-", "")


@dataclass(frozen=True)
class PoolScope:
    """资源池授权范围：整机节点集合与（节点，加速器）设备对集合。"""

    whole_nodes: frozenset[str]
    devices: frozenset[tuple[str, str]]
    cpu_nodes: frozenset[str] = frozenset()

    @property
    def nodes(self) -> frozenset[str]:
        """返回范围覆盖的全部节点（整机节点与设备节点之并集）。"""
        return self.whole_nodes.union(self.cpu_nodes).union(node for node, _ in self.devices)

    def allows(self, node_uuid: str, accelerator_id: str) -> bool:
        """判断指定节点上的指定加速器是否在本资源池授权范围内。"""
        node = node_key(node_uuid)
        return node in self.whole_nodes or (node, accelerator_id) in self.devices


def pool_scope(repository: SchedulerDataRepository, pool_id: str) -> PoolScope:
    """读取指定资源池的整机节点与设备清单，构造授权范围视图。"""
    members = repository.list_resource_pool_nodes(pool_id)
    return PoolScope(
        frozenset(node_key(node) for node, _, *mode in members if mode != [False]),
        frozenset((node_key(node), device) for node, device, _ in repository.list_resource_pool_devices(pool_id)),
        frozenset(node_key(node) for node, _, *mode in members if mode == [False]),
    )

def project_pool_scope(repository: SchedulerDataRepository, slugs: tuple[str, ...]) -> PoolScope | None:
    """返回所选启用资源池的精确成员并集；所选池全部消失时不做全局回退。"""
    if not slugs:
        return None
    whole, devices, cpu = set(), set(), set()
    for slug in slugs:
        pool = repository.get_resource_pool_by_slug(slug)
        if pool is None or not pool.enabled:
            continue
        scope = pool_scope(repository, pool.id)
        cpu.update(scope.cpu_nodes)
        whole.update(scope.whole_nodes)
        devices.update(scope.devices)
    return PoolScope(frozenset(whole), frozenset(devices), frozenset(cpu))
