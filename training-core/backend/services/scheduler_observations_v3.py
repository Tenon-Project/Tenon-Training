"""Post-commit side-effect orchestration for hook observations."""

from __future__ import annotations

from typing import Callable, Mapping

from src.plugin_sdk.data import DataClient

from ..repositories.scheduler_observations import SchedulerObservationRepository


class SchedulerObservationV3Service:
    __slots__ = ("__enqueue", "__repository")

    def __init__(self, data: DataClient, enqueue: Callable[[str, str], None]) -> None:
        if type(data) is not DataClient or not callable(enqueue):
            raise TypeError("SchedulerObservationV3Service 依赖无效")
        self.__repository = SchedulerObservationRepository(data)
        self.__enqueue = enqueue

    def observe(self, event_name: str, payload: Mapping[str, object]) -> dict[str, object]:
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
