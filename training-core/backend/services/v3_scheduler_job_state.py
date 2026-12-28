"""training-scheduler 调用 TrainingJob 固定派发状态机的 V3 用例。"""

from __future__ import annotations

from src.plugin_sdk.data import DataClient

from ..repositories.training_job_states import (
    SchedulerDispatchBinding,
    SchedulerJobDispatchResult,
    TrainingJobDispatchStateRepository,
    rebuild_scheduler_dispatch_binding,
    rebuild_scheduler_job_ensure_dispatch_result,
    rebuild_scheduler_job_dispatch_result,
)


_SCHEDULER_PLUGIN_ID = "training-scheduler"


class SchedulerJobStateV3Service:
    """仅暴露 prepare/ensure/commit 派发状态操作。"""

    __slots__ = ("__repository",)

    def __init__(
        self,
        data: DataClient,
        *,
        caller_plugin_id: str,
    ) -> None:
        """初始化派发状态机服务，仅允许 training-scheduler 插件调用。

        Args:
            data: 插件 SDK 数据客户端。
            caller_plugin_id: 调用方插件 id。

        Raises:
            PermissionError: 调用方不是 training-scheduler 时抛出。
            TypeError: data 不是精确 DataClient 时抛出。
        """
        if (
            type(caller_plugin_id) is not str
            or caller_plugin_id != _SCHEDULER_PLUGIN_ID
        ):
            raise PermissionError(
                "SchedulerJobStateV3Service 仅允许 training-scheduler 调用"
            )
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__repository = TrainingJobDispatchStateRepository(data)

    def prepare_dispatch(
        self,
        request: SchedulerDispatchBinding,
    ) -> SchedulerJobDispatchResult:
        """预派发（prepared 阶段）：登记派发意图并重建结果视图。"""
        binding = rebuild_scheduler_dispatch_binding(request)
        result = self.__repository.prepare_dispatch(binding)
        return rebuild_scheduler_job_dispatch_result(
            result,
            request=binding,
            expected_phase="prepared",
        )

    def ensure_dispatch(
        self,
        request: SchedulerDispatchBinding,
    ) -> SchedulerJobDispatchResult:
        """确保派发（幂等）：保证派发记录存在并返回当前派发结果。"""
        binding = rebuild_scheduler_dispatch_binding(request)
        result = self.__repository.ensure_dispatch(binding)
        return rebuild_scheduler_job_ensure_dispatch_result(
            result,
            request=binding,
        )

    def commit_dispatch(
        self,
        request: SchedulerDispatchBinding,
    ) -> SchedulerJobDispatchResult:
        """提交派发（committed 阶段）：确认派发完成并推进任务状态。"""
        binding = rebuild_scheduler_dispatch_binding(request)
        result = self.__repository.commit_dispatch(binding)
        return rebuild_scheduler_job_dispatch_result(
            result,
            request=binding,
            expected_phase="committed",
        )


__all__ = (
    "SchedulerDispatchBinding",
    "SchedulerJobDispatchResult",
    "SchedulerJobStateV3Service",
)
