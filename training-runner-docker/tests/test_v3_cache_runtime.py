"""Docker Runner 缓存必须经真实 SDK 声明式网关运行。"""
from __future__ import annotations

from src.plugin_sdk.runtime import bind_context
from src.plugin_sdk.testing import FakeHost


def _runner_cache_host() -> FakeHost:
    """构造声明了 Runner 四个缓存命名空间的假宿主。

    Returns:
        FakeHost: 已声明 prep_state、exec_state、log_offset、active_execs 的测试宿主。
    """
    return (
        FakeHost(plugin_id="training-runner-docker")
        .declare_cache_namespace(
            "prep_state", operations=("get", "set", "delete"),
            key_fields=(("handle_id", "str"),), default_ttl_seconds=3600,
            max_ttl_seconds=3600, max_value_bytes=262144,
            recovery="recompute_on_dispatch",
        )
        .declare_cache_namespace(
            "exec_state", operations=("get", "set", "delete"),
            key_fields=(("handle_id", "str"),), default_ttl_seconds=604800,
            max_ttl_seconds=604800, max_value_bytes=262144,
            recovery="reprobe_from_node",
        )
        .declare_cache_namespace(
            "log_offset", operations=("get", "set", "delete"),
            key_fields=(("handle_id", "str"), ("stream", "enum")), default_ttl_seconds=604800,
            max_ttl_seconds=604800, max_value_bytes=64,
            recovery="rescan_from_start", enum_values={"stream": ("stdout", "stderr")},
        )
        .declare_cache_namespace(
            "schedule_demand", operations=("get", "set", "delete"),
            key_fields=(("scope", "enum"),), default_ttl_seconds=5,
            max_ttl_seconds=86400, max_value_bytes=512,
            recovery="force_authoritative_monitor_scan", enum_values={"scope": ("wake", "idle")},
        )
        .declare_cache_namespace(
            "active_execs", operations=("get", "set", "delete"),
            key_fields=(("scope", "enum"),), default_ttl_seconds=604800,
            max_ttl_seconds=604800, max_value_bytes=262144,
            recovery="rebuild_from_exec_keys", enum_values={"scope": ("active",)},
        )
    )


def test_runner_state_uses_bound_declared_namespaces_without_physical_key_access():
    """Runner 状态读写全部经绑定的声明式命名空间网关完成，不触达物理键。"""
    from backend.services import state_cache

    host = _runner_cache_host()
    with bind_context(host.context()):
        state_cache.save_prep_state("handle-1", {"job_id": "job-1"})
        state_cache.save_exec_state("handle-1", {"state": "running"})
        state_cache.save_log_offset("handle-1", "stdout", 12)
        state_cache.add_active_exec("handle-1")

        assert state_cache.load_prep_state("handle-1") == {"job_id": "job-1"}
        assert state_cache.load_exec_state("handle-1") == {"state": "running"}
        assert state_cache.load_log_offset("handle-1", "stdout") == 12
        assert state_cache.list_active_execs() == ["handle-1"]

    operations = [name for name, _args, _kwargs in host.gateway.calls]
    assert operations == [
        "cache:prep_state:set", "cache:exec_state:set", "cache:log_offset:set",
        "cache:active_execs:get", "cache:active_execs:set",
        "cache:schedule_demand:set", "cache:schedule_demand:delete", "cache:prep_state:get",
        "cache:exec_state:get", "cache:log_offset:get", "cache:active_execs:get",
    ]
