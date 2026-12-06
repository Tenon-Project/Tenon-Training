"""Training-core HTTP facade for scheduler-owned queue and GPU pool APIs.

The frontend pages are registered by training-core, but queue/resource-pool
business logic belongs to training-scheduler. These views keep the HTTP entry
under /api/plugins/training-core/* while delegating every operation through
the scheduler Plugin API boundary.
"""
from __future__ import annotations

from dataclasses import asdict, is_dataclass
from typing import Any, Iterable, Mapping

from src.plugin_sdk import (
    PluginConflictError,
    PluginNotFoundError,
    PluginPermissionError,
    PluginValidationError,
    PluginUnavailableError,
)
from src.plugin_sdk.http import HttpRequest, JsonResponse

from .. import _require_plugin
from ..exceptions import TrainingCoreError
from ._helpers import (
    error_response,
    from_exception,
    json_response,
    paginated_payload,
    parse_request_body,
)


SCHEDULER_PLUGIN_ID = "training-scheduler"
_SCHEDULER_LOCAL_PERMISSIONS = frozenset({
    "training.scheduler.read",
    "training.scheduler.capacity.read",
    "training.scheduler.admin",
})


class SchedulerFacadeError(Exception):
    def __init__(self, message: str, *, code: str = "training.scheduler.error", status: int = 400):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


def _mapping_get(value: Any, key: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(key, default)
    if is_dataclass(value):
        return asdict(value).get(key, default)
    return default


def _query_value(request: HttpRequest, name: str, default: Any = None) -> Any:
    query = request.GET or {}
    return query.get(name, default)


def _actor_context(request: HttpRequest) -> dict[str, Any]:
    context = request.context
    principal = context.principal if context is not None else None
    if principal is not None and not principal.is_anonymous:
        return {
            "user_id": int(principal.user_id or 0),
            "username": str(principal.username or ""),
            "is_superuser": bool(principal.is_superuser),
            "permissions": tuple(principal.permissions or ()),
        }

    raise SchedulerFacadeError("未授权访问", code="training.scheduler.unauthenticated", status=401)


def _bool_query(value: Any, *, default: bool = False) -> bool:
    if value in (None, ""):
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: Any, field: str, *, default: int | None = None, minimum: int | None = None, maximum: int | None = None) -> int:
    if value in (None, ""):
        if default is None:
            raise SchedulerFacadeError(f"{field} 必填", code="training.scheduler.invalid_param")
        value = default
    try:
        result = int(value)
    except Exception as exc:
        raise SchedulerFacadeError(f"{field} 必须是整数", code="training.scheduler.invalid_param") from exc
    if minimum is not None and result < minimum:
        raise SchedulerFacadeError(f"{field} 不能小于 {minimum}", code="training.scheduler.invalid_param")
    if maximum is not None and result > maximum:
        raise SchedulerFacadeError(f"{field} 不能大于 {maximum}", code="training.scheduler.invalid_param")
    return result


def _list_payload(items: Iterable[Any], *, total: int | None = None, page: int = 1, page_size: int | None = None, extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    payload = paginated_payload(items, total=total, page=page, page_size=page_size)
    if extra:
        payload.update(dict(extra))
    return payload


def _call_scheduler(api_name: str, actor: Mapping[str, Any], **kwargs):
    plugin = _require_plugin()
    # HTTP routes are authorized with the training-core-scoped permission
    # (for example ``plugin.training-core.training.scheduler.capacity.read``),
    # while training-scheduler's public plugin API deliberately consumes its
    # own local permission names.  Project only the explicitly declared
    # scheduler permissions across this facade boundary.  The host invocation
    # context still authenticates the caller plugin and final user; this is not
    # a user-supplied permission grant.
    projected_permissions = list(actor.get("permissions", ()) or ())
    training_core_prefix = "plugin.training-core."
    for permission in tuple(projected_permissions):
        if not permission.startswith(training_core_prefix):
            continue
        local_permission = permission[len(training_core_prefix):]
        if (
            local_permission in _SCHEDULER_LOCAL_PERMISSIONS
            and local_permission not in projected_permissions
        ):
            projected_permissions.append(local_permission)
    scheduler_actor = dict(actor)
    scheduler_actor["permissions"] = tuple(projected_permissions)
    return plugin.call_plugin_api(SCHEDULER_PLUGIN_ID, api_name, scheduler_actor, **kwargs)


def _handle(callable_) -> JsonResponse:
    try:
        return callable_()
    except TrainingCoreError as exc:
        return from_exception(exc)
    except SchedulerFacadeError as exc:
        return error_response(exc.message, code=exc.code, status=exc.status)
    except PluginPermissionError:
        # 跨插件边界把权限拒绝转成 SDK 类型化错误；边界会出于零信任原则净化
        # 目标插件消息，这里使用本端固定的安全文案，保持 403 语义。
        return error_response("权限不足", code="training.scheduler.permission_denied", status=403)
    except PermissionError as exc:
        return error_response(
            str(exc) or "权限不足",
            code="training.scheduler.permission_denied",
            status=403,
        )
    except PluginNotFoundError:
        # 跨插件边界把仓储层 LookupError 转成 SDK 类型化错误；边界会出于零信任
        # 原则净化目标插件消息，这里使用本端固定的安全文案，保持 404 语义。
        return error_response("队列条目不存在", code="training.scheduler.not_found", status=404)
    except PluginConflictError:
        # 状态机拒绝（条目已结束、仍有活跃分配等）是调用方与资源状态的冲突，保持 409 语义。
        return error_response("队列条目当前状态不允许该操作", code="training.scheduler.conflict", status=409)
    except PluginValidationError:
        return error_response("请求参数无效", code="training.scheduler.validation_error", status=400)
    except PluginUnavailableError:
        return error_response("调度服务暂不可用", code="training.scheduler.unavailable", status=503)
    except ValueError as exc:
        message = str(exc)
        if "未加载" in message or "未注册 API" in message:
            return error_response(
                message or "training-scheduler 插件不可用",
                code="training.scheduler.unavailable",
                status=503,
            )
        return error_response(message, code="training.scheduler.validation_error", status=400)
    except RuntimeError as exc:
        return error_response(str(exc), code="training.scheduler.facade_unavailable", status=503)


def list_queue(request: HttpRequest) -> JsonResponse:
    def run():
        snapshot = _call_scheduler("scheduler.queue.detailed_snapshot", _actor_context(request))
        return json_response(_list_payload(
            snapshot.get("items", []),
            total=snapshot.get("total"),
            extra={"counts_by_state": snapshot.get("counts_by_state", {})},
        ))

    return _handle(run)


def adjust_queue_priority(request: HttpRequest, job_id) -> JsonResponse:
    def run():
        body = parse_request_body(request, allowed={"priority"}, required={"priority"})
        return json_response(_call_scheduler(
            "scheduler.queue.adjust_priority",
            _actor_context(request),
            job_id=str(job_id),
            priority=_parse_int(body.get("priority"), "priority", minimum=-1000, maximum=1000),
        ))

    return _handle(run)


def requeue_job(request: HttpRequest, job_id) -> JsonResponse:
    return _handle(lambda: json_response(_call_scheduler(
        "scheduler.queue.requeue",
        _actor_context(request),
        job_id=str(job_id),
    )))


def cancel_queue_entry(request: HttpRequest, job_id) -> JsonResponse:
    return _handle(lambda: json_response(_call_scheduler(
        "scheduler.queue.cancel",
        _actor_context(request),
        job_id=str(job_id),
    )))


def reset_job_dispatch(request: HttpRequest, job_id) -> JsonResponse:
    """清除 uncertain 派发缓存。

    ``uncertain`` 表示「上次派发可能已启动执行资源」，正常流程永久禁止重放；
    这是管理员显式承担风险的出口，重置后调度器会重新派发。
    """
    def run():
        body = parse_request_body(
            request,
            allowed={"dispatch_id", "requeue"},
            required={"dispatch_id"},
        )
        return json_response(_call_scheduler(
            "scheduler.queue.dispatch_reset",
            _actor_context(request),
            job_id=str(job_id),
            dispatch_id=str(body.get("dispatch_id") or ""),
            requeue=body.get("requeue") is not False,
        ))

    return _handle(run)


def list_resource_pools(request: HttpRequest) -> JsonResponse:
    return _handle(lambda: json_response(_list_payload(_call_scheduler(
        "scheduler.resource_pool.list",
        _actor_context(request),
        include_disabled=_bool_query(_query_value(request, "include_disabled")),
    ))))


def upsert_resource_pool(request: HttpRequest) -> JsonResponse:
    def run():
        body = parse_request_body(
            request,
            allowed={"slug", "name", "description", "enabled", "node_uuids", "devices"},
            required={"slug", "name"},
        )
        return json_response(_call_scheduler(
            "scheduler.resource_pool.upsert",
            _actor_context(request),
            slug=str(body.get("slug") or ""),
            name=str(body.get("name") or ""),
            description=str(body.get("description") or ""),
            enabled=bool(body.get("enabled", True)),
            node_uuids=body.get("node_uuids") or (),
            devices=body.get("devices") or (),
        ))

    return _handle(run)


def delete_resource_pool(request: HttpRequest, slug) -> JsonResponse:
    def run():
        deleted = _call_scheduler(
            "scheduler.resource_pool.delete",
            _actor_context(request),
            slug=str(slug),
        )
        return json_response({"deleted": deleted, "slug": str(slug)})

    return _handle(run)


def resource_pool_capacity(request: HttpRequest, slug=None) -> JsonResponse:
    def run():
        result = _call_scheduler(
            "scheduler.resource_pool.capacity",
            _actor_context(request),
            slug=str(slug) if slug else None,
        )
        if slug:
            return json_response(result)
        return json_response(_list_payload(result.get("items", []), total=result.get("total")))

    return _handle(run)


def cluster_capacity(request: HttpRequest) -> JsonResponse:
    """返回集群 GPU 容量和节点展示名称，供资源感知提交表单使用。"""
    def run():
        from ..serializers import parse_optional_uuid
        query = dict(request.GET or {})
        if set(query) - {"project_id"}:
            raise SchedulerFacadeError("未知容量查询参数")
        project_id = parse_optional_uuid(_query_value(request, "project_id"), "project_id")
        result = _project_capacity(request, project_id)

        total_by_vendor = dict(_mapping_get(result, "total_gpus_by_vendor", {}) or {})
        free_by_vendor = dict(_mapping_get(result, "free_gpus_by_vendor", {}) or {})
        by_node = []
        for item in _mapping_get(result, "by_node", ()) or ():
            node_uuid = str(_mapping_get(item, "node_uuid", "") or "")
            node_name = str(_mapping_get(item, "node_name", "") or "").strip()
            node_total = dict(_mapping_get(item, "total_by_vendor", {}) or {})
            node_free = dict(_mapping_get(item, "free_by_vendor", {}) or {})
            devices = []
            for device in _mapping_get(item, "devices", ()) or ():
                devices.append({
                    "vendor": str(_mapping_get(device, "vendor", "") or ""),
                    "model": str(_mapping_get(device, "model", "") or ""),
                    "memory_gb": float(_mapping_get(device, "memory_gb", 0) or 0),
                    "busy": bool(_mapping_get(device, "busy", False)),
                })
            by_node.append({
                "node_uuid": node_uuid,
                "node_name": node_name,
                "total_by_vendor": node_total,
                "free_by_vendor": node_free,
                "total_gpus": sum(int(value or 0) for value in node_total.values()),
                "free_gpus": sum(int(value or 0) for value in node_free.values()),
                "devices": devices,
                **({
                    "cpu_model": str(_mapping_get(item, "cpu_model", "") or ""),
                    "cpu_count": int(_mapping_get(item, "cpu_count", 0) or 0),
                    "memory_bytes": int(_mapping_get(item, "memory_bytes", 0) or 0),
                    "free_cpu_count": int(_mapping_get(item, "free_cpu_count", 0) or 0),
                    "free_memory_bytes": int(_mapping_get(item, "free_memory_bytes", 0) or 0),
                } if project_id else {}),
            })
        return json_response({
            "total_gpus_by_vendor": total_by_vendor,
            "free_gpus_by_vendor": free_by_vendor,
            "total_gpus": sum(int(value or 0) for value in total_by_vendor.values()),
            "free_gpus_total": sum(int(value or 0) for value in free_by_vendor.values()),
            # 可调度 CPU 任务的在线节点数（CPU 任务不占 GPU 设备）。
            "cpu_nodes": int(_mapping_get(result, "cpu_nodes", 0) or 0),
            "max_free_gpus_per_node": max((item["free_gpus"] for item in by_node), default=0),
            "by_node": by_node,
        })

    return _handle(run)


def _project_capacity(request: HttpRequest, project_id: str | None):
    options = {}
    if project_id:
        from ..services.project import get_project_for_user
        from ._helpers import require_actor

        project = get_project_for_user(require_actor(request), project_id)
        # 项目维度必须按调用者可见节点过滤；默认资源池只额外收窄节点集合。
        options["project_scoped"] = True
        pool_slug = str(project.default_resource_pool_slug or "").strip()
        if pool_slug:
            options["project_pool_slug"] = pool_slug
    return _call_scheduler("scheduler.cluster.capacity", _actor_context(request), **options)


def validate_visible_placement_nodes(request: HttpRequest, project_id: str, nodes: list[str]) -> None:
    from ..exceptions import IDORError, UpstreamUnavailable

    if not nodes:
        return
    try:
        result = _project_capacity(request, project_id)
    except (PluginPermissionError, PermissionError) as exc:
        raise IDORError("无权指定训练节点") from exc
    except (PluginNotFoundError, PluginUnavailableError) as exc:
        raise UpstreamUnavailable("当前无法读取训练节点") from exc
    visible = {
        _mapping_get(item, "node_uuid")
        for item in (_mapping_get(result, "by_node", ()) or ())
    }
    if {node.lower() for node in nodes} - {str(node).lower() for node in visible}:
        raise IDORError("指定节点不存在、已离线或不在当前项目可用范围内")


def resource_pool_allocations(request: HttpRequest, slug) -> JsonResponse:
    def run():
        limit = _parse_int(_query_value(request, "limit"), "limit", default=200, minimum=1, maximum=500)
        offset = _parse_int(_query_value(request, "offset"), "offset", default=0, minimum=0)
        result = _call_scheduler(
            "scheduler.resource_pool.allocations",
            _actor_context(request),
            slug=str(slug),
            limit=limit,
            offset=offset,
        )
        return json_response(_list_payload(
            result.get("items", []),
            total=result.get("total"),
            page=offset // limit + 1,
            page_size=limit,
        ))

    return _handle(run)


def set_gpu_device_state(request: HttpRequest) -> JsonResponse:
    def run():
        body = parse_request_body(
            request,
            allowed={"node_uuid", "accelerator_id", "state"},
            required={"node_uuid", "state"},
        )
        return json_response(_call_scheduler(
            "scheduler.gpu_device.set_state",
            _actor_context(request),
            node_uuid=str(body.get("node_uuid") or ""),
            accelerator_id=body.get("accelerator_id"),
            state=str(body.get("state") or ""),
        ))

    return _handle(run)


__all__ = (
    "list_queue",
    "adjust_queue_priority",
    "requeue_job",
    "cancel_queue_entry",
    "list_resource_pools",
    "upsert_resource_pool",
    "delete_resource_pool",
    "resource_pool_capacity",
    "cluster_capacity",
    "resource_pool_allocations",
    "set_gpu_device_state",
)
