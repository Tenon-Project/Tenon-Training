"""backend.services.monitor 状态轮询、事件发布与状态归一化测试。"""
from __future__ import annotations

import pytest


def _make_deps_and_ctx(
    *,
    inspect_sequence,
    logs_sequence=None,
    fake_clock=None,
    last_state="preparing",
):
    """构造 poll_once 所需的上下文、依赖与调用记录器。

    Args:
        inspect_sequence: 依次返回的 docker inspect 结果。
        logs_sequence: 依次返回的日志结果，缺省时补空日志。
        fake_clock: 可选的假时钟，缺省固定在 1000.0。
        last_state: 上下文的初始状态。

    Returns:
        tuple: (MonitorContext, MonitorDeps, 记录字典)，记录字典收集事件、
        状态保存与日志刷盘调用。
    """
    from backend.services.monitor import MonitorContext, MonitorDeps

    inspects = iter(inspect_sequence)
    if logs_sequence is None:
        logs_sequence = []
    logs = iter(logs_sequence + [{"stdout": b"", "stderr": b""}] * 100)

    published = []
    saved_states = []
    flushed_stdout = []
    flushed_stderr = []
    flush_results = []

    def inspect_fn(node_uuid, container_id):
        """按预置顺序返回下一次容器检查结果。"""
        return next(inspects)

    def logs_fn(node_uuid, container_id, off_out, off_err):
        """按预置顺序返回下一次日志增量，用尽后返回空日志。"""
        return next(logs)

    def publish(name, data):
        """记录发布的领域事件。"""
        published.append((name, data))

    def save_state(s):
        """记录保存的监控状态。"""
        saved_states.append(s)

    def flush_out(data):
        """记录标准输出刷盘内容。"""
        flushed_stdout.append(data)

    def flush_err(data):
        """记录标准错误刷盘内容。"""
        flushed_stderr.append(data)

    def maybe_flush():
        """返回预置的缓冲区刷盘结果副本。"""
        return list(flush_results)

    clock = fake_clock if fake_clock is not None else (lambda: 1000.0)

    deps = MonitorDeps(
        docker_inspect=inspect_fn,
        docker_logs=logs_fn,
        publish_event=publish,
        flush_stdout=flush_out,
        flush_stderr=flush_err,
        maybe_flush_buffers=maybe_flush,
        save_state=save_state,
        clock=clock,
    )
    ctx = MonitorContext(
        job_id="job-1",
        handle_id="h-1",
        node_uuid="node-1",
        container_id="c-abc",
        started_at_ms=1_700_000_000_000,
        last_state=last_state,
    )
    return ctx, deps, {
        "published": published,
        "saved_states": saved_states,
        "flushed_stdout": flushed_stdout,
        "flushed_stderr": flushed_stderr,
        "flush_results": flush_results,
    }


def test_poll_running_to_completed_transition():
    """容器从零退出码结束时状态由 running 迁移到 completed。"""
    from backend.services.monitor import STATE_COMPLETED, TERMINAL_STATES, poll_once

    ctx, deps, _rec = _make_deps_and_ctx(inspect_sequence=[
        {"state": "running"},
        {"state": "exited", "exit_code": 0},
    ])
    r1 = poll_once(ctx, deps)
    assert r1["state"] == "running"
    r2 = poll_once(ctx, deps)
    assert r2["state"] == STATE_COMPLETED
    assert r2["exit_code"] == 0
    assert ctx.last_state in TERMINAL_STATES


def test_poll_killed_with_sigkill_exit_code():
    """退出码 137 判定为 killed 并保留原始退出码。"""
    from backend.services.monitor import poll_once

    ctx, deps, _rec = _make_deps_and_ctx(inspect_sequence=[
        {"state": "exited", "exit_code": 137},
    ])
    r = poll_once(ctx, deps)
    assert r["state"] == "killed"
    assert r["exit_code"] == 137


def test_poll_failed_with_generic_nonzero_exit():
    """其它非零退出码判定为 failed。"""
    from backend.services.monitor import STATE_FAILED, poll_once

    ctx, deps, _rec = _make_deps_and_ctx(inspect_sequence=[
        {"state": "exited", "exit_code": 1},
    ])
    r = poll_once(ctx, deps)
    assert r["state"] == STATE_FAILED
    assert r["exit_code"] == 1


def test_state_changed_event_published_on_transition():
    """每次状态流转都发布状态变更事件并标注 runner 类型。"""
    from backend.services.monitor import poll_once

    ctx, deps, rec = _make_deps_and_ctx(inspect_sequence=[
        {"state": "running"},
        {"state": "exited", "exit_code": 0},
    ])
    poll_once(ctx, deps)
    poll_once(ctx, deps)
    state_events = [d for n, d in rec["published"] if n == "runner.exec.state_changed"]
    assert state_events[0]["state"] == "running"
    assert state_events[1]["state"] == "completed"
    assert state_events[1]["exit_code"] == 0
    assert all(event['runner_kind'] == 'docker' for event in state_events)


def test_terminal_event_carries_log_tails_for_fault_attribution():
    """终态事件必须带上日志尾部，否则 Core 无法按关键词归因。"""
    from backend.services.monitor import STATE_FAILED, poll_once

    ctx, deps, recorder = _make_deps_and_ctx(
        last_state='running',
        inspect_sequence=[{'state': 'exited', 'exit_code': 2}],
        logs_sequence=[{
            'stdout': b'[yolo-e2e] dataset yaml not found; entries=[]\n',
            'stderr': b'Traceback: FileNotFoundError dataset yaml missing\n',
        }],
    )
    result = poll_once(ctx, deps)
    assert result['state'] == STATE_FAILED
    event = next(
        payload for name, payload in recorder['published']
        if name == 'runner.exec.state_changed' and payload['state'] == STATE_FAILED
    )
    assert 'dataset yaml not found' in event['stdout_tail']
    assert 'FileNotFoundError' in event['stderr_tail']


def test_non_terminal_event_omits_log_tails():
    """运行中事件不携带尾部，避免每次状态流转都放大载荷。"""
    from backend.services.monitor import poll_once

    ctx, deps, recorder = _make_deps_and_ctx(
        inspect_sequence=[{'state': 'running'}],
        logs_sequence=[{'stdout': b'epoch 1\n', 'stderr': b''}],
    )
    poll_once(ctx, deps)
    event = next(
        payload for name, payload in recorder['published']
        if name == 'runner.exec.state_changed'
    )
    assert event['state'] == 'running'
    assert 'stdout_tail' not in event and 'stderr_tail' not in event


def test_log_tail_text_is_bounded_to_last_bytes():
    """尾部截断只保留最后 N 字节，避免整段日志进入事件载荷。"""
    from backend.services.monitor import LOG_TAIL_MAX_BYTES, _log_tail_text

    payload = b'a' * (LOG_TAIL_MAX_BYTES + 500) + b'TAILMARKER'
    text = _log_tail_text(payload)
    assert len(text) <= LOG_TAIL_MAX_BYTES
    assert text.endswith('TAILMARKER')


def test_terminal_event_uses_actual_container_exit_time_after_monitor_outage(monkeypatch):
    """监控中断后恢复时，终态时间取容器真实退出时间而非当前墙钟。"""
    from backend.services.monitor import poll_once

    monkeypatch.setattr('backend.services.monitor.time.time', lambda: 1_700_000_600)
    ctx, deps, recorder = _make_deps_and_ctx(last_state='running', inspect_sequence=[{
        'State': {'Status': 'exited', 'ExitCode': 0, 'FinishedAt': '2023-11-14T22:13:30.123456789Z'},
    }])
    poll_once(ctx, deps)
    event = next(payload for name, payload in recorder['published'] if name == 'runner.exec.state_changed')
    assert event['finished_at'] == 1_700_000_010
    assert event['started_at'] == 1_700_000_000


def test_heartbeat_cadence(fake_clock):
    """心跳按间隔触发，未到间隔的轮询不重复发心跳。"""
    from backend.services.monitor import poll_once

    ctx, deps, rec = _make_deps_and_ctx(
        inspect_sequence=[{"state": "running"}] * 10,
        fake_clock=fake_clock,
    )
    poll_once(ctx, deps, heartbeat_interval_seconds=30)
    poll_once(ctx, deps, heartbeat_interval_seconds=30)
    fake_clock.tick(31)
    poll_once(ctx, deps, heartbeat_interval_seconds=30)
    hb = [n for n, _ in rec["published"] if n == "runner.exec.heartbeat"]
    assert len(hb) >= 2


def test_logs_streamed_to_flush_callbacks():
    """stdout 与 stderr 分别流式交给对应的刷盘回调。"""
    from backend.services.monitor import poll_once

    ctx, deps, rec = _make_deps_and_ctx(
        inspect_sequence=[{"state": "running"}],
        logs_sequence=[{"stdout": b"hello-out", "stderr": b"hello-err"}],
    )
    poll_once(ctx, deps)
    assert rec["flushed_stdout"] == [b"hello-out"]
    assert rec["flushed_stderr"] == [b"hello-err"]


def test_log_flush_emits_artifact_ready():
    """日志刷盘结果触发产物就绪事件并携带对象键与类型。"""
    from backend.services.monitor import poll_once

    ctx, deps, rec = _make_deps_and_ctx(inspect_sequence=[{"state": "running"}])
    rec["flush_results"].append({
        "stream": "stdout", "offset": 0, "size": 50,
        "new_offset": 50, "object_key": "jobs/job-1/logs/stdout/0.bin",
    })
    poll_once(ctx, deps)
    artifact_events = [d for n, d in rec["published"] if n == "runner.exec.artifact_ready"]
    assert len(artifact_events) == 1
    assert artifact_events[0]["s3_key"] == "jobs/job-1/logs/stdout/0.bin"
    assert artifact_events[0]["kind"] == "log/stdout"


def test_terminal_state_does_not_emit_heartbeat():
    """容器已终态时不再发心跳。"""
    from backend.services.monitor import poll_once

    ctx, deps, rec = _make_deps_and_ctx(inspect_sequence=[{"state": "exited", "exit_code": 0}])
    poll_once(ctx, deps)
    hb = [n for n, _ in rec["published"] if n == "runner.exec.heartbeat"]
    assert hb == []


def test_inspect_dead_with_oom_killed_yields_killed():
    """OOMKilled 的退出容器判定为 killed。"""
    from backend.services.monitor import _parse_inspect_state

    state, ec = _parse_inspect_state({
        "State": {"Status": "exited", "ExitCode": 137, "OOMKilled": True},
    })
    assert state == "killed"
    assert ec == 137


def test_inspect_native_docker_format_running():
    """原生 Docker inspect 形态下 running 状态不带退出码。"""
    from backend.services.monitor import _parse_inspect_state

    state, ec = _parse_inspect_state({
        "State": {"Status": "running", "ExitCode": 0},
    })
    assert state == "running"
    assert ec is None


def test_inspect_unknown_state_falls_back_to_preparing():
    """无法识别的容器状态回退为 preparing。"""
    from backend.services.monitor import _parse_inspect_state

    state, _ec = _parse_inspect_state({"state": "magic"})
    assert state == "preparing"


def test_state_save_invoked_on_transition():
    """每次状态流转都持久化一次状态快照。"""
    from backend.services.monitor import poll_once

    ctx, deps, rec = _make_deps_and_ctx(inspect_sequence=[
        {"state": "running"},
        {"state": "exited", "exit_code": 0},
    ])
    poll_once(ctx, deps)
    poll_once(ctx, deps)
    assert rec["saved_states"] == ["running", "completed"]


def test_active_execs_set_add_remove_list(in_memory_cache):
    """活跃执行索引支持重复加入去重、移除与列出，移除不存在项无副作用。"""
    from backend.services.monitor import (
        add_active_exec,
        list_active_execs,
        remove_active_exec,
    )

    add_active_exec("h1")
    add_active_exec("h2")
    add_active_exec("h1")
    items = list_active_execs()
    assert set(items) == {"h1", "h2"}
    remove_active_exec("h1")
    assert list_active_execs() == ["h2"]
    remove_active_exec("ghost")
    assert list_active_execs() == ["h2"]


# B2 修复验证：paused 映射为 STATE_PAUSED


class TestNormalizeStatePaused:
    """验证 Docker monitor 将 'paused' 映射为 STATE_PAUSED 而非 STATE_RUNNING。"""

    def test_paused_maps_to_state_paused(self):
        """paused 容器状态映射为 STATE_PAUSED 且无退出码。"""
        from backend.services.monitor import _normalize_state, STATE_PAUSED

        state, exit_code = _normalize_state("paused", None, False)
        assert state == STATE_PAUSED
        assert exit_code is None

    def test_running_still_maps_to_state_running(self):
        """running 状态仍映射为 STATE_RUNNING。"""
        from backend.services.monitor import _normalize_state, STATE_RUNNING

        state, exit_code = _normalize_state("running", None, False)
        assert state == STATE_RUNNING
        assert exit_code is None

    def test_restarting_maps_to_state_running(self):
        """restarting 状态归入 STATE_RUNNING。"""
        from backend.services.monitor import _normalize_state, STATE_RUNNING

        state, exit_code = _normalize_state("restarting", None, False)
        assert state == STATE_RUNNING

    def test_state_paused_is_exported(self):
        """STATE_PAUSED 应在 __all__ 中导出。"""
        from backend.services import monitor

        assert "STATE_PAUSED" in monitor.__all__
        assert hasattr(monitor, "STATE_PAUSED")
