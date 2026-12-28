"""声明式数据预算结算的兼容入口（SettlementService 与 api_settle）。"""

from __future__ import annotations

from typing import Optional

from src.plugin_sdk.time import system_now

from ..dtos import ActorContext, SchedulerServiceActor
from ._auth import caller_required, effective_service_caller
from .workers_live_v3 import settlement_service_v3
from ..repositories.settlement import ALLOWED_TERMINAL_OUTCOMES


def _plugin():
    """获取 training-core 插件实例，不可用时抛出 RuntimeError。"""
    from .. import _get_plugin

    value = _get_plugin()
    if value is None:
        raise RuntimeError("training-core 插件实例不可用")
    return value


class SettlementService:
    """声明式数据预算结算服务入口，委托 SDK V3 结算实现。"""

    @staticmethod
    def settle(
        *,
        caller_plugin_id: str,
        actor: ActorContext,
        job_id: str,
        actual_gpu_hours: object,
        outcome: str,
    ):
        """执行任务预算结算（扣费/退费/状态收尾）。

        Args:
            caller_plugin_id: 调用方插件 id。
            actor: 操作者上下文。
            job_id: 待结算任务 id。
            actual_gpu_hours: 实际 GPU 小时数。
            outcome: 任务结果。

        Returns:
            SDK V3 结算结果对象。
        """
        return settlement_service_v3(_plugin()).settle(
            caller_plugin_id=caller_plugin_id,
            actor=actor,
            job_id=str(job_id),
            actual_gpu_hours=actual_gpu_hours,
            outcome=str(outcome),
            now=system_now(),
        )


@caller_required("training-scheduler")
def api_settle(
    actor_context,
    job_id,
    actual_gpu_hours,
    outcome,
    idempotency_token: Optional[str] = None,
) -> dict[str, object]:
    """调度器专用结算 API：校验调用方后执行结算并返回摘要字典。

    Args:
        actor_context: 调度器侧操作者上下文。
        job_id: 待结算任务 id。
        actual_gpu_hours: 实际 GPU 小时数。
        outcome: 任务结果。
        idempotency_token: 幂等令牌（当前未使用）。

    Returns:
        含 job_id、settled、refund_amount、charge_amount、final_state、
        actual_gpu_hours、over_commit_cleared 的字典。
    """
    del idempotency_token
    result = SettlementService.settle(
        caller_plugin_id=effective_service_caller(actor_context),
        actor=_coerce_actor_context(actor_context),
        job_id=str(job_id),
        actual_gpu_hours=actual_gpu_hours,
        outcome=str(outcome),
    )
    return {
        "job_id": result.job_id,
        "settled": result.settled,
        "refund_amount": result.refund_amount,
        "charge_amount": result.charge_amount,
        "final_state": result.final_state,
        "actual_gpu_hours": result.actual_gpu_hours,
        "over_commit_cleared": result.over_commit_cleared,
    }


def _coerce_actor_context(value: object) -> ActorContext:
    """把多种形态的调用方上下文规范化为精确 ActorContext。"""
    if type(value) is ActorContext:
        return value
    if type(value) is SchedulerServiceActor:
        return ActorContext(user_id=value.user_id, username=value.username)
    if type(value) is dict:
        user_id = value.get("user_id", 0)
        if type(user_id) is not int or user_id < 0:
            raise TypeError("actor_context.user_id 无效")
        return ActorContext(
            user_id=user_id,
            username=str(value.get("username") or ""),
            is_superuser=bool(value.get("is_superuser", False)),
        )
    return ActorContext(user_id=0)


__all__ = (
    "ALLOWED_TERMINAL_OUTCOMES",
    "SettlementService",
    "api_settle",
)
