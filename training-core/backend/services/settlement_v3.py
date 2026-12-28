"""SDK V3 TrainingJob 预算结算的服务边界。"""

from __future__ import annotations

from datetime import datetime

from src.plugin_sdk.data import DataClient

from ..dtos import ActorContext, BudgetSettleResult, SCHEDULER_PLUGIN_ID, is_scheduler_caller
from ..exceptions import CrossPluginAuthzError
from ..repositories.settlement import SettlementUnitOfWork


class SettlementV3Service:
    """SDK V3 TrainingJob 预算结算服务：校验调用方身份后在事务内结算并发布事件。"""

    __slots__ = ("__publish", "__uow")

    def __init__(self, data: DataClient, publish) -> None:
        """初始化结算服务。

        Args:
            data: 插件 SDK 数据客户端。
            publish: 事务提交后发布事件 id 的回调。

        Raises:
            TypeError: 依赖类型不满足要求时抛出。
        """
        if type(data) is not DataClient or not callable(publish):
            raise TypeError("SettlementV3Service 依赖无效")
        self.__uow = SettlementUnitOfWork(data)
        self.__publish = publish

    def settle(
        self, *, caller_plugin_id: str, actor: ActorContext, job_id: str,
        actual_gpu_hours: object, outcome: str, now: datetime,
    ) -> BudgetSettleResult:
        """校验调用方为调度器插件后，对任务执行实际 GPU 小时数结算。

        Args:
            caller_plugin_id: 调用方插件 id，必须是调度器插件。
            actor: 操作者上下文（精确 ActorContext）。
            job_id: 待结算任务 id。
            actual_gpu_hours: 实际消耗的 GPU 小时数。
            outcome: 任务结果。
            now: 结算时间。

        Returns:
            预算结算结果。

        Raises:
            CrossPluginAuthzError: 调用方不是调度器插件时抛出。
            TypeError: actor 不是精确 ActorContext 时抛出。
        """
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
