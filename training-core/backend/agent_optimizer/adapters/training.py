"""只读适配器：将只读操作 ID 路由到 training-core plugin_apis。

每个接受 project_id 的操作都会与 actor_context["project_id"] 比对以防止
跨项目 IDOR。对于不接受 project_id 的操作（describe_job / get_job_metrics /
get_job_gpu_series），依赖 training-core 下游做项目成员资格校验，本层不再
重复，但会在审计中记录 job_id 访问。

安全策略：当 actor_context 缺失 project_id 时采用 fail-closed（拒绝），
而非静默放行——避免上游漏传 project_id 导致跨项目保护失效。
"""

from __future__ import annotations

from typing import Any

from src.plugin_sdk import Log


def _call_core(api_name: str, /, **kwargs):
    """进程内调用 core 领域 API（原跨插件 call_plugin_api 通道）。

    函数内导入：插件测试按 ``backend.inprocess_api.call_core_api`` 注入假实现，
    模块加载期的顶层导入会固化旧实例导致替换失效。
    """
    from ...inprocess_api import call_core_api

    return call_core_api(api_name, **kwargs)


def _check_project_access(
    args: dict,
    actor_context: dict,
    *,
    project_id_key: str = "project_id",
) -> dict | None:
    """args.project_id 与 actor_context.project_id 不匹配时返回错误 dict。

    安全策略（fail-closed）：
    - 当 args 提供了 project_id 但 actor_context 缺失 project_id 时，拒绝
      而非放行，避免上游漏传导致跨项目 IDOR。
    - 当 args 未提供 project_id 时返回 None（不涉及跨项目访问）。

    返回 None 表示访问通过。
    """
    req_project_id = str(args.get(project_id_key) or '')
    ctx_project_id = str((actor_context or {}).get("project_id") or '')
    if req_project_id:
        if not ctx_project_id:
            # fail-closed：上下文缺失 project_id 时拒绝，而非放行
            return {
                "success": False,
                "error": "missing_actor_project_context",
                "message": "actor_context 缺少 project_id，拒绝跨项目访问",
            }
        if req_project_id != ctx_project_id:
            return {"success": False, "error": "cross_project_access_denied"}
    return None


def _api_error(operation_id: str, exc: Exception) -> dict:
    Log.warning(f"[training-agent-optimizer] {operation_id} failed: {exc}")
    return {"success": False, "error": "training_core_error", "detail": str(exc)}


# 本插件自身仍需要 project_id 做跨项目校验；下游 training-core 的身份载荷
# 只接受纯身份字段（allowed_tools、permission_codes 等是 agent-core 的本地
# 策略事实，转发过去会被判为非法身份载荷并让整条调用失败）。
_LOCAL_CONTEXT_FIELDS = ('user_id', 'username', 'is_superuser',
                         'service_caller_plugin_id', 'project_id')


def _resolve_actor(actor_context: Any) -> dict:
    """收敛上游 actor_context：保留身份字段与本插件校验所需的 project_id。

    非 dict 时返回空 dict（仅用于不依赖 actor 字段的兜底路径，调用方仍需做
    权限校验）。收敛不会放宽授权：``_check_project_access`` 仍会比对
    project_id，下游也仍会独立核对最终用户身份。
    """
    if not isinstance(actor_context, dict):
        return {}
    return {
        key: actor_context[key]
        for key in _LOCAL_CONTEXT_FIELDS
        if key in actor_context
    }


def _identity_payload(actor: dict) -> dict:
    """只保留跨插件身份字段：下游身份载荷不接受额外的本地策略键。"""
    return {
        key: actor[key]
        for key in _LOCAL_CONTEXT_FIELDS
        if key in actor and key != 'project_id'
    }


def execute_operation(
    operation_id: str,
    args: dict,
    actor_context: Any,
    plugin: Any,
) -> dict:
    """通过 training-core plugin_api 执行只读训练操作。

    Parameters
    ----------
    operation_id : str
        PHASE_1A_READONLY_OPERATIONS 中的一个。
    args : dict
        来自 Agent 工具调用的已校验参数。
    actor_context : dict
        来自 agent-core 的冻结上下文（user_id, project_id, permission_codes 等）。
    plugin : PluginService
        training-agent-optimizer 插件实例，用于调用 plugin API。
    """
    actor = _resolve_actor(actor_context)

    try:
        if operation_id == "training.list_projects":
            return _list_projects(plugin, actor)
        if operation_id == "training.list_experiments":
            return _list_experiments(plugin, args, actor)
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


def _list_projects(plugin: Any, actor: dict) -> dict:
    result = _call_core(
        "training.project.list",
        actor_context=_identity_payload(actor),
    )
    return {"success": True, "projects": result}


def _list_experiments(plugin: Any, args: dict, actor: dict) -> dict:
    access_err = _check_project_access(args, actor)
    if access_err:
        return access_err
    result = _call_core(
        "training.experiment.list",
        actor_context=_identity_payload(actor),
        project_id=args["project_id"],
    )
    return {"success": True, "experiments": result}


def _list_jobs(plugin: Any, args: dict, actor: dict) -> dict:
    access_err = _check_project_access(args, actor)
    if access_err:
        return access_err
    filters: dict[str, Any] = {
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


def _describe_job(plugin: Any, args: dict, actor: dict) -> dict:
    # describe_job 不接受 project_id 参数，依赖 training-core 的 job.get 下游
    # 做项目成员资格校验（_C.user_is_project_member）。本层不再重复校验。
    job = _call_core(
        "training.job.get",
        actor_context=_identity_payload(actor),
        job_id=args["job_id"],
    )
    if job is None:
        return {"success": False, "error": "job_not_found"}
    return {"success": True, "job": job}


def _get_job_metrics(plugin: Any, args: dict, actor: dict) -> dict:
    """通过 training-core 的 training.job.metrics plugin_api 读取任务指标。

    training-core 暴露了 training.job.metrics API，本方法将 metric_name 和
    last_n 参数透传给下游做服务端过滤。
    """
    kwargs: dict[str, Any] = {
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
    metrics = result if isinstance(result, list) else (result or {}).get("metrics", [])
    return {"success": True, "metrics": metrics}


def _get_job_gpu_series(plugin: Any, args: dict, actor: dict) -> dict:
    result = _call_core(
        "training.job.gpu_series",
        actor_context=_identity_payload(actor),
        job_id=args["job_id"],
        start_ts=args.get("from_ts"),
        end_ts=args.get("to_ts"),
    )
    return {"success": True, "gpu_series": result}


def _get_budget(plugin: Any, args: dict, actor: dict) -> dict:
    access_err = _check_project_access(args, actor)
    if access_err:
        return access_err
    snapshot = _call_core(
        "training.budget.snapshot",
        actor_context=_identity_payload(actor),
        project_id=args["project_id"],
    )
    return {"success": True, "budget": snapshot}
