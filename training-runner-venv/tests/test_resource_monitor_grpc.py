"""真实的监控派发与等待信封只保留与本次请求关联的资源数据。"""
import time

import pytest

from test_event_handlers import _StubPlugin


@pytest.mark.parametrize("stale", [False, True])
def test_monitor_dispatch_result_preserves_only_current_node_resource(in_memory_cache, stale):
    """心跳只带当前节点的资源字段；request_id 不匹配的陈旧结果被整体丢弃。"""
    from backend.event_handlers import monitor_tick_handler, _persist_secret_redactions
    from backend.services import state_cache
    from backend.services.monitor import add_active_exec
    state_cache.configure_cache_namespace(in_memory_cache.namespace)
    plugin = _StubPlugin()
    handle = "resource-grpc-handle"
    _persist_secret_redactions(plugin, handle, ())
    state_cache.save_exec_state(handle, {
        "handle_id": handle, "node_uuid": "node-1", "process_id": "pid:123",
        "job_id": "job-resource", "started_at_ms": int(time.time()*1000)-1000,
        "last_known_state": "running", "actor_context": {"user_id": 1},
        "reliable_output": True,
    })
    add_active_exec(handle)
    outbound = {}

    def dispatch(_actor, node_uuid, action, payload):
        """断言探测动作的目标节点与载荷并记录本次请求标识。"""
        assert node_uuid == "node-1" and action == "plugin:training-runner-venv:probe"
        assert payload["pid"] == 123 and payload["job_id"] == "job-resource"
        outbound.update(payload)
        return {"request_id": "host-operation-1"}

    def completed(_actor, operation_id):
        """返回带外层伪造 CPU 值的探测结果，用于验证只取内层数据。"""
        assert operation_id == "host-operation-1"
        return {"status": "completed", "result": {
            "ok": True, "plugin_id": plugin.plugin_id, "action": "plugin:training-runner-venv:probe",
            "request_id": "stale-id" if stale else outbound["request_id"],
            "cpu_usage_pct": 99999,
            "result": {"ok": True, "status": "running", "pid": 123, "resource_scope": "cgroup",
                       "cpu_usage_pct": 82, "memory_used_bytes": 69529600,
                       "disk_write_bytes": 16777216, "network_rx_bytes": 3151776,
                       "network_tx_bytes": None},
        }}

    plugin.host_dispatch_node_action = dispatch
    plugin.host_get_node_operation_result = completed
    monitor_tick_handler(plugin, {})
    heartbeats = [data for name, data in plugin.published if name == "runner.exec.heartbeat"]
    if stale:
        assert not heartbeats
    else:
        assert len(heartbeats) == 1
        resource = heartbeats[0]["resource"]
        assert resource["source"] == "venv_cgroup"
        assert resource["cpu_usage_pct"] == 82
        assert resource["memory_used_bytes"] == 69529600
        assert resource["disk_write_bytes"] == 16777216
        assert resource["network_rx_bytes"] == 3151776
        assert resource["network_tx_bytes"] is None
