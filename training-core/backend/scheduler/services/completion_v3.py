"""训练任务终态的声明式队列完成用例。"""

from __future__ import annotations

from dataclasses import dataclass

from ..repositories import (
    CANCEL_INTENT_MARKER_PREFIX,
    QueueCompletionResult,
    SchedulerDataRepository,
)


_TERMINAL_STATES = frozenset({"completed", "failed", "cancelled", "preempted"})
_LAST_ERROR_MAX_CHARACTERS = 1_000
_LAST_ERROR_MAX_BYTES = 3_000


def _strict_job_id(value: object) -> str:
    """严格校验训练任务 ID：非空、无空白、长度与字符集受限且可 UTF-8 编码。"""
    if (
        type(value) is not str
        or not value
        or value != value.strip()
        or len(value) > 128
        or any(
            character.isspace()
            or ord(character) < 32
            or ord(character) == 127
            for character in value
        )
    ):
        raise ValueError("训练任务 ID 无效")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("训练任务 ID 必须是有效 UTF-8 文本") from exc
    return value


def _strict_last_error(value: object) -> str:
    """严格校验终态原因文本：限制字符与 UTF-8 字节长度，且不得使用保留取消 marker。"""
    if (
        type(value) is not str
        or len(value) > _LAST_ERROR_MAX_CHARACTERS
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise ValueError("训练任务终态原因无效")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("训练任务终态原因必须是有效 UTF-8 文本") from exc
    if len(encoded) > _LAST_ERROR_MAX_BYTES:
        raise ValueError("训练任务终态原因超过 UTF-8 字节上限")
    if value.startswith(CANCEL_INTENT_MARKER_PREFIX):
        raise ValueError("训练任务终态原因使用了保留取消 marker")
    return value


@dataclass(frozen=True)
class TerminalJobCompletion:
    """训练任务终态完成的入参快照，构造时即完成严格校验。"""

    job_id: str
    state: str
    last_error: str = ""

    def __post_init__(self) -> None:
        """校验任务 ID、终态取值与终态原因是否合法。"""
        _strict_job_id(self.job_id)
        if type(self.state) is not str or self.state not in _TERMINAL_STATES:
            raise ValueError("训练任务终态无效")
        _strict_last_error(self.last_error)


@dataclass(frozen=True)
class TerminalJobCompletionResult:
    """终态完成结果：队列完成记录与其对应的任务终态。"""

    completion: QueueCompletionResult
    state: str

    def __post_init__(self) -> None:
        """按字段重建队列完成结果以验证未被篡改，并校验终态取值。"""
        if type(self.completion) is not QueueCompletionResult:
            raise ValueError("队列完成结果类型无效")
        rebuilt = QueueCompletionResult(
            job_id=self.completion.job_id,
            entry=self.completion.entry,
            released_allocations=self.completion.released_allocations,
            settle_budget_after_commit=self.completion.settle_budget_after_commit,
            already_done=self.completion.already_done,
        )
        if self.completion != rebuilt:
            raise ValueError("队列完成结果重建不一致")
        if type(self.state) is not str or self.state not in _TERMINAL_STATES:
            raise ValueError("训练任务终态结果无效")


def complete_terminal_job(
    repository: SchedulerDataRepository,
    *,
    completion: TerminalJobCompletion,
) -> TerminalJobCompletionResult:
    """原子完成队列投影与 GPU 回收，并返回提交后预算结算意图。

    Args:
        repository: 调度器声明式数据仓储。
        completion: 已通过严格校验的终态完成入参。

    Returns:
        终态完成结果，其队列记录身份与终态原因必须与入参一致。

    Raises:
        TypeError: completion 不是 TerminalJobCompletion 实例。
        ValueError: 仓储结果类型非法、身份或终态原因不匹配。
    """
    if type(completion) is not TerminalJobCompletion:
        raise TypeError("completion 必须是 TerminalJobCompletion")
    queue_completion = repository.complete_terminal_queue_entry(
        job_id=completion.job_id,
        last_error=completion.last_error,
    )
    if type(queue_completion) is not QueueCompletionResult:
        raise ValueError("队列完成仓储结果类型无效")
    queue_completion = QueueCompletionResult(
        job_id=queue_completion.job_id,
        entry=queue_completion.entry,
        released_allocations=queue_completion.released_allocations,
        settle_budget_after_commit=queue_completion.settle_budget_after_commit,
        already_done=queue_completion.already_done,
    )
    if (
        queue_completion.job_id != completion.job_id
        or queue_completion.entry.job_id != completion.job_id
        or (
            not queue_completion.already_done
            and queue_completion.entry.last_error != completion.last_error
        )
    ):
        raise ValueError("队列完成仓储结果身份或终态原因不匹配")
    return TerminalJobCompletionResult(
        completion=queue_completion,
        state=completion.state,
    )


__all__ = (
    "TerminalJobCompletion",
    "TerminalJobCompletionResult",
    "complete_terminal_job",
)
