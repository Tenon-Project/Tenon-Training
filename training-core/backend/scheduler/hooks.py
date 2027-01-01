"""training-core 调度器子包 Hook 声明。

本文件由 C1 旧 SDK 插件迁移生成，业务定义保留在本地装饰器中，
由 HookRegistry.collect() 收集后覆盖 plugin.yaml 中对应业务段。
调度器 2026-12 并入 core：HTTP 路由统一由 core 的
``backend/api/scheduler_facade.py`` 承接，本文件不再声明 @route。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

from src.plugin_sdk.errors import PluginPermissionError
from src.plugin_sdk.hooks import (
    audit_action,
    event,
    frontend_component,
    model,
    plugin_api,
    plugin_hook,
    scheduler_job,
)
from src.plugin_sdk.runtime import get_actor_user_id

from .model_definitions import SCHEDULER_DATABASE_MODELS_BY_NAME


@frontend_component(
    component_type='page',
    name='SchedulerGpuPools',
    entry='SchedulerGpuPools.vue',
    frontend_version='resource-pools-v2',
    route='/plugins/training-core/resource-pools',
    menu_title='资源池',
    menu_title_key='training_scheduler.gpuPools.title',
    menu_icon='mdi-memory',
    menu_order=98,
    required_permission='plugin.training-core.training.scheduler.read',
    frontend_dependencies=['vue-router'],
    menu_section='training',
    menu_parent='training-core-resources',
    menu_parent_title='训练资源管理',
    menu_parent_title_key='navigation.training.resources',
    menu_parent_icon='mdi-tune-vertical',
    menu_parent_order=97,
)
def _frontend_scheduler_gpu_pools():
    """声明 资源池管理前端页面组件。"""
    pass


@frontend_component(
    component_type='page', name='LegacyGpuPools', entry='LegacyGpuPools.vue',
    route='/plugins/training-core/gpu-pools', frontend_version='resource-pools-v2',
    menu_active_route='/plugins/training-core/resource-pools', title='资源池',
    required_permission='plugin.training-core.training.scheduler.read', frontend_dependencies=['vue-router'],
)
def _legacy_gpu_pools():
    """资源池旧地址。"""


def _require_plugin():
    """返回宿主加载的 training-core 插件实例（调度器域委托入口）。"""
    # 合并后本包不再有独立插件身份：委托到 training-core 包级实例入口。
    from . import _require_plugin as _package_require_plugin
    return _package_require_plugin()


def _safe_event_call(event_name: str, handler: Callable[..., object], *args, **kwargs) -> object:
    """调用显式事件处理器，并对短暂失败做一次重试。"""
    from src.plugin_sdk import Log
    from src.plugin_sdk.security import safe_error

    last_error = None
    for attempt in range(1, 3):
        try:
            return handler(*args, **kwargs)
        except Exception as exc:
            last_error = exc
            message = safe_error(exc)
            if attempt == 1:
                Log.warning(f"[training-core:scheduler] event {event_name} failed once, retrying: {message}")
            else:
                Log.error(f"[training-core:scheduler] event {event_name} failed after retry: {message}")
    assert last_error is not None
    raise last_error


@event(name='training.job.submitted')
def _event_1_training_job_submitted(*args, **kwargs):
    """任务提交事件：更新实时视图并转发训练通知。"""
    _require_plugin()
    from .services.live_events_v3 import handle_training_job_submitted
    result = _safe_event_call('training.job.submitted', handle_training_job_submitted, *args, **kwargs)
    from ..services.notifications import on_training_event
    on_training_event('training.job.submitted', *args, **kwargs)
    return result

@event(name='runner.exec.state_changed')
def _event_2_runner_exec_state_changed(*args, **kwargs):
    """Runner 执行状态变更事件：更新终端执行视图。"""
    plugin = _require_plugin()
    from .services.terminal_events_v3 import handle_runner_exec_state_changed_v3
    return _safe_event_call('runner.exec.state_changed', handle_runner_exec_state_changed_v3, plugin, *args, **kwargs)

@event(name='training.job.cancelled')
def _event_3_training_job_cancelled(*args, **kwargs):
    """任务取消事件：更新终态视图并转发训练通知。"""
    plugin = _require_plugin()
    from .services.terminal_events_v3 import handle_training_job_cancelled_v3
    result = _safe_event_call('training.job.cancelled', handle_training_job_cancelled_v3, plugin, *args, **kwargs)
    from ..services.notifications import on_training_event
    on_training_event('training.job.cancelled', *args, **kwargs)
    return result

@event(name='training.job.cancel_requested')
def _event_4_training_job_cancel_requested(*args, **kwargs):
    """任务取消请求事件：按取消处理流程更新终态视图。"""
    plugin = _require_plugin()
    from .services.terminal_events_v3 import handle_training_job_cancelled_v3
    return _safe_event_call('training.job.cancel_requested', handle_training_job_cancelled_v3, plugin, *args, **kwargs)

@event(name='training.job.cancel_cleanup_confirmed')
def _event_cancel_cleanup_confirmed(*args, **kwargs):
    """取消清理确认事件：确认取消后的资源清理完成。"""
    plugin = _require_plugin()
    from .services.terminal_events_v3 import handle_cancel_cleanup_confirmed_v3
    return _safe_event_call('training.job.cancel_cleanup_confirmed', handle_cancel_cleanup_confirmed_v3,
                            plugin, *args, **kwargs)


@event(name='node.accelerator_inventory.updated')
def _event_5_node_accelerator_inventory_updated(*args, **kwargs):
    """节点加速器库存更新事件：刷新加速器清单视图。"""
    _require_plugin()
    from .services.live_events_v3 import handle_node_accelerator_inventory_updated
    return _safe_event_call(
        'node.accelerator_inventory.updated',
        handle_node_accelerator_inventory_updated,
        *args,
        **kwargs,
    )


@event(name='node.offline')
def _event_6_node_offline(*args, **kwargs):
    """节点离线时收回调度插件内的设备在线状态。"""
    _require_plugin()
    from .services.live_events_v3 import handle_node_offline_event
    from ..services.notifications import notify_node_offline
    result = _safe_event_call('node.offline', handle_node_offline_event, *args, **kwargs)
    notify_node_offline(result['node_uuid'])
    return result


@plugin_hook(name="node.maintenance.precheck")
def _hook_node_maintenance_precheck(payload: object) -> dict[str, object]:
    """节点维护预检 Hook：检查维护前排空条件是否满足。"""
    from .services.maintenance_drain_v3 import handle_precheck
    return handle_precheck(payload)


@plugin_hook(name="node.system_operation.precheck")
def _hook_node_system_operation_precheck(payload: object) -> dict[str, object]:
    """节点系统操作预检 Hook：检查系统操作前排空条件。"""
    from .services.maintenance_drain_v3 import handle_system_operation_precheck
    return handle_system_operation_precheck(payload)


@plugin_hook(name="node.system_operation.reserve")
def _hook_node_system_operation_reserve(payload: object) -> dict[str, object]:
    """节点系统操作预留 Hook：为系统操作预留排空窗口。"""
    from .services.maintenance_drain_v3 import handle_system_operation_reserve
    return handle_system_operation_reserve(payload)


@plugin_hook(name="node.system_operation.release")
def _hook_node_system_operation_release(payload: object) -> dict[str, object]:
    """节点系统操作释放 Hook：释放系统操作的排空预留。"""
    from .services.maintenance_drain_v3 import handle_system_operation_release
    return handle_system_operation_release(payload)


@plugin_hook(name="node.maintenance.drain.request")
def _hook_node_maintenance_drain_request(payload: object) -> dict[str, object]:
    """节点维护排空请求 Hook：处理维护排空请求。"""
    from .services.maintenance_drain_v3 import handle_drain_request
    return handle_drain_request(payload)


@plugin_hook(name="node.maintenance.drain.status")
def _hook_node_maintenance_drain_status(payload: object) -> dict[str, object]:
    """节点维护排空状态 Hook：查询维护排空进度。"""
    from .services.maintenance_drain_v3 import handle_drain_status
    return handle_drain_status(payload)


@plugin_hook(name="node.maintenance.exited")
def _hook_node_maintenance_exited(payload: object) -> dict[str, object]:
    """节点维护退出 Hook：处理维护结束后的恢复。"""
    from .services.maintenance_drain_v3 import handle_exited
    return handle_exited(payload)

@plugin_api(name='scheduler.queue.snapshot', description='返回当前等待 / 分配中 / 已派发 队列快照（IDOR 按项目成员关系过滤）')
def _plugin_api_1_scheduler_queue_snapshot(*args, **kwargs):
    """队列快照 plugin API：返回等待/分配中/已派发队列。"""
    from .services.plugin_apis_v3 import api_queue_snapshot as _handler
    return _handler(*args, **kwargs)

@plugin_api(name='scheduler.queue.detailed_snapshot', description='返回含排队位置、等待时间和未调度原因的队列快照')
def _plugin_api_2_scheduler_queue_detailed_snapshot(*args, **kwargs):
    """详细队列快照 plugin API：含排队位置、等待时间与未调度原因。"""
    from .services.plugin_apis_v3 import api_queue_detailed_snapshot as _handler
    return _handler(*args, **kwargs)


def _queue_admin_actor(actor_context: object) -> dict[str, object]:
    """校验队列管理操作者身份与管理员权限，返回可信 actor 上下文。"""
    user_id = get_actor_user_id()
    if user_id is None:
        raise PluginPermissionError("队列管理需要已认证的用户")
    if actor_context is not None and (
        not isinstance(actor_context, Mapping)
        or type(actor_context.get("user_id")) is not int
        or actor_context["user_id"] != user_id
    ):
        raise PluginPermissionError("队列管理用户身份不匹配")
    if _require_plugin().host_check_user_permission(
        user_id, "plugin.training-core.training.scheduler.admin",
    ) is not True:
        raise PluginPermissionError("缺少队列管理权限")
    return {"user_id": user_id, "permissions": ("training.scheduler.admin",)}


@plugin_api(name='scheduler.queue.adjust_priority', description='管理员调整队列条目优先级')
def _plugin_api_3_scheduler_queue_adjust_priority(actor_context=None, *, job_id, priority):
    """调整队列条目优先级 plugin API（需管理员身份）。"""
    from .services.plugin_apis_v3 import api_queue_adjust_priority as _handler
    return _handler(_queue_admin_actor(actor_context), job_id=job_id, priority=priority)

@plugin_api(name='scheduler.queue.requeue', description='管理员将异常队列条目重新入队并释放活跃分配')
def _plugin_api_4_scheduler_queue_requeue(actor_context=None, *, job_id):
    """队列条目重新入队 plugin API（需管理员身份）。"""
    from .services.plugin_apis_v3 import api_queue_requeue as _handler
    return _handler(_queue_admin_actor(actor_context), job_id=job_id)

@plugin_api(name='scheduler.queue.cancel', description='管理员取消异常队列条目并释放活跃分配')
def _plugin_api_5_scheduler_queue_cancel(actor_context=None, *, job_id):
    """取消队列条目 plugin API（需管理员身份）。"""
    from .services.plugin_apis_v3 import api_queue_cancel as _handler
    return _handler(_queue_admin_actor(actor_context), job_id=job_id)

@plugin_api(
    name='scheduler.queue.dispatch_reset',
    description='管理员清除 uncertain 派发缓存，使卡住的任务可重新派发',
)
def _plugin_api_scheduler_queue_dispatch_reset(
    actor_context=None, *, job_id, dispatch_id="", runner_kind="", requeue=True,
):
    """派发重置 plugin API（需管理员身份）：清除 uncertain 派发缓存。"""
    from .services.plugin_apis_v3 import api_job_dispatch_reset as _handler
    return _handler(
        _queue_admin_actor(actor_context),
        job_id=job_id, dispatch_id=dispatch_id, runner_kind=runner_kind, requeue=requeue,
    )

@plugin_api(name='scheduler.alloc.list', description='列出当前活跃 GpuAllocation（可按 node_uuid 过滤）')
def _plugin_api_6_scheduler_alloc_list(*args, **kwargs):
    """活跃 GPU 分配列表 plugin API。"""
    from .services.plugin_apis_v3 import api_alloc_list as _handler
    return _handler(*args, **kwargs)

@plugin_api(name='scheduler.cluster.capacity', description='返回集群 GPU 总量 / 空闲量统计（按 vendor 分桶 + per-node 明细）')
def _plugin_api_7_scheduler_cluster_capacity(*args, **kwargs):
    """集群容量 plugin API：GPU 总量/空闲量按厂商分桶。"""
    from .services.plugin_apis_v3 import api_cluster_capacity as _handler
    return _handler(*args, **kwargs)

@plugin_api(name='scheduler.resource_pool.upsert', description='创建或替换 资源池成员')
def _plugin_api_8_scheduler_resource_pool_upsert(*args, **kwargs):
    """资源池成员创建/替换 plugin API。"""
    from .services.plugin_apis_v3 import api_resource_pool_upsert as _handler
    return _handler(*args, **kwargs)

@plugin_api(name='scheduler.resource_pool.list', description='列出 资源池')
def _plugin_api_9_scheduler_resource_pool_list(*args, **kwargs):
    """资源池列表 plugin API。"""
    from .services.plugin_apis_v3 import api_resource_pool_list as _handler
    return _handler(*args, **kwargs)

@plugin_api(name='scheduler.resource_pool.assignment_options', description='返回项目可绑定的资源池摘要')
def _plugin_api_9a_scheduler_resource_pool_assignment_options(*args, **kwargs):
    """项目可绑定资源池摘要 plugin API。"""
    from .services.plugin_apis_v3 import api_resource_pool_assignment_options as _handler
    return _handler(*args, **kwargs)

@plugin_api(name='scheduler.resource_pool.delete', description='删除 资源池')
def _plugin_api_10_scheduler_resource_pool_delete(*args, **kwargs):
    """删除 资源池 plugin API。"""
    from .services.plugin_apis_v3 import api_resource_pool_delete as _handler
    return _handler(*args, **kwargs)

@plugin_api(name='scheduler.resource_pool.capacity', description='查看 资源池容量和活跃分配统计')
def _plugin_api_11_scheduler_resource_pool_capacity(*args, **kwargs):
    """资源池容量与活跃分配统计 plugin API。"""
    from .services.plugin_apis_v3 import api_resource_pool_capacity as _handler
    return _handler(*args, **kwargs)

@plugin_api(name='scheduler.resource_pool.allocations', description='查看指定 资源池活跃分配')
def _plugin_api_12_scheduler_resource_pool_allocations(*args, **kwargs):
    """资源池活跃分配查询 plugin API。"""
    from .services.plugin_apis_v3 import api_resource_pool_allocations as _handler
    return _handler(*args, **kwargs)

@plugin_api(name='scheduler.gpu_device.set_state', description='管理员 drain / online / offline 节点或单卡')
def _plugin_api_13_scheduler_gpu_device_set_state(*args, **kwargs):
    """GPU 设备状态设置 plugin API（drain/online/offline）。"""
    from .services.plugin_apis_v3 import api_gpu_device_set_state as _handler
    return _handler(*args, **kwargs)

@audit_action(action='scheduler.allocation.create', module='TrainingScheduler', description='GPU 分配预留')
def _audit_1_scheduler_allocation_create():
    """声明 GPU 分配预留审计动作。"""
    pass

@audit_action(action='scheduler.allocation.release', module='TrainingScheduler', description='GPU 分配释放')
def _audit_2_scheduler_allocation_release():
    """声明 GPU 分配释放审计动作。"""
    pass

@audit_action(action='scheduler.job.dispatch', module='TrainingScheduler', description='任务派发到 runner')
def _audit_3_scheduler_job_dispatch():
    """声明任务派发到 runner 审计动作。"""
    pass

@audit_action(action='scheduler.job.preempt', module='TrainingScheduler', description='任务被抢占')
def _audit_4_scheduler_job_preempt():
    """声明任务被抢占审计动作。"""
    pass

@audit_action(action='scheduler.gpu_device.state_change', module='TrainingScheduler', description='GPU 设备状态变更(online/offline/drain)')
def _audit_5_scheduler_gpu_device_state_change():
    """声明 GPU 设备状态变更审计动作。"""
    pass

@audit_action(action='scheduler.gpu_catalog.read', module='TrainingScheduler', description='读取受控 GPU 资源目录')
def _audit_5a_scheduler_gpu_catalog_read():
    """声明受控 GPU 资源目录读取审计动作。"""
    pass

@audit_action(action='scheduler.gpu_inventory.read', module='TrainingScheduler', description='读取节点 GPU 库存快照')
def _audit_5aa_scheduler_gpu_inventory_read() -> None:
    """声明节点库存读取审计动作。"""
    pass

@audit_action(action='scheduler.resource_pool.upsert', module='TrainingScheduler', description='创建或更新 资源池')
def _audit_5b_scheduler_resource_pool_upsert():
    """声明创建或更新 资源池审计动作。"""
    pass

@audit_action(action='scheduler.resource_pool.delete', module='TrainingScheduler', description='删除 资源池')
def _audit_5c_scheduler_resource_pool_delete():
    """声明删除 资源池审计动作。"""
    pass

@audit_action(action='scheduler.queue.adjust_priority', module='TrainingScheduler', description='用户调整队列条目优先级')
def _audit_5d_scheduler_queue_adjust_priority():
    """声明用户调整队列条目优先级审计动作。"""
    pass

@audit_action(action='scheduler.queue.requeue', module='TrainingScheduler', description='用户将队列条目重新入队')
def _audit_5e_scheduler_queue_requeue():
    """声明用户将队列条目重新入队审计动作。"""
    pass

@audit_action(action='scheduler.queue.dispatch_reset', module='TrainingScheduler', description='管理员重置任务派发状态')
def _audit_scheduler_queue_dispatch_reset():
    """声明管理员重置任务派发状态审计动作。"""
    pass

@audit_action(action='scheduler.queue.cancel', module='TrainingScheduler', description='用户取消队列条目')
def _audit_5f_scheduler_queue_cancel():
    """声明用户取消队列条目审计动作。"""
    pass

@audit_action(action='scheduler.allocation.leak_recovered', module='TrainingScheduler', description='孤立 GPU 分配泄漏恢复')
def _audit_6_scheduler_allocation_leak_recovered():
    """声明孤立 GPU 分配泄漏恢复审计动作。"""
    pass

@audit_action(action='scheduler.queue.orphan_recovered', module='TrainingScheduler', description='孤立队列条目恢复')
def _audit_7_scheduler_queue_orphan_recovered():
    """声明孤立队列条目恢复审计动作。"""
    pass

@audit_action(action='scheduler.priority.aged', module='TrainingScheduler', description='优先级老化提升')
def _audit_8_scheduler_priority_aged():
    """声明优先级老化提升审计动作。"""
    pass

@audit_action(action='scheduler.fair_share.penalty_applied', module='TrainingScheduler', description='Fair Share 惩罚生效')
def _audit_9_scheduler_fair_share_penalty_applied():
    """声明 Fair Share 惩罚生效审计动作。"""
    pass

@audit_action(action='scheduler.backfill.dispatched', module='TrainingScheduler', description='Backfill 调度派发')
def _audit_10_scheduler_backfill_dispatched():
    """声明 Backfill 调度派发审计动作。"""
    pass

@model(**SCHEDULER_DATABASE_MODELS_BY_NAME['GpuDevice'])
def _model_gpudevice():
    """声明 GpuDevice 模型。"""
    pass

@model(**SCHEDULER_DATABASE_MODELS_BY_NAME['GpuAllocation'])
def _model_gpuallocation():
    """声明 GpuAllocation 模型。"""
    pass

@model(**SCHEDULER_DATABASE_MODELS_BY_NAME['MaintenanceDrainLease'])
def _model_maintenancedrainlease():
    """声明 MaintenanceDrainLease 模型。"""
    pass

@model(**SCHEDULER_DATABASE_MODELS_BY_NAME['GpuResourcePool'])
def _model_gpuresourcepool():
    """声明 GpuResourcePool 模型。"""
    pass

@model(**SCHEDULER_DATABASE_MODELS_BY_NAME['GpuResourcePoolNode'])
def _model_gpuresourcepoolnode():
    """声明 GpuResourcePoolNode 模型。"""
    pass

@model(**SCHEDULER_DATABASE_MODELS_BY_NAME['GpuResourcePoolDevice'])
def _model_gpuresourcepooldevice():
    """声明 GpuResourcePoolDevice 模型。"""
    pass

@model(**SCHEDULER_DATABASE_MODELS_BY_NAME['GangSet'])
def _model_gangset():
    """声明 GangSet 模型。"""
    pass

@model(**SCHEDULER_DATABASE_MODELS_BY_NAME['GangMemberDispatchPlan'])
def _model_gangmemberdispatchplan():
    """声明 GangMemberDispatchPlan 模型。"""
    pass

@model(**SCHEDULER_DATABASE_MODELS_BY_NAME['GangMemberStateFact'])
def _model_gangmemberstatefact():
    """声明 GangMemberStateFact 模型。"""
    pass

@model(**SCHEDULER_DATABASE_MODELS_BY_NAME['GangRendezvousSecretBinding'])
def _model_gangrendezvoussecretbinding():
    """声明 GangRendezvousSecretBinding 模型。"""
    pass

@model(**SCHEDULER_DATABASE_MODELS_BY_NAME['GangRendezvousPortLease'])
def _model_gangrendezvousportlease():
    """声明 GangRendezvousPortLease 模型。"""
    pass

@model(**SCHEDULER_DATABASE_MODELS_BY_NAME['JobAllocationGuard'])
def _model_joballocationguard():
    """声明 JobAllocationGuard 模型。"""
    pass

@model(**SCHEDULER_DATABASE_MODELS_BY_NAME['NodeComputeGuard'])
def _model_nodecomputeguard():
    """声明 NodeComputeGuard 模型。"""
    pass

@model(**SCHEDULER_DATABASE_MODELS_BY_NAME['NodeComputeReservation'])
def _model_nodecomputereservation():
    """声明 NodeComputeReservation 模型。"""
    pass

@model(**SCHEDULER_DATABASE_MODELS_BY_NAME['QueueEntry'])
def _model_queueentry():
    """声明 QueueEntry 模型。"""
    pass

@scheduler_job(**{'id': 'scheduling-tick',
 'schedule': {'interval_seconds': 5},
 'task_type': 'training_core.scheduler_tick',
 'payload': {},
 'single_instance': True})
def _scheduler_job_1_scheduling_tick():
    """声明 5 秒间隔的调度主循环任务。"""
    pass

@scheduler_job(**{'id': 'gpu-inventory-refresh',
 'schedule': {'interval_seconds': 60},
 'task_type': 'training_core.scheduler_refresh_inventory',
 'payload': {},
 'single_instance': True})
def _scheduler_job_2_gpu_inventory_refresh():
    """声明 60 秒间隔的 GPU 库存刷新任务。"""
    pass

@scheduler_job(**{'id': 'queue-wait-alert-scan',
 'schedule': {'interval_seconds': 300},
 'task_type': 'training_core.scheduler_scan_queue_wait_alerts',
 # include_allocating=True：allocating 卡死没有其它自动出口。core 对账器已不
 # 回退带派发绑定的中间态，queue orphan 扫描只处理 job 缺失/终态，因此
 # 「停在 allocating 且长时间无进展」只能靠这条告警暴露给运维。
 'payload': {'limit': 500, 'wait_threshold_seconds': 3600, 'include_allocating': True},
 'single_instance': True})
def _scheduler_job_3_queue_wait_alert_scan():
    """声明 300 秒间隔的队列等待告警扫描任务。"""
    pass

@scheduler_job(**{'id': 'gpu-low-utilization-alert-scan',
 'schedule': {'interval_seconds': 300},
 'task_type': 'training_core.scheduler_scan_low_gpu_utilization',
 'payload': {'limit': 500,
             'window_seconds': 900,
             'min_runtime_seconds': 300,
             'utilization_threshold': 10,
             'min_samples': 1},
 'single_instance': True})
def _scheduler_job_4_gpu_low_utilization_alert_scan():
    """声明 300 秒间隔的低 GPU 利用率扫描任务。"""
    pass

@scheduler_job(**{'id': 'allocation-leak-scan',
 'schedule': {'interval_seconds': 300},
 'task_type': 'training_core.scheduler_scan_allocation_leaks',
 'payload': {'limit': 200},
 'single_instance': True})
def _scheduler_job_5_allocation_leak_scan():
    """声明 300 秒间隔的分配泄漏扫描任务。"""
    pass

@scheduler_job(**{'id': 'queue-orphan-scan',
 'schedule': {'interval_seconds': 300},
 'task_type': 'training_core.scheduler_scan_orphan_queue_entries',
 'payload': {'limit': 200},
 'single_instance': True})
def _scheduler_job_6_queue_orphan_scan():
    """声明 300 秒间隔的队列孤儿扫描任务。"""
    pass
