"""训练任务提交的声明式队列投影用例。

调用方必须先将宿主事件解析为 ``SubmittedTrainingJob``。本模块只在
调度器已声明的 ``QueueEntry`` 数据边界内写入，不发布事件或触发调度。
"""

from __future__ import annotations

from dataclasses import dataclass

from ..repositories import QueueEntryRecord, SchedulerDataRepository


@dataclass(frozen=True)
class SubmittedTrainingJob:
    """已通过宿主事件契约校验的训练任务提交。"""

    job_id: str
    priority: int
    state: str = "queued"

    def __post_init__(self) -> None:
        """严格校验任务 ID、优先级与状态：拒空串、拒未去空白、拒隐式类型转换。

        Raises:
            ValueError: 任一字段不满足约束。
        """
        if (
            not isinstance(self.job_id, str)
            or not self.job_id
            or self.job_id != self.job_id.strip()
            or len(self.job_id) > 64
        ):
            raise ValueError("任务 ID 无效")
        if isinstance(self.priority, bool) or not isinstance(self.priority, int):
            raise ValueError("任务优先级必须为整数")
        if (
            not isinstance(self.state, str)
            or not self.state
            or self.state != self.state.strip().lower()
            or len(self.state) > 40
        ):
            raise ValueError("任务状态无效")


@dataclass(frozen=True)
class QueueProjectionResult:
    """提交事件到调度队列的投影结果。"""

    entry: QueueEntryRecord | None
    created: bool
    ignored_reason: str = ""


def project_submitted_training_job(
    repository: SchedulerDataRepository,
    submission: SubmittedTrainingJob,
) -> QueueProjectionResult:
    """幂等写入已提交任务的队列投影。

    只有 ``queued`` 状态可进入调度队列。跨插件通知和调度 tick 必须由
    调用方在本函数成功返回后的提交后路径处理。
    """
    if submission.state != "queued":
        return QueueProjectionResult(
            entry=None,
            created=False,
            ignored_reason="not_queued",
        )
    entry = repository.upsert_submitted_queue_entry(
        job_id=submission.job_id,
        priority=submission.priority,
    )
    return QueueProjectionResult(entry=entry, created=entry.created)


__all__ = [
    "QueueProjectionResult",
    "SubmittedTrainingJob",
    "project_submitted_training_job",
]
