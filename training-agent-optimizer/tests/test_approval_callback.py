"""Guard 执行器重放已批准 Agent 写操作的正向与反向测试。"""

from unittest.mock import MagicMock


def _context(operation: str, *, args: dict | None = None, actor: dict | None = None):
    from src.plugin_sdk import guard

    return guard.ExecuteContext(
        guard_id="guard-1",
        revision=1,
        kind_id=f"plugin:training-agent-optimizer/{operation}",
        payload={
            "operation": f"training.{operation}",
            "resource_id": "proj-1",
            "context": {
                "operation": f"training.{operation}",
                "args": args or {},
                "actor_context": actor or {"user_id": 1},
            },
        },
        payload_hash="a" * 64,
        actor_user_id=1,
        approved_by=(1,),
        idempotency_key="guard-1:1",
    )


def _handlers():
    from src.apps.plugin.core.sandbox import enter_plugin_context, exit_plugin_context
    from pathlib import Path

    root = str(Path(__file__).resolve().parents[1])
    token = enter_plugin_context("training-agent-optimizer", [], root, True)
    try:
        from backend import guard_handlers
    finally:
        exit_plugin_context(token)
    return guard_handlers


def test_submit_job_executor_replays_approved_submit(monkeypatch):
    handlers = _handlers()
    plugin = MagicMock()
    calls = []

    monkeypatch.setattr(handlers, "get_plugin", lambda plugin_id: plugin)
    monkeypatch.setattr(
        handlers,
        "execute_approved_operation",
        lambda *args: calls.append(args) or {"success": True, "job": {"id": "job-1"}},
    )

    result = handlers._execute_submit_job(
        _context("submit_job", args={"project_id": "proj-1", "name": "job"})
    )

    assert result.ok is True
    assert result.status == "succeeded"
    assert result.detail["result"]["job"]["id"] == "job-1"
    assert calls and calls[0][1] == "training.submit_job"


def test_kill_job_executor_surfaces_business_failure(monkeypatch):
    handlers = _handlers()

    monkeypatch.setattr(handlers, "get_plugin", lambda plugin_id: MagicMock())
    monkeypatch.setattr(
        handlers,
        "execute_approved_operation",
        lambda *args: {"success": False, "error": "job_not_found"},
    )

    result = handlers._execute_kill_job(_context("kill_job", args={"job_id": "job-missing"}))

    assert result.ok is False
    assert result.status == "failed"
    assert result.detail["error"] == "job_not_found"


def test_executor_fails_closed_when_plugin_unavailable(monkeypatch):
    handlers = _handlers()

    monkeypatch.setattr(
        handlers,
        "get_plugin",
        lambda plugin_id: (_ for _ in ()).throw(RuntimeError("missing")),
    )

    result = handlers._execute_submit_job(_context("submit_job"))

    assert result.ok is False
    assert result.detail["error"] == "approved_operation_failed"
