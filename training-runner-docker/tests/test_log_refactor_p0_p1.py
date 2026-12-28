"""Defensive unit tests for Docker Runner P0/P1 log refactoring."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from src.tests.runner_secret_store import SecretStore
from backend import event_handlers
from backend.services import log_redaction_context, reliable_log_control, state_cache
from backend.services.monitor import (
    MonitorContext,
    MonitorDeps,
    STATE_COMPLETED,
    STATE_FAILED,
    STATE_RUNNING,
    TERMINAL_LOG_GRACE_SECONDS,
    poll_once,
)


def _deps(
    *,
    inspect_result=None,
    logs_fn=None,
    events=None,
    saved=None,
    signals=None,
):
    events = events if events is not None else []
    saved = saved if saved is not None else []
    signals = signals if signals is not None else []
    return MonitorDeps(
        docker_inspect=lambda _n, _c: inspect_result or {"State": {"Status": "running"}},
        docker_logs=logs_fn or (lambda _n, _c, _o, _e: {}),
        publish_event=lambda name, data: events.append((name, data)),
        flush_stdout=lambda _d: None,
        flush_stderr=lambda _d: None,
        maybe_flush_buffers=lambda: [],
        save_state=lambda s: saved.append(s),
        request_termination=lambda sig: signals.append(sig),
    )


def test_p0_2_running_closed_incomplete_capture_requests_exact_termination():
    events: list = []
    signals: list = []
    ctx = MonitorContext(
        job_id="job-1",
        handle_id="dispatch-" + "a" * 64,
        node_uuid="node-1",
        container_id="c" * 64,
        started_at_ms=1_000,
        last_state=STATE_RUNNING,
    )
    deps = _deps(
        inspect_result={"State": {"Status": "running", "ExitCode": 0}},
        logs_fn=lambda *_: {"has_more": False, "capture_closed": True, "logs_incomplete": True},
        events=events,
        signals=signals,
    )
    outcome = poll_once(ctx, deps)
    assert outcome["state"] == STATE_RUNNING
    assert outcome["logs_incomplete"] is True
    assert signals == ["TERM"]
    assert not outcome["terminal_committed"] and events == []


def test_p0_2_completed_zero_exit_with_logs_incomplete_is_failed():
    events: list = []
    saved: list = []
    ctx = MonitorContext(
        job_id="job-2",
        handle_id="dispatch-" + "a" * 64,
        node_uuid="node-1",
        container_id="c" * 64,
        started_at_ms=1_000,
        last_state=STATE_RUNNING,
    )
    deps = _deps(
        inspect_result={"State": {"Status": "exited", "ExitCode": 0}},
        logs_fn=lambda *_: {"has_more": False, "capture_closed": True, "logs_incomplete": True},
        events=events,
        saved=saved,
    )
    outcome = poll_once(ctx, deps)
    assert outcome["state"] == STATE_FAILED
    assert outcome["terminal_committed"] is True
    assert outcome["logs_incomplete"] is True
    assert saved == [STATE_FAILED]
    assert len(events) == 1
    assert events[0][0] == "runner.exec.state_changed"
    assert events[0][1]["state"] == STATE_FAILED
    assert events[0][1]["exit_code"] == 0
    assert events[0][1]["logs_incomplete"] is True
    assert events[0][1]["failure_type"] == "logs_incomplete"


def test_p0_4_formal_dispatch_terminal_logs_exception_never_forges_capture_closure(monkeypatch):
    events: list = []
    now = [1_000.0]
    monkeypatch.setattr("backend.services.monitor.time.time", lambda: now[0])

    ctx = MonitorContext(
        job_id="job-3",
        handle_id="dispatch-" + "b" * 64,
        node_uuid="node-1",
        container_id="c" * 64,
        started_at_ms=1_000,
        last_state=STATE_RUNNING,
        gang_compatibility=False,
    )

    def failing_logs(*_args):
        raise RuntimeError("node temporarily unreachable")

    deps = _deps(
        inspect_result={"State": {"Status": "exited", "ExitCode": 0}},
        logs_fn=failing_logs,
        events=events,
    )

    # Unlike the historical gang lane, a formal capture must never infer
    # a terminal receipt solely from the process exit or elapsed time.
    first = poll_once(ctx, deps)
    assert first["terminal_committed"] is False
    assert events == []
    now[0] += TERMINAL_LOG_GRACE_SECONDS + 1
    second = poll_once(ctx, deps)
    assert second["terminal_committed"] is False
    assert events == []
    # Exact authenticated closure is still required; only then may it settle.
    deps = _deps(
        inspect_result={"State": {"Status": "exited", "ExitCode": 0}},
        logs_fn=lambda *_: {"has_more": False, "capture_closed": True, "logs_incomplete": False},
        events=events,
    )
    assert poll_once(ctx, deps)["terminal_committed"] is True
    assert events[0][1]["state"] == STATE_COMPLETED


def test_p0_3_missing_redaction_context_defers_gang_without_leaking_logs(in_memory_cache):
    state_cache.configure_cache_namespace(in_memory_cache.namespace)
    event_handlers._SECRET_REDACTIONS.clear()
    event_handlers._LOG_REDACTORS.clear()
    event_handlers._LOG_RESUME_PENDING.clear()

    class _GangMissingRedactionPlugin(SecretStore):
        plugin_id = "training-runner-docker"

        def __init__(self):
            super().__init__()
            self.docker_calls = []
            self.published = []
            self.enqueued = []

        def call_plugin_api(self, target_plugin_id, api_name, *args, **kwargs):
            return None

        def host_dispatch_docker_action(self, actor, node_uuid, resource, op, payload):
            self.docker_calls.append((resource, op))
            if (resource, op) == ("container", "inspect"):
                return {"request_id": "req-inspect"}
            raise AssertionError(f"must not read unredacted logs: {(resource, op)}")

        def host_get_node_operation_result(self, actor, req_id):
            if req_id == "req-inspect":
                return {"status": "completed", "result": {"ok": True, "data": {"State": {"Status": "exited", "ExitCode": 0}}}}
            return {"status": "completed"}

        def publish_event_strict(self, name, data):
            self.published.append((name, data))

        def publish_event(self, name, data):
            self.published.append((name, data))

        def host_enqueue_task(self, queue, task_type, payload, **kwargs):
            self.enqueued.append((queue, task_type, payload))

    handle_id = "gang-missing-redaction"
    state_cache.save_exec_state(handle_id, {
        "handle_id": handle_id,
        "job_id": "job-gang-1",
        "project_id": "proj-1",
        "node_uuid": "node-1",
        "container_id": "c" * 64,
        "gang_id": "gang-1",
        "actor_context": {"user_id": 1},
        "started_at_ms": 1_000,
        "last_known_state": "running",
    })
    state_cache.add_active_exec(handle_id)

    plugin = _GangMissingRedactionPlugin()
    stats = event_handlers.monitor_tick_handler(plugin, {})

    # A missing durable redaction context blocks the entire gang poll,
    # so it cannot read raw logs or forge a successful terminal event.
    assert stats["polled"] == 0
    assert stats["terminated"] == 0
    assert stats["errors"] == 1
    assert plugin.docker_calls == [] and plugin.published == []
    assert handle_id in state_cache.list_active_execs()


def test_p0_3_redaction_context_renew_extends_expiry():
    class _Plugin(SecretStore):
        plugin_id = "training-runner-docker"

    plugin = _Plugin()
    log_redaction_context.store(plugin, "exec-long", ("secret-value",))
    first_expiry = plugin.secret_contexts[(log_redaction_context.NAMESPACE, "exec-long")].expires_at
    assert (first_expiry - datetime.now(timezone.utc)).days <= 8

    # Simulate expiry approaching and renew
    key = (log_redaction_context.NAMESPACE, "exec-long")
    plugin.secret_contexts[key] = replace(
        plugin.secret_contexts[key],
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    log_redaction_context.renew(plugin, "exec-long", ("secret-value",))
    renewed_expiry = plugin.secret_contexts[key].expires_at
    assert renewed_expiry > datetime.now(timezone.utc) + timedelta(days=7)


def test_p1_6_follow_command_respects_short_timeout_and_running_tick_uses_it(in_memory_cache, monkeypatch):
    state_cache.configure_cache_namespace(in_memory_cache.namespace)
    # 1. Direct command() timeout test
    now = [0.0]

    def fake_clock():
        return now[0]

    def fake_sleep(dt):
        now[0] += dt

    execution = {
        "handle_id": "dispatch-" + "d" * 64,
        "job_id": "job-4",
        "project_id": "proj-4",
        "node_uuid": "node-4",
        "container_id": "e" * 64,
        "actor_context": {},
    }
    with pytest.raises(RuntimeError, match="unavailable"):
        reliable_log_control.command(
            lambda *_: {"status": "pending", "request_id": "req-1"},
            lambda *_: {"status": "pending"},
            execution,
            "follow",
            clock=fake_clock,
            sleep=fake_sleep,
            timeout_seconds=reliable_log_control.RUNNING_FOLLOW_TIMEOUT_SECONDS,
        )
    assert now[0] < 3.5  # Bounded well below 15s

    # 2. monitor_tick_handler passes short timeout for running container, full timeout for terminal
    recorded_timeouts: list[float] = []

    def fake_command(dispatch, get_result, exec_state, action, *, timeout_seconds=15.0, **kwargs):
        recorded_timeouts.append(timeout_seconds)
        return {
            "capture_status": "following",
            "receipt": {
                "capture_closed": False,
                "ack_seq": 0,
                "final_seq": 0,
                "capture_incomplete": False,
                "logs_incomplete": False,
            },
        }

    from backend.services import reliable_log_control as _rlc
    monkeypatch.setattr(_rlc, "command", fake_command)

    class _RunningFormalPlugin(SecretStore):
        plugin_id = "training-runner-docker"

        def __init__(self, status_name: str):
            super().__init__()
            self.status_name = status_name

        def call_plugin_api(self, *_args, **_kwargs):
            return None

        def host_dispatch_docker_action(self, *_args, **_kwargs):
            return {"request_id": "req-inspect"}

        def host_dispatch_node_action(self, *_args, **_kwargs):
            return {}

        def host_get_node_operation_result(self, actor, req_id):
            if req_id == "req-inspect":
                return {"status": "completed", "result": {"ok": True, "data": {"State": {"Status": self.status_name, "ExitCode": 0}}}}
            return {}

        def publish_event_strict(self, *_args, **_kwargs):
            pass

        def publish_event(self, *_args, **_kwargs):
            pass

        def host_enqueue_task(self, *_args, **_kwargs):
            pass

    handle_id = "dispatch-" + "f" * 64
    state_cache.save_exec_state(handle_id, {
        "handle_id": handle_id,
        "job_id": "job-5",
        "project_id": "proj-5",
        "node_uuid": "node-5",
        "container_id": "f" * 64,
        "actor_context": {},
        "started_at_ms": 1_000,
        "last_known_state": "running",
    })
    state_cache.add_active_exec(handle_id)

    running_plugin = _RunningFormalPlugin("running")
    event_handlers._persist_secret_redactions(running_plugin, handle_id, ())
    event_handlers.monitor_tick_handler(running_plugin, {})
    assert recorded_timeouts == [reliable_log_control.RUNNING_FOLLOW_TIMEOUT_SECONDS]

    terminal_plugin = _RunningFormalPlugin("exited")
    event_handlers._persist_secret_redactions(terminal_plugin, handle_id, ())
    event_handlers.monitor_tick_handler(terminal_plugin, {})
    assert recorded_timeouts[-1] == reliable_log_control.DEFAULT_COMMAND_TIMEOUT_SECONDS
