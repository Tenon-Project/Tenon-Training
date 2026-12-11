"""训练 Agent 审批写入的 Guard 执行器。

审批通过后由 Guard outbox 直接调用；执行器复用插件内已有的重放函数，
不再依赖周期任务轮询已批准记录。
"""
from __future__ import annotations

from collections.abc import Mapping

from src.plugin_sdk import guard, get_plugin
from src.plugin_sdk.errors import PluginError

from ..scheduler.guard_execution import QUEUE_GUARD_ACTIONS, QueueGuardExecution
from .adapters.training_write import execute_approved_operation


def _context(ctx: guard.ExecuteContext) -> dict[str, object]:
    """读取 Agent 写入上下文。"""
    value = ctx.payload.get("context")
    return dict(value) if isinstance(value, Mapping) else {}


def _execute(ctx: guard.ExecuteContext, operation: str) -> guard.ExecuteResult:
    """执行一条已批准的 Agent 写操作。"""
    scheduler_execution: dict[str, QueueGuardExecution] = {}
    try:
        plugin = get_plugin("training-core")
        context = _context(ctx)
        args = context.get("args")
        actor = context.get("actor_context")
        if (
            not isinstance(actor, Mapping)
            or type(actor.get("user_id")) is not int
            or type(ctx.actor_user_id) is not int
            or actor["user_id"] != ctx.actor_user_id
        ):
            return guard.ExecuteResult(
                ok=False,
                status="failed",
                detail={"error": "approved_actor_mismatch"},
            )
        if operation in QUEUE_GUARD_ACTIONS:
            scheduler_execution["queue_execution"] = QueueGuardExecution(
                ctx.idempotency_key, ctx.payload_hash, ctx.actor_user_id,
            )
        result = execute_approved_operation(
            plugin,
            operation,
            dict(args) if isinstance(args, Mapping) else {},
            dict(actor),
            **scheduler_execution,
        )
    except Exception as exc:
        if scheduler_execution and isinstance(exc, PluginError) and exc.retryable:
            raise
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


@guard.summary("requeue_job")
def _summary_requeue_job(payload: Mapping[str, object]) -> str:
    """摘要。"""
    return f"Agent 重新入队训练任务：{payload.get('resource_id')}"


@guard.executor("requeue_job")
def _execute_requeue_job(ctx: guard.ExecuteContext) -> guard.ExecuteResult:
    """执行重新入队。"""
    return _execute(ctx, "training.requeue_job")


@guard.summary("cancel_job")
def _summary_cancel_job(payload: Mapping[str, object]) -> str:
    """摘要。"""
    return f"Agent 取消队列条目：{payload.get('resource_id')}"


@guard.executor("cancel_job")
def _execute_cancel_job(ctx: guard.ExecuteContext) -> guard.ExecuteResult:
    """执行取消队列条目。"""
    return _execute(ctx, "training.cancel_job")


@guard.summary("adjust_job_priority")
def _summary_adjust_job_priority(payload: Mapping[str, object]) -> str:
    """摘要。"""
    return f"Agent 调整队列优先级：{payload.get('resource_id')}"


@guard.executor("adjust_job_priority")
def _execute_adjust_job_priority(ctx: guard.ExecuteContext) -> guard.ExecuteResult:
    """执行优先级调整。"""
    return _execute(ctx, "training.adjust_job_priority")
