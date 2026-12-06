"""Restart-safe orchestration between Host Secret claims and plugin data facts."""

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
    """Stable terminal result for a binding whose Host material is unusable."""

    def __init__(self, reason: str) -> None:
        if type(reason) is not str or reason not in _UNAVAILABLE_REASONS:
            raise ValueError("Gang rendezvous Secret 不可用原因无效")
        self.reason = reason
        super().__init__(f"Gang rendezvous Secret 当前不可用: {reason}")


class GangRendezvousSecretRecoveryRequiredError(RuntimeError):
    """The saga is safe to retry but its compensation could not be confirmed."""

    def __init__(self) -> None:
        super().__init__("Gang rendezvous Secret binding 需要重试恢复")


@dataclass(frozen=True)
class PersistedGangRendezvousSecret:
    material: GangRendezvousSecret
    binding: GangRendezvousSecretBindingRecord
    recovered: bool

    def __post_init__(self) -> None:
        if type(self.material) is not GangRendezvousSecret:
            raise TypeError("Gang rendezvous Secret material 无效")
        if type(self.binding) is not GangRendezvousSecretBindingRecord:
            raise TypeError("Gang rendezvous Secret binding 无效")
        if type(self.recovered) is not bool:
            raise TypeError("Gang rendezvous Secret recovered 必须是 bool")
        _assert_binding_matches(self.binding, self.material)


@dataclass(frozen=True)
class PersistedGangRendezvousSecretRelease:
    binding: GangRendezvousSecretBindingRecord | None
    deleted: bool
    replayed: bool
    stale: bool

    def __post_init__(self) -> None:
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
    if type(repository) is not SchedulerDataRepository:
        raise TypeError("repository 必须是精确 SchedulerDataRepository")
    return repository


def _assert_binding_matches(
    binding: GangRendezvousSecretBindingRecord,
    material: GangRendezvousSecret,
    *,
    root_job_id: str | None = None,
) -> None:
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
    message = error.args[0] if len(error.args) == 1 else ""
    if type(message) is str and "expired" in message.lower():
        return "expired"
    if type(message) is str and "changed" in message.lower():
        return "replaced"
    return "missing"


def _binding_terminal_reason(binding: GangRendezvousSecretBindingRecord) -> str:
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
    """Best-effort saga cleanup; the original bind failure remains authoritative."""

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
    """Resolve a durable winner or claim then persist its exact fencing identity."""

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
    """Compare-delete Host material first, then durably mark the binding released."""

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
