"""工作区运行时租约看门狗：跟踪租约绑定并在失联/过期时撤销路由并隔离。"""
from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, replace
from typing import Awaitable, Callable


@dataclass(frozen=True)
class LeaseLostPolicy:
    """租约丢失策略：续期间隔、租约 TTL 与丢失宽限期。"""

    renew_interval_seconds: int
    lease_ttl_seconds: int
    lost_grace_seconds: int

    def __post_init__(self) -> None:
        """校验时序参数：正整数、TTL 覆盖至少五个续期间隔、宽限不超一个 TTL。"""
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
    """被监视的运行时租约快照：绑定、围栏纪元、存储模式与失效时刻。"""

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
    """运行时租约看门狗：注册/续期/注销租约，控制面失联或过期时撤销路由并隔离运行时。"""

    def __init__(
        self,
        *,
        policy: LeaseLostPolicy,
        clock: Callable[[], float],
        revoke_route: LeaseCallback,
        fence_runtime: LeaseCallback,
    ) -> None:
        """注入策略、时钟与路由撤销/运行时隔离回调。"""
        self._policy = policy
        self._clock = clock
        self._revoke_route = revoke_route
        self._fence_runtime = fence_runtime
        self._leases: dict[str, WatchedRuntimeLease] = {}
        self._lock = asyncio.Lock()
        self._connected = True

    def get(self, workspace_id: str) -> WatchedRuntimeLease:
        """读取工作区当前的被监视租约；未知工作区抛错。"""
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
        """登记工作区的租约绑定；冲突或非法绑定时拒绝。"""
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
        """续期租约：校验绑定一致与到期时间前进后更新快照。"""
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
        """判断存活的已认证节点本地租约能否上报可恢复的保存拒绝。

        重连后、下一次续期清除 route_revoked 之前，节点本地租约也
        允许上报保存拒绝。本方法只读：既不恢复路由也不延长时间。
        失联、过期或已隔离的运行时绝不能上报可恢复拒绝；被撤销路
        由的共享存储租约保持不可上报。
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
        """按围栏纪元注销租约；纪元不符时抛错。"""
        workspace = str(uuid.UUID(workspace_id))
        current = self._leases.get(workspace)
        if current is None:
            return
        if fencing_epoch != current.fencing_epoch:
            raise ValueError("watched lease unregistration epoch differs")
        self._leases.pop(workspace, None)

    async def control_disconnected(self) -> None:
        """控制面失联：撤销全部路由；共享存储租约立即隔离，本地租约进入宽限。"""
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
        """控制面恢复：清除未过期且未隔离租约的丢失宽限。"""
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
        """周期巡检：到期或超宽限的租约撤销路由并隔离运行时。"""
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
