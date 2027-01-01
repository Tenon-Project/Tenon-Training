"""Manifest contract tests（training-core 合并后的调度器契约面）。

原 training-scheduler 插件的清单契约测试（2026-12 并入 training-core，
事件前缀改名 training.scheduler.*）。本文件通过真实 loader 与
``HookRegistry.merge_with_yaml`` 生成 training-core 的有效清单，锁定调度器
贡献给合并插件的公开契约：模型数据契约、事件订阅、插件 API、HTTP 路由、
调度任务、遥测访问与审计动作。核心自身契约面由 tests/ 顶层清单测试覆盖，
这里只断言调度器条目的存在与形状。
"""
from __future__ import annotations

import os
import warnings

import pytest
from django.apps import apps
from django.conf import settings

from src.plugin_sdk.hook_registry import HookDefinitions, HookRegistry


# tests/scheduler/ 的父级两级即插件根；插件目录名带连字符，按路径而非包名引用。
PLUGIN_DIR = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
)
PLUGIN_ID = 'training-core'

# 本文件只读清单与 Hook 注册表，不访问数据库；标 unit 后单独运行也无需建库。
pytestmark = pytest.mark.unit


@pytest.fixture(scope='module')
def manifest():
    from src.apps.plugin.core.loader import PluginLoader

    loader = PluginLoader()
    raw = loader.load_manifest(PLUGIN_DIR)
    plugin_class = loader._find_plugin_class(
        PLUGIN_ID,
        os.path.join(PLUGIN_DIR, "backend"),
        raw,
        sandbox_disabled=True,
        permissions=None,
    )
    hook_defs = getattr(plugin_class, "_hook_definitions", HookDefinitions())
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        return HookRegistry.merge_with_yaml(hook_defs, raw, PLUGIN_ID)


def _permission_names(manifest):
    from src.apps.plugin.permissions import get_manifest_permission_names
    return set(get_manifest_permission_names(manifest))


def test_manifest_basic_identity(manifest):
    assert manifest['id'] == PLUGIN_ID
    assert manifest['version'] == '0.3.2'
    assert manifest['api_version'] == 2
    assert manifest['auto_enable'] is False
    assert manifest.get('runtime', {}).get('profile') != 'trusted_builtin'


@pytest.mark.unit
def test_effective_manifest_predeclares_the_v2_scheduler_data_contract(manifest) -> None:
    """调度器并入后，V2 数据契约由 training-core 的 @model Hook 声明。"""
    from src.apps.plugin.core.manifest_v2 import normalize_api_v2_data_contract
    from backend.scheduler.model_definitions import SCHEDULER_DATABASE_MODELS_BY_NAME

    contract = normalize_api_v2_data_contract(manifest)

    scheduler_system_operations = {
        ('nodes', 'count.read'),
        ('nodes', 'detail.read'),
        ('nodes', 'inventory.online.list'),
        ('nodes', 'inventory.gpu_indices.read'),
        ('nodes', 'inventory.gpu_indices.collect'),
        ('nodes', 'visible.list'),
    }
    assert scheduler_system_operations.issubset({
        (grant.service, grant.operation)
        for grant in contract.system_operations
    })

    scheduler_models = {
        'GpuDevice', 'GpuAllocation', 'MaintenanceDrainLease', 'GpuResourcePool', 'GpuResourcePoolNode',
        'GpuResourcePoolDevice', 'GangSet', 'GangMemberDispatchPlan', 'GangMemberStateFact',
        'GangRendezvousSecretBinding', 'GangRendezvousPortLease',
        'JobAllocationGuard', 'QueueEntry', 'NodeComputeGuard', 'NodeComputeReservation',
    }
    assert scheduler_models.issubset({model.name for model in contract.plugin_models})
    assert {'gang_secret', 'port_claim', 'member_ready'}.issubset(
        {namespace.name for namespace in contract.cache_namespaces}
    )
    device = next(model for model in contract.plugin_models if model.name == 'GpuDevice')
    assert {relation.name for relation in device.relations} == {
        'allocations', 'mig_children', 'mig_parent',
    }
    queue_entry = next(model for model in contract.plugin_models if model.name == 'QueueEntry')
    assert 'submitted_at' in queue_entry.writable_fields
    raw_queue_entry = SCHEDULER_DATABASE_MODELS_BY_NAME['QueueEntry']
    assert raw_queue_entry['access']['filters']['submitted_at'] == ['lt', 'lte']
    assert raw_queue_entry['access']['filters']['state_changed_at'] == ['lte', 'is_null']
    allocation = next(model for model in contract.plugin_models if model.name == 'GpuAllocation')
    assert dict(allocation.filters)['reserved_at'] == frozenset({'lte'})
    assert allocation.ordering == ('reserved_at', 'id')
    assert len(allocation.relations) == 1
    allocation_device = allocation.relations[0]
    assert allocation_device.name == 'device'
    assert allocation_device.target == 'GpuDevice'
    assert allocation_device.direction == 'forward'
    assert allocation_device.local_field == 'gpu_device'
    assert allocation_device.remote_field == 'id'
    assert allocation_device.cardinality == 'one'
    forward_relations = {
        (model.name, relation.local_field): (
            relation.name,
            relation.target,
            relation.remote_field,
            relation.cardinality,
        )
        for model in contract.plugin_models
        for relation in model.relations
        if relation.direction == 'forward'
    }
    scheduler_forward_relations = {
        ('GpuDevice', 'mig_parent_id'): ('mig_parent', 'GpuDevice', 'id', 'one'),
        ('GpuAllocation', 'gpu_device'): ('device', 'GpuDevice', 'id', 'one'),
        ('GpuResourcePoolNode', 'pool'): ('pool_record', 'GpuResourcePool', 'id', 'one'),
        ('GpuResourcePoolDevice', 'pool'): ('pool_record', 'GpuResourcePool', 'id', 'one'),
        ('GangMemberDispatchPlan', 'gang_id'): ('gang', 'GangSet', 'id', 'one'),
        ('GangMemberStateFact', 'gang_id'): ('gang', 'GangSet', 'id', 'one'),
        ('GangRendezvousSecretBinding', 'gang_id'): ('gang', 'GangSet', 'id', 'one'),
        ('GangRendezvousPortLease', 'gang_id'): ('gang', 'GangSet', 'id', 'one'),
        ('QueueEntry', 'gang_id'): ('gang', 'GangSet', 'id', 'one'),
    }
    assert {
        key: value
        for key, value in forward_relations.items()
        if key in scheduler_forward_relations
    } == scheduler_forward_relations
    active_counts = next(query for query in allocation.named_queries if query.name == 'active_allocation_counts_by_job')
    assert active_counts.aggregate == 'count'
    assert active_counts.group_fields == ('job_id',)
    job_guard = next(
        model for model in contract.plugin_models
        if model.name == 'JobAllocationGuard'
    )
    assert dict(job_guard.filters) == {'job_id': frozenset({'eq'})}
    assert job_guard.ordering == ('job_id', 'id')
    assert job_guard.concurrency.version_field == 'version'
    assert job_guard.concurrency.idempotency_field == 'idempotency_key'


def test_scheduler_models_are_not_globally_installed_apps() -> None:
    """调度模型只能由插件管理器动态注册，不得注册为宿主 Django app。"""
    assert "training_scheduler" not in apps.app_configs
    assert "training_core" not in apps.app_configs
    configured = {
        entry for entry in settings.INSTALLED_APPS if isinstance(entry, str)
    }
    assert not any(
        entry.startswith('plugins.training-core.backend')
        or entry.startswith('plugins.training-scheduler.backend')
        for entry in configured
    )


def test_merged_manifest_does_not_reference_the_retired_plugin(manifest):
    """并入后不得再声明对 training-scheduler 的依赖，也不得自我依赖。"""
    assert manifest['id'] == PLUGIN_ID
    deps = manifest.get('dependencies') or []
    dep_ids = {
        d.get('id') for d in deps if isinstance(d, dict)
    }
    assert 'training-scheduler' not in dep_ids
    assert PLUGIN_ID not in dep_ids


def test_manifest_declares_required_permissions(manifest):
    """Every capability the scheduler will actually use must appear in the
    permission list — the loader requires this and so do the sandbox checks
    at runtime."""
    perms = _permission_names(manifest)
    required = {
        'plugin.scheduler.register',
        'plugin.scheduler.manage',
        'command.execute_node',
        'plugin.realtime.publish',
        'plugin.telemetry.read',
        'worker.enqueue',
        'worker.handler',
        'audit.define',
        'audit.write',
        'plugin.api',
        'plugin.api:training-runner-docker.training.runner.dispatch.v3',
        'plugin.api:training-runner-venv.training.runner.dispatch.v3',
        'plugin.hook',
        'event.subscribe',
        'event.publish',
    }
    missing = required - perms
    assert not missing, f'manifest missing required permissions: {sorted(missing)}'


def test_manifest_event_subscriptions(manifest):
    """The scheduler must subscribe to runner terminal state events and
    cancel events; runners and training-core depend on these names being
    stable."""
    events = manifest.get('events') or []
    by_name = {e['name']: e for e in events if isinstance(e, dict)}
    required = {
        'training.job.submitted',
        'runner.exec.state_changed',
        'training.job.cancelled',
        'training.job.cancel_requested',
    }
    missing = required - set(by_name)
    assert not missing, f'missing event subscriptions: {sorted(missing)}'
    legacy_instance_handlers = {
        'on_training_job_submitted',
        'on_runner_exec_state_changed',
        'on_training_job_cancelled',
    }
    for event_name in required:
        handler = by_name[event_name].get('handler')
        assert callable(handler), f'{event_name} handler must be a callable, got {handler!r}'
        assert not isinstance(handler, str), f'{event_name} handler must not be a string name'
        assert getattr(handler, '__name__', '') not in legacy_instance_handlers


def test_manifest_plugin_apis(manifest):
    """Scheduler plugin APIs must expose read and controlled admin operations."""
    apis = manifest.get('plugin_apis') or []
    names = {a['name'] for a in apis if isinstance(a, dict)}
    expected = {
        'scheduler.queue.snapshot',
        'scheduler.queue.detailed_snapshot',
        'scheduler.queue.adjust_priority',
        'scheduler.queue.requeue',
        'scheduler.queue.cancel',
        'scheduler.alloc.list',
        'scheduler.cluster.capacity',
        'scheduler.resource_pool.upsert',
        'scheduler.resource_pool.list',
        'scheduler.resource_pool.delete',
        'scheduler.resource_pool.capacity',
        'scheduler.resource_pool.allocations',
        'scheduler.gpu_device.set_state',
    }
    missing = expected - names
    assert not missing, f'manifest missing plugin_apis: {sorted(missing)}'


def test_manifest_declares_maintenance_drain_hooks(manifest):
    hooks = manifest.get('plugin_hooks') or []
    names = {item['name'] for item in hooks if isinstance(item, dict)}
    assert {
        'node.maintenance.precheck',
        'node.maintenance.drain.request',
        'node.maintenance.drain.status',
        'node.maintenance.exited',
        'node.system_operation.precheck',
        'node.system_operation.reserve',
        'node.system_operation.release',
    }.issubset(names)


def test_manifest_declares_scheduler_http_routes(manifest):
    """调度器 HTTP 路由并入 training-core 命名空间，权限码为宿主前缀形态。"""
    routes = manifest.get('api_routes') or []
    declared = {
        (route.get('path'), route.get('required_permission'))
        for route in routes
        if isinstance(route, dict)
    }
    expected = {
        ('queue', 'plugin.training-core.training.scheduler.read'),
        ('queue/<uuid:job_id>/priority', 'plugin.training-core.training.scheduler.admin'),
        ('queue/<uuid:job_id>/requeue', 'plugin.training-core.training.scheduler.admin'),
        ('queue/<uuid:job_id>/cancel', 'plugin.training-core.training.scheduler.admin'),
        ('queue/<uuid:job_id>/dispatch-reset', 'plugin.training-core.training.scheduler.admin'),
        ('gpu-pools', 'plugin.training-core.training.scheduler.read'),
        ('gpu-pools', 'plugin.training-core.training.scheduler.admin'),
        ('gpu-inventory', 'plugin.training-core.training.scheduler.read'),
        ('gpu-catalog', 'plugin.training-core.training.scheduler.read'),
        ('gpu-pools/upsert', 'plugin.training-core.training.scheduler.admin'),
        ('gpu-pools/<slug:slug>/delete', 'plugin.training-core.training.scheduler.admin'),
        ('gpu-pools/capacity', 'plugin.training-core.training.scheduler.read'),
        ('gpu-pools/<slug:slug>/capacity', 'plugin.training-core.training.scheduler.read'),
        ('gpu-pools/<slug:slug>/allocations', 'plugin.training-core.training.scheduler.read'),
        ('gpu-devices/state', 'plugin.training-core.training.scheduler.admin'),
        ('cluster-capacity', 'plugin.training-core.training.scheduler.capacity.read'),
    }
    missing = expected - declared
    assert not missing, f'manifest missing api_routes: {sorted(missing)}'


def test_manifest_declares_scheduler_owned_gpu_pool_page(manifest):
    frontend = {
        item.get('name'): item
        for item in manifest.get('frontend') or []
    }
    page = frontend['SchedulerGpuPools']
    assert page.get('entry') == 'SchedulerGpuPools.vue'
    assert page.get('route') == '/plugins/training-core/gpu-pools'
    assert page.get('required_permission') == 'plugin.training-core.training.scheduler.read'
    # GPU 资源池聚合在训练中心的训练资源管理分组下（父级由 training-core 声明）
    assert page.get('menu_section') == 'training'
    assert page.get('menu_parent') == 'training-core-resources'
    assert page.get('menu_parent_title_key') == 'navigation.training.resources'


def test_manifest_scheduler_jobs_declared(manifest):
    """Scheduler tick + GPU inventory refresh are the two periodic jobs.
    They must be declared so the host scheduler picks them up on enable."""
    jobs = manifest.get('scheduler_jobs') or []
    job_ids = {j['id'] for j in jobs}
    assert {
        'scheduling-tick',
        'gpu-inventory-refresh',
        'queue-wait-alert-scan',
        'gpu-low-utilization-alert-scan',
    }.issubset(job_ids)

    by_id = {j['id']: j for j in jobs}
    assert by_id['scheduling-tick']['task_type'] == 'training_core.scheduler_tick'
    assert by_id['scheduling-tick']['schedule']['interval_seconds'] == 5

    assert by_id['gpu-inventory-refresh']['task_type'] == 'training_core.scheduler_refresh_inventory'
    assert by_id['gpu-inventory-refresh']['schedule']['interval_seconds'] == 60

    assert by_id['queue-wait-alert-scan']['task_type'] == 'training_core.scheduler_scan_queue_wait_alerts'
    assert by_id['queue-wait-alert-scan']['schedule']['interval_seconds'] == 300

    assert by_id['gpu-low-utilization-alert-scan']['task_type'] == 'training_core.scheduler_scan_low_gpu_utilization'
    assert by_id['gpu-low-utilization-alert-scan']['schedule']['interval_seconds'] == 300


def test_manifest_telemetry_access_valid(manifest):
    """Telemetry allowlist must reference real TDengine super tables; the
    loader cross-checks against ``apps.tdengine.schema.get_known_super_tables``.
    """
    access = manifest.get('telemetry_access') or []
    by_table = {
        entry['super_table']: entry
        for entry in access
    }
    assert {'st_node_accelerator', 'st_node_accelerator_process'}.issubset(by_table)
    assert by_table['st_node_accelerator']['scope'] == 'all_nodes'
    assert by_table['st_node_accelerator_process']['scope'] == 'all_nodes'


def test_manifest_permission_items_declared(manifest):
    """权限项按本地裸码声明；宿主注册时统一加 ``plugin.<id>.`` 前缀。"""
    items = manifest.get('permission_items') or []
    by_perm = {p['permission']: p for p in items}
    assert 'training.scheduler.read' in by_perm
    assert 'training.scheduler.admin' in by_perm
    assert 'training.scheduler.capacity.read' in by_perm


def test_manifest_audit_actions_declared(manifest):
    """The audit actions cover the scheduler events that get persisted
    to the audit log. Adding/removing any here must be a deliberate change,
    so we lock them down by name."""
    actions = manifest.get('audit_actions') or []
    names = {a['action'] for a in actions}
    expected = {
        'scheduler.allocation.create',
        'scheduler.allocation.release',
        'scheduler.job.dispatch',
        'scheduler.job.preempt',
        'scheduler.gpu_device.state_change',
        'scheduler.gpu_catalog.read',
        'scheduler.gpu_inventory.read',
    }
    assert expected.issubset(names), f'missing audit actions: {expected - names}'


def test_manifest_loader_round_trip_normalizes_payload(manifest):
    """调度器 Hook 声明的周期任务经 load_manifest 后形状稳定。

    仅约束调度器自己的 4 个任务（yaml 中 core 自有任务的字段由 core 的
    清单测试覆盖）：``payload`` 始终是 dict，``single_instance`` 恒为 True。
    """
    scheduler_job_ids = {
        'scheduling-tick',
        'gpu-inventory-refresh',
        'queue-wait-alert-scan',
        'gpu-low-utilization-alert-scan',
    }
    seen: set[str] = set()
    for job in manifest.get('scheduler_jobs') or []:
        if job.get('id') not in scheduler_job_ids:
            continue
        seen.add(job['id'])
        assert isinstance(job.get('payload'), dict)
        assert job.get('single_instance') is True
    assert seen == scheduler_job_ids
