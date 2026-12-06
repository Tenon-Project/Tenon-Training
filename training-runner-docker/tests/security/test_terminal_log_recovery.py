"""终态日志与状态事件投递的失败恢复边界。"""
from backend.services.monitor import MonitorContext, MonitorDeps, poll_once


def test_terminal_log_failure_keeps_execution_active_until_flush_recovers():
    events, saved, data = [], [], []
    failing = [True]

    def flush():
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
    failing[0] = False
    poll_once(context, dependencies)
    assert context.last_state == "completed"
    assert events[0][0] == "runner.exec.state_changed"
    assert events[0][1]["state"] == "completed"
    assert len(saved) == 1


def test_terminal_event_failure_is_retried_before_state_cache_advances():
    events, saved = [], []
    failing = [True]

    def publish(name, payload):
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
