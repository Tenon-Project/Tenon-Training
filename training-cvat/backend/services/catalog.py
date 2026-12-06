from __future__ import annotations

from src.plugin_sdk.cache_namespace import CacheKey
from src.plugin_sdk.runtime import get_context

from ..exceptions import CvatProtocolError, CvatValidationError
from .connections import build_client, get_connection_config


_CACHE_TIMEOUT_SECONDS = 60


def _pagination(page: object, page_size: object) -> tuple[int, int]:
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        raise CvatValidationError('page 必须是正整数')
    if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 200:
        raise CvatValidationError('page_size 必须在 1 到 200 之间')
    return page, page_size


def _positive_id(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise CvatValidationError(f'{field} 必须是正整数')
    return value


def _cache_key(kind: str, project_id: str, connection_id: str, page: int, page_size: int, resource_id: int = 0) -> CacheKey:
    return CacheKey({
        'kind': kind,
        'project_id': project_id,
        'connection_id': connection_id,
        'resource_id': resource_id,
        'page': page,
        'page_size': page_size,
    })


def _catalog_cache():
    return get_context().cache.namespace('catalog_page')


def _sanitize_page(page_result) -> dict[str, object]:
    items = []
    for item in page_result.items:
        items.append({
            'id': int(item.id),
            'name': str(item.name),
            'updated_date': str(item.updated_date),
            'subset': str(item.subset),
        })
    count = page_result.count
    next_page = page_result.next_page
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise CvatProtocolError('CVAT 目录 count 非法')
    if next_page is not None and (isinstance(next_page, bool) or not isinstance(next_page, int) or next_page <= 0):
        raise CvatProtocolError('CVAT 目录 next_page 非法')
    return {'items': items, 'count': count, 'next_page': next_page}


def _validated_cached_page(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict) or set(value) != {'items', 'count', 'next_page'}:
        return None
    items = value.get('items')
    count = value.get('count')
    next_page = value.get('next_page')
    if not isinstance(items, list) or isinstance(count, bool) or not isinstance(count, int) or count < 0:
        return None
    if next_page is not None and (isinstance(next_page, bool) or not isinstance(next_page, int) or next_page <= 0):
        return None
    sanitized_items = []
    for item in items:
        if not isinstance(item, dict) or set(item) != {'id', 'name', 'updated_date', 'subset'}:
            return None
        item_id = item.get('id')
        name = item.get('name')
        updated_date = item.get('updated_date')
        subset = item.get('subset')
        if isinstance(item_id, bool) or not isinstance(item_id, int) or item_id <= 0:
            return None
        if not all(isinstance(field, str) for field in (name, updated_date, subset)):
            return None
        sanitized_items.append({
            'id': item_id,
            'name': name,
            'updated_date': updated_date,
            'subset': subset,
        })
    return {'items': sanitized_items, 'count': count, 'next_page': next_page}


def _client_for(config, plugin_service, client_factory):
    if client_factory is not None:
        return client_factory(config)
    return build_client(config, plugin_service)


def list_projects(
    actor,
    *,
    project_id: object,
    connection_id: object,
    page: int,
    page_size: int,
    plugin_service,
    client_factory=None,
) -> dict[str, object]:
    page, page_size = _pagination(page, page_size)
    config = get_connection_config(
        actor,
        project_id=project_id,
        connection_id=connection_id,
        plugin_service=plugin_service,
    )
    key = _cache_key('projects', config.project_id, config.id, page, page_size)
    cached = _validated_cached_page(_catalog_cache().get(key=key, default=None))
    if cached is not None:
        return cached
    result = _sanitize_page(_client_for(config, plugin_service, client_factory).list_projects(
        page=page,
        page_size=page_size,
    ))
    _catalog_cache().set(key=key, value=result, ttl_seconds=_CACHE_TIMEOUT_SECONDS)
    return result


def list_project_tasks(
    actor,
    *,
    project_id: object,
    connection_id: object,
    cvat_project_id: int,
    page: int,
    page_size: int,
    plugin_service,
    client_factory=None,
) -> dict[str, object]:
    page, page_size = _pagination(page, page_size)
    cvat_project_id = _positive_id(cvat_project_id, 'cvat_project_id')
    config = get_connection_config(
        actor,
        project_id=project_id,
        connection_id=connection_id,
        plugin_service=plugin_service,
    )
    key = _cache_key('tasks', config.project_id, config.id, page, page_size, cvat_project_id)
    cached = _validated_cached_page(_catalog_cache().get(key=key, default=None))
    if cached is not None:
        return cached
    result = _sanitize_page(_client_for(config, plugin_service, client_factory).list_project_tasks(
        cvat_project_id,
        page=page,
        page_size=page_size,
    ))
    _catalog_cache().set(key=key, value=result, ttl_seconds=_CACHE_TIMEOUT_SECONDS)
    return result


__all__ = ('list_project_tasks', 'list_projects')
