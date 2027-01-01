"""声明式调度规划到单条准备的本地批量消费边界。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from src.plugin_sdk import Log

from ...exceptions import RunnerDatasetIntegrityError, RunnerDatasetLimitError
from ..repositories import (
    QueueEntryRecord,
    GpuAllocationSelection,
    QueueFailureResult,
    SchedulerDataRepository,
    SingleEntryDispatchCandidate,
)
from .scheduler_planning_v3 import SchedulerPlanningResult
from .scheduler_tick_v3 import (
    AuthoritativeSingleNodeJob,
    BlockedNoRunnerIntent,
    DispatchAllocation,
    RunnerSelection,
    SingleEntryDispatchIntent,
    SingleEntryDispatchOutcome,
    prepare_single_entry_dispatch,
)


_PREPARATION_FAILURE_CODE = "dispatch_prepare_failed"
_DATASET_LIMIT_FAILURE_CODE = "dataset_dispatch_limit"
_DATASET_INTEGRITY_FAILURE_CODE = "dataset_dispatch_integrity"
_PREPARATION_FAILURE_CODES = frozenset({_PREPARATION_FAILURE_CODE, _DATASET_LIMIT_FAILURE_CODE, _DATASET_INTEGRITY_FAILURE_CODE})


class JobNotDispatchableError(ValueError):
    """权威任务状态不是可派发状态（queued/allocating）。

    典型场景：core 对账器因无可用 Runner 把任务挂起为
    ``blocked_no_runner``。这是可恢复的中间态——Runner 上线后对账器会把
    任务转回 ``queued``，调度器随后正常派发；调用方应跳过本 tick 并降级
    日志，而不是当作失败重试刷屏。
    """


class DatasetPreparationPendingError(JobNotDispatchableError):
    """Dataset archive worker is not ready; no resource reservation is allowed."""

def _copy_exact_utc_datetime(value: object, *, field_name: str) -> datetime:
    """校验时间为精确 UTC datetime，并重建为规范 UTC 实例保留 fold 语义。"""
    if (
        type(value) is not datetime
        or value.tzinfo is None
        or value.utcoffset() != timedelta(0)
    ):
        raise ValueError(f"{field_name} 必须是精确 UTC datetime")
    return datetime(
        value.year,
        value.month,
        value.day,
        value.hour,
        value.minute,
        value.second,
        value.microsecond,
        tzinfo=timezone.utc,
        fold=value.fold,
    )


def _rebuild_candidate(value: object) -> SingleEntryDispatchCandidate:
    """按字段深重建规划候选，确保下游拿到的是未被篡改的副本。"""
    if type(value) is not SingleEntryDispatchCandidate:
        raise TypeError("candidate 必须是精确 SingleEntryDispatchCandidate")
    return SingleEntryDispatchCandidate(
        id=value.id,
        job_id=value.job_id,
        priority=value.priority,
        submitted_at=value.submitted_at,
        state=value.state,
        attempts=value.attempts,
        last_error=value.last_error,
        state_changed_at=value.state_changed_at,
        version=value.version,
    )


def _rebuild_waiting_entry(value: object) -> QueueEntryRecord:
    """重建失败恢复后的 waiting 队列投影，要求无 gang 且非新建。

    Raises:
        TypeError: 输入不是精确的 QueueEntryRecord。
        ValueError: 队列投影带 gang 或标记为新建。
    """
    if type(value) is not QueueEntryRecord:
        raise TypeError("failure entry 必须是精确 QueueEntryRecord")
    candidate = SingleEntryDispatchCandidate(
        id=value.id,
        job_id=value.job_id,
        priority=value.priority,
        submitted_at=value.submitted_at,
        state=value.state,
        attempts=value.attempts,
        last_error=value.last_error,
        state_changed_at=value.state_changed_at,
        version=value.version,
    )
    if value.gang_id is not None or value.created is not False:
        raise ValueError("failure entry 队列投影无效")
    return QueueEntryRecord(
        id=candidate.id,
        job_id=candidate.job_id,
        priority=candidate.priority,
        submitted_at=candidate.submitted_at,
        state_changed_at=candidate.state_changed_at,
        state=candidate.state,
        attempts=candidate.attempts,
        last_error=candidate.last_error,
        gang_id=None,
        version=candidate.version,
        created=False,
    )


def _rebuild_outcome(
    value: object,
    *,
    candidate: SingleEntryDispatchCandidate,
) -> SingleEntryDispatchOutcome:
    """深重建准备结果，并核对身份、状态、intent 版本与 retryable 语义自洽。

    Args:
        value: 待重建的准备结果对象。
        candidate: 产生该结果的规划候选，作为一致性基准。

    Returns:
        重建后的 SingleEntryDispatchOutcome。

    Raises:
        TypeError: 结果、intent 或 allocation 类型不符。
        ValueError: 身份、状态、版本或 retryable 与规划候选不匹配。
    """
    if type(value) is not SingleEntryDispatchOutcome:
        raise TypeError("准备结果必须是精确 SingleEntryDispatchOutcome")
    if value.intent is None:
        intent = None
    else:
        if type(value.intent) is not SingleEntryDispatchIntent:
            raise TypeError("准备 intent 必须是精确 SingleEntryDispatchIntent")
        if type(value.intent.allocations) is not tuple:
            raise TypeError("准备 intent allocations 必须是精确 tuple")
        allocations: list[DispatchAllocation] = []
        for allocation in value.intent.allocations:
            if type(allocation) is not DispatchAllocation:
                raise TypeError("准备 allocation 必须是精确 DispatchAllocation")
            allocations.append(DispatchAllocation(
                allocation_id=allocation.allocation_id,
                gpu_device_id=allocation.gpu_device_id,
                mig_slice_id=allocation.mig_slice_id,
                state=allocation.state,
            ))
        intent = SingleEntryDispatchIntent(
            entry_id=value.intent.entry_id,
            job_id=value.intent.job_id,
            project_id=value.intent.project_id,
            job_version=value.intent.job_version,
            entry_version=value.intent.entry_version,
            transitioned_at=_copy_exact_utc_datetime(
                value.intent.transitioned_at,
                field_name="准备 intent transitioned_at",
            ),
            runner_kind=value.intent.runner_kind,
            runner_plugin_id=value.intent.runner_plugin_id,
            node_uuid=value.intent.node_uuid,
            allocations=tuple(allocations),
        )
    if value.blocked_no_runner_intent is None:
        blocked = None
    else:
        if type(value.blocked_no_runner_intent) is not BlockedNoRunnerIntent:
            raise TypeError("blocked intent 必须是精确 BlockedNoRunnerIntent")
        blocked = BlockedNoRunnerIntent(
            entry_id=value.blocked_no_runner_intent.entry_id,
            job_id=value.blocked_no_runner_intent.job_id,
            entry_version=value.blocked_no_runner_intent.entry_version,
            runner_kind=value.blocked_no_runner_intent.runner_kind,
        )
    rebuilt = SingleEntryDispatchOutcome(
        entry_id=value.entry_id,
        job_id=value.job_id,
        status=value.status,
        intent=intent,
        reservation_retained=value.reservation_retained,
        blocked_no_runner_intent=blocked,
    )
    if rebuilt.entry_id != candidate.id or rebuilt.job_id != candidate.job_id:
        raise ValueError("准备结果与规划候选身份不匹配")
    if (
        (candidate.state == "waiting" and rebuilt.status == "replayed")
        or (
            candidate.state == "allocating"
            and rebuilt.status not in {"replayed", "no_capacity", "retryable"}
        )
    ):
        raise ValueError("准备结果与规划候选状态不匹配")
    if rebuilt.intent is not None:
        expected_intent_version = (
            candidate.version
            if candidate.state == "allocating"
            else candidate.version + 1
        )
        if rebuilt.intent.entry_version != expected_intent_version:
            raise ValueError("准备 intent 版本与规划候选不匹配")
    if (
        rebuilt.blocked_no_runner_intent is not None
        and rebuilt.blocked_no_runner_intent.entry_version != candidate.version + 1
    ):
        raise ValueError("blocked intent 版本与规划候选不匹配")
    if rebuilt.status == "retryable" and (
        rebuilt.reservation_retained is not (candidate.state == "allocating")
    ):
        raise ValueError("retryable 结果与规划候选状态不匹配")
    return rebuilt


class SchedulerPreparationFailure(tuple):
    """单个规划候选已完成本地失败恢复的不可变结果。"""

    __slots__ = ()

    def __new__(
        cls: type[SchedulerPreparationFailure],
        candidate: SingleEntryDispatchCandidate,
        error_code: str,
        entry: QueueEntryRecord,
        released_allocations: int,
    ) -> SchedulerPreparationFailure:
        """创建不保留异常对象的精确失败结果。

        Args:
            candidate: 触发失败的规划候选。
            error_code: 固定的非敏感错误码，须在允许集合内。
            entry: 失败恢复提交后的队列投影。
            released_allocations: 同事务释放的 GPU 分配数量。

        Returns:
            不持有原始异常对象的冻结失败结果。

        Raises:
            TypeError: 尝试子类化。
            ValueError: 错误码非法、释放数越界，或队列投影不符合三种合法失败形态。
        """
        if cls is not SchedulerPreparationFailure:
            raise TypeError("SchedulerPreparationFailure 不允许子类")
        rebuilt_candidate = _rebuild_candidate(candidate)
        if type(error_code) is not str or error_code not in _PREPARATION_FAILURE_CODES:
            raise ValueError("preparation failure error_code 无效")
        rebuilt_entry = _rebuild_waiting_entry(entry)
        if (
            type(released_allocations) is not int
            or not 0 <= released_allocations <= 500
        ):
            raise ValueError("preparation failure released_allocations 无效")
        identity_mismatch = (
            rebuilt_entry.id != rebuilt_candidate.id
            or rebuilt_entry.job_id != rebuilt_candidate.job_id
            or rebuilt_entry.priority != rebuilt_candidate.priority
            or rebuilt_entry.submitted_at != rebuilt_candidate.submitted_at
            or rebuilt_entry.state != "waiting"
            or rebuilt_entry.last_error != error_code
        )
        waiting_before_claim_failure = (
            rebuilt_candidate.state == "waiting"
            and rebuilt_entry.attempts == rebuilt_candidate.attempts + 1
            and rebuilt_entry.version == rebuilt_candidate.version + 1
            and rebuilt_entry.state_changed_at == rebuilt_candidate.state_changed_at
            and released_allocations == 0
        )
        waiting_committed_then_failed = (
            rebuilt_candidate.state == "waiting"
            and rebuilt_entry.attempts == rebuilt_candidate.attempts + 2
            and rebuilt_entry.version == rebuilt_candidate.version + 2
            and rebuilt_entry.state_changed_at is not None
            and rebuilt_entry.state_changed_at != rebuilt_candidate.state_changed_at
            and released_allocations >= 1
        )
        allocating_failure = (
            rebuilt_candidate.state == "allocating"
            and rebuilt_entry.attempts == rebuilt_candidate.attempts + 1
            and rebuilt_entry.version
            in {rebuilt_candidate.version + 1, rebuilt_candidate.version + 2}
            and rebuilt_entry.state_changed_at is not None
            and rebuilt_entry.state_changed_at != rebuilt_candidate.state_changed_at
            and 0 <= released_allocations <= 500
        )
        if identity_mismatch or not (
            waiting_before_claim_failure
            or waiting_committed_then_failed
            or allocating_failure
        ):
            raise ValueError("preparation failure 队列投影无效")
        return tuple.__new__(
            cls,
            (
                rebuilt_candidate,
                error_code,
                rebuilt_entry,
                released_allocations,
            ),
        )

    @property
    def candidate(self) -> SingleEntryDispatchCandidate:
        """返回规划候选身份。"""

        return self[0]

    @property
    def error_code(self) -> str:
        """返回固定的非敏感错误码。"""

        return self[1]

    @property
    def entry(self) -> QueueEntryRecord:
        """返回失败恢复提交后的队列投影。"""

        return self[2]

    @property
    def released_allocations(self) -> int:
        """返回同事务释放的 GPU 分配数量。"""

        return self[3]


class SchedulerPreparationCounts(tuple):
    """准备批次各状态的严格冻结计数。"""

    __slots__ = ()

    def __new__(
        cls: type[SchedulerPreparationCounts],
        scanned: int,
        prepared: int,
        replayed: int,
        no_capacity: int,
        blocked_no_runner: int,
        retryable: int,
        failed: int,
    ) -> SchedulerPreparationCounts:
        """验证 exact 计数及总数不变量并创建冻结值。

        Args:
            scanned: 扫描的规划候选总数。
            prepared: 新准备成功数。
            replayed: 重放成功数。
            no_capacity: 容量不足数。
            blocked_no_runner: 缺少 runner 的阻断数。
            retryable: 显式可重试数。
            failed: 本地恢复失败数。

        Returns:
            各状态计数均落在 0..150 且总和等于 scanned 的冻结计数。

        Raises:
            TypeError: 尝试子类化。
            ValueError: 计数非精确整数、越界或与 scanned 不一致。
        """
        if cls is not SchedulerPreparationCounts:
            raise TypeError("SchedulerPreparationCounts 不允许子类")
        values = (
            scanned,
            prepared,
            replayed,
            no_capacity,
            blocked_no_runner,
            retryable,
            failed,
        )
        if any(type(value) is not int or not 0 <= value <= 150 for value in values):
            raise ValueError("preparation counts 必须是 0 到 150 的精确整数")
        if sum(values[1:]) != scanned:
            raise ValueError("preparation counts 与 scanned 不一致")
        return tuple.__new__(cls, values)

    @property
    def scanned(self) -> int:
        """返回扫描的规划候选数。"""

        return self[0]

    @property
    def prepared(self) -> int:
        """返回新准备成功数。"""

        return self[1]

    @property
    def replayed(self) -> int:
        """返回重放成功数。"""

        return self[2]

    @property
    def no_capacity(self) -> int:
        """返回容量不足数。"""

        return self[3]

    @property
    def blocked_no_runner(self) -> int:
        """返回缺少 runner 的阻断数。"""

        return self[4]

    @property
    def retryable(self) -> int:
        """返回显式可重试数。"""

        return self[5]

    @property
    def failed(self) -> int:
        """返回本地恢复失败数。"""

        return self[6]


def _rebuild_counts(value: object) -> SchedulerPreparationCounts:
    """重建计数对象，并核对底层 tuple 值与暴露字段完全一致。"""
    if type(value) is not SchedulerPreparationCounts:
        raise TypeError("counts 必须是精确 SchedulerPreparationCounts")
    raw_values = tuple(value)
    if len(raw_values) != 7:
        raise ValueError("preparation counts tuple shape 无效")
    exposed_values = (
        value.scanned,
        value.prepared,
        value.replayed,
        value.no_capacity,
        value.blocked_no_runner,
        value.retryable,
        value.failed,
    )
    if raw_values != exposed_values:
        raise ValueError("preparation counts 底层值与字段不一致")
    rebuilt = SchedulerPreparationCounts(
        scanned=exposed_values[0],
        prepared=exposed_values[1],
        replayed=exposed_values[2],
        no_capacity=exposed_values[3],
        blocked_no_runner=exposed_values[4],
        retryable=exposed_values[5],
        failed=exposed_values[6],
    )
    if tuple(rebuilt) != raw_values:
        raise ValueError("preparation counts 重建结果不一致")
    return rebuilt


class SchedulerPreparationBatch(tuple):
    """按规划顺序保存准备结果与本地恢复结果的不可变批次。"""

    __slots__ = ()

    def __new__(
        cls: type[SchedulerPreparationBatch],
        planned_candidates: tuple[SingleEntryDispatchCandidate, ...],
        items: tuple[SingleEntryDispatchOutcome | SchedulerPreparationFailure, ...],
        counts: SchedulerPreparationCounts,
    ) -> SchedulerPreparationBatch:
        """按规划候选重建、绑定并创建精确批次。

        Args:
            planned_candidates: 保持原规划顺序的候选证明。
            items: 与候选一一对应的准备结果或失败结果。
            counts: 各状态计数，必须与 items 实际状态分布一致。

        Returns:
            不可变的准备批次。

        Raises:
            TypeError: 尝试子类化、容器非精确 tuple 或 item 类型非法。
            ValueError: 候选身份不完整或重复、失败与候选不匹配、计数与 item 状态不一致。
        """
        if cls is not SchedulerPreparationBatch:
            raise TypeError("SchedulerPreparationBatch 不允许子类")
        if type(planned_candidates) is not tuple or type(items) is not tuple:
            raise TypeError("准备批次容器必须是精确 tuple")
        candidates = tuple(_rebuild_candidate(candidate) for candidate in planned_candidates)
        candidate_ids = tuple(candidate.id for candidate in candidates)
        candidate_jobs = tuple(candidate.job_id for candidate in candidates)
        if (
            len(candidate_ids) != len(set(candidate_ids))
            or len(candidate_jobs) != len(set(candidate_jobs))
            or len(items) != len(candidates)
        ):
            raise ValueError("准备批次候选身份必须完整且唯一")
        rebuilt_items: list[SingleEntryDispatchOutcome | SchedulerPreparationFailure] = []
        for candidate, item in zip(candidates, items, strict=True):
            if type(item) is SingleEntryDispatchOutcome:
                rebuilt_item: SingleEntryDispatchOutcome | SchedulerPreparationFailure = (
                    _rebuild_outcome(item, candidate=candidate)
                )
            elif type(item) is SchedulerPreparationFailure:
                rebuilt_item = SchedulerPreparationFailure(
                    candidate=item.candidate,
                    error_code=item.error_code,
                    entry=item.entry,
                    released_allocations=item.released_allocations,
                )
                if rebuilt_item.candidate != candidate:
                    raise ValueError("准备失败与规划候选身份不匹配")
            else:
                raise TypeError("准备批次 item 类型无效")
            rebuilt_items.append(rebuilt_item)
        rebuilt_counts = _rebuild_counts(counts)
        expected_counts = SchedulerPreparationCounts(
            scanned=len(rebuilt_items),
            prepared=sum(
                type(item) is SingleEntryDispatchOutcome and item.status == "prepared"
                for item in rebuilt_items
            ),
            replayed=sum(
                type(item) is SingleEntryDispatchOutcome and item.status == "replayed"
                for item in rebuilt_items
            ),
            no_capacity=sum(
                type(item) is SingleEntryDispatchOutcome and item.status == "no_capacity"
                for item in rebuilt_items
            ),
            blocked_no_runner=sum(
                type(item) is SingleEntryDispatchOutcome
                and item.status == "blocked_no_runner"
                for item in rebuilt_items
            ),
            retryable=sum(
                type(item) is SingleEntryDispatchOutcome and item.status == "retryable"
                for item in rebuilt_items
            ),
            failed=sum(
                type(item) is SchedulerPreparationFailure for item in rebuilt_items
            ),
        )
        if rebuilt_counts != expected_counts:
            raise ValueError("preparation counts 与批次 item 状态不一致")
        return tuple.__new__(
            cls,
            (
                candidates,
                tuple(rebuilt_items),
                rebuilt_counts,
            ),
        )

    @property
    def planned_candidates(self) -> tuple[SingleEntryDispatchCandidate, ...]:
        """返回深重建并保持原规划顺序的候选证明。"""

        return self[0]

    @property
    def items(
        self,
    ) -> tuple[SingleEntryDispatchOutcome | SchedulerPreparationFailure, ...]:
        """返回保持规划顺序的全部正常与失败结果。"""

        return self[1]

    @property
    def outcomes(self) -> tuple[SingleEntryDispatchOutcome, ...]:
        """返回正常准备结果。"""

        return tuple(
            item for item in self.items if type(item) is SingleEntryDispatchOutcome
        )

    @property
    def failures(self) -> tuple[SchedulerPreparationFailure, ...]:
        """返回已安全恢复的准备失败。"""

        return tuple(
            item for item in self.items if type(item) is SchedulerPreparationFailure
        )

    @property
    def counts(self) -> SchedulerPreparationCounts:
        """返回按批次 item 严格重建并校验的计数。"""

        return self[2]


def prepare_planned_single_entries(
    planning: SchedulerPlanningResult,
    repository: SchedulerDataRepository,
    *,
    resolve_job: Callable[[str], AuthoritativeSingleNodeJob | None],
    resolve_runner: Callable[[AuthoritativeSingleNodeJob], RunnerSelection | None],
    verify_gpu_selection: Callable[[str, tuple[GpuAllocationSelection, ...]], None] | None = None,
) -> SchedulerPreparationBatch:
    """按本地规划顺序逐一准备非 gang 队列候选。

    Args:
        planning: 本轮调度规划结果，提供有序派发候选。
        repository: 调度器声明式数据仓储。
        resolve_job: 按任务 ID 解析权威单节点任务的回调。
        resolve_runner: 为任务选定 runner 的回调。

    Returns:
        准备批次，逐项含正常结果或已安全恢复的失败结果及状态计数。

    Raises:
        TypeError: planning 或 repository 类型不符，或队列失败写入返回类型非法。
    """
    if type(planning) is not SchedulerPlanningResult:
        raise TypeError("planning 必须是精确 SchedulerPlanningResult")
    if type(repository) is not SchedulerDataRepository:
        raise TypeError("repository 必须是精确 SchedulerDataRepository")
    current = SchedulerPlanningResult(
        aging=planning.aging,
        fair_share=planning.fair_share,
        ordering=planning.ordering,
    )
    items: list[SingleEntryDispatchOutcome | SchedulerPreparationFailure] = []
    for candidate in current.ordering.dispatch_candidates:
        try:
            outcome = _rebuild_outcome(
                prepare_single_entry_dispatch(
                    repository,
                    candidate=candidate,
                    resolve_job=resolve_job,
                    resolve_runner=resolve_runner,
                    **({"verify_gpu_selection":verify_gpu_selection} if verify_gpu_selection is not None else {}),
                ),
                candidate=candidate,
            )
        except JobNotDispatchableError as exc:
            if isinstance(exc, DatasetPreparationPendingError):
                repository.record_capacity_wait(candidate, "preparation:正在准备数据集归档")
            # 权威任务处于不可派发态（节点离线、型号过滤为空、blocked_no_runner
            # 等）是可恢复中间态：条件恢复后任务自然重新可派发。这类原因每个 tick
            # 都会复现，所以不能走失败写入——那会累计 attempts（UI 显示
            # 「重试中（第 N 次）」）并刷新 state_changed_at（transitioned_at
            # 漂移会让 ensure 响应被判无效）。改成 retryable：不写库，allocating
            # 条目保留预留等待下一轮重放。
            Log.info(
                "[training-scheduler] job not dispatchable, waiting for "
                f"recovery: job_id={candidate.job_id} error={exc}"
            )
            items.append(SingleEntryDispatchOutcome(
                candidate.id,
                candidate.job_id,
                "retryable",
                None,
                candidate.state == "allocating",
            ))
        except Exception as exc:
            detail = (
                str(exc)
                if isinstance(exc, (RuntimeError, TypeError, ValueError))
                else ""
            )
            suffix = f": {detail[:240]}" if detail else ""
            Log.error(
                "[training-scheduler] dispatch preparation failed "
                f"job_id={candidate.job_id} error={type(exc).__name__}{suffix}"
            )
            failure_code = (
                _DATASET_LIMIT_FAILURE_CODE if isinstance(exc, RunnerDatasetLimitError)
                else _DATASET_INTEGRITY_FAILURE_CODE if isinstance(exc, RunnerDatasetIntegrityError)
                else _PREPARATION_FAILURE_CODE
            )
            raw_failure = repository.record_queue_entry_failure(
                candidate.id, error_message=failure_code,
            )
            if type(raw_failure) is not QueueFailureResult:
                raise TypeError("队列失败写入必须返回精确 QueueFailureResult")
            items.append(SchedulerPreparationFailure(
                candidate=candidate,
                error_code=failure_code,
                entry=raw_failure.entry,
                released_allocations=raw_failure.released_allocations,
            ))
        else:
            items.append(outcome)
    return SchedulerPreparationBatch(
        planned_candidates=current.ordering.dispatch_candidates,
        items=tuple(items),
        counts=SchedulerPreparationCounts(
            scanned=len(items),
            prepared=sum(
                type(item) is SingleEntryDispatchOutcome and item.status == "prepared"
                for item in items
            ),
            replayed=sum(
                type(item) is SingleEntryDispatchOutcome and item.status == "replayed"
                for item in items
            ),
            no_capacity=sum(
                type(item) is SingleEntryDispatchOutcome and item.status == "no_capacity"
                for item in items
            ),
            blocked_no_runner=sum(
                type(item) is SingleEntryDispatchOutcome
                and item.status == "blocked_no_runner"
                for item in items
            ),
            retryable=sum(
                type(item) is SingleEntryDispatchOutcome and item.status == "retryable"
                for item in items
            ),
            failed=sum(type(item) is SchedulerPreparationFailure for item in items),
        ),
    )


__all__ = (
    "SchedulerPreparationBatch",
    "SchedulerPreparationCounts",
    "SchedulerPreparationFailure",
    "prepare_planned_single_entries",
)
