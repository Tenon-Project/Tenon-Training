"""Scheduler HTTP API views.

These endpoints expose the resource-pool and queue management services to the
plugin dynamic HTTP router. Business logic stays in ``backend.services``.
"""
from __future__ import annotations

import json
from dataclasses import asdict, is_dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Iterable, Mapping

from src.plugin_sdk import (
    PluginConflictError,
    PluginNotFoundError,
    PluginPermissionError,
    PluginValidationError,
    PluginUnavailableError,
)
from src.plugin_sdk.response import api_fail, api_success
from src.plugin_sdk.http import HttpRequest, JsonResponse
from ..services import plugin_apis_v3 as plugin_apis


class SchedulerHttpError(Exception):
    def __init__(self, message: str, *, code: str = 'training.scheduler.error', status: int = 400):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


def _coerce(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if is_dataclass(value):
        return _coerce(asdict(value))
    if isinstance(value, Mapping):
        return {str(k): _coerce(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_coerce(v) for v in value]
    return str(value)


def _ok(data: Any, *, status: int = 200) -> Any:
    return api_success(data=_coerce(data), http_status=status)


def _list_payload(items: Iterable[Any], *, total: int | None = None, page: int = 1, page_size: int | None = None, extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    rows = list(items)
    resolved_total = len(rows) if total is None else max(int(total), 0)
    resolved_page_size = page_size if page_size is not None else (resolved_total or 1)
    max_page = (resolved_total + resolved_page_size - 1) // resolved_page_size if resolved_page_size > 0 else 0
    payload = {
        'list': rows,
        'maxPage': max_page,
        'currentPage': page if max_page == 0 or page <= max_page else max_page,
    }
    if extra:
        payload.update(dict(extra))
    return payload


def _fail(message: str, *, code: str = 'training.scheduler.error', status: int = 400) -> Any:
    return api_fail(message=message, code=code, http_status=status)


def _actor_context(request: Any) -> dict[str, Any]:
    context = request.context
    principal = context.principal if context is not None else None
    if principal is not None and not principal.is_anonymous:
        return {
            'user_id': int(principal.user_id or 0),
            'username': str(principal.username or ''),
            'is_superuser': bool(principal.is_superuser),
            'permissions': tuple(principal.permissions or ()),
        }
    payload = request.jwt_payload
    if payload is not None and int(payload.user_id or 0):
        return {
            'user_id': int(payload.user_id or 0),
            'username': str(payload.username or ''),
            'is_superuser': False,
            'permissions': (),
        }
    raise SchedulerHttpError('未授权访问', code='training.scheduler.unauthenticated', status=401)


def _parse_body(request: Any, *, allowed: Iterable[str], required: Iterable[str] = ()) -> dict[str, Any]:
    raw = request.data
    if raw is None:
        raw = request.body
    if raw in (None, b'', ''):
        body: Any = {}
    elif isinstance(raw, dict):
        body = raw
    else:
        import json
        try:
            body = json.loads(raw.decode('utf-8') if isinstance(raw, (bytes, bytearray)) else str(raw))
        except Exception as exc:
            raise SchedulerHttpError('JSON 解析失败', code='training.scheduler.invalid_json') from exc
    if not isinstance(body, dict):
        raise SchedulerHttpError('请求体必须是 JSON 对象', code='training.scheduler.invalid_body')
    allowed_set = set(allowed)
    required_set = set(required)
    unknown = set(body) - allowed_set
    if unknown:
        raise SchedulerHttpError(
            f'未知字段: {", ".join(sorted(unknown))}',
            code='training.scheduler.unknown_field',
        )
    missing = required_set - set(body)
    if missing:
        raise SchedulerHttpError(
            f'缺少字段: {", ".join(sorted(missing))}',
            code='training.scheduler.missing_field',
        )
    return dict(body)


def _parse_int(value: Any, field: str, *, default: int | None = None, minimum: int | None = None, maximum: int | None = None) -> int:
    if value in (None, ''):
        if default is None:
            raise SchedulerHttpError(f'{field} 必填', code='training.scheduler.invalid_param')
        value = default
    try:
        result = int(value)
    except Exception as exc:
        raise SchedulerHttpError(f'{field} 必须是整数', code='training.scheduler.invalid_param') from exc
    if minimum is not None and result < minimum:
        raise SchedulerHttpError(f'{field} 不能小于 {minimum}', code='training.scheduler.invalid_param')
    if maximum is not None and result > maximum:
        raise SchedulerHttpError(f'{field} 不能大于 {maximum}', code='training.scheduler.invalid_param')
    return result


def _bool_query(value: Any, *, default: bool = False) -> bool:
    if value in (None, ''):
        return default
    if type(value) is not str:
        raise SchedulerHttpError('布尔查询参数无效', code='training.scheduler.invalid_param')
    normalized = value.strip().lower()
    if normalized in {'1', 'true', 'yes', 'on'}:
        return True
    if normalized in {'0', 'false', 'no', 'off'}:
        return False
    raise SchedulerHttpError('布尔查询参数无效', code='training.scheduler.invalid_param')


def _parse_query(request: Any, *, allowed: set[str]) -> None:
    unknown = set(request.GET) - allowed
    if unknown:
        raise SchedulerHttpError(
            f'未知查询参数: {", ".join(sorted(unknown))}',
            code='training.scheduler.unknown_field',
        )
    for name in allowed:
        if len(request.GET.getlist(name)) > 1:
            raise SchedulerHttpError(
                f'{name} 只能出现一次',
                code='training.scheduler.invalid_param',
            )


def _handle(callable_):
    try:
        return callable_()
    except SchedulerHttpError as exc:
        return _fail(exc.message, code=exc.code, status=exc.status)
    except PluginPermissionError:
        return _fail('权限不足', code='training.scheduler.permission_denied', status=403)
    except PermissionError as exc:
        return _fail(str(exc) or '权限不足', code='training.scheduler.permission_denied', status=403)
    except PluginNotFoundError:
        return _fail('资源不存在', code='training.scheduler.not_found', status=404)
    except PluginConflictError:
        return _fail('资源当前状态不允许该操作', code='training.scheduler.conflict', status=409)
    except PluginValidationError as exc:
        return _fail(str(exc) or '请求参数无效', code='training.scheduler.validation_error', status=400)
    except PluginUnavailableError:
        return _fail('调度服务暂不可用', code='training.scheduler.unavailable', status=503)
    except ValueError as exc:
        return _fail(str(exc), code='training.scheduler.validation_error', status=400)


def _write_audit(actor: Mapping[str, Any], action: str, resource: str, payload: Mapping[str, Any]) -> None:
    from .. import _require_plugin

    _require_plugin().write_audit(
        int(actor['user_id']),
        action,
        'TrainingScheduler',
        json.dumps(
            {'resource': resource, **dict(payload)},
            ensure_ascii=False,
            separators=(',', ':'),
            sort_keys=True,
        ),
    )


def list_queue(request: Any) -> Any:
    def run():
        snapshot = plugin_apis.api_queue_detailed_snapshot(_actor_context(request))
        return _ok(_list_payload(
            snapshot.get('items', []),
            total=snapshot.get('total'),
            extra={'counts_by_state': snapshot.get('counts_by_state', {})},
        ))
    return _handle(run)


def adjust_queue_priority(request: Any, job_id) -> Any:
    def run():
        body = _parse_body(request, allowed={'priority'}, required={'priority'})
        return _ok(plugin_apis.api_queue_adjust_priority(
            _actor_context(request),
            job_id=str(job_id),
            priority=_parse_int(body.get('priority'), 'priority', minimum=-1000, maximum=1000),
        ))
    return _handle(run)


def requeue_job(request: Any, job_id) -> Any:
    return _handle(lambda: _ok(plugin_apis.api_queue_requeue(_actor_context(request), job_id=str(job_id))))


def cancel_queue_entry(request: Any, job_id) -> Any:
    return _handle(lambda: _ok(plugin_apis.api_queue_cancel(_actor_context(request), job_id=str(job_id))))


def reset_job_dispatch(request: Any, job_id) -> Any:
    """清除 uncertain 派发缓存，让卡住的任务可以重新派发。

    请求体：``dispatch_id``（必填）、``runner_kind``（可选）、
    ``requeue``（可选，默认 true）。
    """
    def run():
        body = _parse_body(
            request,
            allowed={'dispatch_id', 'runner_kind', 'requeue'},
            required={'dispatch_id'},
        )
        return _ok(plugin_apis.api_job_dispatch_reset(
            _actor_context(request),
            job_id=str(job_id),
            dispatch_id=str(body['dispatch_id']),
            runner_kind=str(body.get('runner_kind') or ''),
            requeue=body.get('requeue') is not False,
        ))
    return _handle(run)


def list_resource_pools(request: Any) -> Any:
    def run():
        _parse_query(request, allowed={'include_disabled'})
        return _ok(_list_payload(plugin_apis.api_resource_pool_list(
            _actor_context(request),
            include_disabled=_bool_query(request.GET.get('include_disabled')),
        )))
    return _handle(run)


def resource_pool_catalog(request: Any) -> Any:
    def run():
        if set(request.GET):
            raise SchedulerHttpError(
                f'未知查询参数: {", ".join(sorted(request.GET))}',
                code='training.scheduler.unknown_field',
            )
        actor = _actor_context(request)
        result = plugin_apis.api_resource_pool_catalog(actor)
        _write_audit(
            actor,
            'scheduler.gpu_catalog.read',
            'TrainingSchedulerGpuCatalog',
            {'operation': 'read'},
        )
        return _ok(result)
    return _handle(run)


def gpu_inventory(request: HttpRequest) -> JsonResponse:
    """返回节点级 GPU 库存；不接受筛选参数，避免绕过宿主可见性边界。"""

    def run() -> JsonResponse:
        if request.body:
            raise SchedulerHttpError('库存读取不接受请求体', code='training.scheduler.unknown_field')
        if set(request.GET):
            raise SchedulerHttpError(
                f'未知查询参数: {", ".join(sorted(request.GET))}',
                code='training.scheduler.unknown_field',
            )
        actor = _actor_context(request)
        result = plugin_apis.api_gpu_inventory(actor)
        _write_audit(
            actor,
            'scheduler.gpu_inventory.read',
            'TrainingSchedulerGpuInventory',
            {'operation': 'read', 'node_count': result.summary.node_count},
        )
        return _ok(result)

    return _handle(run)


def upsert_resource_pool(request: Any) -> Any:
    def run():
        body = _parse_body(
            request,
            allowed={'slug', 'name', 'description', 'enabled', 'node_uuids', 'devices'},
            required={'slug', 'name'},
        )
        enabled = body.get('enabled', True)
        if type(enabled) is not bool:
            raise SchedulerHttpError(
                'enabled 必须是布尔值',
                code='training.scheduler.validation_error',
            )
        actor = _actor_context(request)
        result = plugin_apis.api_resource_pool_upsert(
            actor,
            # 不在 HTTP 层将 JSON 值强转为字符串；服务层的严格 parser
            # 必须能识别 number/object/array 等畸形输入，而不是持久化其
            # Python 文本表示。
            slug=body.get('slug'),
            name=body.get('name'),
            description=body.get('description', ''),
            enabled=enabled,
            node_uuids=body.get('node_uuids') or (),
            devices=body.get('devices') or (),
        )
        _write_audit(
            actor,
            'scheduler.resource_pool.upsert',
            'TrainingSchedulerGpuPool',
            {
                'pool_id': result.pool_id,
                'slug': result.slug,
                'node_member_count': len(result.node_uuids),
                'device_member_count': len(result.devices),
            },
        )
        return _ok(result)
    return _handle(run)


def delete_resource_pool(request: Any, slug) -> Any:
    def run():
        actor = _actor_context(request)
        slug_text = str(slug)
        deleted = plugin_apis.api_resource_pool_delete(actor, slug=slug_text)
        if deleted:
            _write_audit(
                actor,
                'scheduler.resource_pool.delete',
                'TrainingSchedulerGpuPool',
                {'slug': slug_text},
            )
        return _ok({'deleted': deleted, 'slug': slug_text})
    return _handle(run)


def resource_pool_capacity(request: Any, slug=None) -> Any:
    def run():
        _parse_query(request, allowed=set())
        result = plugin_apis.api_resource_pool_capacity(
            _actor_context(request),
            slug=str(slug) if slug else None,
        )
        if slug:
            return _ok(result)
        return _ok(_list_payload(result.get('items', []), total=result.get('total')))
    return _handle(run)


def resource_pool_allocations(request: Any, slug) -> Any:
    def run():
        _parse_query(request, allowed={'limit', 'offset'})
        limit = _parse_int(request.GET.get('limit'), 'limit', default=200, minimum=1, maximum=500)
        offset = _parse_int(request.GET.get('offset'), 'offset', default=0, minimum=0)
        result = plugin_apis.api_resource_pool_allocations(
            _actor_context(request),
            slug=str(slug),
            limit=limit,
            offset=offset,
        )
        return _ok(_list_payload(result.get('items', []), total=result.get('total'), page=offset // limit + 1, page_size=limit))
    return _handle(run)


def set_gpu_device_state(request: Any) -> Any:
    def run():
        body = _parse_body(
            request,
            allowed={'node_uuid', 'accelerator_id', 'state'},
            required={'node_uuid', 'state'},
        )
        node_uuid = body.get('node_uuid')
        state = body.get('state')
        accelerator_id = body.get('accelerator_id')
        if type(node_uuid) is not str or type(state) is not str:
            raise SchedulerHttpError(
                'node_uuid 和 state 必须是字符串',
                code='training.scheduler.validation_error',
            )
        if accelerator_id is not None and type(accelerator_id) is not str:
            raise SchedulerHttpError(
                'accelerator_id 必须是字符串或 null',
                code='training.scheduler.validation_error',
            )
        actor = _actor_context(request)
        result = plugin_apis.api_gpu_device_set_state(
            actor,
            node_uuid=node_uuid,
            accelerator_id=accelerator_id,
            state=state,
        )
        _write_audit(
            actor,
            'scheduler.gpu_device.state_change',
            'TrainingSchedulerGpuDevice',
            {
                'node_uuid': result['node_uuid'],
                'accelerator_id': result['accelerator_id'],
                'state': result['state'],
                'affected': result['affected'],
            },
        )
        return _ok(result)
    return _handle(run)


__all__ = (
    'list_queue',
    'adjust_queue_priority',
    'requeue_job',
    'cancel_queue_entry',
    'list_resource_pools',
    'gpu_inventory',
    'upsert_resource_pool',
    'delete_resource_pool',
    'resource_pool_capacity',
    'resource_pool_allocations',
    'set_gpu_device_state',
)
