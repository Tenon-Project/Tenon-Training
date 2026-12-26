"""Defensive unit tests for Venv Runner P0/P1 log refactoring."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

from src.tests.runner_secret_store import SecretStore
from backend import event_handlers
from backend.services import log_redaction_context, state_cache
from backend.services.monitor import (
    MonitorContext,
    MonitorDeps,
    STATE_COMPLETED,
    STATE_RUNNING,
    TERMINAL_LOG_GRACE_SECONDS,
    poll_once,
)


def test_p1_3_venv_terminal_waits_for_tail_frame_ack_within_grace(monkeypatch):
    now = [1_000.0]
    monkeypatch.setattr("backend.services.monitor.time.time", lambda: now[0])

    events: list = []
    probe_responses = iter([
        {
            "status": "completed",
            "exit_code": 0,
            "reliable_output": True,
            "output_final_seq": 5,
            "output_ack_seq": 3,
            "output_capture_incomplete": False,
            "logs_incomplete": True,
        },
        {
            "status": "completed",
            "exit_code": 0,
            "reliable_output": True,
            "output_final_seq": 5,
            "output_ack_seq": 5,
            "output_capture_incomplete": False,
            "logs_incomplete": False,
        },
    ])

    ctx = MonitorContext(
        job_id="job-venv-1",
        handle_id="dispatch-" + "a" * 64,
        node_uuid="node-1",
        process_id="pid:100",
        started_at_ms=1_000,
        last_state=STATE_RUNNING,
        reliable_output=True,
    )
    deps = MonitorDeps(
        venv_probe=lambda _n, _p: next(probe_responses),
        venv_logs=lambda *_a: {},
        publish_event=lambda name, data: events.append((name, data)),
        flush_stdout=lambda _d: None,
        flush_stderr=lambda _d: None,
        maybe_flush_buffers=lambda: [],
        save_state=lambda *_a: None,
        clock=lambda:0,
        seal_reliable_output=lambda final_seq, partial, ack: {
            "sealed": True,
            "final_sequence": final_seq,
            "ack_global_seq": ack,
            "terminal_ack_sequence": ack,
            "capture_incomplete": partial,
            "stdout_tail": "done\n",
            "stderr_tail": "",
        },
    )

    # Tick 1: ack_seq < final_seq -> defers terminal commit within grace
    first = poll_once(ctx, deps)
    assert first["terminal_committed"] is False
    assert first["reliable_output_ack_pending"] is True
    assert ctx.terminal_log_failed_since_ms == 1_000_000
    assert events == []

    # Tick 2: tail frames ACKed -> commits cleanly with logs_incomplete absent/False
    now[0] += 5.0
    second = poll_once(ctx, deps)
    assert second["terminal_committed"] is True
    assert second["state"] == STATE_COMPLETED
    assert not second.get("logs_incomplete")
    assert ctx.terminal_log_failed_since_ms == 0
    assert len(events) == 1
    assert events[0][1]["state"] == STATE_COMPLETED
    assert "logs_incomplete" not in events[0][1]


def test_p1_3_venv_terminal_ack_stall_retains_execution_after_grace(monkeypatch):
    now = [2_000.0]
    monkeypatch.setattr("backend.services.monitor.time.time", lambda: now[0])

    events: list = []
    pending_probe = {
        "status": "completed",
        "exit_code": 0,
        "reliable_output": True,
        "output_final_seq": 5,
        "output_ack_seq": 3,
        "output_capture_incomplete": False,
        "logs_incomplete": True,
    }
    ctx = MonitorContext(
        job_id="job-venv-2",
        handle_id="dispatch-" + "b" * 64,
        node_uuid="node-1",
        process_id="pid:101",
        started_at_ms=1_000,
        last_state=STATE_RUNNING,
        reliable_output=True,
    )
    deps = MonitorDeps(
        venv_probe=lambda _n, _p: pending_probe,
        venv_logs=lambda *_a: {},
        publish_event=lambda name, data: events.append((name, data)),
        flush_stdout=lambda _d: None,
        flush_stderr=lambda _d: None,
        maybe_flush_buffers=lambda: [],
        save_state=lambda *_a: None,
        clock=lambda:0,
        seal_reliable_output=lambda final_seq, partial, ack: {
            "sealed": True,
            "final_sequence": final_seq,
            "ack_global_seq": ack,
            "terminal_ack_sequence": ack,
            "capture_incomplete": partial,
        },
    )

    first = poll_once(ctx, deps)
    assert first["terminal_committed"] is False
    now[0] += TERMINAL_LOG_GRACE_SECONDS + 1
    second = poll_once(ctx, deps)
    assert second["terminal_committed"] is False
    assert second["reliable_output_stalled"] is True
    assert second["reliable_output_ack_pending"] is True
    assert not second.get("logs_incomplete")
    assert events == []


def test_p0_3_venv_missing_redaction_context_retains_execution_without_leaking_secret(in_memory_cache):
    state_cache.configure_cache_namespace(in_memory_cache.namespace)
    event_handlers._SECRET_REDACTIONS.clear()
    event_handlers._LOG_REDACTORS.clear()
    event_handlers._LOG_RESUME_PENDING.clear()

    secret_canary = "SUPER_SECRET_TOKEN_XYZ_999"

    class _Plugin(SecretStore):
        plugin_id = "training-runner-venv"

        def __init__(self):
            super().__init__()
            self.published = []
            self.stored_logs = []
            self.enqueued = []

        def call_plugin_api(self, target_plugin_id, api_name, *args, **kwargs):
            if api_name == "training.logs.store_chunk":
                self.stored_logs.append(kwargs)
                return {"stored": True}
            return None

        def host_execute_command_on_node(self, *_args, **_kwargs):
            return {}

        def host_dispatch_node_action(self, actor, node_uuid, action, payload):
            return {"request_id": "req-probe"}

        def host_get_node_operation_result(self, actor, req_id):
            if req_id == "req-probe":
                return {"status": "completed", "result": {"status": "completed", "exit_code": 0, "pid": 42}}
            return {"status": "completed"}

        def publish_event_strict(self, name, data):
            self.published.append((name, data))

        def publish_event(self, name, data):
            self.published.append((name, data))

        def host_enqueue_task(self, queue, task_type, payload, **kwargs):
            self.enqueued.append((queue, task_type, payload))

    handle_id = "venv-legacy-missing-redaction"
    state_cache.save_exec_state(handle_id, {
        "handle_id": handle_id,
        "job_id": "job-venv-legacy",
        "project_id": "proj-1",
        "node_uuid": "node-1",
        "process_id": "pid:42",
        "actor_context": {"user_id": 1},
        "started_at_ms": 1_000,
        "last_known_state": "running",
    })
    state_cache.add_active_exec(handle_id)
    # Plant raw output containing secret canary in state_cache
    state_cache.append_node_output(handle_id, "stdout", f"leaked={secret_canary}\n".encode())

    plugin = _Plugin()
    stats = event_handlers.monitor_tick_handler(plugin, {})

    # Security contract: no monitor/cleanup without the decryptable redactor.
    assert stats["polled"] == 0
    assert stats["terminated"] == 0
    assert stats["errors"] == 1
    assert plugin.stored_logs == []
    assert plugin.published == [] and plugin.enqueued == []
    assert handle_id in state_cache.list_active_execs()
    assert state_cache.load_exec_state(handle_id)["last_known_state"] == "running"
    assert secret_canary not in str(plugin.published)


def test_p0_3_venv_redaction_context_renew_extends_expiry():
    class _Plugin(SecretStore):
        plugin_id = "training-runner-venv"

    plugin = _Plugin()
    log_redaction_context.store(plugin, "exec-long", ("secret-value",))
    first_expiry = plugin.secret_contexts[(log_redaction_context.NAMESPACE, "exec-long")].expires_at
    assert (first_expiry - datetime.now(timezone.utc)).days <= 8

    key = (log_redaction_context.NAMESPACE, "exec-long")
    plugin.secret_contexts[key] = replace(
        plugin.secret_contexts[key],
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    log_redaction_context.renew(plugin, "exec-long", ("secret-value",))
    renewed_expiry = plugin.secret_contexts[key].expires_at
    assert renewed_expiry > datetime.now(timezone.utc) + timedelta(days=7)
