"""项目资源池绑定的规范形态：Core 只存快照，不存 Scheduler 模型。"""
from dataclasses import dataclass

MAX_PROJECT_RESOURCE_POOLS = 64


@dataclass(frozen=True, slots=True)
class ResourcePoolBinding:
    """项目与资源池的绑定快照条目。"""

    slug: str
    name: str
    cpu_architecture: str = ""
    has_gpu_members: bool = True


def normalize_pool_slug(value: object) -> str:
    """校验并归一化单个资源池标识，非法时抛出 ValueError。"""
    if (not isinstance(value, str) or not value or value != value.strip() or len(value) > 64
            or any(not (c.isalnum() or c in {'_', '-'}) for c in value)):
        raise ValueError('资源池标识无效')
    return value


def normalize_pool_slugs(value: object) -> tuple[str, ...]:
    """校验资源池标识数组：有限数量、逐项合法、按首次出现顺序去重。"""
    if not isinstance(value, (list, tuple)) or len(value) > MAX_PROJECT_RESOURCE_POOLS:
        raise ValueError('项目资源池必须是有限的标识数组')
    slugs = tuple(normalize_pool_slug(item) for item in value)
    return tuple(dict.fromkeys(slugs))


def stored_pool_bindings(raw: object, legacy_slug: str = '', legacy_name: str = '') -> tuple[ResourcePoolBinding, ...]:
    """把持久化的资源池配置规范化为绑定快照元组，并校验与旧列的一致性。"""
    # Additive migrations leave old rows with an empty JSON field; the legacy
    # singleton is authoritative only in that exact compatibility case.
    if raw is None or raw == [] or raw == ():
        if not legacy_slug:
            return ()
        return (ResourcePoolBinding(normalize_pool_slug(legacy_slug), legacy_name or legacy_slug),)
    if not isinstance(raw, (list, tuple)):
        raise ValueError('项目资源池配置无效')
    slugs = normalize_pool_slugs([entry.get('slug') if isinstance(entry, dict) else None for entry in raw])
    if len(slugs) != len(raw):
        raise ValueError('项目资源池快照重复')
    by_slug = {}
    for entry in raw:
        if set(entry) - {'cpu_architecture', 'has_gpu_members'} != {'slug', 'name'} or type(entry.get('has_gpu_members', True)) is not bool or type(entry.get('cpu_architecture', '')) is not str or not isinstance(entry['name'], str) or not entry['name'].strip() or len(entry['name']) > 128:
            raise ValueError('项目资源池快照无效')
        by_slug[entry['slug']] = ResourcePoolBinding(entry['slug'], entry['name'], entry.get('cpu_architecture', ''), entry.get('has_gpu_members', True))
    # A stale writer changing the legacy column cannot broaden a multi-pool
    # scope; mismatched data fails closed instead of silently choosing a pool.
    if slugs and legacy_slug != slugs[0]:
        raise ValueError('项目资源池配置版本不一致')
    return tuple(by_slug[slug] for slug in slugs)


def scoped_pool_slugs(explicit: object = None, legacy_slug: object = '') -> tuple[str, ...]:
    """校验调度器输入：未传数组时接受旧的单例标识，否则要求与旧列一致。"""
    if explicit is None:
        return () if not legacy_slug else (normalize_pool_slug(legacy_slug),)
    slugs = normalize_pool_slugs(explicit)
    if len(slugs) != len(explicit):
        raise ValueError("项目资源池标识重复")
    if legacy_slug and (not slugs or normalize_pool_slug(legacy_slug) != slugs[0]):
        raise ValueError('项目资源池配置版本不一致')
    return slugs
