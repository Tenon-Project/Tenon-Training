"""training-cvat 资源目录浏览服务。

封装 CVAT 项目/任务目录的分页读取：参数校验、连接鉴权、
短 TTL 缓存与结果清洗，向 API 层返回统一的分页字典。
"""

from __future__ import annotations

from src.plugin_sdk.cache_namespace import CacheKey
from src.plugin_sdk.runtime import get_context

from ..exceptions import CvatProtocolError, CvatValidationError
from .connections import build_client, get_connection_config


_CACHE_TIMEOUT_SECONDS = 60


def _pagination(page: object, page_size: object) -> tuple[int, int]:
    """校验分页参数。

    Args:
        page: 页码，必须为正整数。
        page_size: 每页条数，必须在 1 到 200 之间。

    Returns:
        (页码, 每页条数) 元组。

    Raises:
        CvatValidationError: 参数类型或范围非法时。
    """
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        raise CvatValidationError('page 必须是正整数')
    if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 200:
        raise CvatValidationError('page_size 必须在 1 到 200 之间')
    return page, page_size


def _positive_id(value: object, field: str) -> int:
    """校验字段值为正整数。

    Args:
        value: 待校验的值，拒绝 bool 与非正整数。
        field: 字段名，用于错误提示。

    Returns:
        校验通过的正整数。

    Raises:
        CvatValidationError: 值不是正整数时。
    """
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise CvatValidationError(f'{field} 必须是正整数')
    return value


def _cache_key(kind: str, project_id: str, connection_id: str, page: int, page_size: int, resource_id: int = 0) -> CacheKey:
    """构造目录分页缓存键（按种类、项目、连接、资源与分页参数维度）。"""
    return CacheKey({
        'kind': kind,
        'project_id': project_id,
        'connection_id': connection_id,
        'resource_id': resource_id,
        'page': page,
        'page_size': page_size,
    })


def _catalog_cache():
    """获取目录分页缓存命名空间。"""
    return get_context().cache.namespace('catalog_page')


def _sanitize_page(page_result) -> dict[str, object]:
    """清洗 CVAT 分页结果为统一字典，并校验 count/next_page 合法性。

    Args:
        page_result: CVAT 客户端返回的分页结果。

    Returns:
        包含 items/count/next_page 的字典。

    Raises:
        CvatProtocolError: count 或 next_page 不符合协议约定时。
    """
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
    """严格校验缓存的分页字典结构，非法时返回 None 触发回源。

    Args:
        value: 缓存读取的原始值。

    Returns:
        结构合法时返回清洗后的分页字典，否则 None。
    """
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
    """按可选工厂构造 CVAT 客户端，缺省走连接服务默认构造。"""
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
    """分页列出连接下的 CVAT 项目目录，优先命中缓存。

    Args:
        actor: 操作主体上下文。
        project_id: 训练项目 ID。
        connection_id: CVAT 连接 ID。
        page: 页码，正整数。
        page_size: 每页条数，1-200。
        plugin_service: 插件服务对象。
        client_factory: 可选客户端工厂，用于测试注入。

    Returns:
        包含 items/count/next_page 的分页字典。

    Raises:
        CvatValidationError: 分页参数非法或连接不可用时。
        CvatProtocolError: CVAT 响应结构非法时。
    """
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
    """分页列出指定 CVAT 项目下的任务目录，优先命中缓存。

    Args:
        actor: 操作主体上下文。
        project_id: 训练项目 ID。
        connection_id: CVAT 连接 ID。
        cvat_project_id: CVAT 侧项目 ID，必须为正整数。
        page: 页码，正整数。
        page_size: 每页条数，1-200。
        plugin_service: 插件服务对象。
        client_factory: 可选客户端工厂，用于测试注入。

    Returns:
        包含 items/count/next_page 的分页字典。

    Raises:
        CvatValidationError: 参数非法或连接不可用时。
        CvatProtocolError: CVAT 响应结构非法时。
    """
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
