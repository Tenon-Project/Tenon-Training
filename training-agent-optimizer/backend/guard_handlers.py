"""training-agent-optimizer 审批写入的 Guard 执行器。

审批通过后由 Guard outbox 直接调用；执行器复用插件内已有的重放函数，
不再依赖周期任务轮询已批准记录。
"""
from __future__ import annotations

from collections.abc import Mapping

from src.plugin_sdk import guard, get_plugin

from .adapters.training_write import execute_approved_operation


def _context(ctx: guard.ExecuteContext) -> dict[str, object]:
    """读取 Agent 写入上下文。"""
    value = ctx.payload.get("context")
    return dict(value) if isinstance(value, Mapping) else {}


def _execute(ctx: guard.ExecuteContext, operation: str) -> guard.ExecuteResult:
    """执行一条已批准的 Agent 写操作。"""
    try:
        plugin = get_plugin("training-agent-optimizer")
        context = _context(ctx)
        args = context.get("args")
        actor = context.get("actor_context")
        result = execute_approved_operation(
            plugin,
            operation,
            dict(args) if isinstance(args, Mapping) else {},
            dict(actor) if isinstance(actor, Mapping) else {},
        )
    except Exception as exc:
        return guard.ExecuteResult(
            ok=False,
            status="failed",
            detail={"error": "approved_operation_failed", "message": str(exc)[:500]},
        )
    if isinstance(result, Mapping) and result.get("success") is True:
        return guard.ExecuteResult(
            ok=True,
            status="succeeded",
            detail={"operation": operation, "result": dict(result)},
        )
    return guard.ExecuteResult(
        ok=False,
        status="failed",
        detail={
            "error": str((result or {}).get("error") if isinstance(result, Mapping) else "replay_failed"),
            "result": dict(result) if isinstance(result, Mapping) else {},
        },
    )


@guard.summary("submit_job")
def _summary_submit_job(payload: Mapping[str, object]) -> str:
    """摘要。"""
    return f"Agent 提交训练任务：{payload.get('resource_id')}"


@guard.executor("submit_job")
def _execute_submit_job(ctx: guard.ExecuteContext) -> guard.ExecuteResult:
    """执行提交训练任务。"""
    return _execute(ctx, "training.submit_job")


@guard.summary("kill_job")
def _summary_kill_job(payload: Mapping[str, object]) -> str:
    """摘要。"""
    return f"Agent 终止训练任务：{payload.get('resource_id')}"


@guard.executor("kill_job")
def _execute_kill_job(ctx: guard.ExecuteContext) -> guard.ExecuteResult:
    """执行终止训练任务。"""
    return _execute(ctx, "training.kill_job")
