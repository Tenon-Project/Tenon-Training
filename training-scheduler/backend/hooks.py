"""training-scheduler Python Hook 声明。

本文件由 C1 旧 SDK 插件迁移生成，业务定义保留在本地装饰器中，
由 HookRegistry.collect() 收集后覆盖 plugin.yaml 中对应业务段。
"""

from __future__ import annotations

from collections.abc import Callable
from src.plugin_sdk.http import HttpRequest, JsonResponse

from src.plugin_sdk.hooks import (
    audit_action,
    event,
    frontend_component,
    model,
    plugin_api,
    plugin_hook,
    route,
    scheduler_job,
)


@frontend_component(
    component_type='page',
    name='SchedulerGpuPools',
    entry='SchedulerGpuPools.vue',
    route='/plugins/training-scheduler/gpu-pools',
    menu_title='GPU 资源池',
    menu_title_key='training_scheduler.gpuPools.title',
    menu_icon='mdi-memory',
    menu_order=98,
    required_permission='training.scheduler.read',
    frontend_dependencies=['vue-router'],
    menu_section='training',
    menu_parent='training-core-resources',
    menu_parent_title='训练资源管理',
    menu_parent_title_key='navigation.training.resources',
    menu_parent_icon='mdi-tune-vertical',
    menu_parent_order=97,
)
def _frontend_scheduler_gpu_pools():
    pass


def _require_plugin():
    from . import _plugin_instance
    if _plugin_instance is None:
        raise RuntimeError("plugin is not loaded")
    return _plugin_instance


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
                Log.warning(f"[training-scheduler] event {event_name} failed once, retrying: {message}")
            else:
                Log.error(f"[training-scheduler] event {event_name} failed after retry: {message}")
    assert last_error is not None
    raise last_error


@route(path='queue', methods=['GET'], required_permission='training.scheduler.read')
def _route_1_queue(request, *args, **kwargs):
    from .api.scheduler import list_queue as _handler
    return _handler(request, *args, **kwargs)

@route(path='queue/<uuid:job_id>/priority', methods=['POST'], required_permission='training.scheduler.admin')
def _route_2_queue_uuid_job_id_priority(request, *args, **kwargs):
    from .api.scheduler import adjust_queue_priority as _handler
    return _handler(request, *args, **kwargs)

@route(path='queue/<uuid:job_id>/requeue', methods=['POST'], required_permission='training.scheduler.admin')
def _route_3_queue_uuid_job_id_requeue(request, *args, **kwargs):
    from .api.scheduler import requeue_job as _handler
    return _handler(request, *args, **kwargs)

@route(path='queue/<uuid:job_id>/cancel', methods=['POST'], required_permission='training.scheduler.admin')
def _route_4_queue_uuid_job_id_cancel(request, *args, **kwargs):
    from .api.scheduler import cancel_queue_entry as _handler
    return _handler(request, *args, **kwargs)

@route(path='queue/<uuid:job_id>/dispatch-reset', methods=['POST'], required_permission='training.scheduler.admin')
def _route_queue_dispatch_reset(request, *args, **kwargs):
    """清除 uncertain 派发缓存，让卡住的任务可以重新排队。

    这是管理员显式承担风险的入口：重置后调度器会重新派发，若上次执行其实
    已经启动，节点上可能残留容器或进程。调用方应先确认节点无残留。
    """
    from .api.scheduler import reset_job_dispatch as _handler
    return _handler(request, *args, **kwargs)

@route(path='gpu-pools', methods=['GET'], required_permission='training.scheduler.read')
def _route_5_gpu_pools(request, *args, **kwargs):
    from .api.scheduler import list_resource_pools as _handler
    return _handler(request, *args, **kwargs)

@route(path='gpu-inventory', methods=['GET'], required_permission='training.scheduler.read')
def _route_5b_gpu_inventory(request: HttpRequest) -> JsonResponse:
    """读取已授权的节点库存快照。"""
    from .api.scheduler import gpu_inventory as _handler
    return _handler(request)

@route(path='gpu-catalog', methods=['GET'], required_permission='training.scheduler.read')
def _route_5a_gpu_catalog(request, *args, **kwargs):
    from .api.scheduler import resource_pool_catalog as _handler
    return _handler(request, *args, **kwargs)

@route(path='gpu-pools/upsert', methods=['POST'], required_permission='training.scheduler.admin')
def _route_6_gpu_pools_upsert(request, *args, **kwargs):
    from .api.scheduler import upsert_resource_pool as _handler
    return _handler(request, *args, **kwargs)

@route(path='gpu-pools/<slug:slug>/delete', methods=['POST'], required_permission='training.scheduler.admin')
def _route_7_gpu_pools_slug_slug_delete(request, *args, **kwargs):
    from .api.scheduler import delete_resource_pool as _handler
    return _handler(request, *args, **kwargs)

@route(path='gpu-pools/capacity', methods=['GET'], required_permission='training.scheduler.read')
def _route_8_gpu_pools_capacity(request, *args, **kwargs):
    from .api.scheduler import resource_pool_capacity as _handler
    return _handler(request, *args, **kwargs)

@route(path='gpu-pools/<slug:slug>/capacity', methods=['GET'], required_permission='training.scheduler.read')
def _route_9_gpu_pools_slug_slug_capacity(request, *args, **kwargs):
    from .api.scheduler import resource_pool_capacity as _handler
    return _handler(request, *args, **kwargs)

@route(path='gpu-pools/<slug:slug>/allocations', methods=['GET'], required_permission='training.scheduler.read')
def _route_10_gpu_pools_slug_slug_allocations(request, *args, **kwargs):
    from .api.scheduler import resource_pool_allocations as _handler
    return _handler(request, *args, **kwargs)

@route(path='gpu-devices/state', methods=['POST'], required_permission='training.scheduler.admin')
def _route_11_gpu_devices_state(request, *args, **kwargs):
    from .api.scheduler import set_gpu_device_state as _handler
    return _handler(request, *args, **kwargs)

@event(name='training.job.submitted')
def _event_1_training_job_submitted(*args, **kwargs):
    _require_plugin()
    from .services.live_events_v3 import handle_training_job_submitted
    return _safe_event_call('training.job.submitted', handle_training_job_submitted, *args, **kwargs)

@event(name='runner.exec.state_changed')
def _event_2_runner_exec_state_changed(*args, **kwargs):
    plugin = _require_plugin()
    from .services.terminal_events_v3 import handle_runner_exec_state_changed_v3
    return _safe_event_call('runner.exec.state_changed', handle_runner_exec_state_changed_v3, plugin, *args, **kwargs)

@event(name='training.job.cancelled')
def _event_3_training_job_cancelled(*args, **kwargs):
    plugin = _require_plugin()
    from .services.terminal_events_v3 import handle_training_job_cancelled_v3
    return _safe_event_call('training.job.cancelled', handle_training_job_cancelled_v3, plugin, *args, **kwargs)

@event(name='training.job.cancel_requested')
def _event_4_training_job_cancel_requested(*args, **kwargs):
    plugin = _require_plugin()
    from .services.terminal_events_v3 import handle_training_job_cancelled_v3
    return _safe_event_call('training.job.cancel_requested', handle_training_job_cancelled_v3, plugin, *args, **kwargs)

@event(name='node.accelerator_inventory.updated')
def _event_5_node_accelerator_inventory_updated(*args, **kwargs):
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
    return _safe_event_call('node.offline', handle_node_offline_event, *args, **kwargs)


@plugin_hook(name="node.maintenance.precheck")
def _hook_node_maintenance_precheck(payload: object) -> dict[str, object]:
    from .services.maintenance_drain_v3 import handle_precheck
    return handle_precheck(payload)


@plugin_hook(name="node.system_operation.precheck")
def _hook_node_system_operation_precheck(payload: object) -> dict[str, object]:
    from .services.maintenance_drain_v3 import handle_system_operation_precheck
    return handle_system_operation_precheck(payload)


@plugin_hook(name="node.system_operation.reserve")
def _hook_node_system_operation_reserve(payload: object) -> dict[str, object]:
    from .services.maintenance_drain_v3 import handle_system_operation_reserve
    return handle_system_operation_reserve(payload)


@plugin_hook(name="node.system_operation.release")
def _hook_node_system_operation_release(payload: object) -> dict[str, object]:
    from .services.maintenance_drain_v3 import handle_system_operation_release
    return handle_system_operation_release(payload)


@plugin_hook(name="node.maintenance.drain.request")
def _hook_node_maintenance_drain_request(payload: object) -> dict[str, object]:
    from .services.maintenance_drain_v3 import handle_drain_request
    return handle_drain_request(payload)


@plugin_hook(name="node.maintenance.drain.status")
def _hook_node_maintenance_drain_status(payload: object) -> dict[str, object]:
    from .services.maintenance_drain_v3 import handle_drain_status
    return handle_drain_status(payload)


@plugin_hook(name="node.maintenance.exited")
def _hook_node_maintenance_exited(payload: object) -> dict[str, object]:
    from .services.maintenance_drain_v3 import handle_exited
    return handle_exited(payload)

@plugin_api(name='scheduler.queue.snapshot', description='返回当前等待 / 分配中 / 已派发 队列快照（IDOR 按项目成员关系过滤）')
def _plugin_api_1_scheduler_queue_snapshot(*args, **kwargs):
    from .services.plugin_apis_v3 import api_queue_snapshot as _handler
    return _handler(*args, **kwargs)

@plugin_api(name='scheduler.queue.detailed_snapshot', description='返回含排队位置、等待时间和未调度原因的队列快照')
def _plugin_api_2_scheduler_queue_detailed_snapshot(*args, **kwargs):
    from .services.plugin_apis_v3 import api_queue_detailed_snapshot as _handler
    return _handler(*args, **kwargs)

@plugin_api(name='scheduler.queue.adjust_priority', description='管理员调整队列条目优先级')
def _plugin_api_3_scheduler_queue_adjust_priority(*args, **kwargs):
    from .services.plugin_apis_v3 import api_queue_adjust_priority as _handler
    return _handler(*args, **kwargs)

@plugin_api(name='scheduler.queue.requeue', description='管理员将异常队列条目重新入队并释放活跃分配')
def _plugin_api_4_scheduler_queue_requeue(*args, **kwargs):
    from .services.plugin_apis_v3 import api_queue_requeue as _handler
    return _handler(*args, **kwargs)

@plugin_api(name='scheduler.queue.cancel', description='管理员取消异常队列条目并释放活跃分配')
def _plugin_api_5_scheduler_queue_cancel(*args, **kwargs):
    from .services.plugin_apis_v3 import api_queue_cancel as _handler
    return _handler(*args, **kwargs)

@plugin_api(
    name='scheduler.queue.dispatch_reset',
    description='管理员清除 uncertain 派发缓存，使卡住的任务可重新派发',
)
def _plugin_api_scheduler_queue_dispatch_reset(*args, **kwargs):
    from .services.plugin_apis_v3 import api_job_dispatch_reset as _handler
    return _handler(*args, **kwargs)

@plugin_api(name='scheduler.alloc.list', description='列出当前活跃 GpuAllocation（可按 node_uuid 过滤）')
def _plugin_api_6_scheduler_alloc_list(*args, **kwargs):
    from .services.plugin_apis_v3 import api_alloc_list as _handler
    return _handler(*args, **kwargs)

@plugin_api(name='scheduler.cluster.capacity', description='返回集群 GPU 总量 / 空闲量统计（按 vendor 分桶 + per-node 明细）')
def _plugin_api_7_scheduler_cluster_capacity(*args, **kwargs):
    from .services.plugin_apis_v3 import api_cluster_capacity as _handler
    return _handler(*args, **kwargs)

@plugin_api(name='scheduler.resource_pool.upsert', description='创建或替换 GPU 资源池成员')
def _plugin_api_8_scheduler_resource_pool_upsert(*args, **kwargs):
    from .services.plugin_apis_v3 import api_resource_pool_upsert as _handler
    return _handler(*args, **kwargs)

@plugin_api(name='scheduler.resource_pool.list', description='列出 GPU 资源池')
def _plugin_api_9_scheduler_resource_pool_list(*args, **kwargs):
    from .services.plugin_apis_v3 import api_resource_pool_list as _handler
    return _handler(*args, **kwargs)

@plugin_api(name='scheduler.resource_pool.assignment_options', description='返回项目可绑定的资源池摘要')
def _plugin_api_9a_scheduler_resource_pool_assignment_options(*args, **kwargs):
    from .services.plugin_apis_v3 import api_resource_pool_assignment_options as _handler
    return _handler(*args, **kwargs)

@plugin_api(name='scheduler.resource_pool.delete', description='删除 GPU 资源池')
def _plugin_api_10_scheduler_resource_pool_delete(*args, **kwargs):
    from .services.plugin_apis_v3 import api_resource_pool_delete as _handler
    return _handler(*args, **kwargs)

@plugin_api(name='scheduler.resource_pool.capacity', description='查看 GPU 资源池容量和活跃分配统计')
def _plugin_api_11_scheduler_resource_pool_capacity(*args, **kwargs):
    from .services.plugin_apis_v3 import api_resource_pool_capacity as _handler
    return _handler(*args, **kwargs)

@plugin_api(name='scheduler.resource_pool.allocations', description='查看指定 GPU 资源池活跃分配')
def _plugin_api_12_scheduler_resource_pool_allocations(*args, **kwargs):
    from .services.plugin_apis_v3 import api_resource_pool_allocations as _handler
    return _handler(*args, **kwargs)

@plugin_api(name='scheduler.gpu_device.set_state', description='管理员 drain / online / offline 节点或单卡')
def _plugin_api_13_scheduler_gpu_device_set_state(*args, **kwargs):
    from .services.plugin_apis_v3 import api_gpu_device_set_state as _handler
    return _handler(*args, **kwargs)

@audit_action(action='scheduler.allocation.create', module='TrainingScheduler', description='GPU 分配预留')
def _audit_1_scheduler_allocation_create():
    pass

@audit_action(action='scheduler.allocation.release', module='TrainingScheduler', description='GPU 分配释放')
def _audit_2_scheduler_allocation_release():
    pass

@audit_action(action='scheduler.job.dispatch', module='TrainingScheduler', description='任务派发到 runner')
def _audit_3_scheduler_job_dispatch():
    pass

@audit_action(action='scheduler.job.preempt', module='TrainingScheduler', description='任务被抢占')
def _audit_4_scheduler_job_preempt():
    pass

@audit_action(action='scheduler.gpu_device.state_change', module='TrainingScheduler', description='GPU 设备状态变更(online/offline/drain)')
def _audit_5_scheduler_gpu_device_state_change():
    pass

@audit_action(action='scheduler.gpu_catalog.read', module='TrainingScheduler', description='读取受控 GPU 资源目录')
def _audit_5a_scheduler_gpu_catalog_read():
    pass

@audit_action(action='scheduler.gpu_inventory.read', module='TrainingScheduler', description='读取节点 GPU 库存快照')
def _audit_5aa_scheduler_gpu_inventory_read() -> None:
    """声明节点库存读取审计动作。"""
    pass

@audit_action(action='scheduler.resource_pool.upsert', module='TrainingScheduler', description='创建或更新 GPU 资源池')
def _audit_5b_scheduler_resource_pool_upsert():
    pass

@audit_action(action='scheduler.resource_pool.delete', module='TrainingScheduler', description='删除 GPU 资源池')
def _audit_5c_scheduler_resource_pool_delete():
    pass

@audit_action(action='scheduler.queue.adjust_priority', module='TrainingScheduler', description='用户调整队列条目优先级')
def _audit_5d_scheduler_queue_adjust_priority():
    pass

@audit_action(action='scheduler.queue.requeue', module='TrainingScheduler', description='用户将队列条目重新入队')
def _audit_5e_scheduler_queue_requeue():
    pass

@audit_action(action='scheduler.queue.cancel', module='TrainingScheduler', description='用户取消队列条目')
def _audit_5f_scheduler_queue_cancel():
    pass

@audit_action(action='scheduler.allocation.leak_recovered', module='TrainingScheduler', description='孤立 GPU 分配泄漏恢复')
def _audit_6_scheduler_allocation_leak_recovered():
    pass

@audit_action(action='scheduler.queue.orphan_recovered', module='TrainingScheduler', description='孤立队列条目恢复')
def _audit_7_scheduler_queue_orphan_recovered():
    pass

@audit_action(action='scheduler.priority.aged', module='TrainingScheduler', description='优先级老化提升')
def _audit_8_scheduler_priority_aged():
    pass

@audit_action(action='scheduler.fair_share.penalty_applied', module='TrainingScheduler', description='Fair Share 惩罚生效')
def _audit_9_scheduler_fair_share_penalty_applied():
    pass

@audit_action(action='scheduler.backfill.dispatched', module='TrainingScheduler', description='Backfill 调度派发')
def _audit_10_scheduler_backfill_dispatched():
    pass

@model(**{'name': 'GpuDevice',
 'table': 'gpu_device',
 'fields': {'id': {'type': 'uuid', 'primary_key': True},
            'node_uuid': {'type': 'str', 'max_length': 64, 'index': True},
            'accelerator_id': {'type': 'str', 'max_length': 128},
            'vendor': {'type': 'str', 'max_length': 32},
            'model': {'type': 'str', 'max_length': 128},
            'accelerator_backend': {'type': 'str', 'max_length': 32, 'default': ''},
            'architecture': {'type': 'str', 'max_length': 64, 'default': ''},
            'generation': {'type': 'str', 'max_length': 64, 'default': ''},
            'sdk_family': {'type': 'str', 'max_length': 32, 'default': ''},
            'sdk_version': {'type': 'str', 'max_length': 32, 'default': ''},
            'compute_capability': {'type': 'str', 'max_length': 32, 'default': ''},
            'total_memory_bytes': {'type': 'bigint'},
            'mig_enabled': {'type': 'bool', 'default': False},
            'mig_profile': {'type': 'str', 'max_length': 32, 'null': True},
            'state': {'type': 'str',
                      'max_length': 16,
                      'default': 'online',
                      'index': True,
                      'choices': [['online', 'online'],
                                  ['offline', 'offline'],
                                  ['drain', 'drain']]},
            'version': {'type': 'bigint', 'default': 1},
            'idempotency_key': {'type': 'str', 'max_length': 160, 'null': True, 'unique': True},
            'created_at': {'type': 'datetime', 'auto_now_add': True},
            'updated_at': {'type': 'datetime', 'auto_now': True}},
 'foreign_keys': {'mig_parent_id': {'to': 'self',
                                    'on_delete': 'CASCADE',
                                    'related_name': 'mig_children',
                                    'null': True}},
 'constraints': [{'fields': ['node_uuid', 'accelerator_id'],
                  'name': 'ts_gpu_device_uniq_per_node_accel'}],
 'indexes': [{'fields': ['node_uuid', 'state'], 'name': 'ts_gpu_dev_node_state_idx'}]})
class _Model_1_gpudevice:
    pass

@model(**{'name': 'GpuAllocation',
 'table': 'gpu_allocation',
 'fields': {'id': {'type': 'uuid', 'primary_key': True},
            'job_id': {'type': 'uuid', 'index': True},
            'state': {'type': 'str',
                      'max_length': 16,
                      'default': 'reserved',
                      'index': True,
                      'choices': [['reserved', 'reserved'],
                                  ['active', 'active'],
                                  ['released', 'released']]},
            'mig_slice_id': {'type': 'str', 'max_length': 128, 'default': ''},
            'reserved_at': {'type': 'datetime', 'auto_now_add': True},
            'released_at': {'type': 'datetime', 'null': True},
            'version': {'type': 'int', 'default': 0},
            'idempotency_key': {'type': 'str', 'max_length': 160, 'null': True, 'unique': True}},
 'foreign_keys': {'gpu_device': {'to': 'GpuDevice',
                                 'on_delete': 'CASCADE',
                                 'related_name': 'allocations'}},
 'constraints': [{'fields': ['gpu_device', 'mig_slice_id'],
                  'name': 'ts_alloc_uniq_active_per_slice',
                  'condition': {'state__in': ['reserved', 'active']}}],
 'indexes': [{'fields': ['job_id', 'state'], 'name': 'ts_alloc_job_state_idx'},
             {'fields': ['gpu_device', 'state'], 'name': 'ts_alloc_dev_state_idx'}]})
class _Model_2_gpuallocation:
    pass

@model(**{'name': 'GpuResourcePool',
 'table': 'gpu_resource_pool',
 'fields': {'id': {'type': 'uuid', 'primary_key': True},
            'slug': {'type': 'slug', 'max_length': 64, 'unique': True},
            'name': {'type': 'str', 'max_length': 128},
            'description': {'type': 'text', 'default': ''},
            'enabled': {'type': 'bool', 'default': True, 'index': True},
            'accelerator_backend': {'type': 'str', 'max_length': 32, 'default': ''},
            'vendor': {'type': 'str', 'max_length': 32, 'default': ''},
            'architecture': {'type': 'str', 'max_length': 64, 'default': ''},
            'generation': {'type': 'str', 'max_length': 64, 'default': ''},
            'sdk_family': {'type': 'str', 'max_length': 32, 'default': ''},
            'min_sdk_version': {'type': 'str', 'max_length': 32, 'default': ''},
            'min_compute_capability': {'type': 'str', 'max_length': 32, 'default': ''},
            'created_by_user_id': {'type': 'int', 'null': True},
            'version': {'type': 'bigint', 'default': 1},
            'idempotency_key': {'type': 'str', 'max_length': 160, 'null': True, 'unique': True},
            'created_at': {'type': 'datetime', 'auto_now_add': True},
            'updated_at': {'type': 'datetime', 'auto_now': True}},
 'indexes': [{'fields': ['enabled', 'slug'], 'name': 'ts_gpu_pool_enabled_idx'}]})
class _Model_3_gpuresourcepool:
    pass

@model(**{'name': 'GpuResourcePoolNode',
 'table': 'gpu_resource_pool_node',
 'fields': {'id': {'type': 'uuid', 'primary_key': True},
            'node_uuid': {'type': 'str', 'max_length': 64, 'index': True},
            'note': {'type': 'str', 'max_length': 255, 'default': ''},
            'version': {'type': 'bigint', 'default': 1},
            'idempotency_key': {'type': 'str', 'max_length': 160, 'null': True, 'unique': True},
            'created_at': {'type': 'datetime', 'auto_now_add': True}},
 'foreign_keys': {'pool': {'to': 'GpuResourcePool',
                           'on_delete': 'CASCADE',
                           'related_name': 'node_members'}},
 'constraints': [{'fields': ['pool', 'node_uuid'], 'name': 'ts_gpu_pool_node_uniq'}],
 'indexes': [{'fields': ['node_uuid'], 'name': 'ts_gpu_pool_node_idx'}]})
class _Model_4_gpuresourcepoolnode:
    pass

@model(**{'name': 'GpuResourcePoolDevice',
 'table': 'gpu_resource_pool_device',
 'fields': {'id': {'type': 'uuid', 'primary_key': True},
            'node_uuid': {'type': 'str', 'max_length': 64, 'index': True},
            'accelerator_id': {'type': 'str', 'max_length': 128},
            'note': {'type': 'str', 'max_length': 255, 'default': ''},
            'version': {'type': 'bigint', 'default': 1},
            'idempotency_key': {'type': 'str', 'max_length': 160, 'null': True, 'unique': True},
            'created_at': {'type': 'datetime', 'auto_now_add': True}},
 'foreign_keys': {'pool': {'to': 'GpuResourcePool',
                           'on_delete': 'CASCADE',
                           'related_name': 'device_members'}},
 'constraints': [{'fields': ['pool', 'node_uuid', 'accelerator_id'],
                  'name': 'ts_gpu_pool_device_uniq'}],
 'indexes': [{'fields': ['node_uuid', 'accelerator_id'], 'name': 'ts_gpu_pool_dev_idx'}]})
class _Model_5_gpuresourcepooldevice:
    pass

@model(**{'name': 'GangSet',
 'table': 'gang_set',
 'fields': {'id': {'type': 'uuid', 'primary_key': True},
            'root_job_id': {'type': 'uuid', 'index': True},
            'expected_members': {'type': 'int'},
            'members_ready': {'type': 'int', 'default': 0},
            'members_completed': {'type': 'int', 'default': 0},
            'rendezvous_master_addr': {'type': 'str', 'max_length': 255, 'default': ''},
            'rendezvous_master_port': {'type': 'int', 'default': 0},
            'rendezvous_secret_redacted': {'type': 'str',
                                           'max_length': 32,
                                           'default': '[REDACTED]'},
            'state': {'type': 'str',
                      'max_length': 16,
                      'default': 'forming',
                      'index': True,
                      'choices': [['forming', 'forming'],
                                  ['ready', 'ready'],
                                  ['dispatched', 'dispatched'],
                                  ['completed', 'completed'],
                                  ['aborted', 'aborted']]},
            'version': {'type': 'bigint', 'default': 1},
            'idempotency_key': {'type': 'str', 'max_length': 160, 'null': True, 'unique': True},
            'created_at': {'type': 'datetime', 'auto_now_add': True},
            'updated_at': {'type': 'datetime', 'auto_now': True}}})
class _Model_6_gangset:
    pass

@model(**{'name': 'GangMemberDispatchPlan',
 'table': 'gang_member_dispatch_plan',
 'fields': {'id': {'type': 'uuid', 'primary_key': True},
            'gang_id': {'type': 'uuid', 'index': True},
            'rank': {'type': 'int'},
            'node_uuid': {'type': 'str', 'max_length': 64, 'index': True},
            'allocation_ids': {'type': 'json'},
            'runner_kind': {'type': 'str', 'max_length': 32},
            'runner_plugin_id': {'type': 'str', 'max_length': 128},
            'dispatch_id': {'type': 'str', 'max_length': 64, 'unique': True},
            'queue_entry_version': {'type': 'bigint', 'default': 1},
            'version': {'type': 'bigint', 'default': 1},
            'idempotency_key': {'type': 'str', 'max_length': 160, 'unique': True},
            'created_at': {'type': 'datetime', 'auto_now_add': True},
            'updated_at': {'type': 'datetime', 'auto_now': True}},
 'constraints': [{'fields': ['gang_id', 'rank'], 'name': 'ts_gang_plan_rank_uniq'},
                 {'fields': ['gang_id', 'node_uuid'], 'name': 'ts_gang_plan_node_uniq'}],
 'indexes': [{'fields': ['gang_id', 'rank'], 'name': 'ts_gang_plan_rank_idx'}]})
class _Model_7_gangmemberdispatchplan:
    pass

@model(**{'name': 'GangMemberStateFact',
 'table': 'gang_member_state_fact',
 'fields': {'id': {'type': 'uuid', 'primary_key': True},
            'gang_id': {'type': 'uuid', 'index': True},
            'member_id': {'type': 'str', 'max_length': 128},
            'phase': {'type': 'str',
                      'max_length': 16,
                      'choices': [['ready', 'ready'], ['completed', 'completed'], ['failed', 'failed'],
                                  ['cancelled', 'cancelled']]},
            'version': {'type': 'bigint', 'default': 1},
            'idempotency_key': {'type': 'str', 'max_length': 160, 'unique': True},
            'created_at': {'type': 'datetime', 'auto_now_add': True}},
 'constraints': [{'fields': ['gang_id', 'member_id', 'phase'],
                  'name': 'ts_gang_member_phase_uniq'}],
 'indexes': [{'fields': ['gang_id', 'phase'], 'name': 'ts_gang_member_phase_idx'}]})
class _Model_8_gangmemberstatefact:
    pass

@model(**{'name': 'GangRendezvousSecretBinding',
 'table': 'gang_rendezvous_secret_binding',
 'fields': {'id': {'type': 'uuid', 'primary_key': True},
            'gang_id': {'type': 'uuid', 'unique': True},
            'root_job_id': {'type': 'uuid', 'index': True},
            'secret_ref': {'type': 'str', 'max_length': 255},
            'claim_id': {'type': 'uuid', 'unique': True},
            'claim_generation': {'type': 'bigint'},
            'state': {'type': 'str',
                      'max_length': 16,
                      'default': 'active',
                      'index': True,
                      'choices': [['active', 'active'],
                                  ['released', 'released'],
                                  ['invalid', 'invalid']]},
            'released_at': {'type': 'datetime', 'null': True},
            'invalidated_at': {'type': 'datetime', 'null': True},
            'invalid_reason': {'type': 'str',
                               'max_length': 16,
                               'null': True,
                               'choices': [['missing', 'missing'],
                                           ['expired', 'expired'],
                                           ['replaced', 'replaced'],
                                           ['stale', 'stale']]},
            'version': {'type': 'bigint', 'default': 1},
            'idempotency_key': {'type': 'str', 'max_length': 160, 'unique': True},
            'created_at': {'type': 'datetime', 'auto_now_add': True},
            'updated_at': {'type': 'datetime', 'auto_now': True}},
 'indexes': [{'fields': ['state', 'updated_at'], 'name': 'ts_gang_secret_state_idx'}]})
class _Model_12_gangrendezvoussecretbinding:
    pass

@model(**{'name': 'GangRendezvousPortLease',
 'table': 'gang_rendezvous_port_lease',
 'fields': {'id': {'type': 'uuid', 'primary_key': True},
            'port': {'type': 'int', 'unique': True},
            'owner_job_id': {'type': 'uuid', 'index': True},
            'active_owner_job_id': {'type': 'uuid', 'null': True, 'unique': True},
            'gang_id': {'type': 'uuid', 'null': True, 'index': True},
            'lease_id': {'type': 'uuid', 'unique': True},
            'generation': {'type': 'bigint', 'default': 1},
            'state': {'type': 'str',
                      'max_length': 16,
                      'default': 'active',
                      'index': True,
                      'choices': [['active', 'active'], ['released', 'released']]},
            'expires_at': {'type': 'datetime', 'index': True},
            'released_at': {'type': 'datetime', 'null': True},
            'version': {'type': 'bigint', 'default': 1},
            'idempotency_key': {'type': 'str', 'max_length': 160, 'unique': True},
            'created_at': {'type': 'datetime', 'auto_now_add': True},
            'updated_at': {'type': 'datetime', 'auto_now': True}},
 'indexes': [{'fields': ['state', 'expires_at'], 'name': 'ts_rdz_port_state_exp_idx'},
             {'fields': ['owner_job_id', 'generation'], 'name': 'ts_rdz_port_owner_gen_idx'}]})
class _Model_8_gangrendezvousportlease:
    pass

@model(**{'name': 'JobAllocationGuard',
 'table': 'job_allocation_guard',
 'fields': {'id': {'type': 'uuid', 'primary_key': True},
            'job_id': {'type': 'uuid', 'unique': True},
            'version': {'type': 'bigint', 'default': 1},
            'idempotency_key': {'type': 'str', 'max_length': 160, 'unique': True},
            'created_at': {'type': 'datetime', 'auto_now_add': True},
            'updated_at': {'type': 'datetime', 'auto_now': True}}})
class _Model_9_joballocationguard:
    pass

@model(**{'name': 'MaintenanceDrainLease',
 'table': 'maintenance_drain_lease',
 'fields': {'id': {'type': 'uuid', 'primary_key': True},
            'window_id': {'type': 'uuid', 'unique': True},
            'node_uuid': {'type': 'str', 'max_length': 64, 'index': True},
            'device_snapshots': {'type': 'json', 'default': '[]'},
            'status': {'type': 'str', 'max_length': 16, 'default': 'draining', 'index': True,
                       'choices': [['draining', 'draining'], ['drained', 'drained'], ['restored', 'restored']]},
            'active_allocations': {'type': 'int', 'default': 0},
            'restored_count': {'type': 'int', 'default': 0},
            'skipped_count': {'type': 'int', 'default': 0},
            'version': {'type': 'bigint', 'default': 1},
            'idempotency_key': {'type': 'str', 'max_length': 160, 'null': True, 'unique': True},
            'created_at': {'type': 'datetime', 'auto_now_add': True},
            'updated_at': {'type': 'datetime', 'auto_now': True}},
 'indexes': [{'fields': ['node_uuid', 'status'], 'name': 'ts_maint_drain_node_status_idx'}]})
class _Model_10_maintenancedrainlease:
    pass

@model(**{'name': 'QueueEntry',
 'table': 'queue_entry',
 'fields': {'id': {'type': 'uuid', 'primary_key': True},
            'job_id': {'type': 'uuid', 'unique': True},
            'priority': {'type': 'int', 'default': 0},
            'submitted_at': {'type': 'datetime', 'auto_now_add': True},
            'state': {'type': 'str',
                      'max_length': 16,
                      'default': 'waiting',
                      'choices': [['waiting', 'waiting'],
                                  ['allocating', 'allocating'],
                                  ['ready', 'ready'],
                                  ['dispatched', 'dispatched'],
                                  ['done', 'done']]},
            'attempts': {'type': 'int', 'default': 0},
            'last_error': {'type': 'text', 'default': ''},
            'state_changed_at': {'type': 'datetime', 'null': True},
            'version': {'type': 'bigint', 'default': 1},
            'idempotency_key': {'type': 'str', 'max_length': 160, 'null': True, 'unique': True}},
 'foreign_keys': {'gang_id': {'to': 'GangSet',
                              'on_delete': 'SET_NULL',
                              'related_name': 'queue_entries',
                              'null': True}},
 'indexes': [{'fields': ['state', '-priority', 'submitted_at'], 'name': 'ts_queue_dispatch_idx'}]})
class _Model_11_queueentry:
    pass

@scheduler_job(**{'id': 'scheduling-tick',
 'schedule': {'interval_seconds': 5},
 'task_type': 'training_scheduler.tick',
 'payload': {},
 'single_instance': True})
def _scheduler_job_1_scheduling_tick():
    pass

@scheduler_job(**{'id': 'gpu-inventory-refresh',
 'schedule': {'interval_seconds': 60},
 'task_type': 'training_scheduler.refresh_inventory',
 'payload': {},
 'single_instance': True})
def _scheduler_job_2_gpu_inventory_refresh():
    pass

@scheduler_job(**{'id': 'queue-wait-alert-scan',
 'schedule': {'interval_seconds': 300},
 'task_type': 'training_scheduler.scan_queue_wait_alerts',
 # include_allocating=True：allocating 卡死没有其它自动出口。core 对账器已不
 # 回退带派发绑定的中间态，queue orphan 扫描只处理 job 缺失/终态，因此
 # 「停在 allocating 且长时间无进展」只能靠这条告警暴露给运维。
 'payload': {'limit': 500, 'wait_threshold_seconds': 3600, 'include_allocating': True},
 'single_instance': True})
def _scheduler_job_3_queue_wait_alert_scan():
    pass

@scheduler_job(**{'id': 'gpu-low-utilization-alert-scan',
 'schedule': {'interval_seconds': 300},
 'task_type': 'training_scheduler.scan_low_gpu_utilization',
 'payload': {'limit': 500,
             'window_seconds': 900,
             'min_runtime_seconds': 300,
             'utilization_threshold': 10,
             'min_samples': 1},
 'single_instance': True})
def _scheduler_job_4_gpu_low_utilization_alert_scan():
    pass

@scheduler_job(**{'id': 'allocation-leak-scan',
 'schedule': {'interval_seconds': 300},
 'task_type': 'training_scheduler.scan_allocation_leaks',
 'payload': {'limit': 200},
 'single_instance': True})
def _scheduler_job_5_allocation_leak_scan():
    pass

@scheduler_job(**{'id': 'queue-orphan-scan',
 'schedule': {'interval_seconds': 300},
 'task_type': 'training_scheduler.scan_orphan_queue_entries',
 'payload': {'limit': 200},
 'single_instance': True})
def _scheduler_job_6_queue_orphan_scan():
    pass
