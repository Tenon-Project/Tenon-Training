"""进程内调用 training-core 领域 plugin API（原跨插件 ``call_plugin_api`` 通道）。

调度器与优化器（原 ``training-scheduler`` / ``training-agent-optimizer`` 插件，
2026-12 并入 training-core）都在 core 进程内执行，跨插件网关被替换为本模块的
显式冻结注册表：每个 API 名称到服务函数的映射在此集中登记，未知名称一律拒绝。

身份语义与合并前一致：
- 调度器域 API 缺省 ``actor_context`` 时以 ``SCHEDULER_INTERNAL_IDENTITY`` 声明，
  供 worker 线程内的纯内进程调用通过 core 的 ``@caller_required`` 认证；
- 优化器 worker/分析路径缺省 ``actor_context`` 时以
  ``OBSERVER_INTERNAL_IDENTITY`` 声明（user_id=0 的无最终用户调用）；
- 调用方显式传入 ``actor_context`` 时原样透传，仅对不接受 actor 的 API 剥离。
"""

from __future__ import annotations

from .dtos import OBSERVER_INTERNAL_IDENTITY, SCHEDULER_INTERNAL_IDENTITY


#: 接受 ``actor_context`` 的 API 名称（缺省 actor 只对下表可注入）。
_ACTOR_CONTEXT_APIS = frozenset({
    'training.project.get',
    'training.project.list',
    'training.project.delete',
    'training.experiment.list',
    'training.experiment.delete',
    'training.job.get',
    'training.queue.metadata',
    'training.queue.projects',
    'training.job.list',
    'training.job.submit',
    'training.job.cancel',
    'training.job.update_state',
    'training.job.filter_visible',
    'training.job.metrics',
    'training.job.gpu_series',
    'training.env.resolve',
    'training.dataset.list',
    'training.dataset.versions',
    'training.dataset.resolve',
    'training.dataset.delete',
    'training.envpreset.modify',
    'training.envpreset.delete',
    'training.budget.snapshot',
    'training.budget.settle',
})

#: 缺省 ``actor_context`` 的受信内部身份（无最终用户的 service 调用）。
_DEFAULT_ACTORS: dict[str, dict[str, object]] = {
    'training.queue.projects': {
        'user_id': 0,
        'service_caller_plugin_id': SCHEDULER_INTERNAL_IDENTITY,
    },
    'training.job.get': {
        'user_id': 0,
        'service_caller_plugin_id': SCHEDULER_INTERNAL_IDENTITY,
    },
    'training.job.update_state': {
        'user_id': 0,
        'service_caller_plugin_id': SCHEDULER_INTERNAL_IDENTITY,
    },
    'training.env.resolve': {
        'user_id': 0,
        'service_caller_plugin_id': SCHEDULER_INTERNAL_IDENTITY,
    },
    'training.dataset.resolve': {
        'user_id': 0,
        'service_caller_plugin_id': SCHEDULER_INTERNAL_IDENTITY,
    },
    'training.budget.snapshot': {
        'user_id': 0,
        'service_caller_plugin_id': SCHEDULER_INTERNAL_IDENTITY,
    },
    'training.budget.settle': {
        'user_id': 0,
        'service_caller_plugin_id': SCHEDULER_INTERNAL_IDENTITY,
    },
    'training.job.metrics': {
        'user_id': 0,
        'service_caller_plugin_id': OBSERVER_INTERNAL_IDENTITY,
    },
}

#: 单载荷 API：第三个位置参数即完整请求体（与宿主网关调用形状一致）。
_PAYLOAD_APIS = frozenset({
    'training.job.dispatch.ensure.v3',
    'training.job.dispatch.commit.v3',
    'training.job.gang.members.ensure',
})


def _normalize_kwargs(api_name: str, kwargs: dict) -> dict:
    """统一内部 API 调用的 actor_context 缺省值与剥离规则。"""
    if 'actor_context' in kwargs:
        if api_name not in _ACTOR_CONTEXT_APIS:
            return {key: value for key, value in kwargs.items() if key != 'actor_context'}
        return kwargs
    default_actor = _DEFAULT_ACTORS.get(api_name)
    if default_actor is None:
        return kwargs
    return dict(actor_context=dict(default_actor), **kwargs)


def call_core_api(
    api_name: str,
    /,
    payload: dict | None = None,
    **kwargs,
):
    """进程内调用 training-core 领域 plugin API。

    Args:
        api_name: ``training.*`` 形式的内部 API 名称；未知名称直接拒绝。
        payload: 单载荷 API 的完整请求体；与 ``**kwargs`` 互斥。
        **kwargs: 具名 API 参数（可含 ``actor_context``）。

    Returns:
        对应服务函数的返回值。

    Raises:
        ValueError: 未知 API 名称，或同时传入 payload 与具名参数。
    """
    normalized = _normalize_kwargs(str(api_name or ''), dict(kwargs))
    from .services import gang_executions, job_query, settlement, v3_scheduler_job_api, write_api

    functions = {
        'training.project.get': job_query.api_project_get,
        'training.project.list': job_query.api_project_list,
        'training.project.delete': write_api.api_project_delete,
        'training.project.access': job_query.api_project_access,
        'training.experiment.list': job_query.api_experiment_list,
        'training.experiment.delete': write_api.api_experiment_delete,
        'training.job.list': job_query.api_job_list,
        'training.job.get': job_query.api_job_get,
        'training.queue.metadata': job_query.api_queue_metadata,
        'training.queue.projects': job_query.api_queue_projects,
        'training.job.submit': job_query.api_job_submit,
        'training.job.cancel': job_query.api_job_cancel,
        'training.job.update_state': job_query.api_job_update_state,
        'training.job.filter_visible': job_query.api_filter_visible_jobs,
        'training.job.metrics': job_query.api_job_metrics,
        'training.job.gpu_series': job_query.api_gpu_series,
        'training.env.resolve': job_query.api_env_resolve,
        'training.dataset.list': job_query.api_dataset_list,
        'training.dataset.versions': job_query.api_dataset_versions,
        'training.dataset.resolve': job_query.api_dataset_resolve,
        'training.dataset.delete': write_api.api_dataset_delete,
        'training.envpreset.modify': write_api.api_envpreset_modify,
        'training.envpreset.delete': write_api.api_envpreset_delete,
        'training.budget.snapshot': job_query.api_budget_snapshot,
        'training.budget.settle': settlement.api_settle,
        'training.job.dispatch.ensure.v3': v3_scheduler_job_api.ensure_dispatch_from_plugin_api,
        'training.job.dispatch.commit.v3': v3_scheduler_job_api.commit_dispatch_from_plugin_api,
        'training.job.gang.members.ensure': gang_executions.ensure_members,
        'training.job.gang.network.record': gang_executions.record_network,
    }
    func = functions.get(str(api_name or ''))
    if func is None:
        raise ValueError(f"未知的 training-core 内部 API: {api_name}")
    if payload is not None and normalized:
        raise ValueError(f"training-core 内部 API 载荷与参数混用: {api_name}")
    if payload is not None:
        if api_name not in _PAYLOAD_APIS:
            raise ValueError(f"training-core 内部 API 不接受单载荷: {api_name}")
        return func(dict(payload))
    return func(**normalized)


__all__ = ("call_core_api",)
