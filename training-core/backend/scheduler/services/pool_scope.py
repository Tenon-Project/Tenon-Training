from dataclasses import dataclass

from ..repositories import SchedulerDataRepository


def node_key(value: str) -> str:
    return value.strip().lower().replace("-", "")


@dataclass(frozen=True)
class PoolScope:
    whole_nodes: frozenset[str]
    devices: frozenset[tuple[str, str]]

    @property
    def nodes(self) -> frozenset[str]:
        return self.whole_nodes.union(node for node, _ in self.devices)

    def allows(self, node_uuid: str, accelerator_id: str) -> bool:
        node = node_key(node_uuid)
        return node in self.whole_nodes or (node, accelerator_id) in self.devices


def pool_scope(repository: SchedulerDataRepository, pool_id: str) -> PoolScope:
    return PoolScope(
        frozenset(node_key(node) for node, _ in repository.list_resource_pool_nodes(pool_id)),
        frozenset((node_key(node), device) for node, device, _ in repository.list_resource_pool_devices(pool_id)),
    )

def project_pool_scope(repository: SchedulerDataRepository, slugs: tuple[str, ...]) -> PoolScope | None:
    """Union of exact enabled pool memberships, with no global fallback if selected pools disappear."""
    if not slugs:
        return None
    whole, devices = set(), set()
    for slug in slugs:
        pool = repository.get_resource_pool_by_slug(slug)
        if pool is None or not pool.enabled:
            continue
        scope = pool_scope(repository, pool.id)
        whole.update(scope.whole_nodes)
        devices.update(scope.devices)
    return PoolScope(frozenset(whole), frozenset(devices))
