"""调度器 Hook 观测事件的事务提交后副作用编排服务。"""

from __future__ import annotations

from typing import Callable, Mapping

from src.plugin_sdk.data import DataClient

from ..repositories.scheduler_observations import SchedulerObservationRepository


class SchedulerObservationV3Service:
    """记录调度器 Hook 观测事件，并为非重放事件投递后台处理任务。"""

    __slots__ = ("__enqueue", "__repository")

    def __init__(self, data: DataClient, enqueue: Callable[[str, str], None]) -> None:
        """初始化观测服务。

        Args:
            data: 插件 SDK 数据客户端。
            enqueue: 接收（聚合 id、任务名）的后台任务投递回调。

        Raises:
            TypeError: 依赖类型不满足要求时抛出。
        """
        if type(data) is not DataClient or not callable(enqueue):
            raise TypeError("SchedulerObservationV3Service 依赖无效")
        self.__repository = SchedulerObservationRepository(data)
        self.__enqueue = enqueue

    def observe(self, event_name: str, payload: Mapping[str, object]) -> dict[str, object]:
        """记录一条观测事件；非重放时投递 hook 处理任务。

        Args:
            event_name: Hook 事件名称。
            payload: 事件载荷。

        Returns:
            含 observed 标志；重放事件附带 event_id 与 replayed 标志，
            无法识别聚合时返回 missing_or_invalid_aggregate 原因。
        """
        observation = self.__repository.record(event_name, payload)
        if observation is None:
            return {"observed": False, "reason": "missing_or_invalid_aggregate"}
        if not observation.replayed:
            self.__enqueue(observation.aggregate_id, f"hook.{event_name}"[:80])
        return {
            "observed": True,
            "event_id": observation.event_id,
            "replayed": observation.replayed,
        }


__all__ = ("SchedulerObservationV3Service",)
