"""Canonical project resource-pool bindings; Core stores snapshots, not Scheduler models."""
from dataclasses import dataclass

MAX_PROJECT_RESOURCE_POOLS = 64


@dataclass(frozen=True, slots=True)
class ResourcePoolBinding:
    slug: str
    name: str


def normalize_pool_slug(value: object) -> str:
    if (not isinstance(value, str) or not value or value != value.strip() or len(value) > 64
            or any(not (c.isalnum() or c in {'_', '-'}) for c in value)):
        raise ValueError('资源池标识无效')
    return value


def normalize_pool_slugs(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or len(value) > MAX_PROJECT_RESOURCE_POOLS:
        raise ValueError('项目资源池必须是有限的标识数组')
    slugs = tuple(normalize_pool_slug(item) for item in value)
    if len(set(slugs)) != len(slugs):
        raise ValueError('项目资源池标识重复')
    return tuple(sorted(slugs))


def stored_pool_bindings(raw: object, legacy_slug: str = '', legacy_name: str = '') -> tuple[ResourcePoolBinding, ...]:
    # Additive migrations leave old rows with an empty JSON field; the legacy
    # singleton is authoritative only in that exact compatibility case.
    if raw is None or raw == [] or raw == ():
        if not legacy_slug:
            return ()
        return (ResourcePoolBinding(normalize_pool_slug(legacy_slug), legacy_name or legacy_slug),)
    if not isinstance(raw, (list, tuple)):
        raise ValueError('项目资源池配置无效')
    slugs = normalize_pool_slugs([entry.get('slug') if isinstance(entry, dict) else None for entry in raw])
    by_slug = {}
    for entry in raw:
        if set(entry) != {'slug', 'name'} or not isinstance(entry['name'], str) or not entry['name'].strip() or len(entry['name']) > 128:
            raise ValueError('项目资源池快照无效')
        by_slug[entry['slug']] = ResourcePoolBinding(entry['slug'], entry['name'])
    # A stale writer changing the legacy column cannot broaden a multi-pool
    # scope; mismatched data fails closed instead of silently choosing a pool.
    if slugs and legacy_slug != slugs[0]:
        raise ValueError('项目资源池配置版本不一致')
    return tuple(by_slug[slug] for slug in slugs)


def scoped_pool_slugs(explicit: object = None, legacy_slug: object = '') -> tuple[str, ...]:
    """Validate scheduler inputs, accepting the former singleton only when no array was sent."""
    if explicit is None:
        return () if not legacy_slug else (normalize_pool_slug(legacy_slug),)
    slugs = normalize_pool_slugs(explicit)
    if legacy_slug and (not slugs or normalize_pool_slug(legacy_slug) != slugs[0]):
        raise ValueError('项目资源池配置版本不一致')
    return slugs
