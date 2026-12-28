"""终态日志与状态事件投递的失败恢复边界。"""
import time


def test_timeout_waits_for_confirmed_exit_and_retries_kill(monkeypatch):
    """超时后按 TERM/KILL/KILL 顺序重试终止，直到确认容器退出才提交终态。"""
    from backend.services import monitor

    signals, events = [], []
    ctx = MonitorContext(job_id="job", handle_id="h", node_uuid="node",
        container_id="123", started_at_ms=1000, last_state="running", timeout_seconds=60)
    probe = {"State": {"Status": "running"}}
    deps = MonitorDeps(
        docker_inspect=lambda *_: probe, docker_logs=lambda *_: {},
        publish_event=lambda name, data: events.append((name, data)),
        flush_stdout=lambda _: None, flush_stderr=lambda _: None, maybe_flush_buffers=lambda: [],
        save_state=lambda *_: None, request_termination=signals.append,
    )
    for now in (61, 62, 91, 211):
        monkeypatch.setattr(monitor.time, "time", lambda: now)
        assert not poll_once(ctx, deps)["terminal_committed"]
    assert signals == ["TERM", "KILL", "KILL"]
    probe.update({"State": {"Status": "exited", "ExitCode": 137}})
    assert poll_once(ctx, deps)["terminal_committed"]
    assert ctx.last_state == "failed"
    assert next(data for name, data in events if name == "runner.exec.state_changed")["failure_type"] == "timeout"
from backend.services.monitor import TERMINAL_LOG_GRACE_SECONDS, MonitorContext, MonitorDeps, poll_once


def test_large_log_chunks_fit_sdk_and_preserve_utf8_offsets():
    """大段多字节日志分块后仍满足 SDK 载荷上限，且偏移连续可完整还原。"""
    import base64
    from backend.services.log_buffer import LogBuffer
    from src.plugin_sdk.validation import validate_payload_size

    original = ("训练日志🌍" * 6000).encode()
    for limit in (7, 65536):
        received = bytearray()

        def store(stream, offset, data):
            """校验分块偏移、字节上限、UTF-8 完整性与 SDK 载荷上限后累加。"""
            assert offset == len(received)
            assert len(data) <= limit
            data.decode()
            assert not validate_payload_size(("a" * 36,), {
                "stream": stream, "offset": offset, "exec_handle_id": "b" * 36,
                "data_base64": base64.b64encode(data).decode(),
            })
            received.extend(data)
            return "key"

        buffer = LogBuffer("job", "stdout", store, flush_bytes_threshold=limit)
        buffer.append(original)
        buffer.close()
        assert received == original


def _failed_beyond_grace() -> int:
    """返回早于宽限窗口的失败起点（墙钟毫秒）。"""
    return int(time.time() * 1000) - TERMINAL_LOG_GRACE_SECONDS * 1000 - 1


def test_terminal_log_failure_keeps_execution_active_until_flush_recovers():
    """终态日志刷盘失败时任务保持运行态，存储恢复后才结算并清零失败起点。"""
    events, saved, data = [], [], []
    failing = [True]

    def flush():
        """故障开关打开时抛连接错误，恢复后返回空刷盘结果。"""
        if failing[0]:
            raise ConnectionError("temporary log storage outage")
        return []

    context = MonitorContext(job_id="job", handle_id="handle", node_uuid="node",
        container_id="container", started_at_ms=1000, last_state="running")
    dependencies = MonitorDeps(
        docker_inspect=lambda *_args: {"State": {"Status": "exited", "ExitCode": 0}},
        docker_logs=lambda *_args: {"stdout": b"", "stderr": b""},
        publish_event=lambda name, payload: events.append((name, payload)),
        flush_stdout=data.append, flush_stderr=data.append,
        maybe_flush_buffers=lambda: [], flush_terminal_buffers=flush,
        save_state=lambda *args: saved.append(args))
    poll_once(context, dependencies)
    assert context.last_state == "running" and not events and not saved
    assert context.terminal_log_failed_since_ms > 0
    failing[0] = False
    poll_once(context, dependencies)
    assert context.last_state == "completed"
    assert events[0][0] == "runner.exec.state_changed"
    assert events[0][1]["state"] == "completed"
    assert len(saved) == 1
    assert context.terminal_log_failed_since_ms == 0
    assert "logs_incomplete" not in events[0][1]


def test_terminal_log_failure_beyond_grace_settles_with_incomplete_logs():
    """日志存储持续不可用时不得让任务永久停在运行态：超宽限即结算并声明日志不完整。"""
    events, saved = [], []

    def flush():
        """模拟日志存储持续不可用。"""
        raise ConnectionError("persistent log storage outage")

    context = MonitorContext(job_id="job", handle_id="handle", node_uuid="node",
        container_id="container", started_at_ms=1000, last_state="running",
        terminal_log_failed_since_ms=_failed_beyond_grace())
    dependencies = MonitorDeps(
        docker_inspect=lambda *_args: {"State": {"Status": "exited", "ExitCode": 2}},
        docker_logs=lambda *_args: {"stdout": b"epoch done\n", "stderr": b"boom\n"},
        publish_event=lambda name, payload: events.append((name, payload)),
        flush_stdout=lambda _data: None, flush_stderr=lambda _data: None,
        maybe_flush_buffers=lambda: [], flush_terminal_buffers=flush,
        save_state=lambda *args: saved.append(args))
    outcome = poll_once(context, dependencies)
    assert outcome["logs_incomplete"] is True and outcome["terminal_committed"] is True
    assert context.last_state == "failed" and len(saved) == 1
    assert events[0][1]["logs_incomplete"] is True
    assert events[0][1]["stdout_tail"] == "epoch done\n"
    assert events[0][1]["stderr_tail"] == "boom\n"


def test_terminal_log_fetch_failure_waits_within_grace_and_keeps_wait_start():
    """终态日志拉取失败时在宽限窗口内等待，恢复后正常结算且不带不完整标记。"""
    events, saved, failing = [], [], [True]

    def logs(*_args: object) -> dict:
        """故障开关打开时抛日志流不可用，恢复后返回完整终态日志。"""
        if failing[0]:
            raise ConnectionError("container log stream unavailable")
        return {"stdout": b"epoch done\n", "stderr": b"", "has_more": False}

    context = MonitorContext(job_id="job", handle_id="handle", node_uuid="node",
        container_id="container", started_at_ms=1000, last_state="running")
    dependencies = MonitorDeps(
        docker_inspect=lambda *_args: {"State": {"Status": "exited", "ExitCode": 0}},
        docker_logs=logs,
        publish_event=lambda name, payload: events.append((name, payload)),
        flush_stdout=lambda _data: None, flush_stderr=lambda _data: None,
        maybe_flush_buffers=lambda: [], flush_terminal_buffers=lambda: [],
        save_state=lambda *args: saved.append(args))
    outcome = poll_once(context, dependencies)
    assert outcome["terminal_committed"] is False and not events and not saved
    assert context.terminal_log_failed_since_ms > 0
    failing[0] = False
    outcome = poll_once(context, dependencies)
    assert outcome["terminal_committed"] is True and "logs_incomplete" not in outcome
    assert context.terminal_log_failed_since_ms == 0 and len(events) == 1


def test_running_log_failure_does_not_start_terminal_wait():
    """运行态的日志缓冲刷盘失败不触发终态等待，仅正常上报 running 状态。"""
    events = []

    def flush():
        """模拟运行态缓冲区刷盘的瞬时故障。"""
        raise ConnectionError("transient log storage outage")

    context = MonitorContext(job_id="job", handle_id="handle", node_uuid="node",
        container_id="container", started_at_ms=1000, last_state="preparing")
    dependencies = MonitorDeps(
        docker_inspect=lambda *_args: {"State": {"Status": "running"}},
        docker_logs=lambda *_args: {"stdout": b"epoch 1\n", "stderr": b""},
        publish_event=lambda name, payload: events.append((name, payload)),
        flush_stdout=lambda _data: None, flush_stderr=lambda _data: None,
        maybe_flush_buffers=flush, flush_terminal_buffers=lambda: [],
        save_state=lambda *_args: None)
    outcome = poll_once(context, dependencies)
    assert context.last_state == "running" and context.terminal_log_failed_since_ms == 0
    assert "logs_incomplete" not in outcome and events[0][1]["state"] == "running"


def test_terminal_event_failure_is_retried_before_state_cache_advances():
    """终态事件发布失败时先重试，状态缓存不得提前推进到终态。"""
    events, saved = [], []
    failing = [True]

    def publish(name, payload):
        """故障开关打开时抛事件发布失败，恢复后记录事件。"""
        if failing[0]:
            raise ConnectionError("temporary event outage")
        events.append((name, payload))

    context = MonitorContext(job_id="job", handle_id="handle", node_uuid="node",
        container_id="container", started_at_ms=1000, last_state="running")
    dependencies = MonitorDeps(
        docker_inspect=lambda *_args: {"State": {"Status": "exited", "ExitCode": 0}},
        docker_logs=lambda *_args: {},
        publish_event=publish, flush_stdout=lambda _data: None, flush_stderr=lambda _data: None,
        maybe_flush_buffers=lambda: [], flush_terminal_buffers=lambda: [],
        save_state=lambda *args: saved.append(args))
    poll_once(context, dependencies)
    assert context.last_state == "running" and not saved
    failing[0] = False
    poll_once(context, dependencies)
    assert context.last_state == "completed" and len(saved) == 1 and len(events) == 1


def test_docker_failed_terminal_event_populates_failure_type_and_reason():
    """U-32：Docker Runner 进程非零退出时填充 failure_type=process_exit 与可读 failure_reason。"""
    events = []
    context = MonitorContext(
        job_id="job-docker-fail", handle_id="handle", node_uuid="node",
        container_id="container", started_at_ms=1000, last_state="running",
    )
    dependencies = MonitorDeps(
        docker_inspect=lambda *_args: {"State": {"Status": "exited", "ExitCode": 2}},
        docker_logs=lambda *_args: {"stdout": b"", "stderr": b"RuntimeError: CUDA out of memory\n"},
        publish_event=lambda name, payload: events.append((name, payload)),
        flush_stdout=lambda _data: None, flush_stderr=lambda _data: None,
        maybe_flush_buffers=lambda: [], flush_terminal_buffers=lambda: [],
        save_state=lambda *_args: None,
    )
    poll_once(context, dependencies)
    assert len(events) == 1
    payload = events[0][1]
    assert payload["state"] == "failed"
    assert payload["failure_type"] == "process_exit"
    assert "CUDA out of memory" in payload["failure_reason"]

    # 零日志非零退出时回退为包含退出码的兜底原因
    events.clear()
    context2 = MonitorContext(
        job_id="job-docker-silent-fail", handle_id="handle2", node_uuid="node",
        container_id="container2", started_at_ms=1000, last_state="running",
    )
    dependencies2 = MonitorDeps(
        docker_inspect=lambda *_args: {"State": {"Status": "exited", "ExitCode": 42}},
        docker_logs=lambda *_args: {},
        publish_event=lambda name, payload: events.append((name, payload)),
        flush_stdout=lambda _data: None, flush_stderr=lambda _data: None,
        maybe_flush_buffers=lambda: [], flush_terminal_buffers=lambda: [],
        save_state=lambda *_args: None,
    )
    poll_once(context2, dependencies2)
    payload2 = events[0][1]
    assert payload2["failure_type"] == "process_exit"
    assert "42" in payload2["failure_reason"]
