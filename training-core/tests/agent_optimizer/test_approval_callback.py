"""Guard 执行器重放已批准 Agent 写操作的正向与反向测试。"""
from src.tests.plugin_modules import plugin_paths_for

from unittest.mock import MagicMock

import pytest


def _context(operation: str, *, args: dict | None = None, actor: dict | None = None):
    """构造 Guard 执行上下文，用于模拟已批准 Agent 写操作的重放场景。"""
    from src.plugin_sdk import guard

    return guard.ExecuteContext(
        guard_id="guard-1",
        revision=1,
        kind_id=f"plugin:training-core/{operation}",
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
    """加载 training-core 的 Guard 处理器模块。"""
    from src.apps.plugin.core.sandbox import enter_plugin_context, exit_plugin_context
    from pathlib import Path

    root = str(plugin_paths_for(__file__).root)
    token = enter_plugin_context("training-core", [], root, True)
    try:
        from backend.agent_optimizer import guard_handlers
    finally:
        exit_plugin_context(token)
    return guard_handlers


def test_submit_job_executor_replays_approved_submit(monkeypatch):
    """验证提交作业执行器能正确重放已批准的提交操作。"""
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
    """验证终止作业执行器在业务失败时正确上报错误信息。"""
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
    """验证插件不可用时执行器以失败关闭（fail-closed）方式拒绝执行。"""
    handlers = _handlers()

    monkeypatch.setattr(
        handlers,
        "get_plugin",
        lambda plugin_id: (_ for _ in ()).throw(RuntimeError("missing")),
    )

    result = handlers._execute_submit_job(_context("submit_job"))

    assert result.ok is False
    assert result.detail["error"] == "approved_operation_failed"


@pytest.mark.parametrize(("operation", "api_name", "options"), [
    ("requeue_job", "api_queue_requeue", {}),
    ("cancel_job", "api_queue_cancel", {}),
    ("adjust_job_priority", "api_queue_adjust_priority", {"priority": 10}),
])
def test_scheduler_executor_rechecks_requester(operation, api_name, options, monkeypatch):
    """验证调度器执行器会重新校验请求者权限并拒绝伪造身份。"""
    from backend.agent_optimizer.adapters import scheduler
    from backend.scheduler.services import plugin_apis_v3

    handlers = _handlers()
    plugin = MagicMock()
    plugin.host_check_user_permission.side_effect = [True, False]
    monkeypatch.setattr(handlers, "get_plugin", lambda plugin_id: plugin)
    monkeypatch.setattr(scheduler, "get_context", MagicMock())
    monkeypatch.setattr(scheduler, "read_queue_guard_result", lambda *args, **kwargs: None)
    api = MagicMock(return_value={"state": "updated"})
    monkeypatch.setattr(plugin_apis_v3, api_name, api)

    execute = getattr(handlers, f"_execute_{operation}")
    ctx = _context(operation, args={"job_id": "job-1", **options})
    assert execute(ctx).ok
    denied = execute(ctx)
    assert denied.detail["error"] == "scheduler_admin_required"
    api.assert_called_once()

    forged = _context(operation, args={"job_id": "job-1", **options}, actor={"user_id": 2})
    assert execute(forged).detail["error"] == "approved_actor_mismatch"
    assert plugin.host_check_user_permission.call_count == 2
