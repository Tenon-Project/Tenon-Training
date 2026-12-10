"""training-core 调度器子包（原 training-scheduler 插件，2026-12 并入 core）。

数据库模型通过 hooks.py 的 @model 装饰器声明式定义，服务代码只经
SDK V3 ``ctx.data`` 仓储访问，不依赖 Django 模型或宿主模型注册表。

Worker handler registration uses thin shim closures so that the heavy modules
(which use ``@dataclass`` decorators rejected by the sandbox at on_load time)
are only imported lazily when the worker first dispatches the task. 事件订阅由
``hooks`` 中的 ``@event`` 装饰器声明，loader 直接绑定 callable，不再通过
插件实例上的字符串 handler 名称解析。

合并后本包不再有独立插件身份：宿主端口（遥测、命令、runner 目录、事件发布）
经 training-core 插件实例访问；对 core 域 API 的调用改为进程内直调
（``call_training_core``），身份以 ``SCHEDULER_INTERNAL_IDENTITY`` 声明，
由 core 认证层（``_auth``）按受信内部身份授权。
"""
from __future__ import annotations

import time

from src.plugin_sdk import Log

try:
    from . import hooks  # noqa: F401
except ImportError:
    if str(__package__ or "").startswith("plugins."):
        raise
    hooks = None


_ACTOR_CONTEXT_APIS = frozenset({
    'training.job.get',
    'training.job.update_state',
    'training.env.resolve',
    'training.dataset.resolve',
    'training.budget.settle',
    'training.budget.snapshot',
})


def _require_plugin():
    """返回宿主加载的 training-core 插件实例（宿主端口入口）。"""
    from .. import _get_plugin

    value = _get_plugin()
    if value is None:
        raise RuntimeError("training-core plugin is not loaded")
    return value


def _list_online_node_uuids(plugin) -> tuple[str, ...]:
    """返回 NodePort 当前确认在线的全部节点。"""
    try:
        return tuple(
            node_uuid
            for node in plugin.get_inventory_nodes()
            if (node_uuid := str(node.node_id or '').strip())
        )
    except Exception as exc:
        Log.warning(f"[training-core:scheduler] 读取在线节点失败，跳过 GPU 探测: {exc}")
        return ()


def _list_command_probe_node_uuids(plugin) -> tuple[str, ...]:
    """返回在线节点；命令权限和节点安全开关由 Host 命令端口最终裁决。"""
    return _list_online_node_uuids(plugin)


def _query_node_accelerator_telemetry(
    plugin,
    node_uuid: str,
    *,
    now_ts: int | None = None,
) -> tuple[dict[str, object], ...]:
    """经 manifest 授权的 TelemetryPort 查询节点最近 GPU 清单。"""
    from src.plugin_sdk.command import ActorContext
    from src.plugin_sdk.telemetry import TelemetryFilter, TelemetryTimeRange

    end_ts = int(time.time()) if now_ts is None else int(now_ts)
    # 窗口必须明显大于节点遥测采样间隔：采样间隔本身就是 300 秒时，5 分钟窗口
    # 在派发瞬间经常抓到空结果，进而让整台节点的 GPU 任务因「缺少可信物理
    # index」构建失败。放宽到 30 分钟后，只要节点近期上报过就能取到每个加速器
    # UUID 的最新索引。
    rows = plugin.host_query_telemetry(
        ActorContext(user_id=1, is_superuser=True, allowed_nodes=(str(node_uuid),)),
        'st_node_accelerator',
        filters=(TelemetryFilter('node_uuid', 'eq', str(node_uuid)),),
        time_range=TelemetryTimeRange(
            start_ts=max(0, end_ts - 1800),
            end_ts=end_ts,
        ),
        aggregation=None,
    )
    snapshots: list[dict[str, object]] = []
    for row in rows:
        snapshot: dict[str, object] = {'ts': row.ts}
        snapshot.update(dict(row.tags))
        snapshot.update(dict(row.values))
        snapshots.append(snapshot)
    return tuple(snapshots)


def _normalize_training_core_kwargs(api_name: str, kwargs: dict) -> dict:
    """统一内部 API 调用的 actor_context 缺省值（无最终用户的 service 调用）。"""
    if 'actor_context' not in kwargs:
        if api_name in _ACTOR_CONTEXT_APIS:
            from ..dtos import SCHEDULER_INTERNAL_IDENTITY

            return dict(actor_context={
                'user_id': 0,
                'service_caller_plugin_id': SCHEDULER_INTERNAL_IDENTITY,
            }, **kwargs)
        return kwargs
    if api_name not in _ACTOR_CONTEXT_APIS:
        return {key: value for key, value in kwargs.items() if key != 'actor_context'}
    return kwargs


def call_training_core(api_name: str, /, payload: dict | None = None, **kwargs):
    """进程内调用 core 域 plugin API（原跨插件 call_plugin_api 通道）。

    合并后不再经过宿主跨插件网关：直接调用 core 服务函数，身份以
    ``SCHEDULER_INTERNAL_IDENTITY`` 声明，由 core 认证装饰器授权。
    ``payload`` 供单载荷 API（dispatch ensure/commit）按位置传递，
    与宿主网关的 ``call_plugin_api(api, payload)`` 调用形状一致。
    """
    normalized = _normalize_training_core_kwargs(str(api_name or ''), dict(kwargs))
    from ..services import gang_executions, job_query, settlement, v3_scheduler_job_api

    functions = {
        'training.job.get': job_query.api_job_get,
        'training.job.update_state': job_query.api_job_update_state,
        'training.job.cancel': job_query.api_job_cancel,
        'training.job.filter_visible': job_query.api_filter_visible_jobs,
        'training.env.resolve': job_query.api_env_resolve,
        'training.dataset.resolve': job_query.api_dataset_resolve,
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
        return func(dict(payload))
    return func(**normalized)


def publish_scheduler_event(event_name: str, data):
    """以 core 插件身份发布调度器域事件（source_plugin=training-core）。"""
    return _require_plugin().publish_event(event_name, data)


def resolve_runner_plugin(kind: str) -> str | None:
    """Resolve a runner through the narrow Host runner catalog capability."""
    return _require_plugin().host_resolve_runner(str(kind or ""))


def _tick_shim(payload):
    from .services.scheduler_live_v3 import run_scheduler_tick_v3
    return run_scheduler_tick_v3(_require_plugin(), payload)


def _refresh_inventory_shim(payload):
    from .services.inventory_live_v3 import refresh_inventory_handler_v3
    return refresh_inventory_handler_v3(_require_plugin(), payload)


def _queue_wait_alerts_shim(payload):
    from .services.workers_live_v3 import scan_queue_wait_alerts_handler_v3
    return scan_queue_wait_alerts_handler_v3(_require_plugin(), payload)


def _low_gpu_utilization_shim(payload):
    from .services.workers_live_v3 import scan_low_gpu_utilization_handler_v3
    return scan_low_gpu_utilization_handler_v3(_require_plugin(), payload)


def _allocation_leak_shim(payload):
    from .services.workers_live_v3 import scan_allocation_leaks_handler_v3
    return scan_allocation_leaks_handler_v3(_require_plugin(), payload)


def _queue_orphan_shim(payload):
    from .services.workers_live_v3 import scan_queue_orphans_handler_v3
    return scan_queue_orphans_handler_v3(_require_plugin(), payload)


def _apply_runner_running_shim(payload):
    from .services.terminal_events_v3 import apply_runner_running_handler_v3
    return apply_runner_running_handler_v3(_require_plugin(), payload)
