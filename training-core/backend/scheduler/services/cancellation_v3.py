"""训练任务取消的声明式队列用例。"""

from __future__ import annotations

from dataclasses import dataclass

from ..repositories import (
    GangCancellationResult,
    QueueCancellationResult,
    SchedulerDataRepository,
)


def _strict_job_id(value: object) -> str:
    """严格校验训练任务 ID：非空、无空白字符、长度受限且可 UTF-8 编码。"""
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


@dataclass(frozen=True)
class JobCancellationRequest:
    """取消请求的入参快照，构造时即校验任务 ID。"""

    job_id: str

    def __post_init__(self) -> None:
        """严格校验任务 ID 合法性。"""
        _strict_job_id(self.job_id)


@dataclass(frozen=True)
class JobCancellationResult:
    """单任务取消结果：队列取消记录及其提交后副作用意图。"""

    cancellation: QueueCancellationResult
    request_runner_cancellation_after_commit: bool
    settle_budget_after_commit: bool

    def __post_init__(self) -> None:
        """按字段重建队列取消结果，校验结果未被篡改且意图与仓储一致。"""
        if type(self.cancellation) is not QueueCancellationResult:
            raise ValueError("队列取消结果类型无效")
        rebuilt = QueueCancellationResult(
            job_id=self.cancellation.job_id,
            entry=self.cancellation.entry,
            previous_state=self.cancellation.previous_state,
            released_allocations=self.cancellation.released_allocations,
            request_runner_cancellation_after_commit=(
                self.cancellation.request_runner_cancellation_after_commit
            ),
            settle_budget_after_commit=self.cancellation.settle_budget_after_commit,
            already_done=self.cancellation.already_done,
        )
        if self.cancellation != rebuilt:
            raise ValueError("队列取消结果重建不一致")
        if (
            type(self.request_runner_cancellation_after_commit) is not bool
            or type(self.settle_budget_after_commit) is not bool
            or self.request_runner_cancellation_after_commit
            is not rebuilt.request_runner_cancellation_after_commit
            or self.settle_budget_after_commit
            is not rebuilt.settle_budget_after_commit
        ):
            raise ValueError("队列取消结果意图不一致")


@dataclass(frozen=True)
class GangAwareCancellationResult:
    """Gang 感知的取消结果：单任务与 gang 两条路径二选一，附提交后意图。"""

    job_id: str
    single: JobCancellationResult | None
    gang: GangCancellationResult | None
    runner_job_ids_after_commit: tuple[str, ...]
    release_rendezvous_after_commit: bool

    def __post_init__(self) -> None:
        """校验 single/gang 互斥、runner 任务 ID 唯一有序，且提交后意图与结果一致。"""
        _strict_job_id(self.job_id)
        if (self.single is None) is (self.gang is None):
            raise ValueError("取消结果必须精确包含 single 或 gang")
        if type(self.runner_job_ids_after_commit) is not tuple or any(
            type(job_id) is not str for job_id in self.runner_job_ids_after_commit
        ):
            raise TypeError("runner 取消任务必须是精确字符串 tuple")
        rebuilt_ids = tuple(_strict_job_id(job_id) for job_id in self.runner_job_ids_after_commit)
        if rebuilt_ids != tuple(sorted(set(rebuilt_ids))):
            raise ValueError("runner 取消任务必须唯一且有序")
        if type(self.release_rendezvous_after_commit) is not bool:
            raise TypeError("rendezvous 清理意图必须是精确 bool")
        if self.single is not None:
            if type(self.single) is not JobCancellationResult:
                raise TypeError("single 取消结果类型无效")
            if self.single.cancellation.job_id != self.job_id:
                raise ValueError("single 取消结果身份无效")
            expected_ids = (self.job_id,) if self.single.request_runner_cancellation_after_commit else ()
            if rebuilt_ids != expected_ids or self.release_rendezvous_after_commit:
                raise ValueError("single 取消提交后意图不一致")
        else:
            if type(self.gang) is not GangCancellationResult:
                raise TypeError("gang 取消结果类型无效")
            member_ids = tuple(sorted(member.job_id for member in self.gang.members))
            if rebuilt_ids != member_ids:
                raise ValueError("gang 取消成员意图不一致")
            if self.release_rendezvous_after_commit is not self.gang.release_rendezvous_after_commit:
                raise ValueError("gang rendezvous 清理意图不一致")


def request_job_cancellation(
    repository: SchedulerDataRepository,
    *,
    request: JobCancellationRequest,
) -> JobCancellationResult:
    """原子更新队列/GPU 状态，并将所有外部副作用保留为提交后意图。

    Args:
        repository: 调度器声明式数据仓储。
        request: 已通过严格校验的取消请求。

    Returns:
        单任务取消结果，其身份必须与请求任务一致。

    Raises:
        TypeError: request 不是 JobCancellationRequest 实例。
        ValueError: 仓储结果类型非法或身份不匹配。
    """
    if type(request) is not JobCancellationRequest:
        raise TypeError("request 必须是 JobCancellationRequest")
    cancellation = repository.cancel_queue_entry(job_id=request.job_id)
    if type(cancellation) is not QueueCancellationResult:
        raise ValueError("队列取消仓储结果类型无效")
    cancellation = QueueCancellationResult(
        job_id=cancellation.job_id,
        entry=cancellation.entry,
        previous_state=cancellation.previous_state,
        released_allocations=cancellation.released_allocations,
        request_runner_cancellation_after_commit=(
            cancellation.request_runner_cancellation_after_commit
        ),
        settle_budget_after_commit=cancellation.settle_budget_after_commit,
        already_done=cancellation.already_done,
    )
    if cancellation.job_id != request.job_id or cancellation.entry.job_id != request.job_id:
        raise ValueError("队列取消仓储结果身份不匹配")
    return JobCancellationResult(
        cancellation=cancellation,
        request_runner_cancellation_after_commit=(
            cancellation.request_runner_cancellation_after_commit
        ),
        settle_budget_after_commit=cancellation.settle_budget_after_commit,
    )


def request_job_or_gang_cancellation(
    repository: SchedulerDataRepository,
    *,
    request: JobCancellationRequest,
) -> GangAwareCancellationResult:
    """取消单任务或原子中止其所属 gang，并只返回提交后副作用意图。

    Args:
        repository: 调度器声明式数据仓储，必须是精确的 SchedulerDataRepository。
        request: 已通过严格校验的取消请求。

    Returns:
        Gang 感知取消结果：无 gang 时填 single，有 gang 时填 gang 并列出全部成员。

    Raises:
        TypeError: repository 或 request 类型不符。
        LookupError: 队列条目不存在。
        ValueError: 取消结果校验失败。
    """
    if type(repository) is not SchedulerDataRepository:
        raise TypeError("repository 必须是精确 SchedulerDataRepository")
    if type(request) is not JobCancellationRequest:
        raise TypeError("request 必须是 JobCancellationRequest")
    entry = repository.get_queue_entry_by_job(request.job_id)
    if entry is None:
        raise LookupError("队列条目不存在")
    if entry.gang_id is None:
        single = request_job_cancellation(repository, request=request)
        runner_ids = (
            (request.job_id,)
            if single.request_runner_cancellation_after_commit
            else ()
        )
        return GangAwareCancellationResult(
            job_id=request.job_id,
            single=single,
            gang=None,
            runner_job_ids_after_commit=runner_ids,
            release_rendezvous_after_commit=False,
        )
    gang = repository.abort_gang_and_release_members(entry.gang_id)
    return GangAwareCancellationResult(
        job_id=request.job_id,
        single=None,
        gang=gang,
        runner_job_ids_after_commit=tuple(sorted(member.job_id for member in gang.members)),
        release_rendezvous_after_commit=gang.release_rendezvous_after_commit,
    )


__all__ = (
    "GangAwareCancellationResult",
    "JobCancellationRequest",
    "JobCancellationResult",
    "request_job_cancellation",
    "request_job_or_gang_cancellation",
)
