"""只读适配器：将只读操作 ID 路由到 training-core plugin_apis。

项目级只读操作（list_experiments / list_jobs / get_budget）把 ``project_id``
透传给下游服务，由 ``training-core`` 的 ProjectAccessRepository 按最终用户
做成员资格校验（list_jobs 还按可见项目裁剪）；本层不持有项目上下文，也不
重复实现跨项目校验。describe_job / metrics / gpu_series 同样依赖下游对
job_id 所属项目的成员校验与 IDOR 拒绝。
"""

from __future__ import annotations

from src.plugin_sdk import Log


def _call_core(api_name: str, /, **kwargs: object) -> object:
    """进程内调用 core 领域 API（原跨插件 call_plugin_api 通道）。

    函数内导入：插件测试按 ``backend.inprocess_api.call_core_api`` 注入假实现，
    模块加载期的顶层导入会固化旧实例导致替换失效。
    """
    from ...inprocess_api import call_core_api

    return call_core_api(api_name, **kwargs)


def _api_error(operation_id: str, exc: Exception) -> dict[str, object]:
    """记录下游调用失败并返回统一的失败结构。"""
    Log.warning(f"[training-core/agent-optimizer] {operation_id} failed: {exc}")
    return {"success": False, "error": "training_core_error", "detail": str(exc)}


# 转发给下游 training-core 的身份载荷只接受纯身份字段：allowed_tools、
# permission_codes 等项目上下文以外的策略事实会被判为非法身份载荷。
_LOCAL_CONTEXT_FIELDS = ('user_id', 'username', 'is_superuser',
                         'service_caller_plugin_id')


def _resolve_actor(actor_context: object) -> dict[str, object]:
    """收敛上游 actor_context，只保留宿主已核实的身份字段。

    非 dict 时返回空 dict；下游服务仍会独立核对最终用户身份与资源归属。
    """
    if not isinstance(actor_context, dict):
        return {}
    return {
        key: actor_context[key]
        for key in _LOCAL_CONTEXT_FIELDS
        if key in actor_context
    }


def _identity_payload(actor: dict[str, object]) -> dict[str, object]:
    """只保留跨插件身份字段：下游身份载荷不接受额外的本地策略键。"""
    return {
        key: actor[key]
        for key in _LOCAL_CONTEXT_FIELDS
        if key in actor
    }


def execute_operation(
    operation_id: str,
    args: dict[str, object],
    actor_context: object,
    plugin: object,
) -> dict[str, object]:
    """通过 training-core plugin_api 执行只读训练操作。

    Args:
        operation_id: PHASE_1A_READONLY_OPERATIONS 中的一个。
        args: 来自 Agent 工具调用的已校验参数。
        actor_context: 来自宿主的冻结上下文（仅 user_id/username/is_superuser）。
        plugin: training-core 插件实例（保留以兼容调用约定）。

    Returns:
        ``{'success': True, ...}`` 的结果结构；操作未知或下游异常时返回失败结构。
    """
    actor = _resolve_actor(actor_context)

    try:
        if operation_id == "training.list_projects":
            return _list_projects(plugin, actor)
        if operation_id == "training.list_experiments":
            return _list_experiments(plugin, args, actor)
        if operation_id in ("training.list_datasets", "training.list_dataset_versions"):
            return _dataset_page(operation_id, args, actor)
        if operation_id == "training.list_jobs":
            return _list_jobs(plugin, args, actor)
        if operation_id == "training.describe_job":
            return _describe_job(plugin, args, actor)
        if operation_id == "training.get_job_metrics":
            return _get_job_metrics(plugin, args, actor)
        if operation_id == "training.get_job_gpu_series":
            return _get_job_gpu_series(plugin, args, actor)
        if operation_id == "training.get_budget":
            return _get_budget(plugin, args, actor)
        return {"success": False, "error": f"unknown operation: {operation_id}"}
    except Exception as exc:
        return _api_error(operation_id, exc)


def _list_projects(plugin: object, actor: dict[str, object]) -> dict[str, object]:
    """读取当前最终用户可见的训练项目列表。"""
    result = _call_core(
        "training.project.list",
        actor_context=_identity_payload(actor),
    )
    return {"success": True, "projects": result}


def _list_experiments(
    plugin: object,
    args: dict[str, object],
    actor: dict[str, object],
) -> dict[str, object]:
    """读取指定项目下的训练实验列表。"""
    result = _call_core(
        "training.experiment.list",
        actor_context=_identity_payload(actor),
        project_id=args["project_id"],
    )
    return {"success": True, "experiments": result}


def _dataset_page(operation_id: str, args: dict, actor: dict) -> dict:
    from uuid import UUID

    versions = operation_id == "training.list_dataset_versions"
    identifiers = ("project_id", "dataset_id") if versions else ("project_id",)
    page, size = args.get("page", 1), args.get("page_size", 20)
    if (set(args).difference(identifiers, {"page", "page_size"})
            or type(page) is not int or page < 1 or type(size) is not int or not 1 <= size <= 200):
        return {"success": False, "error": "invalid_arguments"}
    try:
        ids = {key: str(UUID(args[key])) for key in identifiers if isinstance(args.get(key), str)}
        if len(ids) != len(identifiers):
            return {"success": False, "error": "invalid_arguments"}
    except ValueError:
        return {"success": False, "error": "invalid_arguments"}
    try:
        result = _call_core(
            "training.dataset.versions" if versions else "training.dataset.list",
            actor_context=_identity_payload(actor), page=page, page_size=size, **ids,
        )
    except Exception as exc:
        Log.warning(f"[training-core] {operation_id} failed: {type(exc).__name__}")
        return {"success": False, "error": "dataset_query_failed"}
    return {"success": True, **result}


def _list_jobs(
    plugin: object,
    args: dict[str, object],
    actor: dict[str, object],
) -> dict[str, object]:
    """按项目、状态与实验筛选读取训练任务列表。"""
    filters: dict[str, object] = {
        "project_id": args["project_id"],
    }
    if args.get("state"):
        filters["state"] = args["state"]
    # experiment_id 透传给 training-core 做服务端过滤，避免客户端分页+过滤的
    # 数据正确性 bug（某 experiment 的 job 落在 page 之外会得到空列表）。
    if args.get("experiment_id"):
        filters["experiment_id"] = args["experiment_id"]
    limit = args.get("limit", 50)
    filters["pageSize"] = min(int(limit), 200) if limit else 50
    result = _call_core(
        "training.job.list",
        actor_context=_identity_payload(actor),
        filters=filters,
    )
    return {"success": True, "jobs": result}


def _describe_job(
    plugin: object,
    args: dict[str, object],
    actor: dict[str, object],
) -> dict[str, object]:
    """读取单个训练任务的详情快照。"""
    # describe_job 不接受 project_id 参数，依赖 training-core 的 job.get 下游
    # 做项目成员资格校验。本层不再重复校验。
    job = _call_core(
        "training.job.get",
        actor_context=_identity_payload(actor),
        job_id=args["job_id"],
        include_dataset_refs=False,
    )
    if job is None:
        return {"success": False, "error": "job_not_found"}
    return {"success": True, "job": job}


def _get_job_metrics(
    plugin: object,
    args: dict[str, object],
    actor: dict[str, object],
) -> dict[str, object]:
    """通过 training-core 的 training.job.metrics plugin_api 读取任务指标。

    training-core 暴露了 training.job.metrics API，本方法将 metric_name 和
    last_n 参数透传给下游做服务端过滤。
    """
    kwargs: dict[str, object] = {
        "actor_context": _identity_payload(actor),
        "job_id": args["job_id"],
    }
    if args.get("metric_name"):
        kwargs["metric_name"] = args["metric_name"]
    if args.get("last_n"):
        kwargs["last_n"] = int(args["last_n"])
    result = _call_core(
        "training.job.metrics",
        **kwargs,
    )
    if isinstance(result, list):
        metrics: object = result
    elif isinstance(result, dict):
        metrics = result.get("metrics", [])
    else:
        metrics = []
    return {"success": True, "metrics": metrics}


def _get_job_gpu_series(
    plugin: object,
    args: dict[str, object],
    actor: dict[str, object],
) -> dict[str, object]:
    """读取任务在指定时间窗内的 GPU 时序数据。"""
    result = _call_core(
        "training.job.gpu_series",
        actor_context=_identity_payload(actor),
        job_id=args["job_id"],
        start_ts=args.get("from_ts"),
        end_ts=args.get("to_ts"),
    )
    return {"success": True, "gpu_series": result}


def _get_budget(
    plugin: object,
    args: dict[str, object],
    actor: dict[str, object],
) -> dict[str, object]:
    """读取项目的训练预算快照。"""
    snapshot = _call_core(
        "training.budget.snapshot",
        actor_context=_identity_payload(actor),
        project_id=args["project_id"],
    )
    return {"success": True, "budget": snapshot}
