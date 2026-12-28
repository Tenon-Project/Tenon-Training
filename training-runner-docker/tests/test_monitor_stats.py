"""Docker runner 容器资源快照与心跳载荷测试。"""
from __future__ import annotations

import pytest

from backend.services.monitor import (
    STATE_RUNNING,
    MonitorContext,
    MonitorDeps,
    _cpu_usage_percent,
    _sample_container_resource,
    poll_once,
)


def _stats(total_usage, pre_total_usage, system_usage, pre_system_usage,
           online_cpus=4, usage=1_000, limit=2_000, cache=200):
    """构造一份 docker stats 快照（字段与 Docker Engine 一致）。"""
    return {
        "cpu_stats": {
            "cpu_usage": {"total_usage": total_usage},
            "system_cpu_usage": system_usage,
            "online_cpus": online_cpus,
        },
        "precpu_stats": {
            "cpu_usage": {"total_usage": pre_total_usage},
            "system_cpu_usage": pre_system_usage,
        },
        "memory_stats": {
            "usage": usage,
            "limit": limit,
            "stats": {"cache": cache},
        },
    }


def _deps(stats_fn, events):
    """构造注入了 docker_stats 的监控依赖集合。

    Args:
        stats_fn: docker stats 采集函数。
        events: 收集发布事件的列表。

    Returns:
        MonitorDeps: 时钟固定在 1000.0 的监控依赖。
    """
    return MonitorDeps(
        docker_inspect=lambda node, cid: {"State": {"Status": "running"}},
        docker_logs=lambda *args: {"stdout": b"", "stderr": b""},
        docker_stats=stats_fn,
        publish_event=lambda name, data: events.append((name, data)),
        flush_stdout=lambda data: None,
        flush_stderr=lambda data: None,
        maybe_flush_buffers=lambda: [],
        save_state=lambda state: None,
        clock=lambda: 1000.0,
    )


def _ctx():
    """构造一个处于 RUNNING 态的监控上下文。"""
    return MonitorContext(
        job_id="job-1",
        handle_id="h-1",
        node_uuid="node-1",
        container_id="c-abc",
        started_at_ms=1_700_000_000_000,
        last_state=STATE_RUNNING,
    )


def test_cpu_usage_percent_matches_docker_formula():
    """CPU 使用率按 Docker 官方公式计算。"""
    stats = _stats(2_000_000_000, 1_000_000_000, 20_000_000_000, 10_000_000_000, online_cpus=4)
    # (2e9-1e9)/(2e10-1e10) * 4 * 100 = 40%
    assert _cpu_usage_percent(stats) == pytest.approx(40.0)


def test_cpu_usage_percent_falls_back_to_percpu_count():
    """缺少 online_cpus 时回退用 percpu_usage 长度推算核数。"""
    stats = _stats(2_000_000_000, 1_000_000_000, 20_000_000_000, 10_000_000_000)
    stats["cpu_stats"].pop("online_cpus")
    stats["cpu_stats"]["cpu_usage"]["percpu_usage"] = [1, 2]
    # 无 online_cpus 时用 percpu_usage 长度（2）作为核数。
    assert _cpu_usage_percent(stats) == pytest.approx(20.0)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda s: s.pop("cpu_stats"),
        lambda s: s.pop("precpu_stats"),
        lambda s: s["cpu_stats"].pop("system_cpu_usage"),
        lambda s: s["cpu_stats"].__setitem__("system_cpu_usage", 10_000_000_000),  # 差值为 0
        lambda s: s["precpu_stats"].__setitem__("system_cpu_usage", 30_000_000_000),  # 差值为负
    ],
)
def test_cpu_usage_percent_returns_none_for_invalid(mutate):
    """stats 缺失或系统 CPU 差值非正时返回 None。"""
    stats = _stats(2_000_000_000, 1_000_000_000, 20_000_000_000, 10_000_000_000)
    mutate(stats)
    assert _cpu_usage_percent(stats) is None


def test_sample_container_resource_normalizes_memory_cache():
    """内存使用量扣除 page cache，上限取容器配置值。"""
    stats = _stats(2_000_000_000, 1_000_000_000, 20_000_000_000, 10_000_000_000,
                   usage=1_000, limit=2_000, cache=200)
    resource = _sample_container_resource(_ctx(), _deps(lambda n, c: stats, []), {"HostConfig": {"Memory": 2000}})

    assert resource["source"] == "docker"
    assert resource["cpu_usage_pct"] == pytest.approx(40.0)
    assert resource["memory_used_bytes"] == 800.0
    assert resource["memory_limit_bytes"] == 2_000.0


def test_sample_container_resource_without_cache_uses_raw_usage():
    """stats 中没有 cache 字段时直接使用原始 usage。"""
    stats = _stats(2_000_000_000, 1_000_000_000, 20_000_000_000, 10_000_000_000,
                   usage=1_000, limit=2_000)
    stats["memory_stats"].pop("stats")
    resource = _sample_container_resource(_ctx(), _deps(lambda n, c: stats, []))

    assert resource["memory_used_bytes"] == 1_000.0


def test_sample_container_resource_ignores_zero_limit():
    """容器未设内存上限（0）时上限字段为 None。"""
    stats = _stats(2_000_000_000, 1_000_000_000, 20_000_000_000, 10_000_000_000,
                   limit=0)
    resource = _sample_container_resource(_ctx(), _deps(lambda n, c: stats, []))

    assert resource["memory_limit_bytes"] is None


def test_sample_container_resource_returns_none_on_stats_failure():
    """stats 采集抛异常时返回 None，不阻断监控轮询。"""
    def boom(node, cid):
        """模拟节点离线导致 stats 采集失败。"""
        raise RuntimeError("node offline")

    assert _sample_container_resource(_ctx(), _deps(boom, [])) is None


def test_sample_container_resource_returns_none_for_empty_stats():
    """stats 返回空字典时视为采集失败。"""
    assert _sample_container_resource(_ctx(), _deps(lambda n, c: {}, [])) is None


def test_sample_container_resource_without_stats_dep():
    """未注入 docker_stats 依赖时直接返回 None。"""
    deps = _deps_without_stats()
    assert _sample_container_resource(_ctx(), deps) is None


def _deps_without_stats() -> MonitorDeps:
    """构造未注入 docker_stats 的依赖集合。"""
    return MonitorDeps(
        docker_inspect=lambda node, cid: {},
        docker_logs=lambda *args: {},
        publish_event=lambda name, data: None,
        flush_stdout=lambda data: None,
        flush_stderr=lambda data: None,
        maybe_flush_buffers=lambda: [],
        save_state=lambda state: None,
    )


def test_heartbeat_includes_resource_payload():
    """心跳事件携带 docker 来源的资源快照。"""
    events: list = []
    stats = _stats(2_000_000_000, 1_000_000_000, 20_000_000_000, 10_000_000_000)
    ctx = _ctx()
    ctx.last_heartbeat_ts = 0.0
    outcome = poll_once(ctx, _deps(lambda n, c: stats, events), heartbeat_interval_seconds=0)

    assert outcome["heartbeat_emitted"] is True
    heartbeat = next(data for name, data in events if name == "runner.exec.heartbeat")
    assert heartbeat["resource"]["source"] == "docker"
    assert heartbeat["resource"]["cpu_usage_pct"] == pytest.approx(40.0)


def test_stats_called_once_per_heartbeat_not_every_tick():
    """stats 只在心跳点调用，避免每次 tick 都打一次节点。"""
    calls: list = []

    def stats_fn(node, cid):
        """记录调用并返回一组合法的 CPU 与内存计数。"""
        calls.append((node, cid))
        return _stats(2_000_000_000, 1_000_000_000, 20_000_000_000, 10_000_000_000)

    events: list = []
    ctx = _ctx()
    ctx.last_heartbeat_ts = 1000.0  # 时钟停在 1000，尚未到心跳点
    poll_once(ctx, _deps(stats_fn, events), heartbeat_interval_seconds=30)

    assert calls == []
    assert not any(name == "runner.exec.heartbeat" for name, _ in events)


def test_stats_failure_does_not_block_heartbeat():
    """stats 失败时心跳仍必须发出，只是不带 resource。"""
    def boom(node, cid):
        """模拟 stats 采集不可用。"""
        raise RuntimeError("stats unavailable")

    events: list = []
    ctx = _ctx()
    ctx.last_heartbeat_ts = 0.0
    outcome = poll_once(ctx, _deps(boom, events), heartbeat_interval_seconds=0)

    assert outcome["heartbeat_emitted"] is True
    heartbeat = next(data for name, data in events if name == "runner.exec.heartbeat")
    assert "resource" not in heartbeat
    assert set(heartbeat) == {"handle_id", "job_id", "runner_kind", "started_at", "ts"}
    assert heartbeat["runner_kind"] == "docker"
    assert heartbeat["started_at"] == 1_700_000_000


def test_stats_not_sampled_for_non_running_state():
    """非 RUNNING 容器不采集资源。"""
    calls: list = []

    def stats_fn(node, cid):
        """记录调用并返回空统计，用于确认非运行态不采集。"""
        calls.append((node, cid))
        return {}

    events: list = []
    deps = MonitorDeps(
        docker_inspect=lambda node, cid: {"State": {"Status": "exited", "ExitCode": 0}},
        docker_logs=lambda *args: {"stdout": b"", "stderr": b"", "has_more": False},
        docker_stats=stats_fn,
        publish_event=lambda name, data: events.append((name, data)),
        flush_stdout=lambda data: None,
        flush_stderr=lambda data: None,
        maybe_flush_buffers=lambda: [],
        flush_terminal_buffers=lambda: [],
        save_state=lambda state: None,
        clock=lambda: 1000.0,
    )
    ctx = _ctx()
    ctx.last_heartbeat_ts = 0.0
    poll_once(ctx, deps, heartbeat_interval_seconds=0)

    assert calls == []

def test_container_io_and_network_only_for_owned_network_namespace():
    """磁盘 IO 始终上报，网络统计仅在容器自有网络命名空间时上报。"""
    stats = _stats(2_000_000_000, 1_000_000_000, 20_000_000_000, 10_000_000_000, usage=1000, limit=2000)
    stats["blkio_stats"] = {"io_service_bytes_recursive": [
        {"op": "Read", "value": 4096}, {"op": "Write", "value": 8192}, {"op": "Total", "value": 12288}]}
    stats["networks"] = {"eth0": {"rx_bytes": 120, "tx_bytes": 99}}
    deps = _deps(lambda n, c: stats, [])
    for mode in ("host", "container:other", ""):
        result = _sample_container_resource(_ctx(), deps, {"HostConfig": {"NetworkMode": mode}})
        assert "network_rx_bytes" not in result
        assert result["disk_read_bytes"] == 4096 and result["disk_write_bytes"] == 8192
    result = _sample_container_resource(_ctx(), deps, {"HostConfig": {"NetworkMode": "bridge"}})
    assert result["network_rx_bytes"] == 120 and result["network_tx_bytes"] == 99


def test_memory_total_only_when_container_has_an_explicit_limit():
    """仅当容器显式设置内存上限时才上报上限，且以生效的 cgroup 限制为准。"""
    stats = _stats(2_000_000_000, 1_000_000_000, 20_000_000_000, 10_000_000_000, usage=1000, limit=8000)
    deps = _deps(lambda n, c: stats, [])
    for inspect in ({}, {"HostConfig": {"Memory": 0}}, {"HostConfig": {"Memory": None}}):
        result = _sample_container_resource(_ctx(), deps, inspect)
        assert result["memory_used_bytes"] == 800
        assert result["memory_limit_bytes"] is None
    result = _sample_container_resource(_ctx(), deps, {"HostConfig": {"Memory": 4000}})
    assert result["memory_used_bytes"] == 800 and result["memory_limit_bytes"] == 4000
    # 生效的 cgroup 上限可能小于配置的上限
    stats["memory_stats"]["limit"] = 3000
    result = _sample_container_resource(_ctx(), deps, {"HostConfig": {"Memory": 4000}})
    assert result["memory_limit_bytes"] == 3000
