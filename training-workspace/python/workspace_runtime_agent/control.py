from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, replace
from typing import Awaitable, Callable


@dataclass(frozen=True)
class LeaseLostPolicy:
    renew_interval_seconds: int
    lease_ttl_seconds: int
    lost_grace_seconds: int

    def __post_init__(self) -> None:
        values = (
            self.renew_interval_seconds,
            self.lease_ttl_seconds,
            self.lost_grace_seconds,
        )
        if any(isinstance(value, bool) or not isinstance(value, int) or value < 1 for value in values):
            raise ValueError("lease timing values must be positive integers")
        if self.lease_ttl_seconds < 5 * self.renew_interval_seconds:
            raise ValueError("lease TTL must cover at least five renew intervals")
        if self.lost_grace_seconds > self.lease_ttl_seconds:
            raise ValueError("lease lost grace cannot exceed one lease TTL")


@dataclass(frozen=True)
class WatchedRuntimeLease:
    workspace_id: str
    lease_id: str
    fencing_epoch: int
    placement_version: int
    storage_mode: str
    expires_at: float
    lost_deadline: float | None = None
    route_revoked: bool = False
    runtime_fenced: bool = False


LeaseCallback = Callable[[WatchedRuntimeLease], Awaitable[None]]


class RuntimeLeaseWatchdog:
    def __init__(
        self,
        *,
        policy: LeaseLostPolicy,
        clock: Callable[[], float],
        revoke_route: LeaseCallback,
        fence_runtime: LeaseCallback,
    ) -> None:
        self._policy = policy
        self._clock = clock
        self._revoke_route = revoke_route
        self._fence_runtime = fence_runtime
        self._leases: dict[str, WatchedRuntimeLease] = {}
        self._lock = asyncio.Lock()
        self._connected = True

    def get(self, workspace_id: str) -> WatchedRuntimeLease:
        workspace = str(uuid.UUID(workspace_id))
        current = self._leases.get(workspace)
        if current is None:
            raise ValueError("unknown watched lease")
        return current

    def register(
        self,
        *,
        workspace_id: str,
        lease_id: str,
        fencing_epoch: int,
        placement_version: int,
        storage_mode: str,
        expires_at: float,
    ) -> WatchedRuntimeLease:
        workspace = str(uuid.UUID(workspace_id))
        lease = str(uuid.UUID(lease_id))
        if storage_mode not in {"node_local", "shared"}:
            raise ValueError("storage_mode is invalid")
        if fencing_epoch < 1 or placement_version < 1 or expires_at <= self._clock():
            raise ValueError("lease binding or expiry is invalid")
        binding = WatchedRuntimeLease(
            workspace_id=workspace,
            lease_id=lease,
            fencing_epoch=fencing_epoch,
            placement_version=placement_version,
            storage_mode=storage_mode,
            expires_at=float(expires_at),
        )
        current = self._leases.get(workspace)
        if current is not None and current != binding and not (
            current.runtime_fenced
            and current.route_revoked
            and binding.fencing_epoch > current.fencing_epoch
            and binding.placement_version >= current.placement_version
            and binding.lease_id != current.lease_id
        ):
            raise ValueError("Workspace already has a different watched lease")
        self._leases[workspace] = binding
        return binding

    def renew(
        self,
        *,
        workspace_id: str,
        lease_id: str,
        fencing_epoch: int,
        placement_version: int,
        expires_at: float,
    ) -> WatchedRuntimeLease:
        workspace = str(uuid.UUID(workspace_id))
        current = self._leases.get(workspace)
        if current is None:
            raise ValueError("unknown watched lease")
        if fencing_epoch < current.fencing_epoch:
            raise ValueError("stale lease renewal")
        if (
            lease_id != current.lease_id
            or fencing_epoch != current.fencing_epoch
            or placement_version != current.placement_version
        ):
            raise ValueError("lease renewal binding differs")
        if current.runtime_fenced:
            raise ValueError("fenced Runtime lease cannot be renewed")
        if expires_at == current.expires_at:
            return current
        if expires_at <= max(self._clock(), current.expires_at):
            raise ValueError("lease renewal expiry did not advance")
        renewed = replace(
            current,
            expires_at=float(expires_at),
            lost_deadline=None,
            route_revoked=False,
        )
        self._leases[workspace] = renewed
        return renewed

    def can_report_stop_refusal(self, binding: WatchedRuntimeLease) -> bool:
        """A live, authenticated node-local lease may report a save refusal
        after reconnect, even before its next renewal clears route_revoked.

        This is read-only: it neither restores a route nor extends a lease.
        Disconnected, expired or fenced runtimes must never report a recoverable
        refusal. A revoked shared-storage route remains ineligible.
        """
        now = self._clock()
        return (
            self._connected
            and self._leases.get(binding.workspace_id) == binding
            and not binding.runtime_fenced
            and now < binding.expires_at
            and (binding.lost_deadline is None or now < binding.lost_deadline)
            and (not binding.route_revoked or binding.storage_mode == "node_local")
        )

    def unregister(self, *, workspace_id: str, fencing_epoch: int) -> None:
        workspace = str(uuid.UUID(workspace_id))
        current = self._leases.get(workspace)
        if current is None:
            return
        if fencing_epoch != current.fencing_epoch:
            raise ValueError("watched lease unregistration epoch differs")
        self._leases.pop(workspace, None)

    async def control_disconnected(self) -> None:
        async with self._lock:
            self._connected = False
            now = self._clock()
            for workspace_id in tuple(self._leases):
                current = self._leases[workspace_id]
                if not current.route_revoked:
                    await self._revoke_route(current)
                    current = replace(current, route_revoked=True)
                if current.storage_mode == "shared" and not current.runtime_fenced:
                    await self._fence_runtime(current)
                    current = replace(current, runtime_fenced=True)
                elif current.storage_mode == "node_local":
                    current = replace(
                        current,
                        lost_deadline=min(
                            current.expires_at,
                            now + self._policy.lost_grace_seconds,
                        ),
                    )
                self._leases[workspace_id] = current

    async def control_restored(self) -> None:
        async with self._lock:
            now = self._clock()
            self._connected = True
            for workspace_id in tuple(self._leases):
                current = self._leases[workspace_id]
                if current.runtime_fenced:
                    continue
                if now >= current.expires_at:
                    continue
                self._leases[workspace_id] = replace(
                    current,
                    lost_deadline=None,
                )

    async def tick(self) -> None:
        async with self._lock:
            now = self._clock()
            for workspace_id in tuple(self._leases):
                current = self._leases[workspace_id]
                deadline = current.expires_at
                if current.lost_deadline is not None:
                    deadline = min(deadline, current.lost_deadline)
                if now >= deadline and not current.runtime_fenced:
                    if not current.route_revoked:
                        await self._revoke_route(current)
                        current = replace(current, route_revoked=True)
                    await self._fence_runtime(current)
                    current = replace(current, runtime_fenced=True)
                    self._leases[workspace_id] = current
