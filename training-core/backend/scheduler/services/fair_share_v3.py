"""声明式 GPU 分配聚合上的公平调度计算。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from math import isfinite
from unicodedata import category as unicode_category

from ..repositories import SchedulerDataRepository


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


def _strict_penalty(value: object, *, field_name: str) -> int:
    """严格校验罚分为 0 到 1000 之间的整数。"""
    if type(value) is not int or not 0 <= value <= 1_000:
        raise ValueError(f"{field_name} 无效")
    return value


class RetryableFairShareResolutionError(RuntimeError):
    """训练任务归属暂时不可解析，当前任务应记为 unresolved。"""


@dataclass(frozen=True)
class FairShareConfig:
    """公平调度计算配置：用户权重与最大罚分。"""

    weight: float
    max_penalty: int

    def __post_init__(self) -> None:
        """校验权重为 0 到 1 的有限值，罚分为 0 到 1000 的整数。"""
        if type(self.weight) not in {int, float}:
            raise ValueError("公平调度权重必须为数值")
        if not 0 <= self.weight <= 1 or not isfinite(self.weight):
            raise ValueError("公平调度权重必须是 0 到 1 之间的有限值")
        if type(self.max_penalty) is not int:
            raise ValueError("公平调度最大罚分必须为整数")
        if not 0 <= self.max_penalty <= 1_000:
            raise ValueError("公平调度最大罚分超出范围")


@dataclass(frozen=True)
class JobFairShareIdentity:
    """公平份额计算所需的任务归属：任务 ID、提交用户与所属项目。"""

    job_id: str
    submitted_by_user_id: int
    project_id: str

    def __post_init__(self) -> None:
        """严格校验任务 ID、提交用户 ID 与项目 ID。"""
        _strict_identity(self.job_id, field_name="训练任务 ID")
        if type(self.submitted_by_user_id) is not int:
            raise ValueError("训练提交用户 ID 必须为整数")
        if self.submitted_by_user_id <= 0:
            raise ValueError("训练提交用户 ID 无效")
        _strict_identity(self.project_id, field_name="训练项目 ID")


def _validate_penalties(
    value: object,
    *,
    key_kind: str,
) -> None:
    """校验罚分序列为精确 tuple，键类型正确、已排序且唯一。

    Args:
        value: 待校验的 (键, 罚分) 二元组序列。
        key_kind: 键种类描述，用于生成错误文案（用户或项目）。

    Raises:
        ValueError: 类型不符、键或罚分越界、键未排序或存在重复。
    """
    if type(value) is not tuple:
        raise ValueError(f"{key_kind}罚分必须是精确 tuple")
    keys: list[int | str] = []
    for item in value:
        if type(item) is not tuple or len(item) != 2:
            raise ValueError(f"{key_kind}罚分项无效")
        key, penalty = item
        if key_kind == "用户":
            if type(key) is not int or key <= 0:
                raise ValueError("用户罚分键无效")
        else:
            _strict_identity(key, field_name="项目罚分键")
        _strict_penalty(penalty, field_name=f"{key_kind}罚分")
        keys.append(key)
    if len(set(keys)) != len(keys) or tuple(keys) != tuple(sorted(keys)):
        raise ValueError(f"{key_kind}罚分键必须排序且唯一")


@dataclass(frozen=True)
class FairShareResult:
    """公平份额计算结果：用户与项目罚分、活跃分配总数及未解析任务。"""

    user_penalties: tuple[tuple[int, int], ...]
    project_penalties: tuple[tuple[str, int], ...]
    active_allocations: int
    unresolved_job_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        """校验罚分序列、活跃分配总数与未解析任务列表的合法性。"""
        _validate_penalties(self.user_penalties, key_kind="用户")
        _validate_penalties(self.project_penalties, key_kind="项目")
        if type(self.active_allocations) is not int or self.active_allocations < 0:
            raise ValueError("活跃分配总数无效")
        if type(self.unresolved_job_ids) is not tuple:
            raise ValueError("未解析任务必须是精确 tuple")
        unresolved = tuple(
            _strict_identity(job_id, field_name="未解析任务 ID")
            for job_id in self.unresolved_job_ids
        )
        if len(set(unresolved)) != len(unresolved) or unresolved != tuple(sorted(unresolved)):
            raise ValueError("未解析任务必须排序且唯一")


def compute_fair_share(
    repository: SchedulerDataRepository,
    *,
    resolve_job_identity: Callable[[str], JobFairShareIdentity | None],
    config: FairShareConfig,
) -> FairShareResult:
    """基于固定分组查询计算用户和项目的公平调度罚分。

    ``resolve_job_identity`` 是事务外的跨插件读取边界。只有显式可重试异常和
    ``None`` 会把任务归类为未解析；其余异常与畸形 DTO 必须向调用方传播。

    Args:
        repository: 调度器声明式数据仓储，提供活跃分配计数。
        resolve_job_identity: 按任务 ID 解析归属身份的回调。
        config: 公平调度配置，决定权重与罚分上限。

    Returns:
        公平份额计算结果，含用户/项目罚分与未解析任务列表。

    Raises:
        TypeError: config 不是 FairShareConfig，或归属解析结果类型不符。
        ValueError: 解析出的任务 ID 与请求不一致。
    """
    if type(config) is not FairShareConfig:
        raise TypeError("config 必须是精确 FairShareConfig")
    validated_config = FairShareConfig(
        weight=config.weight,
        max_penalty=config.max_penalty,
    )
    allocation_counts = repository.active_allocation_counts_by_job()
    user_counts: dict[int, int] = {}
    project_counts: dict[str, int] = {}
    unresolved: list[str] = []
    for job_id, allocation_count in sorted(allocation_counts.items()):
        try:
            identity = resolve_job_identity(job_id)
        except RetryableFairShareResolutionError:
            unresolved.append(job_id)
            continue
        if identity is None:
            unresolved.append(job_id)
            continue
        if type(identity) is not JobFairShareIdentity:
            raise TypeError("训练任务归属解析结果必须是精确 JobFairShareIdentity")
        validated_identity = JobFairShareIdentity(
            job_id=identity.job_id,
            submitted_by_user_id=identity.submitted_by_user_id,
            project_id=identity.project_id,
        )
        if validated_identity.job_id != job_id:
            raise ValueError("训练任务归属解析结果与请求任务不匹配")
        user_counts[validated_identity.submitted_by_user_id] = (
            user_counts.get(validated_identity.submitted_by_user_id, 0) + allocation_count
        )
        project_counts[validated_identity.project_id] = (
            project_counts.get(validated_identity.project_id, 0) + allocation_count
        )
    total = sum(user_counts.values())
    return FairShareResult(
        user_penalties=_penalties(user_counts, total, validated_config),
        project_penalties=_penalties(project_counts, total, validated_config),
        active_allocations=total,
        unresolved_job_ids=tuple(unresolved),
    )


def _penalties(
    counts: dict[int, int] | dict[str, int],
    total: int,
    config: FairShareConfig,
) -> tuple[tuple[int, int], ...] | tuple[tuple[str, int], ...]:
    """按平均占用比例计算各分组罚分，低于或等于均值的分组不罚分。

    Args:
        counts: 各分组（用户 ID 或项目 ID）的活跃分配数。
        total: 活跃分配总数，作为均分基准。
        config: 公平调度配置。

    Returns:
        按键升序排列的 (键, 罚分) 元组；无活跃分配时返回空元组。
    """
    if total == 0 or not counts:
        return ()
    expected = total / len(counts)
    result: list[tuple[int, int] | tuple[str, int]] = []
    for key, allocation_count in sorted(counts.items()):
        if allocation_count <= expected:
            penalty = 0
        else:
            ratio = allocation_count / expected
            penalty = min(
                config.max_penalty,
                max(0, int(config.weight * (ratio - 1.0) * config.max_penalty)),
            )
        result.append((key, penalty))
    return tuple(result)


__all__ = (
    "FairShareConfig",
    "FairShareResult",
    "JobFairShareIdentity",
    "RetryableFairShareResolutionError",
    "compute_fair_share",
)
