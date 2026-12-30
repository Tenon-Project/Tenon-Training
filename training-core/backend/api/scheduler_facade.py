"""training-core 面向调度器所属队列与 GPU 池 API 的 HTTP 门面。

前端页面由 training-core 注册，队列/资源池业务逻辑位于 scheduler 子包
（2026-12 并入 core）。这些视图保持 /api/plugins/training-core/* 下的
HTTP 入口，进程内直调调度器服务函数，并保留调度器自身的本地权限校验。
"""
from __future__ import annotations

import json
from dataclasses import asdict, is_dataclass
from typing import Any, Iterable, Mapping

from src.plugin_sdk import (
    Log,
    PluginConflictError,
    PluginNotFoundError,
    PluginPermissionError,
    PluginValidationError,
    PluginUnavailableError,
)
from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..exceptions import TrainingCoreError, UnknownFieldError
from ._helpers import (
    error_response,
    from_exception,
    has_permission,
    has_request_body,
    json_response,
    paginated_payload,
    parse_request_body,
)


_SCHEDULER_LOCAL_PERMISSIONS = frozenset({
    "training.scheduler.read",
    "training.scheduler.capacity.read",
    "training.scheduler.admin",
})


class SchedulerFacadeError(Exception):
    """调度器门面错误：携带稳定错误码与 HTTP 状态。"""

    def __init__(self, message: str, *, code: str = "training.scheduler.error", status: int = 400):
        """记录错误消息、稳定错误码与 HTTP 状态。"""
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


def _mapping_get(value: Any, key: str, default: Any = None) -> Any:
    """从 Mapping 或 dataclass 安全读取字段。"""
    if isinstance(value, Mapping):
        return value.get(key, default)
    if is_dataclass(value):
        return asdict(value).get(key, default)
    return default


def _query_value(request: HttpRequest, name: str, default: Any = None) -> Any:
    """读取查询参数，缺省返回默认值。"""
    query = request.GET or {}
    return query.get(name, default)


def _actor_context(request: HttpRequest) -> dict[str, Any]:
    """从请求上下文构造操作者身份；未认证时抛 401。"""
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
    """解析布尔查询参数；未知取值一律 400。"""
    # 与调度器原 HTTP 层一致：未知布尔值一律 400，而不是静默按默认值处理。
    if value in (None, ""):
        return default
    if type(value) is not str:
        raise SchedulerFacadeError("布尔查询参数无效", code="training.scheduler.invalid_param")
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise SchedulerFacadeError("布尔查询参数无效", code="training.scheduler.invalid_param")


def _check_query(request: HttpRequest, allowed: frozenset[str]) -> None:
    """拒绝未知查询参数与重复参数（与调度器原 HTTP 层契约一致）。"""
    query = request.GET or {}
    unknown = set(query) - set(allowed)
    if unknown:
        raise SchedulerFacadeError(
            f"未知查询参数: {', '.join(sorted(unknown))}",
            code="training.scheduler.unknown_field",
        )
    for name in sorted(allowed):
        try:
            values = query.getlist(name)
        except AttributeError:
            values = [query.get(name)]
        if len([value for value in values if value is not None]) > 1:
            raise SchedulerFacadeError(
                f"{name} 只能出现一次",
                code="training.scheduler.invalid_param",
            )


def _write_audit(actor: Mapping[str, Any], action: str, resource: str, payload: Mapping[str, Any]) -> None:
    """落审计；资源类型与动作名沿用调度器原 HTTP 层，保证新旧审计连续可查。"""
    from .. import _require_plugin

    _require_plugin().write_audit(
        int(actor["user_id"]),
        action,
        "TrainingScheduler",
        json.dumps(
            {"resource": resource, **dict(payload)},
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ),
    )


def _parse_body(
    request: HttpRequest,
    *,
    allowed: set[str],
    required: set[str] | None = None,
) -> dict:
    """解析请求体；未知字段映射为调度器稳定错误码 ``training.scheduler.unknown_field``。

    并入后路由由 core 的 facade 承接，调度器原 HTTP 契约（错误码、文案）保持
    不变，避免前端按码分支失效。
    """
    try:
        return parse_request_body(request, allowed=allowed, required=required or ())
    except UnknownFieldError as exc:
        raise SchedulerFacadeError(
            f"未知字段: {', '.join(exc.fields)}",
            code="training.scheduler.unknown_field",
            status=400,
        ) from exc


def _parse_int(value: Any, field: str, *, default: int | None = None, minimum: int | None = None, maximum: int | None = None) -> int:
    """解析整数字段并校验必填与取值范围。"""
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
    """构造分页响应负载并合并附加字段。"""
    payload = paginated_payload(items, total=total, page=page, page_size=page_size)
    if extra:
        payload.update(dict(extra))
    return payload


def _call_scheduler(api_name: str, actor: Mapping[str, Any], **kwargs):
    """把 core 权限投影为调度器本地权限后进程内直调调度器服务。"""
    # HTTP routes are authorized with the training-core-scoped permission
    # (for example ``plugin.training-core.training.scheduler.capacity.read``),
    # while the scheduler service functions deliberately consume their own
    # local permission names.  Project only the explicitly declared
    # scheduler permissions across this facade boundary.  The host request
    # middleware still authenticates the final user; this is not a
    # user-supplied permission grant.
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
    # 调度器并入 core 后进程内直调（显式注册表查找，未知 API 一律拒绝）；
    # 服务侧的载荷校验与本地权限判定照常执行。
    from ..scheduler.services import plugin_apis_v3

    functions = {
        "scheduler.queue.detailed_snapshot": plugin_apis_v3.api_queue_detailed_snapshot,
        "scheduler.queue.adjust_priority": plugin_apis_v3.api_queue_adjust_priority,
        "scheduler.queue.requeue": plugin_apis_v3.api_queue_requeue,
        "scheduler.queue.cancel": plugin_apis_v3.api_queue_cancel,
        "scheduler.queue.dispatch_reset": plugin_apis_v3.api_job_dispatch_reset,
        "scheduler.resource_pool.list": plugin_apis_v3.api_resource_pool_list,
        "scheduler.resource_pool.upsert": plugin_apis_v3.api_resource_pool_upsert,
        "scheduler.resource_pool.delete": plugin_apis_v3.api_resource_pool_delete,
        "scheduler.resource_pool.capacity": plugin_apis_v3.api_resource_pool_capacity,
        "scheduler.resource_pool.allocations": plugin_apis_v3.api_resource_pool_allocations,
        "scheduler.cluster.capacity": plugin_apis_v3.api_cluster_capacity,
        "scheduler.gpu_device.set_state": plugin_apis_v3.api_gpu_device_set_state,
        "scheduler.gpu.inventory": plugin_apis_v3.api_gpu_inventory,
        "scheduler.gpu.catalog": plugin_apis_v3.api_resource_pool_catalog,
    }
    func = functions.get(str(api_name or ""))
    if func is None:
        raise SchedulerFacadeError(
            f"未注册的调度器内部 API: {api_name}",
            code="training.scheduler.unavailable",
            status=503,
        )
    return func(scheduler_actor, **kwargs)


def _handle(callable_) -> JsonResponse:
    """统一执行入口并把各类异常翻译为调度器稳定错误响应。"""
    try:
        return callable_()
    except TrainingCoreError as exc:
        return from_exception(exc)
    except SchedulerFacadeError as exc:
        return error_response(exc.message, code=exc.code, status=exc.status)
    except PluginPermissionError as exc:
        Log.warning(f"[training-scheduler] facade permission denied: {exc}")
        # 权限拒绝统一用固定安全文案，保持 403 语义。
        return error_response("权限不足", code="training.scheduler.permission_denied", status=403)
    except PermissionError as exc:
        return error_response(
            str(exc) or "权限不足",
            code="training.scheduler.permission_denied",
            status=403,
        )
    except PluginNotFoundError:
        # 仓储层 LookupError 转成固定文案，保持 404 语义。
        return error_response("队列条目不存在", code="training.scheduler.not_found", status=404)
    except PluginConflictError:
        # 状态机拒绝（条目已结束、仍有活跃分配等）是调用方与资源状态的冲突，保持 409 语义。
        return error_response("队列条目当前状态不允许该操作", code="training.scheduler.conflict", status=409)
    except PluginValidationError:
        return error_response("请求参数无效", code="training.scheduler.validation_error", status=400)
    except PluginUnavailableError:
        return error_response("调度服务暂不可用", code="training.scheduler.unavailable", status=503)
    except ValueError as exc:
        return error_response(str(exc), code="training.scheduler.validation_error", status=400)
    except RuntimeError as exc:
        return error_response(str(exc), code="training.scheduler.facade_unavailable", status=503)


def list_queue(request: HttpRequest) -> JsonResponse:
    """列出调度队列详细快照；按任务读权限决定观察项脱敏。"""
    def run():
        """执行队列快照查询与观察项脱敏。"""
        _check_query(request, frozenset({"page", "page_size", "state"}))
        page = _parse_int(_query_value(request, "page"), "page", default=1, minimum=1)
        page_size = None
        if "page_size" in request.GET or "page" in request.GET:
            page_size = _parse_int(_query_value(request, "page_size"), "page_size", default=20, minimum=1, maximum=100)
        state = _query_value(request, "state")
        if state not in (None, "waiting", "allocating", "ready", "dispatched"):
            raise SchedulerFacadeError("队列状态无效", code="training.scheduler.invalid_param")
        actor = _actor_context(request)
        # Resolve the exact detail-route permission with the authenticated host
        # principal, including wildcards and explicit denies. Do not interpret
        # the actor's raw permission-code list as a grant for this capability.
        job_read_permission = "plugin.training-core.job.read"
        can_read_jobs = has_permission(request, job_read_permission)
        permissions = tuple(code for code in actor["permissions"] if code != job_read_permission)
        actor["permissions"] = permissions + ((job_read_permission,) if can_read_jobs else ())
        snapshot = _call_scheduler("scheduler.queue.detailed_snapshot", actor,
                                   page=page, page_size=page_size, state=state)
        from ..scheduler.services.plugin_apis_v3 import redact_queue_observer_item
        items = [
            {**item, "can_open_job_detail": True} if can_read_jobs and item.get("can_open_job_detail") is True
            else redact_queue_observer_item(item)
            for item in snapshot.get("items", [])
        ]
        return json_response(_list_payload(
            items,
            total=snapshot.get("total"), page=page, page_size=page_size,
            extra={"counts_by_state": snapshot.get("counts_by_state", {}), "total": snapshot.get("total", len(items))},
        ))

    return _handle(run)


def get_queue_telemetry_stream_ticket(request: HttpRequest) -> JsonResponse:
    """签发队列遥测实时流票据。"""
    def run():
        """签发并返回流票据。"""
        from ._helpers import require_actor
        from ..services.queue_realtime_stream import issue_queue_telemetry_stream_ticket
        _check_query(request, frozenset())
        if has_request_body(request):
            _parse_body(request, allowed=set())
        return json_response(issue_queue_telemetry_stream_ticket(require_actor(request)))
    return _handle(run)


def adjust_queue_priority(request: HttpRequest, job_id) -> JsonResponse:
    """调整队列条目优先级（-1000..1000）。"""
    def run():
        """校验优先级并转发调整请求。"""
        body = _parse_body(request, allowed={"priority"}, required={"priority"})
        return json_response(_call_scheduler(
            "scheduler.queue.adjust_priority",
            _actor_context(request),
            job_id=str(job_id),
            priority=_parse_int(body.get("priority"), "priority", minimum=-1000, maximum=1000),
        ))

    return _handle(run)


def requeue_job(request: HttpRequest, job_id) -> JsonResponse:
    """把任务重新入队。"""
    return _handle(lambda: json_response(_call_scheduler(
        "scheduler.queue.requeue",
        _actor_context(request),
        job_id=str(job_id),
    )))


def cancel_queue_entry(request: HttpRequest, job_id) -> JsonResponse:
    """取消队列条目。"""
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
        """解析重置参数并转发派发重置。"""
        body = _parse_body(
            request,
            allowed={"dispatch_id", "requeue"},
            required=set(),
        )
        return json_response(_call_scheduler(
            "scheduler.queue.dispatch_reset",
            _actor_context(request),
            job_id=str(job_id),
            dispatch_id=body.get("dispatch_id", ""),
            requeue=body.get("requeue", True),
        ))

    return _handle(run)


def list_resource_pools(request: HttpRequest) -> JsonResponse:
    """列出资源池（可选包含已禁用）。"""
    def run():
        """执行资源池列表查询。"""
        _check_query(request, frozenset({"include_disabled"}))
        return json_response(_list_payload(_call_scheduler(
            "scheduler.resource_pool.list",
            _actor_context(request),
            include_disabled=_bool_query(_query_value(request, "include_disabled")),
        )))

    return _handle(run)


def resource_pool_catalog(request: HttpRequest) -> JsonResponse:
    """返回资源池目录的展示元数据；不接受任何查询参数。"""
    def run():
        """执行目录读取并落审计。"""
        _check_query(request, frozenset())
        actor = _actor_context(request)
        result = _call_scheduler("scheduler.gpu.catalog", actor)
        _write_audit(
            actor,
            "scheduler.gpu_catalog.read",
            "TrainingSchedulerGpuCatalog",
            {"operation": "read"},
        )
        return json_response(result)

    return _handle(run)


def gpu_inventory(request: HttpRequest) -> JsonResponse:
    """返回节点级 GPU 库存；不接受筛选参数，避免绕过宿主可见性边界。"""
    def run():
        """执行库存读取并落审计。"""
        if has_request_body(request):
            raise SchedulerFacadeError("库存读取不接受请求体", code="training.scheduler.unknown_field")
        _check_query(request, frozenset())
        actor = _actor_context(request)
        result = _call_scheduler("scheduler.gpu.inventory", actor)
        _write_audit(
            actor,
            "scheduler.gpu_inventory.read",
            "TrainingSchedulerGpuInventory",
            {"operation": "read", "node_count": result.summary.node_count},
        )
        return json_response(result)

    return _handle(run)


def upsert_resource_pool(request: HttpRequest) -> JsonResponse:
    """创建或更新资源池并落审计。"""
    def run():
        """解析请求体、调用服务并记录审计。"""
        body = _parse_body(
            request,
            allowed={"slug", "name", "description", "enabled", "node_uuids", "devices"},
            required={"slug", "name"},
        )
        enabled = body.get("enabled", True)
        if type(enabled) is not bool:
            raise SchedulerFacadeError("enabled 必须是布尔值", code="training.scheduler.validation_error")
        actor = _actor_context(request)
        result = _call_scheduler(
            "scheduler.resource_pool.upsert",
            actor,
            # 不在 HTTP 层将 JSON 值强转为字符串；服务层的严格 parser
            # 必须能识别 number/object/array 等畸形输入，而不是持久化其
            # Python 文本表示。
            slug=body.get("slug"),
            name=body.get("name"),
            description=body.get("description", ""),
            enabled=enabled,
            node_uuids=body.get("node_uuids") or (),
            devices=body.get("devices") or (),
        )
        _write_audit(
            actor,
            "scheduler.resource_pool.upsert",
            "TrainingSchedulerGpuPool",
            {
                "pool_id": result.pool_id,
                "slug": result.slug,
                "node_member_count": len(result.node_uuids),
                "device_member_count": len(result.devices),
            },
        )
        return json_response(result)

    return _handle(run)


def delete_resource_pool(request: HttpRequest, slug) -> JsonResponse:
    """删除资源池；实际删除时落审计。"""
    def run():
        """执行删除并按结果落审计。"""
        actor = _actor_context(request)
        slug_text = str(slug)
        deleted = _call_scheduler(
            "scheduler.resource_pool.delete",
            actor,
            slug=slug_text,
        )
        if deleted:
            _write_audit(
                actor,
                "scheduler.resource_pool.delete",
                "TrainingSchedulerGpuPool",
                {"slug": slug_text},
            )
        return json_response({"deleted": deleted, "slug": slug_text})

    return _handle(run)


def resource_pool_capacity(request: HttpRequest, slug=None) -> JsonResponse:
    """查询资源池容量：单个池返回详情，未指定时返回列表。"""
    def run():
        """执行容量查询并按参数形态组装响应。"""
        _check_query(request, frozenset())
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
        """查询集群容量并组装节点/厂商汇总视图。"""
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
                    "cpu_architecture": str(_mapping_get(item, "cpu_architecture", "") or ""),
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
    """按项目维度查询集群容量；项目可见节点过滤由调度器侧执行。"""
    options = {}
    if project_id:
        from ..services.project import get_project_for_user
        from ._helpers import require_actor

        project = get_project_for_user(require_actor(request), project_id)
        # 项目维度必须按调用者可见节点过滤；默认资源池只额外收窄节点集合。
        options["project_scoped"] = True
        slugs = project.resource_pool_slugs
        if len(slugs) > 1:
            options["project_pool_slugs"] = list(slugs)
        elif slugs:
            options["project_pool_slug"] = slugs[0]
    return _call_scheduler("scheduler.cluster.capacity", _actor_context(request), **options)


def validate_visible_placement_nodes(request: HttpRequest, project_id: str, nodes: list[str]) -> None:
    """校验指定节点全部落在当前项目可见范围内，否则抛 IDOR。"""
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
    """分页列出资源池分配明细。"""
    def run():
        """解析分页参数并转发分配查询。"""
        _check_query(request, frozenset({"limit", "offset"}))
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
    """设置 GPU 设备状态（维护/恢复）并落审计。"""
    def run():
        """校验字段、调用服务并记录审计。"""
        body = _parse_body(
            request,
            allowed={"node_uuid", "accelerator_id", "state"},
            required={"node_uuid", "state"},
        )
        node_uuid = body.get("node_uuid")
        state = body.get("state")
        accelerator_id = body.get("accelerator_id")
        if type(node_uuid) is not str or type(state) is not str:
            raise SchedulerFacadeError(
                "node_uuid 和 state 必须是字符串",
                code="training.scheduler.validation_error",
            )
        if accelerator_id is not None and type(accelerator_id) is not str:
            raise SchedulerFacadeError(
                "accelerator_id 必须是字符串或 null",
                code="training.scheduler.validation_error",
            )
        actor = _actor_context(request)
        result = _call_scheduler(
            "scheduler.gpu_device.set_state",
            actor,
            node_uuid=node_uuid,
            accelerator_id=accelerator_id,
            state=state,
        )
        _write_audit(
            actor,
            "scheduler.gpu_device.state_change",
            "TrainingSchedulerGpuDevice",
            {
                "node_uuid": result["node_uuid"],
                "accelerator_id": result["accelerator_id"],
                "state": result["state"],
                "affected": result["affected"],
            },
        )
        return json_response(result)

    return _handle(run)


__all__ = (
    "list_queue",
    "adjust_queue_priority",
    "requeue_job",
    "cancel_queue_entry",
    "list_resource_pools",
    "resource_pool_catalog",
    "gpu_inventory",
    "upsert_resource_pool",
    "delete_resource_pool",
    "resource_pool_capacity",
    "cluster_capacity",
    "get_queue_telemetry_stream_ticket",
    "resource_pool_allocations",
    "set_gpu_device_state",
)
