"""Venv Runner 进程资源用量透传与心跳测试。

覆盖 probe 回传的 CPU / 内存字段在 node_actions 层的白名单与数值校验，
以及 monitor 心跳带上 ``resource`` 载荷的行为。
"""
from __future__ import annotations

import pytest

from backend.node_actions import handle_state_changed
from backend.services import state_cache
from backend.services.monitor import (
    MonitorContext,
    MonitorDeps,
    STATE_COMPLETED,
    STATE_FAILED,
    STATE_KILLED,
    STATE_RUNNING,
    _extract_probe_resource,
    _parse_probe_state,
    poll_once,
)


class _Plugin:
    """记录 host_complete_node_operation 调用的最小替身。"""

    def __init__(self) -> None:
        """初始化空的 completion 调用记录列表。"""
        self.calls: list[tuple] = []

    def host_complete_node_operation(
        self,
        actor_context: dict,
        request_id: str,
        status: str,
        result: dict,
        error: str,
    ) -> dict[str, object]:
        """记录 completion。"""
        self.calls.append((actor_context, request_id, status, result, error))
        return {"updated": True, "status": status}


@pytest.fixture(autouse=True)
def isolated_cache():
    """隔离节点输出缓存命名空间。"""
    class _Namespace:
        """单命名空间内存视图，键字段排序后归一为可哈希标识。"""

        def __init__(self) -> None:
            """初始化空存储字典。"""
            self.data: dict[tuple, object] = {}

        def get(self, *, key, default=None):
            """按键读取值，缺失时返回默认值。"""
            return self.data.get(tuple(sorted(dict(key.fields).items())), default)

        def set(self, *, key, value, ttl_seconds):
            """写入值并忽略 TTL。"""
            self.data[tuple(sorted(dict(key.fields).items()))] = value

        def delete(self, *, key):
            """按键删除值，缺失时静默忽略。"""
            self.data.pop(tuple(sorted(dict(key.fields).items())), None)

        def add(self, *, key, value, ttl_seconds):
            """集合追加恒成功，用于活动执行注册。"""
            return True

    def factory(name: str):
        """为每个命名名称返回独立的内存命名空间。"""
        return _Namespace()

    state_cache.configure_cache_namespace(factory)
    try:
        yield
    finally:
        state_cache.reset_cache_namespace()


def _probe_payload(**extra) -> dict:
    """构造基础 probe 回传载荷并合并额外字段。"""
    payload = {
        "request_id": "request-1",
        "job_id": "job-1",
        "phase": "probe",
        "status": "running",
    }
    payload.update(extra)
    return payload


def test_state_changed_accepts_resource_fields() -> None:
    """probe 回传的资源字段必须被接受并写入结果。"""
    plugin = _Plugin()
    handle_state_changed(plugin, _probe_payload(
        cpu_usage_pct=42.5,
        memory_used_bytes=1_073_741_824,
        memory_limit_bytes=4_294_967_296,
    ))

    result = plugin.calls[0][3]
    assert result["cpu_usage_pct"] == 42.5
    assert result["memory_used_bytes"] == 1_073_741_824.0
    assert result["memory_limit_bytes"] == 4_294_967_296.0


def test_state_changed_normalizes_missing_resource_fields() -> None:
    """未携带资源字段时统一写 None，调用方可直接解析。"""
    plugin = _Plugin()
    handle_state_changed(plugin, _probe_payload())

    result = plugin.calls[0][3]
    assert result["cpu_usage_pct"] is None
    assert result["memory_used_bytes"] is None
    assert result["memory_limit_bytes"] is None


@pytest.mark.parametrize(
    "bad_value",
    ["not-a-number", True, float("nan"), float("inf"), "", {}, []],
)
def test_state_changed_rejects_non_finite_resource_values(bad_value) -> None:
    """非法资源值必须归一为 None，不得写入结果。"""
    plugin = _Plugin()
    handle_state_changed(plugin, _probe_payload(cpu_usage_pct=bad_value))

    assert plugin.calls[0][3]["cpu_usage_pct"] is None


def test_state_changed_rejects_unknown_field_still() -> None:
    """资源字段扩展不得放宽未知字段默认拒绝的策略。"""
    plugin = _Plugin()
    with pytest.raises(ValueError):
        handle_state_changed(plugin, _probe_payload(unexpected_resource=1))


def test_extract_probe_resource_returns_source_venv() -> None:
    """资源采样完整时整数值归一为浮点，并标记来源为 venv。"""
    resource = _extract_probe_resource({
        "cpu_usage_pct": 12.5,
        "memory_used_bytes": 1024,
        "memory_limit_bytes": 4096,
    })
    assert resource == {
        "cpu_usage_pct": 12.5,
        "memory_used_bytes": 1024.0,
        "memory_limit_bytes": 4096.0,
        "source": "venv",
    }


def test_extract_probe_resource_returns_none_without_data() -> None:
    """没有任何资源数据或全为 None 时返回 None，不产生空资源对象。"""
    assert _extract_probe_resource({}) is None
    assert _extract_probe_resource({"cpu_usage_pct": None, "memory_used_bytes": None}) is None


def test_extract_probe_resource_ignores_non_finite() -> None:
    """NaN 与无穷值不是有效采样，整体丢弃而不是部分上报。"""
    resource = _extract_probe_resource({
        "cpu_usage_pct": float("nan"),
        "memory_used_bytes": float("inf"),
    })
    assert resource is None


def test_extract_probe_resource_tolerates_partial_data() -> None:
    """只有内存没有 CPU 时仍应上报，二者不强制成对。"""
    resource = _extract_probe_resource({"memory_used_bytes": 2048})
    assert resource == {
        "cpu_usage_pct": None,
        "memory_used_bytes": 2048.0,
        "memory_limit_bytes": None,
        "source": "venv",
    }


def _deps(events: list) -> MonitorDeps:
    """构造带资源采样的监控依赖集合，事件写入传入列表。"""
    return MonitorDeps(
        venv_probe=lambda node, proc: {
            "status": "running",
            "cpu_usage_pct": 25.0,
            "memory_used_bytes": 5_000,
            "memory_limit_bytes": 10_000,
        },
        venv_logs=lambda *args: {"stdout": b"", "stderr": b""},
        publish_event=lambda name, data: events.append((name, data)),
        flush_stdout=lambda data: None,
        flush_stderr=lambda data: None,
        maybe_flush_buffers=lambda: [],
        save_state=lambda state, exit_code, finished_at: None,
        clock=lambda: 10_000.0,
    )


def test_heartbeat_carries_resource_payload() -> None:
    """运行中心跳必须带上进程资源用量。"""
    events: list = []
    ctx = MonitorContext(
        job_id="job-1",
        handle_id="handle-1",
        node_uuid="node-1",
        process_id="pid:123",
        started_at_ms=1_000_000,
        last_state=STATE_RUNNING,
    )
    outcome = poll_once(ctx, _deps(events), heartbeat_interval_seconds=0)

    assert outcome["heartbeat_emitted"] is True
    heartbeat = next(data for name, data in events if name == "runner.exec.heartbeat")
    assert heartbeat["resource"] == {
        "cpu_usage_pct": 25.0,
        "memory_used_bytes": 5_000.0,
        "memory_limit_bytes": 10_000.0,
        "source": "venv",
    }


def test_heartbeat_omits_resource_when_probe_lacks_fields() -> None:
    """节点不提供资源采样时，心跳退化为原载荷而不报错。"""
    events: list = []
    deps = MonitorDeps(
        venv_probe=lambda node, proc: {"status": "running"},
        venv_logs=lambda *args: {"stdout": b"", "stderr": b""},
        publish_event=lambda name, data: events.append((name, data)),
        flush_stdout=lambda data: None,
        flush_stderr=lambda data: None,
        maybe_flush_buffers=lambda: [],
        save_state=lambda state, exit_code, finished_at: None,
        clock=lambda: 10_000.0,
    )
    ctx = MonitorContext(
        job_id="job-1",
        handle_id="handle-1",
        node_uuid="node-1",
        process_id="pid:123",
        started_at_ms=1_000_000,
        last_state=STATE_RUNNING,
    )
    outcome = poll_once(ctx, deps, heartbeat_interval_seconds=0)

    assert outcome["heartbeat_emitted"] is True
    heartbeat = next(data for name, data in events if name == "runner.exec.heartbeat")
    assert "resource" not in heartbeat
    assert set(heartbeat) == {"handle_id", "job_id", "ts"}
    assert heartbeat["handle_id"] == "handle-1" and heartbeat["job_id"] == "job-1"
    assert type(heartbeat["ts"]) is int and heartbeat["ts"] > 0


def test_terminal_state_clears_resource() -> None:
    """终态不再携带资源用量，避免把过期采样当成运行数据。"""
    events: list = []
    saved: list[tuple[str, int | None, int | None]] = []
    deps = MonitorDeps(
        venv_probe=lambda node, proc: {"status": "completed", "exit_code": 0, "finished_at": 9_999},
        venv_logs=lambda *args: {"stdout": b"", "stderr": b""},
        publish_event=lambda name, data: events.append((name, data)),
        flush_stdout=lambda data: None,
        flush_stderr=lambda data: None,
        maybe_flush_buffers=lambda: [],
        save_state=lambda state, exit_code, finished_at: saved.append((state, exit_code, finished_at)),
        clock=lambda: 10_000.0,
    )
    ctx = MonitorContext(
        job_id="job-1",
        handle_id="handle-1",
        node_uuid="node-1",
        process_id="pid:123",
        started_at_ms=1_000_000,
        last_state=STATE_RUNNING,
        last_resource={"cpu_usage_pct": 99.0, "source": "venv"},
    )
    poll_once(ctx, deps, heartbeat_interval_seconds=0)

    assert ctx.last_resource is None
    terminal_event = next(data for name, data in events if name == "runner.exec.state_changed")
    assert terminal_event["finished_at"] == 9_999
    assert saved == [("completed", 0, 9_999)]


def test_probe_state_unwraps_action_result_envelope() -> None:
    """节点统一动作信封中的 result 必须被解包，否则终态永远无法识别。"""
    state, exit_code = _parse_probe_state({
        "action": "plugin:training-runner-venv:probe",
        "ok": True,
        "result": {"ok": True, "status": "completed", "exit_code": 0},
    })
    assert state == STATE_COMPLETED
    assert exit_code == 0


def test_probe_state_negative_exit_code_is_killed() -> None:
    """E62：节点按 Python 惯例上报负数退出码（returncode = -信号号）。

    被信号杀死属「终止」而非「运行失败」，必须归为 KILLED，使 Core 终态映射
    （killed→cancelled）在事件链第 1 步原子落 cancelled，避免取消任务中途
    短暂显示 failed 且无原因。
    """
    # SIGTERM（-15）：取消场景，必须归为 killed 而非 failed。
    assert _parse_probe_state({"status": "exited", "exit_code": -15}) == (STATE_KILLED, -15)
    # SIGKILL（-9）：同样是被信号杀死。
    assert _parse_probe_state({"status": "exited", "exit_code": -9}) == (STATE_KILLED, -9)
    # 兼容正数 wait-status 形式（143 = 128+15）。
    assert _parse_probe_state({"status": "exited", "exit_code": 143}) == (STATE_KILLED, 143)
    assert _parse_probe_state({"status": "exited", "exit_code": 137}) == (STATE_KILLED, 137)


def test_probe_state_real_failure_stays_failed() -> None:
    """回归守卫：非零非信号退出码（如 1/2）仍是真正的运行失败，不得误判为 killed。"""
    assert _parse_probe_state({"status": "exited", "exit_code": 1}) == (STATE_FAILED, 1)
    assert _parse_probe_state({"status": "exited", "exit_code": 2}) == (STATE_FAILED, 2)
    # 退出码 0 仍是成功。
    assert _parse_probe_state({"status": "exited", "exit_code": 0}) == (STATE_COMPLETED, 0)


def test_probe_state_lost_process_reports_infrastructure_failure() -> None:
    """E147：节点重启后进程丢失必须失败结算，不得按 completed exit 0 假成功。"""
    assert _parse_probe_state({"status": "lost"}) == (STATE_FAILED, None)

    events: list[tuple[str, dict]] = []
    saved: list[tuple[str, int | None, int | None]] = []
    deps = MonitorDeps(
        venv_probe=lambda node, proc: {"status": "lost", "exit_code": None},
        venv_logs=lambda *args: {"stdout": b"", "stderr": b""},
        publish_event=lambda name, data: events.append((name, data)),
        flush_stdout=lambda data: None,
        flush_stderr=lambda data: None,
        maybe_flush_buffers=lambda: [],
        save_state=lambda state, exit_code, finished_at: saved.append((state, exit_code, finished_at)),
        clock=lambda: 10_000.0,
    )
    ctx = MonitorContext(
        job_id="job-lost",
        handle_id="handle-lost",
        node_uuid="node-1",
        process_id="pid:123",
        started_at_ms=1_000_000,
        last_state=STATE_RUNNING,
    )
    poll_once(ctx, deps, heartbeat_interval_seconds=0)

    terminal_event = next(data for name, data in events if name == "runner.exec.state_changed")
    assert terminal_event["state"] == STATE_FAILED
    assert terminal_event["failure_type"] == "infrastructure"
    assert "丢失" in terminal_event["failure_reason"]
    assert terminal_event["exit_code"] is None
    assert saved[0][0] == STATE_FAILED


def test_cgroup_resource_heartbeat_keeps_io_and_missing_network_distinct():
    """cgroup 采样保留磁盘 IO，缺失的网络方向仍为 None 而非 0。"""
    from backend.services.monitor import _extract_probe_resource
    sample = {"resource_scope": "cgroup", "cpu_usage_pct": 250.0, "memory_used_bytes": 4096,
              "disk_read_bytes": 0, "disk_write_bytes": 16384, "network_rx_bytes": None, "network_tx_bytes": 2048}
    result = _extract_probe_resource(sample)
    assert result["source"] == "venv_cgroup"
    assert result["disk_read_bytes"] == 0 and result["disk_write_bytes"] == 16384
    assert result["network_rx_bytes"] is None and result["network_tx_bytes"] == 2048

def test_actual_grpc_envelope_resources_in_heartbeat_and_stale_probe_rejected():
    """真实动作信封只取内层 result 的资源，陈旧或错绑定的信封被拒绝。"""
    from backend.services.monitor import validate_resource_probe_envelope
    events = []
    envelope = {"ok": True, "plugin_id": "training-runner-venv",
                "action": "plugin:training-runner-venv:probe", "request_id": "fresh",
                "cpu_usage_pct": 99999, "network_rx_bytes": 99999,
                "result": {"ok": True, "status": "running", "pid": 123, "resource_scope": "cgroup",
                           "cpu_usage_pct": 82, "memory_used_bytes": 69529600, "disk_write_bytes": 16777216,
                           "network_rx_bytes": 3151776, "network_tx_bytes": None}}
    def validate(value, strict=True):
        """按插件、动作、请求标识与进程号校验信封证明。"""
        return validate_resource_probe_envelope(value, plugin_id="training-runner-venv",
            action="plugin:training-runner-venv:probe", request_id="fresh", pid=123, require_proof=strict)
    ctx = MonitorContext(job_id="job-1",handle_id="handle-1",node_uuid="node-1",
                         process_id="pid:123",started_at_ms=1000000,last_state=STATE_RUNNING)
    deps = _deps(events)
    deps.venv_probe = lambda *_: validate(envelope)
    outcome = poll_once(ctx, deps, heartbeat_interval_seconds=0)
    assert outcome["heartbeat_emitted"]
    heartbeat = next(data for name,data in events if name=="runner.exec.heartbeat")
    assert heartbeat["resource"]["source"] == "venv_cgroup"
    assert heartbeat["resource"]["cpu_usage_pct"] == 82
    assert heartbeat["resource"]["disk_write_bytes"] == 16777216
    assert heartbeat["resource"]["network_rx_bytes"] == 3151776
    assert heartbeat["resource"]["network_tx_bytes"] is None
    for stale in ({**envelope,"request_id":"old"},{**envelope,"plugin_id":"training-runner-docker"},
                  {**envelope,"result":{**envelope["result"],"pid":124}}):
        with pytest.raises(RuntimeError,match="probe proof invalid"):
            validate(stale)
        sanitized = validate(stale, strict=False)
        assert _extract_probe_resource(sanitized) is None
    assert _extract_probe_resource(validate({"status":"running","cpu_usage_pct":900},strict=False)) is None
