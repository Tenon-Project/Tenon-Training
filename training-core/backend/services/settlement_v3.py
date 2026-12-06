"""Service boundary for SDK V3 TrainingJob budget settlement."""

from __future__ import annotations

from datetime import datetime

from src.plugin_sdk.data import DataClient

from ..dtos import ActorContext, BudgetSettleResult, SCHEDULER_PLUGIN_ID, is_scheduler_caller
from ..exceptions import CrossPluginAuthzError
from ..repositories.settlement import SettlementUnitOfWork


class SettlementV3Service:
    __slots__ = ("__publish", "__uow")

    def __init__(self, data: DataClient, publish) -> None:
        if type(data) is not DataClient or not callable(publish):
            raise TypeError("SettlementV3Service 依赖无效")
        self.__uow = SettlementUnitOfWork(data)
        self.__publish = publish

    def settle(
        self, *, caller_plugin_id: str, actor: ActorContext, job_id: str,
        actual_gpu_hours: object, outcome: str, now: datetime,
    ) -> BudgetSettleResult:
        if not is_scheduler_caller(caller_plugin_id):
            raise CrossPluginAuthzError(
                caller_plugin_id=caller_plugin_id,
                required=f"caller_plugin_id={SCHEDULER_PLUGIN_ID}",
            )
        if type(actor) is not ActorContext:
            raise TypeError("actor 必须是精确 ActorContext")
        commit = self.__uow.settle(
            job_id=job_id, actual_gpu_hours=actual_gpu_hours, outcome=outcome,
            actor_user_id=actor.user_id, caller_plugin_id=caller_plugin_id, now=now,
        )
        for event_id in commit.event_ids:
            self.__publish(event_id)
        return commit.result


__all__ = ("SettlementV3Service",)
