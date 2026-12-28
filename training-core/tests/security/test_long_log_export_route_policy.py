"""Exact trusted export route and bounded host execution capacity."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.test import RequestFactory

from src.apps.plugin.core.registry import PluginRegistry
from src.apps.plugin.core import sandbox as sandbox_module
from src.apps.plugin.core.route_execution_policy import RouteExecutionGrant
from src.apps.plugin.models import PluginRouteExecutionGrant


GRANT = RouteExecutionGrant("training-core", "jobs/<uuid:job_id>/logs/export", "plugin.training-core.job.read")


@pytest.fixture(autouse=True)
def _real_migration_grant(db):
    # Restore the ordinary reviewed policy in the isolated test DB after flush.
    from src.apps.plugin.tests.host_grant_policy_support import install_test_policy
    PluginRouteExecutionGrant.objects.all().delete()
    install_test_policy(route=[{"owner_plugin_id": "training-core", "route_path": "jobs/<uuid:job_id>/logs/export", "permission": "plugin.training-core.job.read"}])
    assert list(PluginRouteExecutionGrant.objects.values_list("owner_plugin_id", "route_path", "permission")) == [
        (GRANT.owner_plugin_id, GRANT.route_path, GRANT.permission),
    ]



@pytest.mark.django_db
@pytest.mark.parametrize(
    'plugin,method,path_kind,actor,permission,expected',
    [
        ('training-core', 'GET', 'canonical', 7, 'plugin.training-core.job.read', True),
        ('other-plugin', 'GET', 'canonical', 7, 'plugin.training-core.job.read', False),
        ('training-core', 'POST', 'canonical', 7, 'plugin.training-core.job.read', False),
        ('training-core', 'GET', 'history', 7, 'plugin.training-core.job.read', False),
        ('training-core', 'GET', 'trailing', 7, 'plugin.training-core.job.read', False),
        ('training-core', 'GET', 'uppercase', 7, 'plugin.training-core.job.read', False),
        ('training-core', 'GET', 'canonical', None, 'plugin.training-core.job.read', False),
        ('training-core', 'GET', 'canonical', 7, 'allowAny', False),
    ],
)
def test_export_timeout_is_exact_host_route_only(plugin, method, path_kind, actor, permission, expected):
    job = str(uuid4())
    base = f'/api/plugins/{plugin}/jobs/{job}/logs'
    path = {
        'canonical': base + '/export',
        'history': base,
        'trailing': base + '/export/',
        'uppercase': base.replace(job, job.upper()) + '/export',
    }[path_kind]
    request = RequestFactory().generic(method, path)
    request.jwt_payload = SimpleNamespace(user_id=actor)
    request.user_id = actor
    calls = []

    def handler(_request, **kwargs):
        return kwargs

    registry = SimpleNamespace(
        get_context=lambda name: SimpleNamespace(sandbox_disabled=False),
        _api_routes={},
        _invoke_plugin_callable_sync=lambda *args, **kwargs: calls.append(False),
        _invoke_plugin_callable_sync_impl=lambda *_args: calls.append(True),
    )
    PluginRegistry.register_api_route(registry, plugin, GRANT.route_path, handler, ['GET'], permission)
    PluginRegistry.invoke_plugin_route_handler(registry, plugin, handler, request, job_id=job)
    assert calls == [expected]


@pytest.mark.django_db(transaction=True)
def test_export_capacity_two_holds_until_actual_completion():
    sandbox = sandbox_module.PluginSandbox()
    entered = Barrier(3)
    release = Event()

    def wait_for_release():
        entered.wait(timeout=5)
        assert release.wait(timeout=5)
        return 'finished'

    def execute():
        return sandbox._execute_dedicated_route('training-core', GRANT, wait_for_release, (), {}, [], None)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = executor.submit(execute), executor.submit(execute)
        try:
            entered.wait(timeout=5)
            with pytest.raises(sandbox_module.PluginExecutionError) as blocked:
                sandbox._execute_dedicated_route('training-core', GRANT, lambda: 'unexpected', (), {}, [], None)
            assert blocked.value.error_type == sandbox_module.PLUGIN_SYNC_CAPACITY_ERROR_TYPE
            assert blocked.value.retryable
            # Other routes are unaffected by this dedicated two-slot bound.
            assert sandbox.execute_safe('other-plugin', lambda: 'ordinary', permissions=[]) == 'ordinary'
        finally:
            release.set()
        assert first.result() == second.result() == 'finished'
    assert sandbox._execute_dedicated_route('training-core', GRANT, lambda: 'again', (), {}, [], None) == 'again'
    assert sandbox._resolve_timeout('other-plugin', None) == 30
    with pytest.raises(ValueError):
        sandbox._execute_dedicated_route('other-plugin', GRANT, lambda: 'not allowed', (), {}, [], None)


@pytest.mark.django_db(transaction=True)
def test_export_timeout_does_not_release_active_capacity(monkeypatch):
    sandbox = sandbox_module.PluginSandbox()
    monkeypatch.setattr(sandbox_module, '_JOB_LOG_EXPORT_SANDBOX_TIMEOUT', 1)
    entered = Barrier(3)
    release = Event()

    def wait_for_release():
        entered.wait(timeout=5)
        assert release.wait(timeout=5)
        return 'finished'

    def execute():
        return sandbox._execute_dedicated_route('training-core', GRANT, wait_for_release, (), {}, [], None)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = executor.submit(execute), executor.submit(execute)
        try:
            entered.wait(timeout=5)
            for call in (first, second):
                with pytest.raises(sandbox_module.PluginExecutionError) as timeout:
                    call.result(timeout=3)
                assert timeout.value.error_type == 'TimeoutError'
            with pytest.raises(sandbox_module.PluginExecutionError) as blocked:
                sandbox._execute_dedicated_route('training-core', GRANT, lambda: 'unexpected', (), {}, [], None)
            assert blocked.value.error_type == sandbox_module.PLUGIN_SYNC_CAPACITY_ERROR_TYPE
        finally:
            release.set()
    # The timed-out caller did not release the slot; the actual worker exit does.
    for _ in range(100):
        try:
            assert sandbox._execute_dedicated_route('training-core', GRANT, lambda: 'again', (), {}, [], None) == 'again'
            break
        except sandbox_module.PluginExecutionError as error:
            assert error.error_type == sandbox_module.PLUGIN_SYNC_CAPACITY_ERROR_TYPE
            import time
            time.sleep(0.01)
    else:
        pytest.fail('actual server-side work did not release its capacity lease')


@pytest.mark.django_db
def test_revoked_grant_cannot_use_cached_route_or_dedicated_lane(monkeypatch):
    from django.test import RequestFactory
    from src.apps.plugin.core import route_execution_policy as policy

    handler = lambda *_args, **_kwargs: None
    calls = []
    registry = SimpleNamespace(get_context=lambda _: SimpleNamespace(sandbox_disabled=False),
        _api_routes={}, _invoke_plugin_callable_sync=lambda *a, **k:calls.append("ordinary"),
        _invoke_plugin_callable_sync_impl=lambda *a:calls.append("dedicated"))
    PluginRegistry.register_api_route(registry, GRANT.owner_plugin_id, GRANT.route_path, handler,
                                     ["GET"], GRANT.permission)
    assert registry._api_routes[GRANT.owner_plugin_id][0]["_execution_grant"] == GRANT
    job = str(uuid4())
    request = RequestFactory().get(f"/api/plugins/{GRANT.owner_plugin_id}/jobs/{job}/logs/export")
    request.jwt_payload = SimpleNamespace(user_id=7)
    request.user_id = 7
    PluginRouteExecutionGrant.objects.filter(owner_plugin_id=GRANT.owner_plugin_id).delete()
    PluginRegistry.invoke_plugin_route_handler(registry, GRANT.owner_plugin_id, handler, request, job_id=job)
    assert calls == ["ordinary"]
    with pytest.raises(ValueError, match="revoked"):
        sandbox_module.PluginSandbox()._execute_dedicated_route(
            GRANT.owner_plugin_id, GRANT, lambda:pytest.fail("unauthorized execution"), (), {}, [], None)

    # Ordinary routes don't make a DB query on invocation, even after a
    # database/control-plane failure. They never have a cached allocation.
    ordinary = lambda *_a, **_k: None
    PluginRegistry.register_api_route(registry, GRANT.owner_plugin_id, "jobs/<uuid:job_id>/logs",
                                     ordinary, ["GET"], GRANT.permission)
    monkeypatch.setattr(policy, "_live", lambda *_:pytest.fail("unallocated route queried host grant"))
    request = RequestFactory().get(f"/api/plugins/{GRANT.owner_plugin_id}/jobs/{job}/logs")
    request.jwt_payload = SimpleNamespace(user_id=7)
    request.user_id = 7
    PluginRegistry.invoke_plugin_route_handler(registry, GRANT.owner_plugin_id, ordinary, request, job_id=job)
    assert calls == ["ordinary", "ordinary"]
