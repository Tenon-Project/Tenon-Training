"""宿主 Secret 认领与插件数据事实之间的重启安全编排。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from ..repositories import (
    GangRendezvousSecretBindingRecord,
    SchedulerDataRepository,
)
from .rendezvous_secret_v3 import (
    GangRendezvousSecret,
    _MAX_LIFETIME,
    _GangSecretIdentityMismatchError,
    _canonical_uuid,
    _strict_utc_datetime,
    delete_gang_rendezvous_secret,
    ensure_gang_rendezvous_secret,
    resolve_gang_rendezvous_secret,
)


_UNAVAILABLE_REASONS = frozenset({
    "released",
    "missing",
    "expired",
    "replaced",
    "stale",
})


class GangRendezvousSecretUnavailableError(RuntimeError):
    """绑定存在但宿主密钥材料不可用的稳定终态结果。"""

    def __init__(self, reason: str) -> None:
        """记录不可用原因并校验其取值在允许集合内。"""
        if type(reason) is not str or reason not in _UNAVAILABLE_REASONS:
            raise ValueError("Gang rendezvous Secret 不可用原因无效")
        self.reason = reason
        super().__init__(f"Gang rendezvous Secret 当前不可用: {reason}")


class GangRendezvousSecretRecoveryRequiredError(RuntimeError):
    """saga 可安全重试，但补偿结果无法确认，需要后续恢复流程介入。"""

    def __init__(self) -> None:
        """构造固定文案的恢复必需异常。"""
        super().__init__("Gang rendezvous Secret binding 需要重试恢复")


@dataclass(frozen=True)
class PersistedGangRendezvousSecret:
    """已持久化的 gang rendezvous 密钥：宿主材料、数据绑定与恢复标记。"""

    material: GangRendezvousSecret
    binding: GangRendezvousSecretBindingRecord
    recovered: bool

    def __post_init__(self) -> None:
        """校验材料、绑定与标记的类型，并确认绑定与材料身份一致。"""
        if type(self.material) is not GangRendezvousSecret:
            raise TypeError("Gang rendezvous Secret material 无效")
        if type(self.binding) is not GangRendezvousSecretBindingRecord:
            raise TypeError("Gang rendezvous Secret binding 无效")
        if type(self.recovered) is not bool:
            raise TypeError("Gang rendezvous Secret recovered 必须是 bool")
        _assert_binding_matches(self.binding, self.material)


@dataclass(frozen=True)
class PersistedGangRendezvousSecretRelease:
    """密钥持久释放的结果：绑定记录与 deleted/replayed/stale 三态。"""

    binding: GangRendezvousSecretBindingRecord | None
    deleted: bool
    replayed: bool
    stale: bool

    def __post_init__(self) -> None:
        """校验三态互斥、绑定记录与状态字段的组合自洽。"""
        outcomes = (self.deleted, self.replayed, self.stale)
        if any(type(value) is not bool for value in outcomes) or sum(outcomes) != 1:
            raise ValueError("Gang rendezvous Secret 持久释放结果无效")
        if self.binding is None and not self.stale:
            raise ValueError("Gang rendezvous Secret 持久释放缺少 binding")
        if self.binding is not None:
            if type(self.binding) is not GangRendezvousSecretBindingRecord:
                raise TypeError("Gang rendezvous Secret 持久释放 binding 无效")
            if not self.stale and self.binding.state != "released":
                raise ValueError("Gang rendezvous Secret 持久释放状态无效")


def _assert_repository(repository: object) -> SchedulerDataRepository:
    """断言仓储为精确的 SchedulerDataRepository 并原样返回。"""
    if type(repository) is not SchedulerDataRepository:
        raise TypeError("repository 必须是精确 SchedulerDataRepository")
    return repository


def _assert_binding_matches(
    binding: GangRendezvousSecretBindingRecord,
    material: GangRendezvousSecret,
    *,
    root_job_id: str | None = None,
) -> None:
    """断言持久绑定与宿主密钥材料的身份、代号及状态完全一致。

    Raises:
        ValueError: 任一身份字段不符、绑定非 active、已释放或根任务不匹配。
    """
    if (
        binding.gang_id != material.gang_id
        or binding.secret_ref != material.secret_ref
        or binding.claim_id != material.claim_id
        or binding.claim_generation != material.claim_generation
        or binding.state != "active"
        or binding.released_at is not None
        or (root_job_id is not None and binding.root_job_id != root_job_id)
    ):
        raise ValueError("Gang rendezvous Secret 与持久 binding 不一致")


def _binding_matches_material(
    binding: GangRendezvousSecretBindingRecord,
    material: GangRendezvousSecret,
    *,
    root_job_id: str,
) -> bool:
    """以布尔形式判断绑定是否与材料及根任务匹配，不抛异常。"""
    try:
        _assert_binding_matches(
            binding,
            material,
            root_job_id=root_job_id,
        )
    except ValueError:
        return False
    return True


def _missing_reason(error: KeyError) -> str:
    """从宿主 KeyError 文案推断密钥缺失的具体原因（过期、被替换或缺失）。"""
    message = error.args[0] if len(error.args) == 1 else ""
    if type(message) is str and "expired" in message.lower():
        return "expired"
    if type(message) is str and "changed" in message.lower():
        return "replaced"
    return "missing"


def _binding_terminal_reason(binding: GangRendezvousSecretBindingRecord) -> str:
    """由绑定记录推导不可用的终态原因，无法归类时视为 stale。"""
    if binding.state == "released":
        return "released"
    if binding.state == "invalid" and binding.invalid_reason in _UNAVAILABLE_REASONS:
        return binding.invalid_reason
    return "stale"


def _invalidate_binding(
    repository: SchedulerDataRepository,
    binding: GangRendezvousSecretBindingRecord,
    *,
    invalidated_at: datetime,
    reason: str,
) -> GangRendezvousSecretBindingRecord | None:
    """按 claim 身份作废绑定记录，返回作废后的记录（未命中时为 None）。"""
    result = repository.invalidate_gang_rendezvous_secret_binding(
        gang_id=binding.gang_id,
        claim_id=binding.claim_id,
        claim_generation=binding.claim_generation,
        invalidated_at=invalidated_at,
        reason=reason,
    )
    return result.binding


def _compensate_unbound_claim(
    host,
    repository: SchedulerDataRepository,
    material: GangRendezvousSecret,
    *,
    invalidated_at: datetime,
) -> bool:
    """尽力清理未绑定成功的宿主密钥；原始绑定失败仍是权威结论。"""

    try:
        deleted = delete_gang_rendezvous_secret(
            host,
            gang_id=material.gang_id,
            claim_id=material.claim_id,
            claim_generation=material.claim_generation,
        )
    except Exception:
        return False
    try:
        raced_binding = repository.get_gang_rendezvous_secret_binding(material.gang_id)
    except Exception:
        return False
    if (
        raced_binding is None
        or not _binding_matches_material(
            raced_binding,
            material,
            root_job_id=raced_binding.root_job_id,
        )
    ):
        return True
    reason = "replaced" if deleted.stale else "stale"
    try:
        _invalidate_binding(
            repository,
            raced_binding,
            invalidated_at=invalidated_at,
            reason=reason,
        )
    except Exception:
        return False
    return True


def _validated_request(
    *,
    gang_id: object,
    root_job_id: object,
    expires_at: datetime,
    now: datetime,
) -> tuple[str, str, datetime, datetime]:
    """校验并规范化 gang/根任务身份与时间，同时限制密钥期限不超过上限。

    Returns:
        (gang ID, 根任务 ID, 过期时间, 当前时间) 四元组。

    Raises:
        ValueError: 身份非规范 UUID、时间非精确 UTC，或期限区间非法。
    """
    gang_identity = _canonical_uuid(gang_id, field_name="gang_id")
    root_job_identity = _canonical_uuid(root_job_id, field_name="root_job_id")
    current_time = _strict_utc_datetime(now, field_name="now")
    expiry = _strict_utc_datetime(expires_at, field_name="expires_at")
    if not current_time < expiry <= current_time + _MAX_LIFETIME:
        raise ValueError("gang secret 期限无效")
    return gang_identity, root_job_identity, expiry, current_time


def ensure_persisted_gang_rendezvous_secret(
    host,
    repository: SchedulerDataRepository,
    *,
    gang_id: object,
    root_job_id: object,
    expires_at: datetime,
    now: datetime,
) -> PersistedGangRendezvousSecret:
    """解析持久胜者的密钥，或在无绑定时认领并落库其精确 fencing 身份。

    Args:
        host: 宿主密钥能力协议实现。
        repository: 调度器声明式数据仓储。
        gang_id: gang ID，须为规范 UUID。
        root_job_id: 根任务 ID，须为规范 UUID。
        expires_at: 密钥过期时间，须为精确 UTC datetime。
        now: 当前时间基准，须为精确 UTC datetime。

    Returns:
        已持久化的密钥与绑定；重放命中既有绑定时 recovered 为 True。

    Raises:
        ValueError: 身份、时间或期限校验失败，或绑定根任务冲突。
        GangRendezvousSecretUnavailableError: 既有绑定的宿主材料已不可用（终态）。
        GangRendezvousSecretRecoveryRequiredError: 认领成功但绑定失败且补偿无法确认。
    """
    data = _assert_repository(repository)
    gang_identity, root_job_identity, expiry, current_time = _validated_request(
        gang_id=gang_id,
        root_job_id=root_job_id,
        expires_at=expires_at,
        now=now,
    )
    existing = data.get_gang_rendezvous_secret_binding(gang_identity)
    if existing is not None:
        if existing.root_job_id != root_job_identity:
            raise ValueError("Gang rendezvous Secret binding root job 冲突")
        if existing.state != "active":
            raise GangRendezvousSecretUnavailableError(
                _binding_terminal_reason(existing),
            )
        try:
            material = resolve_gang_rendezvous_secret(host, gang_id=gang_identity)
        except _GangSecretIdentityMismatchError as exc:
            terminal = _invalidate_binding(
                data,
                existing,
                invalidated_at=current_time,
                reason="stale",
            )
            raise GangRendezvousSecretUnavailableError(
                "stale" if terminal is None else _binding_terminal_reason(terminal),
            ) from exc
        except KeyError as exc:
            reason = _missing_reason(exc)
            terminal = _invalidate_binding(
                data,
                existing,
                invalidated_at=current_time,
                reason=reason,
            )
            raise GangRendezvousSecretUnavailableError(
                reason if terminal is None else _binding_terminal_reason(terminal),
            ) from exc
        if not _binding_matches_material(
            existing,
            material,
            root_job_id=root_job_identity,
        ):
            terminal = _invalidate_binding(
                data,
                existing,
                invalidated_at=current_time,
                reason="replaced",
            )
            raise GangRendezvousSecretUnavailableError(
                "replaced" if terminal is None else _binding_terminal_reason(terminal),
            )
        return PersistedGangRendezvousSecret(
            material=material,
            binding=existing,
            recovered=True,
        )

    material = ensure_gang_rendezvous_secret(
        host,
        gang_id=gang_identity,
        root_job_id=root_job_identity,
        expires_at=expiry,
        now=current_time,
    )
    try:
        binding = data.bind_gang_rendezvous_secret_claim(
            gang_id=gang_identity,
            root_job_id=root_job_identity,
            secret_ref=material.secret_ref,
            claim_id=material.claim_id,
            claim_generation=material.claim_generation,
        )
    except Exception as bind_error:
        observed = None
        observed_safely = False
        try:
            observed = data.get_gang_rendezvous_secret_binding(gang_identity)
        except Exception:
            pass
        else:
            observed_safely = True
        if (
            observed is not None
            and _binding_matches_material(
                observed,
                material,
                root_job_id=root_job_identity,
            )
        ):
            return PersistedGangRendezvousSecret(
                material=material,
                binding=observed,
                recovered=True,
            )
        if material.created and not observed_safely:
            raise GangRendezvousSecretRecoveryRequiredError() from bind_error
        if material.created and not _compensate_unbound_claim(
            host,
            data,
            material,
            invalidated_at=current_time,
        ):
            raise GangRendezvousSecretRecoveryRequiredError() from bind_error
        raise
    _assert_binding_matches(
        binding,
        material,
        root_job_id=root_job_identity,
    )
    return PersistedGangRendezvousSecret(
        material=material,
        binding=binding,
        recovered=not material.created or not binding.created,
    )


def release_persisted_gang_rendezvous_secret(
    host,
    repository: SchedulerDataRepository,
    *,
    gang_id: object,
    released_at: datetime,
) -> PersistedGangRendezvousSecretRelease:
    """先比较删除宿主密钥材料，再把绑定持久标记为已释放。

    Args:
        host: 宿主密钥能力协议实现。
        repository: 调度器声明式数据仓储。
        gang_id: gang ID，须为规范 UUID。
        released_at: 释放时间，须为精确 UTC datetime。

    Returns:
        持久释放结果；无绑定或绑定已失效时返回 stale，已释放过则返回 replayed。

    Raises:
        ValueError: gang_id 非规范 UUID 或释放时间非精确 UTC。
    """
    data = _assert_repository(repository)
    gang_identity = _canonical_uuid(gang_id, field_name="gang_id")
    release_time = _strict_utc_datetime(released_at, field_name="released_at")
    binding = data.get_gang_rendezvous_secret_binding(gang_identity)
    if binding is None:
        return PersistedGangRendezvousSecretRelease(
            binding=None,
            deleted=False,
            replayed=False,
            stale=True,
        )
    if binding.state == "released":
        return PersistedGangRendezvousSecretRelease(
            binding=binding,
            deleted=False,
            replayed=True,
            stale=False,
        )
    if binding.state == "invalid":
        return PersistedGangRendezvousSecretRelease(
            binding=binding,
            deleted=False,
            replayed=False,
            stale=True,
        )

    host_result = delete_gang_rendezvous_secret(
        host,
        gang_id=gang_identity,
        claim_id=binding.claim_id,
        claim_generation=binding.claim_generation,
    )
    if host_result.stale:
        terminal = _invalidate_binding(
            data,
            binding,
            invalidated_at=release_time,
            reason="stale",
        )
        return PersistedGangRendezvousSecretRelease(
            binding=terminal or binding,
            deleted=False,
            replayed=False,
            stale=True,
        )
    persisted = data.release_gang_rendezvous_secret_binding(
        gang_id=gang_identity,
        claim_id=binding.claim_id,
        claim_generation=binding.claim_generation,
        released_at=release_time,
    )
    if persisted.stale or persisted.binding is None:
        return PersistedGangRendezvousSecretRelease(
            binding=persisted.binding or binding,
            deleted=False,
            replayed=False,
            stale=True,
        )
    return PersistedGangRendezvousSecretRelease(
        binding=persisted.binding,
        deleted=host_result.deleted,
        replayed=not host_result.deleted,
        stale=False,
    )


__all__ = (
    "PersistedGangRendezvousSecret",
    "PersistedGangRendezvousSecretRelease",
    "GangRendezvousSecretUnavailableError",
    "GangRendezvousSecretRecoveryRequiredError",
    "ensure_persisted_gang_rendezvous_secret",
    "release_persisted_gang_rendezvous_secret",
)
