from types import SimpleNamespace
import time
import pytest
from src.apps.plugin.core import schedule_demand as gate
from src.plugin_sdk.cache_namespace import CacheKey
from src.plugin_sdk import schedule_demand as demand
from src.plugin_sdk.runtime import bind_context
from backend.event_handlers import _recover_active_execs
from backend.services import state_cache

KIND = 'docker'
OWNER = "training-runner-" + KIND


def test_authoritative_idle_and_cache_loss(in_memory_cache):
    class Plugin:
        plugin_id = OWNER
        response = {"items": [], "total": 0, "next_page": None}
        mode = "valid"
        def call_plugin_api(self, *args, **kwargs):
            if self.mode == "error":
                raise RuntimeError("projection unavailable")
            if self.mode == "filtered":
                return {"items": [], "total": 1, "next_page": None}
            return self.response
    plugin = Plugin()
    with bind_context(SimpleNamespace(cache=in_memory_cache)):
        ns = in_memory_cache.namespace(demand.NAMESPACE)
        assert demand.wake_schedule_demand()
        epoch = demand.begin_observation()
        assert _recover_active_execs(plugin, state_cache, runner_kind=KIND, idle_epoch=epoch) == (0, [])
        assert ns.get(key=demand.PROOF_KEY)["epoch"] == epoch
        plugin.mode = "filtered"
        epoch = demand.begin_observation()
        _recover_active_execs(plugin, state_cache, runner_kind=KIND, idle_epoch=epoch)
        assert ns.get(key=demand.PROOF_KEY) is None
        ns.delete(key=demand.EPOCH_KEY)
        plugin.mode = "error"
        epoch = demand.begin_observation()
        assert epoch is None
        _recover_active_execs(plugin, state_cache, runner_kind=KIND, idle_epoch=epoch)
        assert ns.get(key=demand.PROOF_KEY) is None
        plugin.mode = "valid"
        state_cache.save_exec_state("pending-handle", {"handle_id": "pending-handle", "terminal_delivery_pending": True})
        state_cache.add_active_exec("pending-handle")
        epoch = demand.begin_observation()
        _, handles = _recover_active_execs(plugin, state_cache, runner_kind=KIND, idle_epoch=epoch)
        assert handles == ["pending-handle"]
        assert ns.get(key=demand.PROOF_KEY) is None
        state_cache.remove_active_exec("pending-handle")
        epoch = demand.begin_observation()
        assert _recover_active_execs(plugin, state_cache, runner_kind=KIND, idle_epoch=epoch) == (0, [])
        assert ns.get(key=demand.PROOF_KEY)["epoch"] == epoch


@pytest.mark.django_db(transaction=True)
def test_loaded_schedule_demand():
    from pathlib import Path
    from src.apps.plugin.core.loader import PluginLoader
    from src.apps.plugin.core.manager import plugin_manager
    from src.apps.plugin.models import Plugin
    from src.apps.plugin.permissions import get_effective_permission_names, get_manifest_approval_ids
    owner = OWNER
    job_id = "runner-docker-monitor-tick"
    directory = str(Path(__file__).resolve().parents[1])
    loader = PluginLoader()
    manifest = loader.load_manifest(directory)
    approvals = get_manifest_approval_ids(manifest)
    assert {f"cache:schedule_demand:{operation}" for operation in ("get", "set", "delete")} <= set(approvals)
    Plugin.objects.update_or_create(name=owner, defaults={
        "directory_name": owner, "version": manifest["version"], "status": "enabled",
    })
    loader.load_plugin(directory, permissions_override=get_effective_permission_names(manifest, approvals),
                       approved_capability_ids=approvals)
    try:
        instance = plugin_manager.registry.get_plugin(owner)
        assert instance is not None
        ctx = instance._bound_sdk_context()
        assert not instance.context.sandbox_disabled
        with bind_context(ctx):
            assert demand.wake_schedule_demand()
            epoch = demand.begin_observation()
            ctx.cache.namespace("active_execs").set(key=CacheKey({"scope": "active"}), value="[]", ttl_seconds=60)
            assert demand.record_verified_idle(epoch, job_id=job_id, index="active_execs")
            assert gate.verified_idle(owner, job_id, now_ms=int(time.time() * 1000))
            demand.wake_schedule_demand()
            assert not gate.verified_idle(owner, job_id, now_ms=int(time.time() * 1000))
    finally:
        loader.unload_plugin(owner)
