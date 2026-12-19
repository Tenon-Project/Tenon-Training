"""单条非 gang 队列的 declaration-only V3 调度准备路径。"""

from __future__ import annotations

from .pool_scope import PoolScope

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from re import fullmatch
from unicodedata import category as unicode_category

from src.plugin_sdk.workload import ALLOWED_RUNNER_KINDS

from ..compute_resources import ComputePlacement
from ..repositories import (
    GpuAllocationRecord,
    QueueDispatchAcknowledgeResult,
    QueueEntryRecord,
    SchedulerDataRepository,
    SingleEntryDispatchCandidate,
)
from .allocation_v3 import (
    GpuCapacityUnavailable,
    SingleNodeGpuAllocationRequest,
    SingleNodeQueueAllocationResult,
    claim_and_reserve_single_node_gpu_allocation,
)


class RetryableDispatchResolutionError(RuntimeError):
    """外部 resolver 明确声明本次失败可安全重试。"""


def _strict_text(
    value: object,
    *,
    field_name: str,
    max_characters: int,
    allow_empty: bool = False,
    identity: bool = False,
) -> str:
    if type(value) is not str or value != value.strip():
        raise ValueError(f"{field_name} 无效")
    if not allow_empty and not value:
        raise ValueError(f"{field_name} 无效")
    if len(value) > max_characters:
        raise ValueError(f"{field_name} 过长")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} 必须是有效 UTF-8") from exc
    for character in value:
        codepoint = ord(character)
        if (
            codepoint < 32
            or 127 <= codepoint <= 159
            or unicode_category(character) in {"Cc", "Cf", "Cs"}
            or (identity and character.isspace())
        ):
            raise ValueError(f"{field_name} 包含不安全字符")
    return value


def _strict_identity(value: object, *, field_name: str, max_characters: int = 128) -> str:
    return _strict_text(
        value,
        field_name=field_name,
        max_characters=max_characters,
        identity=True,
    )


def _strict_exact_int(
    value: object,
    *,
    field_name: str,
    minimum: int,
    maximum: int,
) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{field_name} 无效")
    return value


def _strict_utc_datetime(value: object, *, field_name: str) -> datetime:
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


def _strict_nodes(value: object, *, field_name: str, allow_empty: bool) -> tuple[str, ...]:
    if type(value) is not tuple or (not allow_empty and not value):
        raise TypeError(f"{field_name} 必须是非空 tuple" if not allow_empty else f"{field_name} 必须是 tuple")
    nodes = tuple(
        _strict_identity(item, field_name=f"{field_name}[]", max_characters=64)
        for item in value
    )
    if len(nodes) != len(set(nodes)):
        raise ValueError(f"{field_name} 不能重复")
    return nodes


@dataclass(frozen=True)
class AuthoritativeSingleNodeJob:
    """training-core 已授权返回的最小单节点排队任务事实。"""

    job_id: str
    project_id: str
    job_version: int
    state: str
    runner_kind: str
    gpu_count: int
    gpu_vendor: str
    min_gpu_memory_bytes: int
    online_node_uuids: tuple[str, ...]
    node_uuids: tuple[str, ...] = ()
    mig_profile: str = ""
    # 'gpu'（缺省）| 'cpu'：CPU 任务为单节点执行槽，不产生任何 GPU 分配。
    gpu_request_kind: str = "gpu"
    gpu_model: str = ""
    compute: ComputePlacement | None = None
    scope: PoolScope | None = None

    def __post_init__(self) -> None:
        _strict_identity(self.job_id, field_name="任务 job_id", max_characters=64)
        _strict_identity(
            self.project_id,
            field_name="任务 project_id",
            max_characters=64,
        )
        _strict_exact_int(
            self.job_version,
            field_name="任务 job_version",
            minimum=0,
            maximum=2**63 - 1,
        )
        if type(self.state) is not str or self.state != "queued":
            raise ValueError("任务状态必须是 queued")
        if type(self.runner_kind) is not str or self.runner_kind not in ALLOWED_RUNNER_KINDS:
            raise ValueError("runner_kind 无效")
        _strict_exact_int(
            self.gpu_count,
            field_name="GPU 数量",
            minimum=1,
            maximum=500,
        )
        _strict_text(
            self.gpu_vendor,
            field_name="GPU 厂商",
            max_characters=32,
        )
        _strict_exact_int(
            self.min_gpu_memory_bytes,
            field_name="GPU 最小显存",
            minimum=0,
            maximum=2**63 - 1,
        )
        if self.gpu_request_kind not in ("gpu", "cpu"):
            raise ValueError("任务资源请求 kind 只支持 gpu 或 cpu")
        if self.gpu_request_kind == "cpu":
            if self.gpu_count != 1:
                raise ValueError("CPU 任务 GPU 数量必须为 1")
            if self.gpu_vendor != "cpu":
                raise ValueError("CPU 任务厂商必须为 cpu")
            if self.min_gpu_memory_bytes != 0:
                raise ValueError("CPU 任务不允许申请显存")
            if self.mig_profile:
                raise ValueError("CPU 任务不允许 MIG profile")
        online_nodes = _strict_nodes(
            self.online_node_uuids,
            field_name="在线节点",
            allow_empty=False,
        )
        constrained_nodes = _strict_nodes(
            self.node_uuids,
            field_name="节点约束",
            allow_empty=True,
        )
        if len(constrained_nodes) > 1:
            raise ValueError("只接受单节点任务")
        if set(constrained_nodes) - set(online_nodes):
            raise ValueError("节点约束包含未知在线节点")
        _strict_text(
            self.gpu_model,
            field_name="GPU 型号",
            max_characters=256,
            allow_empty=True,
        )
        _strict_text(
            self.mig_profile,
            field_name="MIG profile",
            max_characters=32,
            allow_empty=True,
        )

    @property
    def expected_allocation_count(self) -> int:
        """派发应产生的 GPU 分配数量：CPU 任务恒为 0。"""
        return 0 if self.gpu_request_kind == "cpu" else self.gpu_count

    def allocation_request(self) -> SingleNodeGpuAllocationRequest:
        return SingleNodeGpuAllocationRequest(
            job_id=self.job_id,
            count=self.gpu_count,
            vendor=self.gpu_vendor,
            min_memory_bytes=self.min_gpu_memory_bytes,
            online_node_uuids=self.online_node_uuids,
            node_uuids=self.node_uuids,
            mig_profile=self.mig_profile,
            kind=self.gpu_request_kind,
            model=self.gpu_model,
            compute=self.compute,
            scope=self.scope,
        )


@dataclass(frozen=True)
class RunnerSelection:
    job_id: str
    runner_kind: str
    runner_plugin_id: str

    def __post_init__(self) -> None:
        _strict_identity(self.job_id, field_name="runner job_id", max_characters=64)
        if type(self.runner_kind) is not str or self.runner_kind not in ALLOWED_RUNNER_KINDS:
            raise ValueError("runner 类型无效")
        plugin_id = _strict_identity(
            self.runner_plugin_id,
            field_name="runner 插件 ID",
            max_characters=128,
        )
        if fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,126}[a-z0-9])?", plugin_id) is None:
            raise ValueError("runner 插件 ID 无效")


@dataclass(frozen=True)
class DispatchAllocation:
    allocation_id: str
    gpu_device_id: str
    mig_slice_id: str
    state: str

    def __post_init__(self) -> None:
        _strict_identity(self.allocation_id, field_name="allocation_id")
        _strict_identity(self.gpu_device_id, field_name="gpu_device_id")
        _strict_text(
            self.mig_slice_id,
            field_name="mig_slice_id",
            max_characters=128,
            allow_empty=True,
            identity=True,
        )
        if type(self.state) is not str or self.state not in {"reserved", "active"}:
            raise ValueError("allocation state 无效")


@dataclass(frozen=True)
class SingleEntryDispatchIntent:
    entry_id: str
    job_id: str
    project_id: str
    job_version: int
    entry_version: int
    transitioned_at: datetime
    runner_kind: str
    runner_plugin_id: str
    node_uuid: str
    allocations: tuple[DispatchAllocation, ...]

    def __post_init__(self) -> None:
        _strict_identity(self.entry_id, field_name="intent entry_id")
        _strict_identity(self.job_id, field_name="intent job_id", max_characters=64)
        _strict_identity(
            self.project_id,
            field_name="intent project_id",
            max_characters=64,
        )
        _strict_exact_int(
            self.job_version,
            field_name="intent job_version",
            minimum=0,
            maximum=2**63 - 1,
        )
        _strict_exact_int(
            self.entry_version,
            field_name="intent entry_version",
            minimum=1,
            maximum=2**63 - 1,
        )
        _strict_utc_datetime(
            self.transitioned_at,
            field_name="intent transitioned_at",
        )
        if type(self.runner_kind) is not str or self.runner_kind not in ALLOWED_RUNNER_KINDS:
            raise ValueError("intent runner 类型无效")
        RunnerSelection(self.job_id, self.runner_kind, self.runner_plugin_id)
        _strict_identity(self.node_uuid, field_name="intent node_uuid", max_characters=64)
        if (
            type(self.allocations) is not tuple
            or not 0 <= len(self.allocations) <= 500
            or any(type(item) is not DispatchAllocation for item in self.allocations)
        ):
            raise ValueError("intent allocations 无效")
        ids = tuple(item.allocation_id for item in self.allocations)
        pairs = tuple((item.gpu_device_id, item.mig_slice_id) for item in self.allocations)
        if len(ids) != len(set(ids)) or len(pairs) != len(set(pairs)):
            raise ValueError("intent allocations 重复")


@dataclass(frozen=True)
class BlockedNoRunnerIntent:
    entry_id: str
    job_id: str
    entry_version: int
    runner_kind: str

    def __post_init__(self) -> None:
        _strict_identity(self.entry_id, field_name="blocked entry_id")
        _strict_identity(self.job_id, field_name="blocked job_id", max_characters=64)
        _strict_exact_int(
            self.entry_version,
            field_name="blocked entry_version",
            minimum=1,
            maximum=2**63 - 1,
        )
        if type(self.runner_kind) is not str or self.runner_kind not in ALLOWED_RUNNER_KINDS:
            raise ValueError("blocked runner 类型无效")


@dataclass(frozen=True)
class SingleEntryDispatchOutcome:
    entry_id: str
    job_id: str
    status: str
    intent: SingleEntryDispatchIntent | None
    reservation_retained: bool
    blocked_no_runner_intent: BlockedNoRunnerIntent | None = None

    def __post_init__(self) -> None:
        _strict_identity(self.entry_id, field_name="outcome entry_id")
        _strict_identity(self.job_id, field_name="outcome job_id", max_characters=64)
        if type(self.status) is not str or self.status not in {
            "prepared",
            "replayed",
            "no_capacity",
            "blocked_no_runner",
            "retryable",
        }:
            raise ValueError("outcome status 无效")
        if type(self.reservation_retained) is not bool:
            raise TypeError("reservation_retained 必须是 bool")
        if self.status in {"prepared", "replayed"}:
            if type(self.intent) is not SingleEntryDispatchIntent or not self.reservation_retained:
                raise ValueError("dispatch outcome 组合无效")
            if (
                self.intent.entry_id != self.entry_id
                or self.intent.job_id != self.job_id
            ):
                raise ValueError("dispatch outcome identity 无效")
        elif self.intent is not None:
            raise ValueError("非 dispatch outcome 不得携带 intent")
        if self.status in {"no_capacity", "blocked_no_runner"} and self.reservation_retained:
            raise ValueError("dispatch outcome reservation 标志无效")
        if self.status == "blocked_no_runner":
            blocked = self.blocked_no_runner_intent
            if (
                type(blocked) is not BlockedNoRunnerIntent
                or blocked.entry_id != self.entry_id
                or blocked.job_id != self.job_id
            ):
                raise ValueError("blocked_no_runner outcome intent 无效")
        elif self.blocked_no_runner_intent is not None:
            raise ValueError("非 blocked outcome 不得携带 blocked intent")


@dataclass(frozen=True)
class DispatchAcknowledgement:
    entry_id: str
    job_id: str
    state: str
    version: int
    replayed: bool

    def __post_init__(self) -> None:
        _strict_identity(self.entry_id, field_name="ack entry_id")
        _strict_identity(self.job_id, field_name="ack job_id", max_characters=64)
        if type(self.state) is not str or self.state != "dispatched":
            raise ValueError("ack state 必须是 dispatched")
        _strict_exact_int(
            self.version,
            field_name="ack version",
            minimum=1,
            maximum=2**63 - 1,
        )
        if type(self.replayed) is not bool:
            raise TypeError("ack replayed 必须是 bool")


def _validated_candidate(candidate: object) -> SingleEntryDispatchCandidate:
    if type(candidate) is not SingleEntryDispatchCandidate:
        raise TypeError("candidate 必须是 SingleEntryDispatchCandidate")
    return SingleEntryDispatchCandidate(
        id=candidate.id,
        job_id=candidate.job_id,
        priority=candidate.priority,
        submitted_at=candidate.submitted_at,
        state=candidate.state,
        attempts=candidate.attempts,
        last_error=candidate.last_error,
        state_changed_at=candidate.state_changed_at,
        version=candidate.version,
    )


def _validated_job(job: object, *, expected_job_id: str) -> AuthoritativeSingleNodeJob:
    if type(job) is not AuthoritativeSingleNodeJob:
        raise ValueError("authoritative job resolver 结果无效")
    validated = AuthoritativeSingleNodeJob(
        job_id=job.job_id,
        project_id=job.project_id,
        job_version=job.job_version,
        state=job.state,
        runner_kind=job.runner_kind,
        gpu_count=job.gpu_count,
        gpu_vendor=job.gpu_vendor,
        min_gpu_memory_bytes=job.min_gpu_memory_bytes,
        online_node_uuids=job.online_node_uuids,
        node_uuids=job.node_uuids,
        mig_profile=job.mig_profile,
        gpu_request_kind=job.gpu_request_kind,
        gpu_model=job.gpu_model,
        compute=job.compute,
        scope=job.scope,
    )
    if validated.job_id != expected_job_id:
        raise ValueError("authoritative job 与 QueueEntry 不匹配")
    return validated


def _validated_runner(
    runner: object,
    *,
    job: AuthoritativeSingleNodeJob,
) -> RunnerSelection:
    if type(runner) is not RunnerSelection:
        raise ValueError("runner resolver 结果无效")
    validated = RunnerSelection(
        job_id=runner.job_id,
        runner_kind=runner.runner_kind,
        runner_plugin_id=runner.runner_plugin_id,
    )
    if validated.job_id != job.job_id or validated.runner_kind != job.runner_kind:
        raise ValueError("runner resolver identity 无效")
    return validated


def _validated_preparation(
    result: object,
    *,
    candidate: SingleEntryDispatchCandidate,
    job: AuthoritativeSingleNodeJob,
    runner: RunnerSelection,
) -> SingleEntryDispatchIntent:
    if type(result) is not SingleNodeQueueAllocationResult:
        raise ValueError("单条 dispatch 准备结果无效")
    entry = result.entry
    transitioned_at = _strict_utc_datetime(
        entry.state_changed_at,
        field_name="allocating state_changed_at",
    )
    expected_attempts = candidate.attempts + (1 if candidate.state == "waiting" else 0)
    expected_entry_version = (
        candidate.version
        if candidate.state == "allocating"
        else candidate.version + 1
    )
    if (
        type(entry) is not QueueEntryRecord
        or entry.id != candidate.id
        or entry.job_id != candidate.job_id
        or entry.priority != candidate.priority
        or entry.submitted_at != candidate.submitted_at
        or entry.state != "allocating"
        or entry.attempts != expected_attempts
        or entry.last_error != ""
        or entry.gang_id is not None
        or type(entry.version) is not int
        or entry.version != expected_entry_version
        or entry.created
        or (
            candidate.state == "allocating"
            and transitioned_at != candidate.state_changed_at
        )
        or type(result.node_uuid) is not str
        or result.node_uuid not in job.online_node_uuids
        or (job.node_uuids and result.node_uuid not in job.node_uuids)
        or type(result.allocations) is not tuple
        or len(result.allocations) != job.expected_allocation_count
        or type(result.already_claimed) is not bool
        or result.already_claimed is (candidate.state == "waiting")
    ):
        raise ValueError("单条 dispatch 准备结果无效")
    allocations: list[DispatchAllocation] = []
    for allocation in result.allocations:
        if (
            type(allocation) is not GpuAllocationRecord
            or allocation.job_id != job.job_id
            or allocation.state not in {"reserved", "active"}
            or allocation.released_at is not None
        ):
            raise ValueError("单条 dispatch allocation 结果无效")
        allocations.append(DispatchAllocation(
            allocation_id=allocation.id,
            gpu_device_id=allocation.gpu_device_id,
            mig_slice_id=allocation.mig_slice_id,
            state=allocation.state,
        ))
    return SingleEntryDispatchIntent(
        entry_id=entry.id,
        job_id=entry.job_id,
        project_id=job.project_id,
        job_version=job.job_version,
        entry_version=entry.version,
        transitioned_at=transitioned_at,
        runner_kind=runner.runner_kind,
        runner_plugin_id=runner.runner_plugin_id,
        node_uuid=result.node_uuid,
        allocations=tuple(allocations),
    )


def prepare_single_entry_dispatch(
    repository: SchedulerDataRepository,
    *,
    candidate: SingleEntryDispatchCandidate,
    resolve_job: Callable[[str], AuthoritativeSingleNodeJob | None],
    resolve_runner: Callable[[AuthoritativeSingleNodeJob], RunnerSelection | None],
) -> SingleEntryDispatchOutcome:
    """准备或重放一条本地分配；只返回提交后外部派发意图。"""

    current = _validated_candidate(candidate)
    try:
        raw_job = resolve_job(current.job_id)
    except RetryableDispatchResolutionError:
        return SingleEntryDispatchOutcome(
            current.id,
            current.job_id,
            "retryable",
            None,
            current.state == "allocating",
        )
    if raw_job is None:
        raise LookupError("authoritative job 不存在")
    authoritative_snapshot = _validated_job(
        raw_job,
        expected_job_id=current.job_id,
    )
    callback_job = _validated_job(
        authoritative_snapshot,
        expected_job_id=current.job_id,
    )
    try:
        raw_runner = resolve_runner(callback_job)
    except RetryableDispatchResolutionError:
        return SingleEntryDispatchOutcome(
            current.id,
            current.job_id,
            "retryable",
            None,
            current.state == "allocating",
        )
    callback_result_job = _validated_job(
        callback_job,
        expected_job_id=current.job_id,
    )
    if callback_result_job != authoritative_snapshot:
        raise ValueError("runner resolver 篡改 authoritative job")
    job = _validated_job(
        authoritative_snapshot,
        expected_job_id=current.job_id,
    )
    if raw_runner is None:
        if current.state == "allocating":
            return SingleEntryDispatchOutcome(
                current.id,
                current.job_id,
                "retryable",
                None,
                True,
            )
        committed = repository.block_waiting_single_entry_no_runner(
            entry_id=current.id,
            job_id=current.job_id,
            runner_kind=job.runner_kind,
            expected_version=current.version,
        )
        if (
            type(committed) is not QueueEntryRecord
            or committed.id != current.id
            or committed.job_id != current.job_id
            or committed.state != "done"
            or committed.attempts != current.attempts + 1
            or committed.last_error != f"no_runner:{job.runner_kind}"
            or committed.version != current.version + 1
            or committed.created
        ):
            raise ValueError("blocked_no_runner 提交结果无效")
        return SingleEntryDispatchOutcome(
            current.id,
            current.job_id,
            "blocked_no_runner",
            None,
            False,
            BlockedNoRunnerIntent(
                entry_id=committed.id,
                job_id=committed.job_id,
                entry_version=committed.version,
                runner_kind=job.runner_kind,
            ),
        )
    runner = _validated_runner(raw_runner, job=job)
    try:
        prepared = claim_and_reserve_single_node_gpu_allocation(
            repository,
            entry_id=current.id,
            request=job.allocation_request(),
            expected_entry_state=current.state,
            expected_entry_version=current.version,
        )
    except GpuCapacityUnavailable as exc:
        repository.record_capacity_wait(current, "capacity:" + exc.waiting_reason)
        return SingleEntryDispatchOutcome(
            current.id,
            current.job_id,
            "no_capacity",
            None,
            False,
        )
    intent = _validated_preparation(
        prepared,
        candidate=current,
        job=job,
        runner=runner,
    )
    return SingleEntryDispatchOutcome(
        current.id,
        current.job_id,
        "replayed" if current.state == "allocating" else "prepared",
        intent,
        True,
    )


def acknowledge_single_entry_dispatch(
    repository: SchedulerDataRepository,
    *,
    intent: SingleEntryDispatchIntent,
) -> DispatchAcknowledgement:
    """外部派发成功后严格确认本地队列；不执行任何外部副作用。"""

    if type(intent) is not SingleEntryDispatchIntent:
        raise TypeError("intent 必须是 SingleEntryDispatchIntent")
    if (
        type(intent.allocations) is not tuple
        or any(type(allocation) is not DispatchAllocation for allocation in intent.allocations)
    ):
        raise TypeError("intent allocations 必须是 exact DispatchAllocation tuple")
    validated_allocations = tuple(
        DispatchAllocation(
            allocation_id=allocation.allocation_id,
            gpu_device_id=allocation.gpu_device_id,
            mig_slice_id=allocation.mig_slice_id,
            state=allocation.state,
        )
        for allocation in intent.allocations
    )
    current_intent = SingleEntryDispatchIntent(
        entry_id=intent.entry_id,
        job_id=intent.job_id,
        project_id=intent.project_id,
        job_version=intent.job_version,
        entry_version=intent.entry_version,
        transitioned_at=_strict_utc_datetime(
            intent.transitioned_at,
            field_name="intent transitioned_at",
        ),
        runner_kind=intent.runner_kind,
        runner_plugin_id=intent.runner_plugin_id,
        node_uuid=intent.node_uuid,
        allocations=validated_allocations,
    )
    result = repository.acknowledge_single_entry_dispatch(
        entry_id=current_intent.entry_id,
        job_id=current_intent.job_id,
        expected_version=current_intent.entry_version,
        expected_allocations=tuple(
            (
                allocation.allocation_id,
                allocation.gpu_device_id,
                allocation.mig_slice_id,
                allocation.state,
            )
            for allocation in current_intent.allocations
        ),
    )
    if type(result) is not QueueDispatchAcknowledgeResult:
        raise ValueError("dispatch ack 仓储结果无效")
    entry = result.entry
    if (
        type(entry) is not QueueEntryRecord
        or entry.id != current_intent.entry_id
        or entry.job_id != current_intent.job_id
        or entry.state != "dispatched"
        or entry.version != current_intent.entry_version + 1
        or entry.state_changed_at is None
        or entry.state_changed_at.tzinfo is None
        or entry.state_changed_at.utcoffset() is None
        or entry.created
        or type(result.replayed) is not bool
    ):
        raise ValueError("dispatch ack 仓储结果无效")
    return DispatchAcknowledgement(
        entry_id=entry.id,
        job_id=entry.job_id,
        state=entry.state,
        version=entry.version,
        replayed=result.replayed,
    )


__all__ = (
    "AuthoritativeSingleNodeJob",
    "BlockedNoRunnerIntent",
    "DispatchAcknowledgement",
    "DispatchAllocation",
    "RetryableDispatchResolutionError",
    "RunnerSelection",
    "SingleEntryDispatchIntent",
    "SingleEntryDispatchOutcome",
    "acknowledge_single_entry_dispatch",
    "prepare_single_entry_dispatch",
)
