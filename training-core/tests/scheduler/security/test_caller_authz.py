"""Authorization tests: only the scheduler tick writes allocations.

The plugin exposes three plugin APIs (queue.snapshot, alloc.list,
cluster.capacity) — all read-only. No public API surface writes GpuAllocation
rows. Writes happen only inside the scheduler tick worker handler and the
completion/cancellation event subscribers — none of which are reachable via
HTTP/WS request paths."""
from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

import pytest


pytestmark = pytest.mark.security


def test_read_plugin_api_handlers_do_not_write_allocations():
    """Static guard: read plugin APIs must not mutate scheduler state."""
    import inspect

    from backend.scheduler.services import plugin_apis_v3 as plugin_apis

    apis = (
        plugin_apis.api_queue_snapshot,
        plugin_apis.api_queue_detailed_snapshot,
        plugin_apis.api_alloc_list,
        plugin_apis.api_cluster_capacity,
        plugin_apis.api_resource_pool_list,
        plugin_apis.api_resource_pool_assignment_options,
        plugin_apis.api_resource_pool_catalog,
        plugin_apis.api_resource_pool_capacity,
        plugin_apis.api_resource_pool_allocations,
    )
    for fn in apis:
        src = inspect.getsource(fn)
        forbidden = ('.objects.create(', '.objects.delete(', '.save(', '.update(')
        offenders = [token for token in forbidden if token in src]
        assert not offenders, (
            f'{fn.__name__} contains write call(s): {offenders}'
        )


def test_admin_plugin_api_handlers_require_admin_permission():
    """Admin plugin APIs may mutate queue/pool/device state, but must be gated."""
    from backend.scheduler.services import plugin_apis_v3 as plugin_apis

    assert getattr(plugin_apis._require_admin, '_scheduler_auth', '') == 'admin'
    for method_name in (
        'adjust_queue_priority', 'requeue_queue_entry', 'cancel_queue_entry',
        'upsert_resource_pool', 'delete_resource_pool', 'set_gpu_device_state',
    ):
        assert '_admin_actor(' in inspect.getsource(
            getattr(plugin_apis.SchedulerPluginApiV3, method_name),
        )


def test_project_assignment_plugin_api_requires_scoped_permission():
    """项目绑定摘要不能因为是只读接口而继承普通用户读取权限。"""
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

    assert getattr(
        SchedulerPluginApiV3.list_resource_pool_assignment_options,
        '_scheduler_auth',
        '',
    ) == 'project_assignment_read'


def test_scheduler_event_hooks_do_not_dispatch_by_string_handler_name():
    """事件 Hook 必须显式绑定处理器，不能按字符串动态查找插件方法。"""
    import inspect

    import backend.scheduler.hooks as hooks

    src = inspect.getsource(hooks)
    assert 'getattr(plugin, handler_name)' not in src
    assert 'handler_name' not in inspect.signature(hooks._safe_event_call).parameters


def test_no_public_view_imports_allocator():
    """The allocator service must not be imported by anything resembling a
    DRF view / serializer / WS consumer in this plugin."""
    from pathlib import Path

    root = plugin_paths_for(__file__).root / 'backend'
    for relative_path in ('api/scheduler_facade.py', 'scheduler/hooks.py', 'scheduler/__init__.py'):
        source = (root / relative_path).read_text(encoding='utf-8')
        assert 'services.allocator' not in source
        assert 'from .allocator import' not in source


import inspect
