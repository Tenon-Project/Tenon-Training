"""training-scheduler backend package.

数据库模型通过 plugin.yaml 的 database_models 声明式定义，服务代码只经
SDK V3 ``ctx.data`` 仓储访问，不依赖 Django 模型或宿主模型注册表。

Worker handler registration uses thin shim closures so that the heavy modules
(which use ``@dataclass`` decorators rejected by the sandbox at on_load time)
are only imported lazily when the worker first dispatches the task. 事件订阅由
``backend.hooks`` 中的 ``@event`` 装饰器声明，loader 直接绑定 callable，
不再通过插件实例上的字符串 handler 名称解析。
"""
from __future__ import annotations

import time

from src.plugin_sdk import PluginService
from src.plugin_sdk import Log

try:
    from . import hooks  # noqa: F401
except ImportError:
    if str(__package__ or "").startswith("plugins."):
        raise
    hooks = None


_plugin_instance: 'TrainingScheduler | None' = None


_ACTOR_CONTEXT_APIS = frozenset({
    'training.job.get',
    'training.env.resolve',
    'training.dataset.resolve',
    'training.budget.settle',
    'training.budget.snapshot',
})


def _list_online_node_uuids(plugin: PluginService) -> tuple[str, ...]:
    """返回 NodePort 当前确认在线的全部节点。"""
    try:
        return tuple(
            node_uuid
            for node in plugin.get_inventory_nodes()
            if (node_uuid := str(node.node_id or '').strip())
        )
    except Exception as exc:
        Log.warning(f"[training-scheduler] 读取在线节点失败，跳过 GPU 探测: {exc}")
        return ()


def _list_command_probe_node_uuids(plugin: PluginService) -> tuple[str, ...]:
    """返回在线节点；命令权限和节点安全开关由 Host 命令端口最终裁决。"""
    return _list_online_node_uuids(plugin)


def _query_node_accelerator_telemetry(
    plugin: PluginService,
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


def _require_plugin():
    if _plugin_instance is None:
        raise RuntimeError("training-scheduler plugin is not loaded")
    return _plugin_instance


def _normalize_training_core_kwargs(api_name: str, kwargs: dict) -> dict:
    if 'actor_context' not in kwargs:
        if api_name in _ACTOR_CONTEXT_APIS:
            return dict(actor_context={
                'user_id': 0,
                'service_caller_plugin_id': 'training-scheduler',
            }, **kwargs)
        return kwargs
    if api_name not in _ACTOR_CONTEXT_APIS:
        return {key: value for key, value in kwargs.items() if key != 'actor_context'}
    return kwargs


def call_training_core(api_name: str, /, **kwargs):
    return _require_plugin().call_plugin_api(
        'training-core',
        api_name,
        **_normalize_training_core_kwargs(str(api_name or ''), dict(kwargs)),
    )


def publish_scheduler_event(event_name: str, data):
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


class TrainingScheduler(PluginService):
    plugin_id = 'training-scheduler'
    plugin_name = 'Training Scheduler'
    version = '0.1.0'
    author = 'Tenon'
    description = '训练调度器：GPU 库存、队列调度、完成与取消处理'

    def on_load(self):
        """注册调度 Worker、事件处理器及仅面向在线节点的 GPU 清单刷新。"""
        global _plugin_instance
        _plugin_instance = self
        self.host_register_worker_handler('training_scheduler.tick', _tick_shim)
        self.host_register_worker_handler(
            'training_scheduler.refresh_inventory', _refresh_inventory_shim,
        )
        self.host_register_worker_handler(
            'training_scheduler.scan_queue_wait_alerts', _queue_wait_alerts_shim,
        )
        self.host_register_worker_handler(
            'training_scheduler.scan_low_gpu_utilization', _low_gpu_utilization_shim,
        )
        self.host_register_worker_handler(
            'training_scheduler.scan_allocation_leaks', _allocation_leak_shim,
        )
        self.host_register_worker_handler(
            'training_scheduler.scan_orphan_queue_entries', _queue_orphan_shim,
        )
        self.host_register_worker_handler(
            'training_scheduler.apply_runner_running', _apply_runner_running_shim,
        )
        Log.info(
            f"[{self.plugin_id}] worker handlers wired "
            f"(tick + refresh_inventory + queue alerts + GPU utilization alerts "
            f"+ allocation leak reconciler + queue orphan reconciler); "
            f"scheduler_jobs and event subscribers auto-registered from manifest"
        )

    def on_enable(self):
        Log.info(f"[{self.plugin_id}] enabled (scheduler loop active)")

    def on_disable(self):
        global _plugin_instance
        _plugin_instance = None
        Log.info(f"[{self.plugin_id}] disabled")


plugin = TrainingScheduler()
