"""声明式调度候选的重放优先与公平份额排序边界。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from unicodedata import category as unicode_category

from ..repositories import SchedulerDataRepository, SingleEntryDispatchCandidate
from .fair_share_v3 import FairShareResult


def _strict_identity(value: object, *, field_name: str) -> str:
    """严格校验标识字符串：非空、无空白与控制字符、长度受限且可 UTF-8 编码。"""
    if type(value) is not str or not value or value != value.strip() or len(value) > 128:
        raise ValueError(f"{field_name} 无效")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} 必须是有效 UTF-8") from exc
    for character in value:
        codepoint = ord(character)
        if (
            character.isspace()
            or codepoint < 32
            or 127 <= codepoint <= 159
            or unicode_category(character) in {"Cc", "Cf", "Cs"}
        ):
            raise ValueError(f"{field_name} 无效")
    return value


def _strict_limit(value: object, *, field_name: str) -> int:
    """严格校验批次上限为 1 到 150 之间的整数。"""
    if type(value) is not int or not 1 <= value <= 150:
        raise ValueError(f"{field_name} 必须在 1 到 150 之间")
    return value


def _strict_penalty(value: object, *, field_name: str) -> int:
    """严格校验罚分为 0 到 1000 之间的整数。"""
    if type(value) is not int or not 0 <= value <= 1_000:
        raise ValueError(f"{field_name} 无效")
    return value


def _strict_aware_datetime(value: object, *, field_name: str) -> datetime:
    """校验时间为带时区的精确 datetime 实例，拒绝 naive 时间。"""
    if type(value) is not datetime:
        raise ValueError(f"{field_name} 必须是 exact datetime")
    try:
        offset = value.utcoffset()
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 必须是带时区的 datetime") from exc
    if value.tzinfo is None or offset is None:
        raise ValueError(f"{field_name} 必须是带时区的 datetime")
    return value


class RetryableCandidateIdentityResolutionError(RuntimeError):
    """候选归属暂时不可解析，当前候选应延后到后续批次。"""


@dataclass(frozen=True)
class CandidateFairShareIdentity:
    """候选任务的公平份额归属：任务 ID、提交用户与所属项目。"""

    job_id: str
    submitted_by_user_id: int
    project_id: str

    def __post_init__(self) -> None:
        """严格校验任务 ID、提交用户 ID 与项目 ID。"""
        _strict_identity(self.job_id, field_name="候选任务 ID")
        if type(self.submitted_by_user_id) is not int or self.submitted_by_user_id <= 0:
            raise ValueError("候选提交用户 ID 无效")
        _strict_identity(self.project_id, field_name="候选项目 ID")


def _validated_candidate(
    candidate: object,
    *,
    expected_state: str,
) -> SingleEntryDispatchCandidate:
    """按字段重建候选对象以验证未被篡改，并核对状态与读取边界一致。

    Args:
        candidate: 待校验的原始候选对象。
        expected_state: 期望的状态取值。

    Returns:
        重建后的 SingleEntryDispatchCandidate。

    Raises:
        TypeError: candidate 不是精确的 SingleEntryDispatchCandidate。
        ValueError: 时间字段不带时区，或状态与期望不符。
    """
    if type(candidate) is not SingleEntryDispatchCandidate:
        raise TypeError("调度候选必须是精确 SingleEntryDispatchCandidate")
    _strict_aware_datetime(candidate.submitted_at, field_name="候选 submitted_at")
    if candidate.state_changed_at is not None:
        _strict_aware_datetime(
            candidate.state_changed_at,
            field_name="候选 state_changed_at",
        )
    validated = SingleEntryDispatchCandidate(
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
    if validated.state != expected_state:
        raise ValueError("调度候选状态与读取边界不匹配")
    return validated


def _validated_candidate_batch(
    value: object,
    *,
    expected_state: str,
    limit: int,
) -> tuple[SingleEntryDispatchCandidate, ...]:
    """校验候选批次：类型、上限、逐项合法性、身份唯一性与排序正确性。"""
    if type(value) is not tuple:
        raise TypeError("调度候选批次必须是精确 tuple")
    if len(value) > limit:
        raise ValueError("调度候选批次超过请求上限")
    candidates = tuple(
        _validated_candidate(candidate, expected_state=expected_state)
        for candidate in value
    )
    entry_ids = tuple(candidate.id for candidate in candidates)
    job_ids = tuple(candidate.job_id for candidate in candidates)
    if len(entry_ids) != len(set(entry_ids)) or len(job_ids) != len(set(job_ids)):
        raise ValueError("调度候选身份重复")
    if candidates != tuple(sorted(
        candidates,
        key=lambda item: (-item.priority, item.submitted_at, item.id),
    )):
        raise ValueError("调度候选批次排序无效")
    return candidates


@dataclass(frozen=True)
class RankedWaitingCandidate:
    """waiting 候选的排名结果：用户/项目罚分、实际罚分与有效优先级。"""

    candidate: SingleEntryDispatchCandidate
    user_penalty: int
    project_penalty: int
    applied_penalty: int
    effective_priority: int

    def __post_init__(self) -> None:
        """校验候选状态为 waiting、罚分区间合法，且有效优先级等于优先级减罚分。"""
        candidate = _validated_candidate(self.candidate, expected_state="waiting")
        user_penalty = _strict_penalty(self.user_penalty, field_name="用户罚分")
        project_penalty = _strict_penalty(self.project_penalty, field_name="项目罚分")
        applied_penalty = _strict_penalty(self.applied_penalty, field_name="应用罚分")
        if applied_penalty != max(user_penalty, project_penalty):
            raise ValueError("应用罚分必须是用户和项目罚分的最大值")
        if type(self.effective_priority) is not int:
            raise ValueError("有效优先级必须是精确整数")
        if self.effective_priority != candidate.priority - applied_penalty:
            raise ValueError("有效优先级与候选优先级和罚分不匹配")


@dataclass(frozen=True)
class SchedulerOrderingBatch:
    """调度排序批次：派发候选、waiting 排名与未解析任务 ID。"""

    dispatch_candidates: tuple[SingleEntryDispatchCandidate, ...]
    ranked_waiting_candidates: tuple[RankedWaitingCandidate, ...]
    unresolved_job_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        """校验批次上限、重放优先于 waiting、排名顺序与身份唯一性及前缀一致性。"""
        if type(self.dispatch_candidates) is not tuple:
            raise TypeError("派发候选必须是精确 tuple")
        if type(self.ranked_waiting_candidates) is not tuple:
            raise TypeError("waiting 排名必须是精确 tuple")
        if type(self.unresolved_job_ids) is not tuple:
            raise TypeError("未解析任务必须是精确 tuple")
        if (
            len(self.dispatch_candidates) > 150
            or len(self.ranked_waiting_candidates) > 150
            or len(self.unresolved_job_ids) > 150
            or len(self.ranked_waiting_candidates) + len(self.unresolved_job_ids) > 150
        ):
            raise ValueError("调度排序结果超过单批上限")

        dispatch: list[SingleEntryDispatchCandidate] = []
        waiting_seen = False
        for candidate in self.dispatch_candidates:
            if type(candidate) is not SingleEntryDispatchCandidate:
                raise TypeError("派发候选项类型无效")
            if candidate.state == "waiting":
                waiting_seen = True
            elif candidate.state == "allocating":
                if waiting_seen:
                    raise ValueError("重放候选必须先于 waiting 候选")
            else:
                raise ValueError("派发候选状态无效")
            dispatch.append(_validated_candidate(candidate, expected_state=candidate.state))

        ranked: list[RankedWaitingCandidate] = []
        for item in self.ranked_waiting_candidates:
            if type(item) is not RankedWaitingCandidate:
                raise TypeError("waiting 排名项类型无效")
            ranked.append(RankedWaitingCandidate(
                candidate=_validated_candidate(item.candidate, expected_state="waiting"),
                user_penalty=item.user_penalty,
                project_penalty=item.project_penalty,
                applied_penalty=item.applied_penalty,
                effective_priority=item.effective_priority,
            ))
        ranked_tuple = tuple(ranked)
        if ranked_tuple != tuple(sorted(
            ranked_tuple,
            key=lambda item: (
                -item.effective_priority,
                item.candidate.submitted_at,
                item.candidate.id,
            ),
        )):
            raise ValueError("waiting 排名顺序无效")
        ranked_ids = tuple(item.candidate.id for item in ranked_tuple)
        ranked_jobs = tuple(item.candidate.job_id for item in ranked_tuple)
        if len(ranked_ids) != len(set(ranked_ids)) or len(ranked_jobs) != len(set(ranked_jobs)):
            raise ValueError("waiting 排名身份重复")

        dispatch_tuple = tuple(dispatch)
        replay_tuple = tuple(
            candidate for candidate in dispatch_tuple if candidate.state == "allocating"
        )
        if replay_tuple != tuple(sorted(
            replay_tuple,
            key=lambda item: (-item.priority, item.submitted_at, item.id),
        )):
            raise ValueError("重放候选排序无效")
        dispatch_ids = tuple(candidate.id for candidate in dispatch_tuple)
        dispatch_jobs = tuple(candidate.job_id for candidate in dispatch_tuple)
        if len(dispatch_ids) != len(set(dispatch_ids)) or len(dispatch_jobs) != len(set(dispatch_jobs)):
            raise ValueError("派发候选身份重复")
        replay_ids = {candidate.id for candidate in replay_tuple}
        replay_jobs = {candidate.job_id for candidate in replay_tuple}
        if replay_ids & set(ranked_ids) or replay_jobs & set(ranked_jobs):
            raise ValueError("replay 与 waiting 排名身份重复")
        selected_waiting = tuple(
            candidate for candidate in dispatch_tuple if candidate.state == "waiting"
        )
        if selected_waiting != tuple(item.candidate for item in ranked_tuple[:len(selected_waiting)]):
            raise ValueError("派发的 waiting 候选必须是排名前缀")

        unresolved = tuple(
            _strict_identity(job_id, field_name="未解析候选任务 ID")
            for job_id in self.unresolved_job_ids
        )
        if unresolved != tuple(sorted(set(unresolved))):
            raise ValueError("未解析候选任务必须排序且唯一")
        if set(unresolved) & (set(dispatch_jobs) | set(ranked_jobs)):
            raise ValueError("未解析候选不得进入排名或派发结果")


def _validated_fair_share(value: object) -> FairShareResult:
    """按字段重建公平份额结果以验证类型与内容未被篡改。"""
    if type(value) is not FairShareResult:
        raise TypeError("fair_share 必须是精确 FairShareResult")
    return FairShareResult(
        user_penalties=value.user_penalties,
        project_penalties=value.project_penalties,
        active_allocations=value.active_allocations,
        unresolved_job_ids=value.unresolved_job_ids,
    )


def rank_scheduler_candidates(
    *,
    replay_candidates: tuple[SingleEntryDispatchCandidate, ...],
    waiting_candidates: tuple[SingleEntryDispatchCandidate, ...],
    fair_share: FairShareResult,
    resolve_candidate_identity: Callable[[str], CandidateFairShareIdentity | None],
    dispatch_limit: int,
) -> SchedulerOrderingBatch:
    """对已读取的 replay 与 waiting 候选执行纯排序，不访问仓储。

    Args:
        replay_candidates: 处于 allocating 的重放候选，必须优先占用派发容量。
        waiting_candidates: 处于 waiting 的候选批次。
        fair_share: 公平份额罚分结果，决定 waiting 候选的有效优先级。
        resolve_candidate_identity: 按任务 ID 解析候选归属的回调；仅在存在罚分时调用。
        dispatch_limit: 本轮派发总容量，取值 1..150。

    Returns:
        排序批次：重放候选在前，waiting 候选按有效优先级取前缀补足剩余容量。

    Raises:
        ValueError: 上限非法、两类候选身份重叠、归属解析结果与请求不匹配。
        TypeError: 候选类型或归属解析结果类型不符。
    """
    dispatch_capacity = _strict_limit(dispatch_limit, field_name="dispatch_limit")
    current_fair_share = _validated_fair_share(fair_share)
    current_replays = _validated_candidate_batch(
        replay_candidates,
        expected_state="allocating",
        limit=dispatch_capacity,
    )
    current_waiting = _validated_candidate_batch(
        waiting_candidates,
        expected_state="waiting",
        limit=150,
    )
    replay_entry_ids = {candidate.id for candidate in current_replays}
    replay_job_ids = {candidate.job_id for candidate in current_replays}
    if replay_entry_ids & {candidate.id for candidate in current_waiting}:
        raise ValueError("replay 与 waiting 候选 entry identity 重复")
    if replay_job_ids & {candidate.job_id for candidate in current_waiting}:
        raise ValueError("replay 与 waiting 候选 job identity 重复")
    if len(current_replays) == dispatch_capacity:
        return SchedulerOrderingBatch(
            dispatch_candidates=current_replays,
            ranked_waiting_candidates=(),
            unresolved_job_ids=(),
        )

    user_penalties = dict(current_fair_share.user_penalties)
    project_penalties = dict(current_fair_share.project_penalties)
    requires_identity = any(user_penalties.values()) or any(project_penalties.values())
    identities: dict[str, CandidateFairShareIdentity] = {}
    unresolved: list[str] = []
    if requires_identity:
        by_job_id = {candidate.job_id: candidate for candidate in current_waiting}
        for job_id in sorted(by_job_id):
            try:
                identity = resolve_candidate_identity(job_id)
            except RetryableCandidateIdentityResolutionError:
                unresolved.append(job_id)
                continue
            if identity is None:
                unresolved.append(job_id)
                continue
            if type(identity) is not CandidateFairShareIdentity:
                raise TypeError(
                    "候选归属解析结果必须是精确 CandidateFairShareIdentity"
                )
            validated_identity = CandidateFairShareIdentity(
                job_id=identity.job_id,
                submitted_by_user_id=identity.submitted_by_user_id,
                project_id=identity.project_id,
            )
            if validated_identity.job_id != job_id:
                raise ValueError("候选归属解析结果与请求任务不匹配")
            identities[job_id] = validated_identity

    ranked: list[RankedWaitingCandidate] = []
    unresolved_set = set(unresolved)
    for candidate in current_waiting:
        if candidate.job_id in unresolved_set:
            continue
        if requires_identity:
            identity = identities[candidate.job_id]
            user_penalty = user_penalties.get(identity.submitted_by_user_id, 0)
            project_penalty = project_penalties.get(identity.project_id, 0)
        else:
            user_penalty = 0
            project_penalty = 0
        applied_penalty = max(user_penalty, project_penalty)
        ranked.append(RankedWaitingCandidate(
            candidate=candidate,
            user_penalty=user_penalty,
            project_penalty=project_penalty,
            applied_penalty=applied_penalty,
            effective_priority=candidate.priority - applied_penalty,
        ))
    ranked.sort(key=lambda item: (
        -item.effective_priority,
        item.candidate.submitted_at,
        item.candidate.id,
    ))
    ranked_tuple = tuple(ranked)
    remaining = dispatch_capacity - len(current_replays)
    return SchedulerOrderingBatch(
        dispatch_candidates=(
            current_replays
            + tuple(item.candidate for item in ranked_tuple[:remaining])
        ),
        ranked_waiting_candidates=ranked_tuple,
        unresolved_job_ids=tuple(unresolved),
    )


def build_scheduler_ordering_batch(
    repository: SchedulerDataRepository,
    *,
    fair_share: FairShareResult,
    resolve_candidate_identity: Callable[[str], CandidateFairShareIdentity | None],
    dispatch_limit: int,
    waiting_scan_limit: int = 150,
) -> SchedulerOrderingBatch:
    """构建 replay 优先、waiting 按公平份额重排的声明式候选批次。

    Args:
        repository: 调度器声明式数据仓储，提供候选读取。
        fair_share: 公平份额罚分结果。
        resolve_candidate_identity: 按任务 ID 解析候选归属的回调。
        dispatch_limit: 本轮派发总容量，取值 1..150。
        waiting_scan_limit: waiting 候选扫描上限，取值 1..150。

    Returns:
        排序批次；重放候选已占满派发容量时跳过 waiting 扫描。
    """
    dispatch_capacity = _strict_limit(dispatch_limit, field_name="dispatch_limit")
    waiting_capacity = _strict_limit(waiting_scan_limit, field_name="waiting_scan_limit")
    current_fair_share = _validated_fair_share(fair_share)

    replay_candidates = _validated_candidate_batch(
        repository.list_allocating_single_entry_replay_candidates(limit=dispatch_capacity),
        expected_state="allocating",
        limit=dispatch_capacity,
    )
    if len(replay_candidates) == dispatch_capacity:
        return rank_scheduler_candidates(
            replay_candidates=replay_candidates,
            waiting_candidates=(),
            fair_share=current_fair_share,
            resolve_candidate_identity=resolve_candidate_identity,
            dispatch_limit=dispatch_capacity,
        )

    waiting_candidates = _validated_candidate_batch(
        repository.list_waiting_single_entry_dispatch_candidates(limit=waiting_capacity),
        expected_state="waiting",
        limit=waiting_capacity,
    )
    return rank_scheduler_candidates(
        replay_candidates=replay_candidates,
        waiting_candidates=waiting_candidates,
        fair_share=current_fair_share,
        resolve_candidate_identity=resolve_candidate_identity,
        dispatch_limit=dispatch_capacity,
    )


__all__ = (
    "CandidateFairShareIdentity",
    "RankedWaitingCandidate",
    "RetryableCandidateIdentityResolutionError",
    "SchedulerOrderingBatch",
    "build_scheduler_ordering_batch",
    "rank_scheduler_candidates",
)
