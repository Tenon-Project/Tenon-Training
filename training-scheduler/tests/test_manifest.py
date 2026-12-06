"""Manifest contract tests.

These tests freeze the public contract of the ``training-scheduler`` plugin so
later changes cannot drift silently. These tests parse ``plugin.yaml`` through the
real loader (same validation path the plugin manager uses at enable time),
not a hand-rolled YAML reader, so any drift between the manifest and the
loader's expectations surfaces immediately.
"""
from __future__ import annotations

import os
import warnings
from pathlib import Path

import pytest
import yaml
from django.apps import apps
from django.conf import settings

from src.plugin_sdk.hook_registry import HookDefinitions, HookRegistry


PLUGIN_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    'training-scheduler',
)


@pytest.fixture(scope='module')
def manifest():
    from src.apps.plugin.core.loader import PluginLoader

    loader = PluginLoader()
    raw = loader.load_manifest(PLUGIN_DIR)
    plugin_class = loader._find_plugin_class(
        "training-scheduler",
        os.path.join(PLUGIN_DIR, "backend"),
        raw,
        sandbox_disabled=True,
        permissions=None,
    )
    hook_defs = getattr(plugin_class, "_hook_definitions", HookDefinitions())
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        return HookRegistry.merge_with_yaml(hook_defs, raw, "training-scheduler")


def _permission_names(manifest):
    from src.apps.plugin.permissions import get_manifest_permission_names
    return set(get_manifest_permission_names(manifest))


def test_manifest_basic_identity(manifest):
    assert manifest['id'] == 'training-scheduler'
    assert manifest['version'] == '0.1.0'
    assert manifest['api_version'] == 2
    assert manifest['auto_enable'] is False
    assert manifest.get('runtime', {}).get('profile') != 'trusted_builtin'


@pytest.mark.unit
def test_raw_manifest_predeclares_the_v2_scheduler_data_contract() -> None:
    """V1 运行时仍由 Hook 建表，但 V2 切换所需契约必须先可独立编译。"""
    from src.apps.plugin.core.manifest_v2 import normalize_api_v2_data_contract

    raw = yaml.safe_load(Path(PLUGIN_DIR, 'plugin.yaml').read_text(encoding='utf-8'))
    contract = normalize_api_v2_data_contract(raw)

    assert {
        (grant.service, grant.operation)
        for grant in contract.system_operations
    } == {
        ('nodes', 'count.read'),
        ('nodes', 'detail.read'),
        ('nodes', 'inventory.online.list'),
        ('nodes', 'visible.list'),
    }

    assert {model.name for model in contract.plugin_models} == {
        'GpuDevice', 'GpuAllocation', 'MaintenanceDrainLease', 'GpuResourcePool', 'GpuResourcePoolNode',
        'GpuResourcePoolDevice', 'GangSet', 'GangMemberDispatchPlan', 'GangMemberStateFact',
        'GangRendezvousSecretBinding', 'GangRendezvousPortLease',
        'JobAllocationGuard', 'QueueEntry', 'NodeComputeGuard', 'NodeComputeReservation',
    }
    assert {namespace.name for namespace in contract.cache_namespaces} == {
        'gang_secret', 'port_claim', 'member_ready',
    }
    device = next(model for model in contract.plugin_models if model.name == 'GpuDevice')
    assert {relation.name for relation in device.relations} == {
        'allocations', 'mig_children', 'mig_parent',
    }
    queue_entry = next(model for model in contract.plugin_models if model.name == 'QueueEntry')
    assert 'submitted_at' in queue_entry.writable_fields
    raw_queue_entry = next(
        model for model in raw['database_models'] if model['name'] == 'QueueEntry'
    )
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
    assert forward_relations == {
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


def test_scheduler_plugin_is_not_globally_installed() -> None:
    """调度插件只能由插件管理器加载，不得注册为宿主 Django app。"""
    assert "plugins.training-scheduler.backend.apps.TrainingSchedulerAppConfig" not in settings.INSTALLED_APPS
    assert "training_scheduler" not in apps.app_configs


def test_manifest_depends_on_training_core(manifest):
    deps = manifest.get('dependencies') or []
    assert any(
        d.get('id') == 'training-core' and d.get('optional') is False
        for d in deps
    ), 'training-scheduler must hard-depend on training-core'


def test_manifest_declares_required_permissions(manifest):
    """Every capability the scheduler will actually use in later waves must
    appear in the permission list — the loader requires this and so do the
    sandbox checks at runtime."""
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
        'plugin.api:training-core.training.job.dispatch.ensure.v3',
        'plugin.api:training-core.training.job.dispatch.commit.v3',
        'plugin.api:training-runner-docker.training.runner.dispatch.v3',
        'plugin.api:training-runner-venv.training.runner.dispatch.v3',
        'plugin.hook',
        'event.subscribe',
        'event.publish',
    }
    missing = required - perms
    assert not missing, f'manifest missing required permissions: {sorted(missing)}'


def test_manifest_event_subscriptions(manifest):
    """The scheduler must subscribe to runner terminal state events and training-core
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
    assert 'runner.exec.state_changed' in by_name, (
        f'missing runner.exec.state_changed subscription: {sorted(by_name)}'
    )
    assert 'training.job.cancelled' in by_name, (
        f'missing training.job.cancelled subscription: {sorted(by_name)}'
    )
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
    routes = manifest.get('api_routes') or []
    by_path = {route.get('path'): route for route in routes if isinstance(route, dict)}
    expected = {
        'queue': 'training.scheduler.read',
        'queue/<uuid:job_id>/priority': 'training.scheduler.admin',
        'queue/<uuid:job_id>/requeue': 'training.scheduler.admin',
        'queue/<uuid:job_id>/cancel': 'training.scheduler.admin',
        'gpu-pools': 'training.scheduler.read',
        'gpu-inventory': 'training.scheduler.read',
        'gpu-pools/upsert': 'training.scheduler.admin',
        'gpu-pools/<slug:slug>/delete': 'training.scheduler.admin',
        'gpu-pools/capacity': 'training.scheduler.read',
        'gpu-pools/<slug:slug>/capacity': 'training.scheduler.read',
        'gpu-pools/<slug:slug>/allocations': 'training.scheduler.read',
        'gpu-devices/state': 'training.scheduler.admin',
    }
    missing = set(expected) - set(by_path)
    assert not missing, f'manifest missing api_routes: {sorted(missing)}'
    for path, permission in expected.items():
        assert by_path[path].get('required_permission') == permission


def test_manifest_declares_scheduler_owned_gpu_pool_page(manifest):
    frontend = {
        item.get('name'): item
        for item in manifest.get('frontend') or []
    }
    page = frontend['SchedulerGpuPools']
    assert page.get('entry') == 'SchedulerGpuPools.vue'
    assert page.get('route') == '/plugins/training-scheduler/gpu-pools'
    assert page.get('required_permission') == 'training.scheduler.read'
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
    assert by_id['scheduling-tick']['task_type'] == 'training_scheduler.tick'
    assert by_id['scheduling-tick']['schedule']['interval_seconds'] == 5

    assert by_id['gpu-inventory-refresh']['task_type'] == 'training_scheduler.refresh_inventory'
    assert by_id['gpu-inventory-refresh']['schedule']['interval_seconds'] == 60

    assert by_id['queue-wait-alert-scan']['task_type'] == 'training_scheduler.scan_queue_wait_alerts'
    assert by_id['queue-wait-alert-scan']['schedule']['interval_seconds'] == 300

    assert by_id['gpu-low-utilization-alert-scan']['task_type'] == 'training_scheduler.scan_low_gpu_utilization'
    assert by_id['gpu-low-utilization-alert-scan']['schedule']['interval_seconds'] == 300


def test_manifest_telemetry_access_valid(manifest):
    """Telemetry allowlist must reference real TDengine super tables; the
    loader cross-checks against ``apps.tdengine.schema.get_known_super_tables``.
    """
    access = manifest.get('telemetry_access') or []
    tables = {entry['super_table'] for entry in access}
    assert tables == {'st_node_accelerator', 'st_node_accelerator_process'}
    for entry in access:
        assert entry['scope'] == 'all_nodes'


def test_manifest_permission_items_declared(manifest):
    items = manifest.get('permission_items') or []
    by_perm = {p['permission']: p for p in items}
    assert 'training.scheduler.read' in by_perm
    assert 'training.scheduler.admin' in by_perm


def test_manifest_audit_actions_declared(manifest):
    """The audit actions cover the five scheduler events that get persisted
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
    """``load_manifest`` should fill in defaults — payload always becomes a
    dict, single_instance defaults to True — so downstream code can rely on
    the shape without re-validating."""
    for job in manifest.get('scheduler_jobs') or []:
        assert isinstance(job.get('payload'), dict)
        assert isinstance(job.get('single_instance'), bool)
