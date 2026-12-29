"""工作区运行时代理（Workspace Runtime Agent）核心生命周期模块。

负责工作区容器的启动、停止、fencing、资源清理、密钥物化、Git 镜像解析，
以及 Docker/Podman 启动计划的编译与资源配额分配。
"""

from __future__ import annotations

import asyncio
import functools
import ipaddress
import logging
import math
import os
import re
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TypeVar
from urllib.parse import urlsplit
from uuid import UUID
from weakref import WeakValueDictionary

from workspace_runtime_contracts import (
    RuntimeStartCommand,
    RuntimeStopCommand,
)

if TYPE_CHECKING:
    from .git_mirror import GitMirrorCache, GitMirrorResult
from workspace_runtime_contracts import (
    RuntimeEnsureAbsentCommand,
    parse_runtime_ensure_absent_command,
)

from .ipc import RuntimeIpcError, RuntimeIpcMount, RuntimeIpcUnavailable
from .broker_ipc import BrokerIpcMount
from .state import AgentStateConflict, AgentStateStore


_STATE_EXECUTOR = ThreadPoolExecutor(
    max_workers=4,
    thread_name_prefix="workspace-agent-state",
)


_T = TypeVar("_T")


async def _finish_before_cancel(operation: Awaitable[_T]) -> _T:
    """等待异步操作完成，即便外层任务被取消也不提前终止。

    Args:
        operation: 待等待的异步操作。

    Returns:
        操作结果。

    Raises:
        asyncio.CancelledError: 外层取消后操作仍继续执行，完成后重新抛出取消异常。
    """
    pending = asyncio.ensure_future(operation)
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError as cancelled:
        while not pending.done():
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not pending.cancelled():
            error = pending.exception()
            if error is not None:
                cancelled.add_note(f"Runtime operation failed: {type(error).__name__}")
        raise


class RuntimeStopSaveBlocked(RuntimeIpcError):
    """停止时无法确认工作区文档保存安全所抛出的异常。"""

    def __init__(self, runtime_id: str) -> None:
        """记录被阻止停止的运行时标识。"""
        super().__init__("Workspace document save safety could not be confirmed")
        self.runtime_id = runtime_id


class RuntimePolicyError(ValueError):
    """运行时策略校验失败时抛出的异常。"""

    pass


_STARTUP_PHASES = frozenset(
    {
        "placement",
        "lease",
        "volume_mount",
        "volume_scan",
        "container",
        "extension",
        "route",
        "ready",
    }
)
_MEMORY_HIGH_ALIGNMENT_BYTES = 64 * 1024
_CACHE_KINDS = frozenset({"image", "volume", "git_mirror"})
_CACHE_RESULTS = frozenset({"hit", "miss", "unknown"})
_OBSERVABILITY_ERROR_TYPES = frozenset(
    {"admission", "upstream", "timeout", "disconnected", "internal"}
)
_ROLLBACK_RESULTS = frozenset({"success", "error"})
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RuntimeStartupObservation:
    """单个启动阶段的耗时观测记录。"""

    phase: str  # 启动阶段名称。
    duration_seconds: float  # 阶段耗时（秒）。

    def __post_init__(self) -> None:
        """校验阶段名称与耗时的合法性。"""
        if self.phase not in _STARTUP_PHASES:
            raise RuntimePolicyError("runtime startup phase is invalid")
        if (
            isinstance(self.duration_seconds, bool)
            or not isinstance(self.duration_seconds, (int, float))
            or not math.isfinite(float(self.duration_seconds))
            or self.duration_seconds < 0
            or self.duration_seconds > 3600
        ):
            raise RuntimePolicyError("runtime startup duration is invalid")

    def to_dict(self) -> dict[str, object]:
        """序列化为可观测性字典。"""
        return {
            "phase": self.phase,
            "duration_seconds": float(self.duration_seconds),
        }


@dataclass(frozen=True)
class RuntimeCacheObservation:
    """缓存命中观测记录（镜像、卷、Git 镜像）。"""

    cache_kind: str  # 缓存种类。
    result: str  # 命中结果（hit/miss/unknown）。
    downloaded_bytes: int | None = None  # 下载字节数（仅 miss 时有意义）。
    total_bytes: int | None = None  # 总字节数（仅 miss 时有意义）。

    def __post_init__(self) -> None:
        """校验缓存观测字段的合法性。"""
        if self.cache_kind not in _CACHE_KINDS or self.result not in _CACHE_RESULTS:
            raise RuntimePolicyError("runtime cache observation is invalid")
        if (
            self.downloaded_bytes is not None
            and (type(self.downloaded_bytes) is bool or not isinstance(self.downloaded_bytes, int) or self.downloaded_bytes < 0)
        ) or (
            self.total_bytes is not None
            and (type(self.total_bytes) is bool or not isinstance(self.total_bytes, int) or self.total_bytes < 0)
        ):
            raise RuntimePolicyError("runtime cache observation bytes are invalid")
        if self.result == "hit" and (self.downloaded_bytes is not None or self.total_bytes is not None):
            # 命中缓存不应附带下载进度；进度字段仅在 miss 时有意义。
            raise RuntimePolicyError("runtime cache observation bytes are invalid")

    def to_dict(self) -> dict[str, object]:
        """序列化为可观测性字典。"""
        payload: dict[str, object] = {
            "cache_kind": self.cache_kind,
            "result": self.result,
        }
        if self.downloaded_bytes is not None:
            payload["downloaded_bytes"] = self.downloaded_bytes
        if self.total_bytes is not None:
            payload["total_bytes"] = self.total_bytes
        return payload


@dataclass(frozen=True)
class RuntimeStartupFailureObservation:
    """启动失败时的完整观测记录（阶段耗时、缓存、回滚结果）。"""

    startup_observations: tuple[RuntimeStartupObservation, ...]  # 启动阶段观测。
    cache_observations: tuple[RuntimeCacheObservation, ...]  # 缓存观测。
    failed_phase: str | None  # 失败阶段（无阶段信息时为 None）。
    failure_duration_seconds: float  # 失败耗时（秒）。
    error_type: str  # 错误类型分类。
    rollback_result: str | None  # 回滚结果（success/error/None）。
    rollback_error_type: str | None  # 回滚错误类型。

    def __post_init__(self) -> None:
        """校验启动失败观测记录的合法性。"""
        if (
            not isinstance(self.startup_observations, tuple)
            or any(
                not isinstance(item, RuntimeStartupObservation)
                for item in self.startup_observations
            )
            or len({item.phase for item in self.startup_observations})
            != len(self.startup_observations)
            or not isinstance(self.cache_observations, tuple)
            or any(
                not isinstance(item, RuntimeCacheObservation)
                for item in self.cache_observations
            )
            or len({item.cache_kind for item in self.cache_observations})
            != len(self.cache_observations)
            or self.failed_phase not in _STARTUP_PHASES | {None}
            or isinstance(self.failure_duration_seconds, bool)
            or not isinstance(self.failure_duration_seconds, (int, float))
            or not math.isfinite(float(self.failure_duration_seconds))
            or not 0 <= self.failure_duration_seconds <= 3600
            or self.error_type not in _OBSERVABILITY_ERROR_TYPES
            or self.rollback_result not in _ROLLBACK_RESULTS | {None}
            or self.rollback_error_type
            not in _OBSERVABILITY_ERROR_TYPES | {"none", None}
            or (self.rollback_result is None) != (self.rollback_error_type is None)
            or (
                self.rollback_result == "success"
                and self.rollback_error_type != "none"
            )
            or (
                self.rollback_result == "error"
                and self.rollback_error_type == "none"
            )
        ):
            raise RuntimePolicyError("runtime startup failure observation is invalid")

    def to_dict(self) -> dict[str, object]:
        """序列化为可观测性字典。"""
        return {
            "startup_phases": [
                item.to_dict() for item in self.startup_observations
            ],
            "cache": [item.to_dict() for item in self.cache_observations],
            "failure": {
                "phase": self.failed_phase,
                "duration_seconds": float(self.failure_duration_seconds),
                "error_type": self.error_type,
            },
            "rollback": (
                None
                if self.rollback_result is None
                else {
                    "result": self.rollback_result,
                    "error_type": self.rollback_error_type,
                }
            ),
        }


@dataclass(frozen=True)
class WorkspaceVolumeMount:
    """工作区卷挂载描述（宿主路径、设备路径、写纪元等）。"""

    workspace_id: str  # 工作区标识。
    volume_ref: str  # 卷引用。
    host_path: str  # 宿主挂载路径。
    io_device_path: str  # IO 设备路径。
    writer_epoch: int  # 写入纪元。
    docker_volume_name: str = ""  # Docker 卷名（托管卷模式）。
    cache_hit: bool | None = None  # 卷缓存命中。
    runtime_tmp_path: str = ""  # 运行时临时目录宿主路径。


@dataclass(frozen=True)
class RuntimeSecretMount:
    """密钥挂载描述（宿主路径、容器内路径、权限模式）。"""

    host_path: Path  # 宿主密钥文件路径。
    mount_path: str  # 容器内挂载路径。
    mode: int  # 文件权限模式。


@dataclass(frozen=True)
class RuntimeLaunchPlan:
    """Docker/Podman 容器启动计划（argv、卷挂载、代理与 broker 配置）。"""

    workspace_id: str  # 工作区标识。
    runtime_id: str  # 运行时标识。
    image_reference: str  # 镜像引用（含摘要）。
    fencing_epoch: int  # 隔离纪元。
    placement_version: int  # 放置版本号。
    spec_sha256: str  # 规格摘要。
    container_name: str  # 容器名称。
    network_name: str  # 网络名称。
    argv: tuple[str, ...]  # 容器创建命令行参数。
    volume_mount: WorkspaceVolumeMount  # 卷挂载。
    container_port: int | None = None  # 容器端口。
    secret_mounts: tuple[RuntimeSecretMount, ...] = ()  # 密钥挂载列表。
    ipc_mount: RuntimeIpcMount | None = None  # IPC 挂载。
    egress_proxy_name: str | None = None  # 出口代理容器名。
    egress_proxy_argv: tuple[str, ...] = ()  # 出口代理命令行参数。
    broker_name: str | None = None  # 推理 broker 容器名。
    broker_argv: tuple[str, ...] = ()  # 推理 broker 命令行参数。
    broker_egress_proxy_name: str | None = None  # broker 出口代理容器名。
    broker_egress_proxy_argv: tuple[str, ...] = ()  # broker 出口代理命令行参数。
    local_git_host_gateway_host: str | None = None  # 本地 Git 主机网关。
    local_storage_host_gateway_host: str | None = None  # 本地存储主机网关。
    memory_high_bytes: int | None = None  # 内存高水位（字节）。
    storage_recovery: bool = False  # 是否为存储恢复模式。


@dataclass(frozen=True)
class RuntimeObservation:
    """运行时观测记录（容器状态、健康、端口、缓存命中）。"""

    workspace_id: str  # 工作区标识。
    container_id: str  # 容器标识。
    runtime_id: str  # 运行时标识。
    fencing_epoch: int  # 隔离纪元。
    placement_version: int  # 放置版本号。
    spec_sha256: str  # 规格摘要。
    healthy: bool  # 是否健康。
    managed: bool  # 是否为托管容器。
    running: bool = True  # 是否运行中。
    container_port: int | None = None  # 容器端口。
    local_port: int | None = None  # 宿主本地端口。
    image_cache_hit: bool | None = None  # 镜像缓存命中。
    image_downloaded_bytes: int | None = None  # 镜像下载字节数。
    image_total_bytes: int | None = None  # 镜像总字节数。
    inference_broker_required: bool = False  # 是否需要推理 broker。
    storage_recovery: bool = False  # 是否为存储恢复模式。


@dataclass(frozen=True)
class RuntimeLifecycleResult:
    """生命周期操作结果（启动/停止后的状态与观测记录）。"""

    workspace_id: str  # 工作区标识。
    state: str  # 状态。
    runtime_id: str  # 运行时标识。
    container_id: str | None  # 容器标识。
    fencing_epoch: int  # 隔离纪元。
    reused: bool  # 是否复用已有运行时。
    container_port: int | None = None  # 容器端口。
    local_port: int | None = None  # 宿主本地端口。
    forced_with_unsaved_risk: bool = False  # 是否带未保存风险强制停止。
    startup_observations: tuple[RuntimeStartupObservation, ...] = ()  # 启动阶段观测。
    cache_observations: tuple[RuntimeCacheObservation, ...] = ()  # 缓存观测。

    def __post_init__(self) -> None:
        """校验生命周期观测记录的合法性。"""
        if (
            not isinstance(self.startup_observations, tuple)
            or len(self.startup_observations) > len(_STARTUP_PHASES)
            or any(
                not isinstance(item, RuntimeStartupObservation)
                for item in self.startup_observations
            )
            or len({item.phase for item in self.startup_observations})
            != len(self.startup_observations)
            or not isinstance(self.cache_observations, tuple)
            or len(self.cache_observations) > len(_CACHE_KINDS)
            or any(
                not isinstance(item, RuntimeCacheObservation)
                for item in self.cache_observations
            )
            or len({item.cache_kind for item in self.cache_observations})
            != len(self.cache_observations)
        ):
            raise RuntimePolicyError("runtime lifecycle observability is invalid")


class RuntimeAdapter(Protocol):
    """运行时适配器协议：定义容器生命周期操作的接口契约。"""

    async def fence_workspace(self, workspace_id: str, accepted_epoch: int) -> None:
        """对指定工作区执行 fencing 隔离。"""
        ...

    async def start(self, plan: RuntimeLaunchPlan) -> RuntimeObservation:
        """按启动计划创建并启动运行时容器。"""
        ...

    async def wait_healthy(self, observation: RuntimeObservation) -> None:
        """等待运行时容器达到健康状态。"""
        ...

    async def stop_workspace(
        self, workspace_id: str, fencing_epoch: int, grace_seconds: int
    ) -> None:
        """停止指定工作区的运行时容器。"""
        ...

    async def assert_absent(self, workspace_id: str, maximum_epoch: int) -> None:
        """断言指定工作区在最大纪元内不存在运行时容器。"""
        ...

    async def inspect_workspace(self, workspace_id: str) -> RuntimeObservation | None:
        """检查工作区运行时状态并返回观测记录。"""
        ...


class VolumeController(Protocol):
    """卷控制器协议：定义工作区卷挂载、释放与用量上报的接口契约。"""

    async def fence_and_mount(
        self, spec, fencing_epoch: int
    ) -> WorkspaceVolumeMount:
        """对卷执行 fencing 并挂载到工作区。"""
        ...

    async def release_writer(self, workspace_id: str, fencing_epoch: int) -> None:
        """释放指定纪元的写入租约。"""
        ...

    async def usage(self, workspace_id: str) -> dict[str, int]:
        """查询工作区卷用量。"""
        ...

    async def pending_usage(self, workspace_id: str) -> dict[str, int] | None:
        """查询待上报的卷用量。"""
        ...

    async def mark_usage_delivered(
        self, workspace_id: str, generation: int
    ) -> bool:
        """标记用量已上报。"""
        ...

    async def release_writer_through(
        self, workspace_id: str, maximum_fencing_epoch: int
    ) -> None:
        """释放不超过最大纪元的所有写入租约。"""
        ...


class SecretController(Protocol):
    """密钥控制器协议：定义密钥物化与清理的接口契约。"""

    async def materialize(
        self, command: RuntimeStartCommand
    ) -> tuple[RuntimeSecretMount, ...]:
        """按启动命令物化密钥挂载。"""
        ...

    async def cleanup(self, workspace_id: str, fencing_epoch: int) -> None:
        """清理指定纪元的密钥。"""
        ...

    async def cleanup_through(
        self, workspace_id: str, maximum_fencing_epoch: int
    ) -> None:
        """清理不超过最大纪元的所有密钥。"""
        ...


class IpcController(Protocol):
    """IPC 控制器协议：定义运行时 IPC 通道准备、停止通知与清理的接口契约。"""

    async def prepare(self, command: RuntimeStartCommand) -> RuntimeIpcMount:
        """准备 IPC 挂载。"""
        ...

    async def configure_git_bootstrap(self, command: RuntimeStartCommand, key_file: Path, hosts_file: Path) -> None:
        """配置 Git SSH 引导所需密钥。"""
        ...

    async def finish_git_bootstrap(self, workspace_id: str, fencing_epoch: int) -> None:
        """完成 Git SSH 引导。"""
        ...

    async def wait_registered(
        self,
        *,
        workspace_id: str,
        lease_id: str,
        fencing_epoch: int,
        timeout_seconds: int,
    ) -> str:
        """等待扩展端在 IPC 通道上完成注册。"""
        ...

    async def prepare_stop(
        self,
        *,
        workspace_id: str,
        lease_id: str,
        fencing_epoch: int,
        reason: str,
        timeout_seconds: int,
    ) -> Mapping[str, object]:
        """停止前检查文档保存状态。"""
        ...

    async def send_stop_notice(
        self,
        *,
        workspace_id: str,
        lease_id: str,
        fencing_epoch: int,
        reason: str,
        countdown_seconds: int,
        cancellable: bool,
        timeout_seconds: int = 10,
    ) -> Mapping[str, object]:
        """向扩展端发送停止倒计时通知。"""
        ...

    async def cleanup(self, workspace_id: str, fencing_epoch: int) -> None:
        """清理指定纪元的 IPC 资源。"""
        ...

    async def cleanup_through(
        self, workspace_id: str, maximum_fencing_epoch: int
    ) -> None:
        """清理不超过最大纪元的所有 IPC 资源。"""
        ...


class RuntimePlanCompiler(Protocol):
    """启动计划编译器协议：将启动命令与挂载编译为容器启动计划。"""

    def compile(
        self,
        command: RuntimeStartCommand,
        mount: WorkspaceVolumeMount,
        secret_mounts: tuple[RuntimeSecretMount, ...] = (),
        ipc_mount: RuntimeIpcMount | None = None,
        broker_ipc_mount: BrokerIpcMount | None = None,
        git_mirror_path: str | None = None,
    ) -> RuntimeLaunchPlan:
        """编译启动计划。"""
        ...


class RuntimeLifecycleManager:
    """工作区运行时生命周期管理器：编排启动、停止、fencing 与资源清理。"""

    # 停止后的用量事件属于可重试记账：运行时与写租约已释放后，后台扫描会
    # 继续投递。这里绝不能等待完整隧道事件 deadline，否则编辑器保存、Docker
    # 优雅退出和控制面确认会串行耗尽 stop RPC 的整体预算。
    _STOP_VOLUME_USAGE_REPORT_TIMEOUT_SECONDS = 5.0

    def __init__(
        self,
        *,
        state: AgentStateStore,
        runtime: RuntimeAdapter,
        volumes: VolumeController,
        compiler: RuntimePlanCompiler,
        clock,
        secrets: SecretController | None = None,
        ipcs: IpcController | None = None,
        broker_ipcs=None,
        report_volume_usage: Callable[[str, int, dict[str, int]], Awaitable[None]] | None = None,
        monotonic_clock: Callable[[], float] = time.monotonic,
        git_mirror_cache: "GitMirrorCache | None" = None,
        image_preparer=None,
    ) -> None:
        """初始化生命周期管理器并注入各控制器依赖。"""
        if not callable(monotonic_clock):
            raise TypeError("monotonic_clock must be callable")
        self._state = state
        self._runtime = runtime
        self._volumes = volumes
        self._compiler = compiler
        self._clock = clock
        self._secrets = secrets
        self._ipcs = ipcs
        self._broker_ipcs = broker_ipcs
        self._report_volume_usage = report_volume_usage
        self._monotonic = monotonic_clock
        self._git_mirror_cache = git_mirror_cache
        self._image_preparer = image_preparer
        self._operation_locks: WeakValueDictionary[UUID, asyncio.Lock] = WeakValueDictionary()
        self._startup_failures: dict[str, RuntimeStartupFailureObservation] = {}

    async def start(
        self, command: RuntimeStartCommand
    ) -> RuntimeLifecycleResult:
        """启动工作区运行时：校验租约、可选镜像缓存检查，失败时记录观测。"""
        if not isinstance(command, RuntimeStartCommand):
            raise TypeError("command must be RuntimeStartCommand")
        self._startup_failures.pop(command.request_id, None)
        started_at = float(self._monotonic())
        try:
            now = int(self._clock())
            if command.lease.state not in {"acquiring", "active"}:
                raise AgentStateConflict("lease state does not permit runtime start")
            if command.lease.expires_at <= now:
                raise AgentStateConflict("lease expired before runtime start")
            async with self._operation_lock(command.spec.workspace_id):
                if command.require_cached_image:
                    # Cache may be evicted after Panel's pre-lease check. Never
                    # initialize/mount or mutate a user volume for this miss.
                    if self._image_preparer is None:
                        raise RuntimePolicyError("Runtime image preparation is unavailable")
                    try:
                        cached = await self._image_preparer.cached(command.spec.image_digest, self._image_preparer.architecture)
                    except Exception as error:
                        raise RuntimePolicyError("Runtime image cache verification failed") from error
                    if not cached:
                        raise RuntimePolicyError("Runtime prepared image cache is no longer present; retry startup")
                return await self._start(command)
        except BaseException as error:
            if command.request_id not in self._startup_failures:
                self._remember_start_failure(
                    command.request_id,
                    RuntimeStartupFailureObservation(
                        startup_observations=(),
                        cache_observations=(),
                        failed_phase=None,
                        failure_duration_seconds=max(
                            0.0,
                            float(self._monotonic()) - started_at,
                        ),
                        error_type=self._observability_error_type(error),
                        rollback_result=None,
                        rollback_error_type=None,
                    ),
                )
            raise

    def take_start_failure(
        self, request_id: str
    ) -> RuntimeStartupFailureObservation | None:
        """取出并清除指定请求的启动失败观测记录。"""
        if not isinstance(request_id, str):
            raise TypeError("request_id must be a string")
        return self._startup_failures.pop(request_id, None)

    async def _start(
        self, command: RuntimeStartCommand
    ) -> RuntimeLifecycleResult:
        """执行实际启动流程：复用检查、fencing、卷挂载、IPC、镜像启动与健康等待。"""
        startup_started = float(self._monotonic())
        recovery = "SM_WORKSPACE_RECOVERY_LIMIT_BYTES" in dict(command.spec.environment)
        now = int(self._clock())
        if command.lease.expires_at <= now:
            raise AgentStateConflict("lease expired before runtime start")
        decision = await self._state_call(self._state.begin_start, command, now=now)
        if decision.reused:
            observations: list[RuntimeStartupObservation] = []
            active_phase: str | None = "container"
            active_phase_started = float(self._monotonic())
            observation = await self._runtime.inspect_workspace(command.spec.workspace_id)
            if observation is not None:
                self._assert_observation(command, observation)
                if observation.container_id != decision.record.container_id:
                    raise RuntimePolicyError("reused Runtime container identity changed")
                if observation.running and not observation.healthy:
                    raise RuntimePolicyError("reused Runtime is not healthy")
            try:
                if observation is None or not observation.running:
                    raise RuntimePolicyError("reused Runtime is unavailable")
                observations.append(
                    self._startup_observation("container", active_phase_started)
                )
                active_phase = None
                if self._ipcs is not None and not recovery:
                    await self._ipcs.prepare(command)
                if self._broker_ipcs is not None and not recovery:
                    await self._broker_ipcs.prepare(
                        workspace_id=command.spec.workspace_id,
                        lease_id=command.lease.lease_id,
                        fencing_epoch=command.lease.fencing_epoch,
                        workspace_uid=command.spec.volume.uid,
                        workspace_gid=command.spec.volume.gid,
                        broker_uid=65532,
                        broker_gid=65532,
                    )
                active_phase = "volume_scan"
                active_phase_started = float(self._monotonic())
                scan_duration = await self._measure_and_report_start(command)
                observations.append(
                    RuntimeStartupObservation("volume_scan", scan_duration)
                )
                active_phase = None
                # The local IPC socket is prepared above, while the extension
                # itself is activated only after an IDE client attaches.  Keep
                # the protocol's required phase for observability, but do not
                # mistake asynchronous extension registration for a startup
                # blocker.
                observations.append(RuntimeStartupObservation("extension", 0.0))
                return self._result(
                    decision.record,
                    reused=True,
                    observation=observation,
                    startup_observations=tuple(observations),
                    cache_observations=(RuntimeCacheObservation("volume", "hit"),),
                )
            except asyncio.CancelledError:
                raise
            except BaseException as start_error:
                rollback_succeeded, cleanup_error = (
                    await self._rollback_failed_start(
                        command,
                        start_error=start_error,
                        release_writer=True,
                    )
                )
                cache_observations = [RuntimeCacheObservation("volume", "hit")]
                if observation is not None and observation.image_cache_hit is not None:
                    cache_observations.append(
                        RuntimeCacheObservation(
                            "image",
                            "hit" if observation.image_cache_hit else "miss",
                            downloaded_bytes=(
                                None if observation.image_cache_hit else observation.image_downloaded_bytes
                            ),
                            total_bytes=(
                                None if observation.image_cache_hit else observation.image_total_bytes
                            ),
                        )
                    )
                self._remember_start_failure(
                    command.request_id,
                    RuntimeStartupFailureObservation(
                        startup_observations=tuple(observations),
                        cache_observations=tuple(cache_observations),
                        failed_phase=active_phase,
                        failure_duration_seconds=max(
                            0.0,
                            float(self._monotonic())
                            - (
                                active_phase_started
                                if active_phase is not None
                                else startup_started
                            ),
                        ),
                        error_type=self._observability_error_type(start_error),
                        rollback_result=(
                            "success" if rollback_succeeded else "error"
                        ),
                        rollback_error_type=(
                            "none"
                            if rollback_succeeded
                            else self._observability_error_type(
                                cleanup_error or start_error
                            )
                        ),
                    ),
                )
                raise

        mount_attempted = False
        mount: WorkspaceVolumeMount | None = None
        ipc_mount: RuntimeIpcMount | None = None
        broker_ipc_mount: BrokerIpcMount | None = None
        observation: RuntimeObservation | None = None
        git_mirror_result: "GitMirrorResult | None" = None
        observations: list[RuntimeStartupObservation] = []
        active_phase: str | None = None
        active_phase_started = startup_started
        try:
            await self._runtime.fence_workspace(
                command.spec.workspace_id, command.lease.fencing_epoch
            )
            maximum_old_epoch = max(
                decision.previous_fencing_epoch,
                command.lease.fencing_epoch - 1,
            )
            await self._runtime.assert_absent(
                command.spec.workspace_id, maximum_old_epoch
            )
            if self._secrets is not None and decision.previous_fencing_epoch > 0:
                await self._secrets.cleanup(
                    command.spec.workspace_id,
                    decision.previous_fencing_epoch,
                )
            if self._ipcs is not None and decision.previous_fencing_epoch > 0:
                await self._ipcs.cleanup(
                    command.spec.workspace_id,
                    decision.previous_fencing_epoch,
                )
            if self._broker_ipcs is not None and decision.previous_fencing_epoch > 0:
                await self._broker_ipcs.cleanup_workspace_through(
                    command.spec.workspace_id,
                    decision.previous_fencing_epoch,
                )
            active_phase = "volume_mount"
            active_phase_started = float(self._monotonic())
            mount_attempted = True
            mount = await _finish_before_cancel(
                self._volumes.fence_and_mount(command.spec, command.lease.fencing_epoch)
            )
            observations.append(
                self._startup_observation("volume_mount", active_phase_started)
            )
            active_phase = None
            await self._state_call(
                self._state.mark_starting,
                command,
                writer_epoch=mount.writer_epoch,
                now=int(self._clock()),
            )
            if self._ipcs is not None and not recovery:
                ipc_mount = await self._ipcs.prepare(command)
            if self._broker_ipcs is not None and not recovery:
                broker_ipc_mount = await self._broker_ipcs.prepare(
                    workspace_id=command.spec.workspace_id,
                    lease_id=command.lease.lease_id,
                    fencing_epoch=command.lease.fencing_epoch,
                    workspace_uid=command.spec.volume.uid,
                    workspace_gid=command.spec.volume.gid,
                    broker_uid=65532,
                    broker_gid=65532,
                )
            active_phase = "volume_scan"
            active_phase_started = float(self._monotonic())
            scan_duration = await self._measure_and_report_start(command)
            observations.append(
                RuntimeStartupObservation("volume_scan", scan_duration)
            )
            active_phase = None
            secret_mounts: tuple[RuntimeSecretMount, ...] = ()
            if command.spec.secret_files:
                if self._secrets is None:
                    raise RuntimePolicyError("runtime secret resolver is unavailable")
                secret_mounts = await self._secrets.materialize(command)
            git_ssh_broker = dict(command.spec.environment).get("SM_WORKSPACE_GIT_SSH_BROKER") == "1"
            if git_ssh_broker:
                if self._ipcs is None or ipc_mount is None:
                    raise RuntimePolicyError("Workspace Git SSH broker requires Runtime IPC")
                paths = {binding.mount_path: binding.host_path for binding in secret_mounts}
                key_file = paths.get("/run/secrets/workspace-git/id_ed25519")
                hosts_file = paths.get("/run/secrets/workspace-git/known_hosts")
                if key_file is None or hosts_file is None:
                    raise RuntimePolicyError("Workspace Git bootstrap secrets are unavailable")
                await self._ipcs.configure_git_bootstrap(command, key_file, hosts_file)
            # SSH mirror fetch 必须发生在 Secret 物化之后；失败会阻断启动，不能
            # 静默退化为一个无法 fetch/push 的 Workspace。
            git_mirror_path: str | None = None
            if self._git_mirror_cache is not None:
                git_mirror_result, git_mirror_path = await self._resolve_git_mirror(
                    command,
                    secret_mounts,
                )
            compiler_kwargs = {"git_mirror_path": git_mirror_path}
            if broker_ipc_mount is not None:
                compiler_kwargs["broker_ipc_mount"] = broker_ipc_mount
            if ipc_mount is not None:
                plan = self._compiler.compile(
                    command,
                    mount,
                    secret_mounts,
                    ipc_mount=ipc_mount,
                    **compiler_kwargs,
                )
            elif secret_mounts:
                plan = self._compiler.compile(
                    command, mount, secret_mounts,
                    **compiler_kwargs,
                )
            else:
                plan = self._compiler.compile(
                    command, mount,
                    **compiler_kwargs,
                )
            active_phase = "container"
            active_phase_started = float(self._monotonic())
            if command.lease.expires_at <= int(self._clock()):
                raise AgentStateConflict("lease expired during runtime start")
            observation = await self._runtime.start(plan)
            self._assert_observation(command, observation)
            await self._runtime.wait_healthy(observation)
            if git_ssh_broker:
                await self._ipcs.finish_git_bootstrap(command.spec.workspace_id, command.lease.fencing_epoch)
            observations.append(
                self._startup_observation("container", active_phase_started)
            )
            active_phase = None
            # code-server creates its Extension Host when the user opens the
            # IDE.  Its platform extension registers over the prepared local
            # IPC channel at that point; waiting for it here would make the
            # route unreachable and deadlock first browser access.  Lifecycle
            # operations which require save/dirty state continue to require a
            # registered extension in ``_prepare_stop``.
            observations.append(RuntimeStartupObservation("extension", 0.0))
            record = await self._state_call(
                self._state.mark_running,
                command,
                container_id=observation.container_id,
                writer_epoch=mount.writer_epoch,
                now=int(self._clock()),
            )
            cache_observations = self._cache_observations(
                mount, observation, git_mirror_result,
            )
            return self._result(
                record,
                reused=False,
                observation=observation,
                startup_observations=tuple(observations),
                cache_observations=tuple(cache_observations),
            )
        except BaseException as start_error:
            rollback_succeeded, cleanup_error = await self._rollback_failed_start(
                command,
                start_error=start_error,
                release_writer=mount_attempted,
                partial_mount=mount_attempted and mount is None,
            )
            self._remember_start_failure(
                command.request_id,
                RuntimeStartupFailureObservation(
                    startup_observations=tuple(observations),
                    cache_observations=self._cache_observations(
                        mount,
                        observation,
                        git_mirror_result,
                    ),
                    failed_phase=active_phase,
                    failure_duration_seconds=max(
                        0.0,
                        float(self._monotonic())
                        - (
                            active_phase_started
                            if active_phase is not None
                            else startup_started
                        ),
                    ),
                    error_type=self._observability_error_type(start_error),
                    rollback_result=(
                        "success" if rollback_succeeded else "error"
                    ),
                    rollback_error_type=(
                        "none"
                        if rollback_succeeded
                        else self._observability_error_type(
                            cleanup_error or start_error
                        )
                    ),
                ),
            )
            raise

    async def stop(
        self, command: RuntimeStopCommand
    ) -> RuntimeLifecycleResult:
        """停止工作区运行时（加操作锁后委托 _stop）。"""
        if not isinstance(command, RuntimeStopCommand):
            raise TypeError("command must be RuntimeStopCommand")
        async with self._operation_lock(command.workspace_id):
            return await self._stop(command)

    async def notify_stop_imminent(
        self,
        *,
        workspace_id: str,
        lease_id: str,
        fencing_epoch: int,
        placement_version: int,
        reason: str,
        countdown_seconds: int = 120,
    ) -> bool:
        """向扩展端推送 120 秒倒计时预警。

        :param workspace_id: 工作区 UUID。
        :param lease_id: 租约 UUID。
        :param fencing_epoch: 隔离代次。
        :param placement_version: 放置版本号。
        :param reason: 停止原因（需为可预警类，排除 lease_lost / workspace_deleted；
            原因枚举与倒计时范围由下游 IPC ``send_stop_notice`` 及契约解析器校验）。
        :param countdown_seconds: 倒计时秒数（默认 120；合法范围 120-600 由下游 IPC 校验）。
        :returns: 通知是否成功送达（扩展不可达或 ack 超时返回 False，不抛异常）。
        """
        if self._ipcs is None:
            return False
        cancellable = reason in {"idle_timeout", "user_requested"}
        try:
            result = await self._ipcs.send_stop_notice(
                workspace_id=workspace_id,
                lease_id=lease_id,
                fencing_epoch=fencing_epoch,
                reason=reason,
                countdown_seconds=countdown_seconds,
                cancellable=cancellable,
            )
        except RuntimeIpcError:
            # lease_lost / workspace_deleted / 不可达：返回 False 不阻塞 reconcile。
            return False
        return isinstance(result, Mapping) and result.get("received") is True

    async def ensure_absent(self, payload: object) -> dict[str, object]:
        """确保工作区运行时不存在：停止容器、清理资源并标记 absent 状态。"""
        command = (
            payload
            if isinstance(payload, RuntimeEnsureAbsentCommand)
            else parse_runtime_ensure_absent_command(payload)
        )
        async with self._operation_lock(command.workspace_id):
            current = await self._state_call(self._state.get, command.workspace_id)
            if (
                current is not None
                and current.highest_fencing_epoch
                > command.maximum_fencing_epoch
            ):
                raise AgentStateConflict(
                    "Runtime absence command is older than local state"
                )
            await self._runtime.stop_workspace(
                command.workspace_id,
                command.maximum_fencing_epoch,
                0,
            )
            await self._runtime.assert_absent(
                command.workspace_id,
                command.maximum_fencing_epoch,
            )
            _, error = await self._cleanup_absent_resources(
                command.workspace_id, command.maximum_fencing_epoch, through=True
            )
            if error is not None:
                raise error
            await self._state_call(
                self._state.mark_absent,
                command.workspace_id,
                maximum_fencing_epoch=command.maximum_fencing_epoch,
                now=int(self._clock()),
            )
            return {
                "workspace_id": command.workspace_id,
                "maximum_fencing_epoch": command.maximum_fencing_epoch,
                "absent": True,
            }

    async def _stop(
        self, command: RuntimeStopCommand
    ) -> RuntimeLifecycleResult:
        """执行实际停止流程：保存检查、停止容器、上报用量、清理资源。"""
        stop_started_at = float(self._monotonic())
        self._log_stop_phase(command, "begin", stop_started_at)
        current = await self._state_call(self._state.get, command.workspace_id)
        forced_with_unsaved_risk = False
        if current is None:
            raise AgentStateConflict("Workspace runtime state is unavailable")
        self._state.validate_stop(command, current)
        if current.state != "stopped":
            observation = await self._runtime.inspect_workspace(command.workspace_id)
            if observation is not None and observation.running and not observation.storage_recovery:
                forced_with_unsaved_risk = await self._prepare_stop(
                    command, current, observation
                )
        self._log_stop_phase(command, "prepared", stop_started_at)
        decision = await self._state_call(
            self._state.begin_stop,
            command,
            now=int(self._clock()),
        )
        if decision.reused:
            return self._result(
                decision.record,
                reused=True,
                forced_with_unsaved_risk=decision.forced_with_unsaved_risk,
            )
        runtime_absent = writer_released = False
        try:
            await self._runtime.stop_workspace(
                command.workspace_id,
                command.fencing_epoch,
                command.grace_seconds,
            )
            self._log_stop_phase(command, "runtime_absent_pending", stop_started_at)
            await self._runtime.assert_absent(
                command.workspace_id,
                command.fencing_epoch,
            )
            runtime_absent = True
            self._log_stop_phase(command, "runtime_absent", stop_started_at)
            if self._report_volume_usage is not None:
                try:
                    usage = await self._volumes.usage(command.workspace_id)
                    await asyncio.wait_for(
                        self._report_volume_usage(
                            command.workspace_id,
                            command.fencing_epoch,
                            usage,
                        ),
                        timeout=self._STOP_VOLUME_USAGE_REPORT_TIMEOUT_SECONDS,
                    )
                    await self._volumes.mark_usage_delivered(
                        command.workspace_id,
                        usage["generation"],
                    )
                except Exception:
                    # Usage delivery is retriable control-plane accounting; it must
                    # never strand an already-stopped Runtime or its writer lease.
                    pass
            self._log_stop_phase(command, "usage_reported_or_deferred", stop_started_at)
            writer_released, error = await self._cleanup_absent_resources(
                command.workspace_id, command.fencing_epoch,
                stop=command, started_at=stop_started_at,
            )
            if error is not None:
                raise error
            record = await self._state_call(
                self._state.mark_stopped,
                command,
                forced_with_unsaved_risk=forced_with_unsaved_risk,
                now=int(self._clock()),
            )
            return self._result(
                record,
                reused=False,
                forced_with_unsaved_risk=forced_with_unsaved_risk,
            )
        except BaseException:
            self._log_stop_phase(command, "failed", stop_started_at)
            await self._state_call(
                self._state.mark_stop_failed,
                command,
                runtime_absent=runtime_absent,
                writer_released=writer_released,
                now=int(self._clock()),
            )
            raise

    def _log_stop_phase(
        self,
        command: RuntimeStopCommand,
        phase: str,
        started_at: float,
    ) -> None:
        """记录停止流程各阶段的耗时日志。"""
        logger.warning(
            "Workspace Runtime stop phase=%s workspace=%s epoch=%s elapsed_seconds=%.3f",
            phase,
            command.workspace_id,
            command.fencing_epoch,
            max(0.0, float(self._monotonic()) - started_at),
        )

    async def _measure_and_report_start(
        self, command: RuntimeStartCommand
    ) -> float:
        """测量卷扫描耗时并上报用量，同时校验逻辑存储限额。"""
        if self._report_volume_usage is None:
            raise RuntimePolicyError("managed volume usage reporting is unavailable")
        started_at = float(self._monotonic())
        usage = await self._volumes.usage(command.spec.workspace_id)
        duration = max(0.0, float(self._monotonic()) - started_at)
        await self._report_volume_usage(
            command.spec.workspace_id,
            command.lease.fencing_epoch,
            usage,
        )
        await self._volumes.mark_usage_delivered(
            command.spec.workspace_id,
            usage["generation"],
        )
        if "SM_WORKSPACE_RECOVERY_LIMIT_BYTES" not in dict(command.spec.environment) and (
            usage["logical_bytes_used"] >= command.spec.volume.bytes_logical_limit
            or usage["inodes_used"] >= command.spec.volume.inodes_logical_limit
        ):
            raise RuntimePolicyError("workspace logical storage limit exceeded")
        return duration

    async def _resolve_git_mirror(
        self,
        command: RuntimeStartCommand,
        secret_mounts: tuple[RuntimeSecretMount, ...],
    ) -> tuple["GitMirrorResult | None", str | None]:
        """从 spec environment 提取 git binding，调 mirror cache resolve。

        :param command: 启动命令。
        :returns: (mirror result, local path) 元组；无 git binding 或
            resolve 失败时返回 (None, None)。
        """
        env = dict(command.spec.environment)
        clone_url = str(env.get("SM_WORKSPACE_GIT_REMOTE_URL", "") or "")
        if not clone_url:
            return None, None
        repository_id = str(
            env.get("SM_WORKSPACE_GIT_REPOSITORY_ID", "") or ""
        )
        checkout_commit = str(
            env.get("SM_WORKSPACE_GIT_CHECKOUT_COMMIT", "") or ""
        )
        try:
            UUID(repository_id)
        except (TypeError, ValueError) as error:
            raise RuntimePolicyError(
                "workspace Git repository identity is unavailable"
            ) from error
        if not checkout_commit:
            # 空仓库尚无可固定的 Git object。此时 code-server bootstrap 会保留
            # 受约束的 `init -b` 首次提交路径；不能伪造 commit 或用 branch
            # 充当 mirror cache key。
            return None, None
        if re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", checkout_commit, flags=re.IGNORECASE) is None:
            raise RuntimePolicyError("workspace Git checkout commit is unavailable")
        mounts = {item.mount_path: str(item.host_path) for item in secret_mounts}
        private_key_path = mounts.get("/run/secrets/workspace-git/id_ed25519")
        known_hosts_path = mounts.get("/run/secrets/workspace-git/known_hosts")
        if not private_key_path or not known_hosts_path:
            raise RuntimePolicyError("workspace Git SSH secrets are unavailable")
        try:
            result = await self._git_mirror_cache.resolve(
                code_repository_id=repository_id,
                commit_sha=checkout_commit,
                clone_url=clone_url,
                ssh_private_key_path=private_key_path,
                ssh_known_hosts_path=known_hosts_path,
                verify_write=True,
            )
        except Exception as error:
            raise RuntimePolicyError(
                "workspace Git deploy key verification failed"
            ) from error
        return result, result.local_path if result.hit else None

    def _startup_observation(
        self, phase: str, started_at: float
    ) -> RuntimeStartupObservation:
        """构造单个启动阶段的耗时观测记录。"""
        return RuntimeStartupObservation(
            phase=phase,
            duration_seconds=max(0.0, float(self._monotonic()) - started_at),
        )

    def _cache_observations(
        self,
        mount: WorkspaceVolumeMount | None,
        observation: RuntimeObservation | None,
        git_mirror_result: "GitMirrorResult | None" = None,
    ) -> tuple[RuntimeCacheObservation, ...]:
        """汇总卷、镜像与 Git 镜像的缓存命中观测。"""
        values: list[RuntimeCacheObservation] = []
        if mount is not None and mount.cache_hit is not None:
            values.append(
                RuntimeCacheObservation(
                    "volume",
                    "hit" if mount.cache_hit else "miss",
                )
            )
        if observation is not None and observation.image_cache_hit is not None:
            values.append(
                RuntimeCacheObservation(
                    "image",
                    "hit" if observation.image_cache_hit else "miss",
                    downloaded_bytes=(
                        None if observation.image_cache_hit else observation.image_downloaded_bytes
                    ),
                    total_bytes=(
                        None if observation.image_cache_hit else observation.image_total_bytes
                    ),
                )
            )
        if git_mirror_result is not None:
            values.append(
                RuntimeCacheObservation(
                    "git_mirror",
                    "hit" if git_mirror_result.hit else "miss",
                    downloaded_bytes=(
                        None if git_mirror_result.hit else git_mirror_result.downloaded_bytes
                    ),
                    total_bytes=(
                        None if git_mirror_result.hit else git_mirror_result.total_bytes
                    ),
                )
            )
        return tuple(values)

    def _remember_start_failure(
        self,
        request_id: str,
        observation: RuntimeStartupFailureObservation,
    ) -> None:
        """记录启动失败观测（超出上限时淘汰最旧条目）。"""
        if len(self._startup_failures) >= 1024:
            self._startup_failures.pop(next(iter(self._startup_failures)))
        self._startup_failures[request_id] = observation

    async def _cleanup_absent_resources(
        self,
        workspace_id: str,
        epoch: int,
        *,
        through: bool = False,
        release_writer: bool = True,
        partial_mount: bool = False,
        stop: RuntimeStopCommand | None = None,
        started_at: float = 0.0,
    ) -> tuple[bool, BaseException | None]:
        """清理 absent 资源：密钥、IPC、broker 与写入租约，返回释放状态与首个错误。"""
        first_error: BaseException | None = None

        async def attempt(action, *args, **kwargs) -> bool:
            """执行单项清理动作，记录首个错误并返回是否成功。"""
            nonlocal first_error
            try:
                await action(*args, **kwargs)
                return True
            except BaseException as error:
                if first_error is None:
                    first_error = error
                else:
                    first_error.add_note(f"Additional cleanup failure: {type(error).__name__}")
                return False

        if self._secrets is not None:
            cleanup = self._secrets.cleanup_through if through else self._secrets.cleanup
            await attempt(cleanup, workspace_id, epoch)
        if stop is not None and first_error is None:
            self._log_stop_phase(stop, "secrets_cleaned", started_at)
        if self._ipcs is not None:
            cleanup = self._ipcs.cleanup_through if through else self._ipcs.cleanup
            await attempt(cleanup, workspace_id, epoch)
        if self._broker_ipcs is not None:
            if stop is None:
                await attempt(self._broker_ipcs.cleanup_workspace_through, workspace_id, epoch)
            else:
                await attempt(
                    self._broker_ipcs.cleanup, workspace_id=workspace_id,
                    lease_id=stop.lease_id, fencing_epoch=epoch,
                )
        if stop is not None and first_error is None:
            self._log_stop_phase(stop, "ipc_cleaned", started_at)
        released = not release_writer
        if release_writer:
            release = (
                self._volumes.release_writer_through
                if through or partial_mount else self._volumes.release_writer
            )
            released = await attempt(release, workspace_id, epoch)
        if stop is not None and released:
            self._log_stop_phase(stop, "writer_released", started_at)
        return released, first_error

    async def _rollback_failed_start(
        self,
        command: RuntimeStartCommand,
        *,
        start_error: BaseException,
        release_writer: bool,
        partial_mount: bool = False,
    ) -> tuple[bool, BaseException | None]:
        """启动失败后的回滚：停止容器、清理资源并更新失败状态。"""
        runtime_absent = False
        writer_released = not release_writer
        cleanup_error: BaseException | None = None
        try:
            await self._runtime.stop_workspace(
                command.spec.workspace_id,
                command.lease.fencing_epoch,
                0,
            )
            await self._runtime.assert_absent(
                command.spec.workspace_id,
                command.lease.fencing_epoch,
            )
            runtime_absent = True
            writer_released, error = await self._cleanup_absent_resources(
                command.spec.workspace_id, command.lease.fencing_epoch,
                release_writer=release_writer, partial_mount=partial_mount,
            )
            if error is not None:
                raise error
        except BaseException as caught_cleanup_error:
            cleanup_error = caught_cleanup_error
            start_error.add_note(
                "Runtime cleanup also failed: "
                f"{type(caught_cleanup_error).__name__}"
            )
        try:
            await self._state_call(
                self._state.mark_start_failed,
                command,
                runtime_absent=runtime_absent,
                writer_released=writer_released,
                now=int(self._clock()),
            )
        except BaseException as state_error:
            if cleanup_error is None:
                cleanup_error = state_error
            start_error.add_note(
                "Runtime failure state update also failed: "
                f"{type(state_error).__name__}"
            )
        return (
            cleanup_error is None and runtime_absent and writer_released,
            cleanup_error,
        )

    @staticmethod
    def _observability_error_type(error: BaseException) -> str:
        """将异常映射为可观测性错误类型分类（沿 __cause__ 链最多追溯 4 层）。"""
        current: BaseException | None = error
        for _ in range(4):
            if current is None:
                break
            if isinstance(current, (asyncio.TimeoutError, TimeoutError)):
                return "timeout"
            if isinstance(current, ConnectionError):
                return "disconnected"
            if isinstance(current, RuntimeIpcError):
                if current.__cause__ is not None:
                    current = current.__cause__
                    continue
                return "upstream"
            if isinstance(current, (RuntimePolicyError, AgentStateConflict)):
                return "admission"
            current = current.__cause__
        return "internal"

    async def _prepare_stop(
        self, command: RuntimeStopCommand, current, observation: RuntimeObservation
    ) -> bool:
        """停止前检查文档保存状态，非强制停止时阻止有未保存风险的停止。"""
        forced = command.reason in {
            "user_confirmed",
            "security_update",
            "admin_forced",
            "lease_lost",
            "workspace_deleted",
            "max_runtime",
        }
        if self._ipcs is None or command.grace_seconds < 1:
            if not forced:
                logger.warning("Workspace stop save check reason=%s",
                               "ipc_controller_missing" if self._ipcs is None else "save_grace_missing")
                self._block_unsafe_stop(command, current, observation)
            return True
        try:
            result = await self._ipcs.prepare_stop(
                workspace_id=command.workspace_id,
                lease_id=command.lease_id,
                fencing_epoch=command.fencing_epoch,
                reason=command.reason,
                timeout_seconds=min(command.grace_seconds, 30),
            )
            if not isinstance(result, Mapping) or set(result) != {"saved", "dirty"}:
                raise RuntimeIpcError("Workspace prepare_stop result is invalid")
            dirty = result["dirty"]
            if not isinstance(result["saved"], bool) or not isinstance(dirty, Mapping):
                raise RuntimeIpcError("Workspace prepare_stop result is invalid")
            dirty_documents = dirty.get("dirty_documents")
            collection_failed = dirty.get("collection_failed", False)
            documents_truncated = dirty.get("dirty_documents_truncated", False)
            if (
                not isinstance(dirty_documents, list)
                or any(not isinstance(item, str) for item in dirty_documents)
                or not isinstance(collection_failed, bool)
                or not isinstance(documents_truncated, bool)
            ):
                raise RuntimeIpcError("Workspace dirty summary is invalid")
            unsaved_risk = (
                result["saved"] is not True
                or bool(dirty_documents)
                or documents_truncated
                or collection_failed
            )
            if unsaved_risk and not forced:
                self._block_unsafe_stop(command, current, observation)
            return bool(unsaved_risk and forced)
        except RuntimeIpcUnavailable:
            if not forced:
                self._block_unsafe_stop(command, current, observation)
            return True
        except RuntimeIpcError:
            if not forced:
                raise
            return True

    @staticmethod
    def _block_unsafe_stop(command: RuntimeStopCommand, current, observation: RuntimeObservation) -> None:
        """校验观测绑定一致后抛出停止阻断异常。"""
        if (
            current is None
            or current.state != "running"
            or current.workspace_id != command.workspace_id
            or current.lease_id != command.lease_id
            or current.highest_fencing_epoch != command.fencing_epoch
            or current.placement_version != command.placement_version
            or not observation.managed
            or observation.workspace_id != command.workspace_id
            or observation.fencing_epoch != command.fencing_epoch
            or observation.placement_version != command.placement_version
            or observation.runtime_id != current.runtime_id
            or observation.container_id != current.container_id
        ):
            raise RuntimePolicyError("Runtime stop observation binding differs")
        raise RuntimeStopSaveBlocked(current.runtime_id)

    def _operation_lock(self, workspace_id: str) -> asyncio.Lock:
        """按工作区标识获取或创建操作锁。"""
        key = UUID(workspace_id)
        lock = self._operation_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._operation_locks[key] = lock
        return lock

    @staticmethod
    async def _state_call(method, *args, **kwargs):
        """在线程池中执行状态存储调用，避免阻塞事件循环。"""
        loop = asyncio.get_running_loop()
        return await _finish_before_cancel(
            loop.run_in_executor(_STATE_EXECUTOR, functools.partial(method, *args, **kwargs))
        )

    @staticmethod
    def _assert_observation(
        command: RuntimeStartCommand,
        observation: RuntimeObservation,
    ) -> None:
        """校验运行时观测记录与启动命令的绑定一致。"""
        if (
            not observation.managed
            or observation.workspace_id != command.spec.workspace_id
            or observation.runtime_id != command.lease.runtime_id
            or observation.fencing_epoch != command.lease.fencing_epoch
            or observation.placement_version != command.lease.placement_version
            or observation.spec_sha256 != command.spec_sha256
            or observation.storage_recovery != ("SM_WORKSPACE_RECOVERY_LIMIT_BYTES" in dict(command.spec.environment))
        ):
            raise RuntimePolicyError("runtime observation does not match start command")
        if not observation.container_id:
            raise RuntimePolicyError("runtime observation has no container id")

    @staticmethod
    def _result(
        record,
        *,
        reused: bool,
        observation=None,
        forced_with_unsaved_risk: bool = False,
        startup_observations: tuple[RuntimeStartupObservation, ...] = (),
        cache_observations: tuple[RuntimeCacheObservation, ...] = (),
    ) -> RuntimeLifecycleResult:
        """由状态记录与观测构造生命周期结果对象。"""
        return RuntimeLifecycleResult(
            workspace_id=record.workspace_id,
            state=record.state,
            runtime_id=record.runtime_id,
            container_id=record.container_id,
            fencing_epoch=record.highest_fencing_epoch,
            reused=reused,
            container_port=(observation.container_port if observation else None),
            local_port=(observation.local_port if observation else None),
            forced_with_unsaved_risk=forced_with_unsaved_risk,
            startup_observations=startup_observations,
            cache_observations=cache_observations,
        )


_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_NETWORK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


SecretResolver = Callable[
    [RuntimeStartCommand, tuple[str, ...]],
    Awaitable[Mapping[str, bytes]],
]


@dataclass(frozen=True)
class _RuntimeSecretBundle:
    """一次性密钥包（工作区、租约、纪元与密钥值映射）。"""

    workspace_id: str  # 工作区标识。
    lease_id: str  # 租约标识。
    fencing_epoch: int  # 隔离纪元。
    values: Mapping[str, bytes]  # 密钥引用到值的映射。


class AgentRuntimeSecretBundleStore:
    """One-shot in-memory handoff from the mTLS control frame to materialization."""

    _MAXIMUM_SECRET_BYTES = 16 * 1024
    _MAXIMUM_TOTAL_BYTES = 32 * 1024

    def __init__(self) -> None:
        """初始化空密钥包存储。"""
        self._bundles: dict[str, _RuntimeSecretBundle] = {}
        self._lock = asyncio.Lock()

    async def stage(
        self,
        command: RuntimeStartCommand,
        values: Mapping[str, bytes],
    ) -> None:
        """暂存密钥包：校验与启动规格一致、大小受限后入库。"""
        refs = tuple(item.secret_ref for item in command.spec.secret_files)
        if not isinstance(values, Mapping) or set(values) != set(refs):
            raise RuntimePolicyError("runtime secret bundle differs from Runtime spec")
        copied: dict[str, bytes] = {}
        total = 0
        for ref in refs:
            value = values.get(ref)
            if not isinstance(value, bytes) or not value:
                raise RuntimePolicyError("runtime secret bundle value is invalid")
            if len(value) > self._MAXIMUM_SECRET_BYTES:
                raise RuntimePolicyError("runtime secret bundle value exceeds size limit")
            total += len(value)
            if total > self._MAXIMUM_TOTAL_BYTES:
                raise RuntimePolicyError("runtime secret bundle exceeds total size limit")
            copied[ref] = bytes(value)
        bundle = _RuntimeSecretBundle(
            workspace_id=command.spec.workspace_id,
            lease_id=command.lease.lease_id,
            fencing_epoch=command.lease.fencing_epoch,
            values=copied,
        )
        async with self._lock:
            if command.request_id in self._bundles:
                raise RuntimePolicyError("runtime secret bundle request is duplicated")
            self._bundles[command.request_id] = bundle

    async def consume(
        self,
        command: RuntimeStartCommand,
        refs: tuple[str, ...],
    ) -> Mapping[str, bytes]:
        """消费并移除密钥包，校验绑定一致后返回密钥值。"""
        async with self._lock:
            bundle = self._bundles.pop(command.request_id, None)
        if bundle is None:
            raise RuntimePolicyError("runtime secret bundle is unavailable")
        if (
            bundle.workspace_id != command.spec.workspace_id
            or bundle.lease_id != command.lease.lease_id
            or bundle.fencing_epoch != command.lease.fencing_epoch
            or tuple(bundle.values) != refs
        ):
            raise RuntimePolicyError("runtime secret bundle binding differs")
        return dict(bundle.values)

    async def discard(self, request_id: str) -> None:
        """丢弃指定请求的暂存密钥包。"""
        async with self._lock:
            self._bundles.pop(request_id, None)


class AgentSecretMaterializer:
    """密钥物化器：将解析出的密钥值安全写入宿主文件系统并生成挂载绑定。"""

    _MAXIMUM_SECRET_BYTES = 16 * 1024
    _MAXIMUM_TOTAL_BYTES = 32 * 1024

    def __init__(
        self,
        *,
        root: Path,
        resolve: SecretResolver,
        apply_owner: Callable[[int, int, int], None] = os.fchown,
    ) -> None:
        """初始化密钥物化器，校验密钥根目录安全性。"""
        if not isinstance(root, Path) or not root.is_absolute():
            raise RuntimePolicyError("runtime secret root must be absolute")
        if str(root) in {"/", "/etc", "/run", "/var", "/srv"}:
            raise RuntimePolicyError("runtime secret root is unsafe")
        if any(part in {".", ".."} for part in root.parts):
            raise RuntimePolicyError("runtime secret root is unsafe")
        self._root = root
        self._resolve = resolve
        self._apply_owner = apply_owner

    async def materialize(
        self, command: RuntimeStartCommand
    ) -> tuple[RuntimeSecretMount, ...]:
        """解析并物化启动命令所需的密钥，返回挂载绑定列表。"""
        specs = command.spec.secret_files
        if not specs:
            return ()
        refs = tuple(item.secret_ref for item in specs)
        try:
            resolved = await self._resolve(command, refs)
        except Exception as error:
            raise RuntimePolicyError("runtime secret resolution failed") from error
        if not isinstance(resolved, Mapping) or set(resolved) != set(refs):
            raise RuntimePolicyError("runtime secret resolution result differs")
        values: list[bytes] = []
        total = 0
        for ref in refs:
            value = resolved.get(ref)
            if not isinstance(value, bytes) or not value:
                raise RuntimePolicyError("runtime secret value is invalid")
            if len(value) > self._MAXIMUM_SECRET_BYTES:
                raise RuntimePolicyError("runtime secret value exceeds size limit")
            total += len(value)
            if total > self._MAXIMUM_TOTAL_BYTES:
                raise RuntimePolicyError("runtime secret values exceed total size limit")
            values.append(value)
        return await _finish_before_cancel(asyncio.to_thread(self._write, command, tuple(values)))

    async def cleanup(self, workspace_id: str, fencing_epoch: int) -> None:
        """清理指定工作区与纪元的密钥目录。"""
        try:
            workspace = str(UUID(workspace_id))
        except (TypeError, ValueError, AttributeError) as error:
            raise RuntimePolicyError("runtime secret workspace id is invalid") from error
        if (
            isinstance(fencing_epoch, bool)
            or not isinstance(fencing_epoch, int)
            or fencing_epoch < 1
        ):
            raise RuntimePolicyError("runtime secret fencing epoch is invalid")
        await asyncio.to_thread(self._cleanup_epoch, workspace, fencing_epoch)

    async def cleanup_through(
        self,
        workspace_id: str,
        maximum_fencing_epoch: int,
    ) -> None:
        """清理不超过最大纪元的所有密钥目录。"""
        try:
            workspace = str(UUID(workspace_id))
        except (TypeError, ValueError, AttributeError) as error:
            raise RuntimePolicyError("runtime secret workspace id is invalid") from error
        if (
            isinstance(maximum_fencing_epoch, bool)
            or not isinstance(maximum_fencing_epoch, int)
            or maximum_fencing_epoch < 1
        ):
            raise RuntimePolicyError("runtime secret maximum epoch is invalid")
        await asyncio.to_thread(
            self._cleanup_through,
            workspace,
            maximum_fencing_epoch,
        )

    async def reconcile_orphans(self, valid_epochs: Mapping[str, int]) -> int:
        """清理孤儿密钥目录（不在有效纪元映射中的），返回清理数量。"""
        if not isinstance(valid_epochs, Mapping):
            raise TypeError("valid secret epochs must be a mapping")
        normalized: dict[str, int] = {}
        for workspace_id, fencing_epoch in valid_epochs.items():
            try:
                workspace = str(UUID(str(workspace_id)))
            except (TypeError, ValueError, AttributeError) as error:
                raise RuntimePolicyError(
                    "valid secret workspace id is invalid"
                ) from error
            if workspace != workspace_id or (
                isinstance(fencing_epoch, bool)
                or not isinstance(fencing_epoch, int)
                or fencing_epoch < 1
            ):
                raise RuntimePolicyError("valid secret epoch is invalid")
            normalized[workspace] = fencing_epoch
        return await asyncio.to_thread(self._reconcile_orphans, normalized)

    def _write(
        self,
        command: RuntimeStartCommand,
        values: tuple[bytes, ...],
    ) -> tuple[RuntimeSecretMount, ...]:
        """将密钥值写入宿主纪元目录并返回挂载绑定（失败时清理已写内容）。"""
        self._ensure_directory(self._root, mode=0o700)
        workspace_dir = self._root / command.spec.workspace_id
        self._ensure_directory(workspace_dir, mode=0o700)
        epoch_dir = workspace_dir / str(command.lease.fencing_epoch)
        try:
            epoch_dir.mkdir(mode=0o700)
        except FileExistsError as error:
            raise RuntimePolicyError("runtime secret epoch directory already exists") from error
        bindings: list[RuntimeSecretMount] = []
        try:
            for index, (spec, value) in enumerate(
                zip(command.spec.secret_files, values, strict=True)
            ):
                path = epoch_dir / f"secret-{index:04d}"
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                try:
                    flags |= os.O_NOFOLLOW
                except AttributeError:
                    pass
                descriptor = os.open(path, flags, 0o600)
                try:
                    view = memoryview(value)
                    while view:
                        written = os.write(descriptor, view)
                        if written <= 0:
                            raise RuntimePolicyError("runtime secret write failed")
                        view = view[written:]
                    os.fsync(descriptor)
                    self._apply_owner(
                        descriptor,
                        command.spec.volume.uid,
                        command.spec.volume.gid,
                    )
                    os.fchmod(descriptor, spec.mode)
                finally:
                    os.close(descriptor)
                bindings.append(RuntimeSecretMount(
                    host_path=path,
                    mount_path=spec.mount_path,
                    mode=spec.mode,
                ))
            return tuple(bindings)
        except BaseException:
            self._cleanup_epoch(command.spec.workspace_id, command.lease.fencing_epoch)
            raise

    @staticmethod
    def _ensure_directory(path: Path, *, mode: int) -> None:
        """确保目录存在且为安全目录（非符号链接、权限正确）。"""
        try:
            path.mkdir(parents=False, mode=mode)
        except FileExistsError:
            metadata = path.lstat()
            if not stat.S_ISDIR(metadata.st_mode) or path.is_symlink():
                raise RuntimePolicyError("runtime secret directory is unsafe")
            os.chmod(path, mode)

    def _cleanup_epoch(self, workspace_id: str, fencing_epoch: int) -> None:
        """删除指定纪元目录及其中的密钥文件。"""
        workspace_dir = self._root / workspace_id
        epoch_dir = workspace_dir / str(fencing_epoch)
        try:
            metadata = epoch_dir.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(metadata.st_mode) or epoch_dir.is_symlink():
            raise RuntimePolicyError("runtime secret epoch directory is unsafe")
        for child in epoch_dir.iterdir():
            child_metadata = child.lstat()
            if (
                not stat.S_ISREG(child_metadata.st_mode)
                or child.is_symlink()
                or not re.fullmatch(r"secret-[0-9]{4}", child.name)
            ):
                raise RuntimePolicyError("runtime secret epoch contains an unsafe entry")
            child.unlink()
        epoch_dir.rmdir()
        try:
            workspace_dir.rmdir()
        except OSError:
            pass

    def _cleanup_through(
        self,
        workspace_id: str,
        maximum_fencing_epoch: int,
    ) -> None:
        """删除工作区目录下不超过最大纪元的所有密钥纪元目录。"""
        workspace_dir = self._root / workspace_id
        try:
            metadata = workspace_dir.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(metadata.st_mode) or workspace_dir.is_symlink():
            raise RuntimePolicyError("runtime secret workspace directory is unsafe")
        entries = tuple(sorted(workspace_dir.iterdir(), key=lambda item: item.name))
        if len(entries) > 1024:
            raise RuntimePolicyError("runtime secret workspace exceeds hard limit")
        epochs: list[int] = []
        for entry in entries:
            try:
                fencing_epoch = int(entry.name)
            except ValueError as error:
                raise RuntimePolicyError(
                    "runtime secret workspace contains an unsafe entry"
                ) from error
            if fencing_epoch < 1:
                raise RuntimePolicyError(
                    "runtime secret workspace contains an unsafe epoch"
                )
            if fencing_epoch <= maximum_fencing_epoch:
                epochs.append(fencing_epoch)
        for fencing_epoch in epochs:
            self._cleanup_epoch(workspace_id, fencing_epoch)

    def _reconcile_orphans(self, valid_epochs: Mapping[str, int]) -> int:
        """扫描密钥根目录，清理不在有效纪元映射中的孤儿目录。"""
        if not self._root.exists():
            return 0
        if self._root.is_symlink() or not self._root.is_dir():
            raise RuntimePolicyError("runtime secret root is unsafe")
        removed = 0
        workspaces = tuple(sorted(self._root.iterdir(), key=lambda item: item.name))
        if len(workspaces) > 100_000:
            raise RuntimePolicyError("runtime secret root exceeds hard limit")
        for workspace_dir in workspaces:
            try:
                workspace_id = str(UUID(workspace_dir.name))
            except (TypeError, ValueError, AttributeError) as error:
                raise RuntimePolicyError(
                    "runtime secret root contains an unknown entry"
                ) from error
            if (
                workspace_id != workspace_dir.name
                or workspace_dir.is_symlink()
                or not workspace_dir.is_dir()
            ):
                raise RuntimePolicyError("runtime secret workspace entry is unsafe")
            epochs = tuple(sorted(workspace_dir.iterdir(), key=lambda item: item.name))
            if len(epochs) > 1024:
                raise RuntimePolicyError("runtime secret workspace exceeds hard limit")
            for epoch_dir in epochs:
                try:
                    fencing_epoch = int(epoch_dir.name)
                except ValueError as error:
                    raise RuntimePolicyError(
                        "runtime secret epoch entry is unsafe"
                    ) from error
                if (
                    fencing_epoch < 1
                    or str(fencing_epoch) != epoch_dir.name
                    or epoch_dir.is_symlink()
                    or not epoch_dir.is_dir()
                ):
                    raise RuntimePolicyError("runtime secret epoch entry is unsafe")
                if valid_epochs.get(workspace_id) == fencing_epoch:
                    continue
                self._cleanup_epoch(workspace_id, fencing_epoch)
                removed += 1
        return removed


@dataclass(frozen=True)
class AgentRuntimePolicy:
    """运行时代理部署策略：可执行文件、镜像目录、网络与各根目录配置。"""

    runtime_executable: str  # 容器运行时可执行文件（docker/podman）。
    image_references: tuple[tuple[str, str], ...]  # 镜像摘要到引用的目录。
    network_name: str  # 网络名称前缀。
    workspace_root: str = "/srv/workspaces"  # 工作区根目录。
    secret_root: str = "/run/workspace-runtime-agent/secrets"  # 密钥根目录。
    ipc_root: str = "/run/workspace-runtime-agent/ipc"  # IPC 根目录。
    daemon_secret_root: str = ""  # Daemon 侧密钥根目录。
    git_mirror_root: str = ""  # Git 镜像根目录。
    daemon_git_mirror_root: str = ""  # Daemon 侧 Git 镜像根目录。
    ipc_volume_name: str = ""  # IPC 卷名。
    require_ipc: bool = False  # 是否强制要求 IPC。
    local_git_host_gateway_host: str | None = None  # 本地 Git 主机网关。
    local_storage_host_gateway_host: str | None = None  # 本地存储主机网关。
    managed_image_repository: str = ""  # 受管镜像仓库。
    storage_recovery_script: str = ""  # 存储恢复脚本路径。
    workspace_trust_enabled: bool = False  # 是否启用工作区信任。

    def __post_init__(self) -> None:
        """校验策略各字段的路径、命名与目录合法性。"""
        executable = Path(self.runtime_executable)
        if (
            not executable.is_absolute()
            or executable.name not in {"docker", "podman"}
            or any(part in {".", ".."} for part in executable.parts)
        ):
            raise RuntimePolicyError("container runtime executable is invalid")
        if not _NETWORK.fullmatch(self.network_name):
            raise RuntimePolicyError("runtime network name is invalid")
        root = Path(self.workspace_root)
        if not root.is_absolute() or str(root) in {"/", "/etc", "/var", "/srv"}:
            raise RuntimePolicyError("workspace root is invalid")
        secret_root = Path(self.secret_root)
        if (
            not secret_root.is_absolute()
            or str(secret_root) in {"/", "/etc", "/run", "/var", "/srv"}
            or any(part in {".", ".."} for part in secret_root.parts)
        ):
            raise RuntimePolicyError("runtime secret root is invalid")
        ipc_root = Path(self.ipc_root)
        if (
            not ipc_root.is_absolute()
            or str(ipc_root) in {"/", "/etc", "/run", "/var", "/srv", "/tmp"}
            or any(part in {".", ".."} for part in ipc_root.parts)
        ):
            raise RuntimePolicyError("runtime IPC root is invalid")
        for daemon_root, label in (
            (self.daemon_secret_root or self.secret_root, "runtime daemon secret root"),
            (self.daemon_git_mirror_root or self.git_mirror_root, "runtime daemon Git mirror root"),
        ):
            if not daemon_root:
                continue
            path = Path(daemon_root)
            if (
                not path.is_absolute()
                or any(part in {".", ".."} for part in path.parts)
                or "," in daemon_root
                or any(character.isspace() for character in daemon_root)
            ):
                raise RuntimePolicyError(f"{label} is invalid")
        if not isinstance(self.require_ipc, bool):
            raise RuntimePolicyError("runtime IPC policy is invalid")
        if type(self.workspace_trust_enabled) is not bool:
            raise RuntimePolicyError("runtime Workspace Trust policy is invalid")
        if self.local_git_host_gateway_host is not None and (
            not isinstance(self.local_git_host_gateway_host, str)
            or self.local_git_host_gateway_host != self.local_git_host_gateway_host.lower()
            or not re.fullmatch(
                r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
                r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?",
                self.local_git_host_gateway_host,
            )
        ):
            raise RuntimePolicyError("local Git host gateway is invalid")
        if self.local_storage_host_gateway_host is not None and (
            not isinstance(self.local_storage_host_gateway_host, str)
            or self.local_storage_host_gateway_host != self.local_storage_host_gateway_host.lower()
            or not re.fullmatch(
                r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
                r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?",
                self.local_storage_host_gateway_host,
            )
        ):
            raise RuntimePolicyError("local storage host gateway is invalid")
        if (
            self.ipc_volume_name
            and re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}",
                self.ipc_volume_name,
            )
            is None
        ):
            raise RuntimePolicyError("runtime IPC volume name is invalid")
        if self.require_ipc and not self.ipc_volume_name:
            raise RuntimePolicyError("runtime IPC volume name is required")
        if bool(self.git_mirror_root) != bool(self.daemon_git_mirror_root):
            raise RuntimePolicyError("runtime Git mirror roots must be configured together")
        if self.managed_image_repository and not re.fullmatch(
            r"(?:[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?)(?::[1-9][0-9]{0,4})?/"
            r"[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*",
            self.managed_image_repository,
        ):
            raise RuntimePolicyError("managed image repository is invalid")
        if self.managed_image_repository:
            registry = self.managed_image_repository.partition("/")[0]
            hostname, sep, port = registry.partition(":")
            if (not sep and "." not in hostname and hostname != "localhost") or (sep and int(port) > 65535):
                raise RuntimePolicyError("managed image repository registry is invalid")
        if self.storage_recovery_script:
            script = Path(self.storage_recovery_script)
            if (not script.is_absolute() or script.name != "storage-recovery.py"
                    or any(part in {".", ".."} for part in script.parts)
                    or "," in str(script) or any(ch.isspace() for ch in str(script))):
                raise RuntimePolicyError("storage recovery script path is invalid")
        seen_digests: set[str] = set()
        for item in self.image_references:
            if not isinstance(item, tuple) or len(item) != 2:
                raise RuntimePolicyError("image catalog entry is invalid")
            digest, reference = item
            if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
                raise RuntimePolicyError("image catalog digest is invalid")
            if (
                not isinstance(reference, str)
                or reference != reference.strip()
                or reference.rsplit("@", 1)[-1] != digest
                or "latest" in reference.lower()
                or any(character.isspace() for character in reference)
            ):
                raise RuntimePolicyError("image catalog reference must be immutable")
            if digest in seen_digests:
                raise RuntimePolicyError("image catalog contains a duplicate digest")
            seen_digests.add(digest)

    def image_reference(self, digest: str) -> str | None:
        """仅解析部署时登记的镜像或受信构建仓库的固定摘要。"""
        for catalog_digest, reference in self.image_references:
            if catalog_digest == digest:
                return reference
        if self.managed_image_repository and _DIGEST.fullmatch(digest):
            return f"{self.managed_image_repository}@{digest}"
        return None


class DockerRuntimePlanCompiler:
    """Docker/Podman 启动计划编译器：校验绑定并生成容器与代理 argv。"""

    def __init__(self, policy: AgentRuntimePolicy) -> None:
        """初始化编译器并注入运行时策略。"""
        self._policy = policy

    def compile(
        self,
        command: RuntimeStartCommand,
        mount: WorkspaceVolumeMount,
        secret_mounts: tuple[RuntimeSecretMount, ...] = (),
        ipc_mount: RuntimeIpcMount | None = None,
        broker_ipc_mount: BrokerIpcMount | None = None,
        git_mirror_path: str | None = None,
    ) -> RuntimeLaunchPlan:
        """编译完整启动计划：校验卷/密钥/IPC 绑定，分配资源配额，生成 argv。"""
        spec = command.spec
        recovery = "SM_WORKSPACE_RECOVERY_LIMIT_BYTES" in dict(spec.environment)
        preview = dict(spec.environment).get("SM_WORKSPACE_ENV_PREVIEW") == "1"
        if "VSCODE_OPTIONS" in dict(spec.environment):
            raise RuntimePolicyError("runtime VS Code options are host-owned")
        if "SM_WORKSPACE_TMP_BIND" in dict(spec.environment):
            raise RuntimePolicyError("runtime temporary mount is host-owned")
        if recovery and (not self._policy.storage_recovery_script or spec.secret_files
                         or spec.network.dns_policy != "deny_all" or spec.network.allowed_hosts
                         or spec.network.allowed_ports or set(dict(spec.plugin_environment)) != {"SM_WORKSPACE_RECOVERY_LIMIT_BYTES"}
                         or git_mirror_path or broker_ipc_mount is not None or ipc_mount is not None):
            raise RuntimePolicyError("restricted storage recovery spec is invalid")
        image_reference = self._policy.image_reference(spec.image_digest)
        if image_reference is None:
            raise RuntimePolicyError("image digest is not in the Agent image catalog")
        if (
            mount.workspace_id != spec.workspace_id
            or mount.volume_ref != spec.volume.volume_ref
            or mount.writer_epoch != command.lease.fencing_epoch
        ):
            raise RuntimePolicyError("volume mount binding does not match start command")
        root = Path(self._policy.workspace_root)
        expected_path = root / spec.workspace_id
        host_path = Path(mount.host_path)
        if host_path != expected_path or not host_path.is_absolute():
            raise RuntimePolicyError("volume mount path is outside the trusted workspace root")
        if "," in mount.host_path or any(character.isspace() for character in mount.host_path):
            raise RuntimePolicyError("volume mount path contains unsafe characters")
        if mount.runtime_tmp_path:
            expected_tmp = root.parent / "control" / "runtime-tmp" / spec.workspace_id
            if (
                recovery or mount.docker_volume_name
                or Path(mount.runtime_tmp_path) != expected_tmp
                or not expected_tmp.is_absolute()
                or "," in mount.runtime_tmp_path
                or any(character.isspace() for character in mount.runtime_tmp_path)
            ):
                raise RuntimePolicyError("workspace tmp mount binding differs")
        io_device = Path(mount.io_device_path)
        if mount.io_device_path and (
            not mount.io_device_path.startswith("/dev/")
            or any(part in {".", ".."} for part in io_device.parts)
            or any(character.isspace() for character in mount.io_device_path)
        ):
            raise RuntimePolicyError("volume IO device is invalid")
        if mount.docker_volume_name and not re.fullmatch(
            r"sm-ws-volume-[0-9a-f-]{36}", mount.docker_volume_name
        ):
            raise RuntimePolicyError("managed Docker volume name is invalid")
        if len(secret_mounts) != len(spec.secret_files):
            raise RuntimePolicyError("materialized secret mounts differ from Runtime spec")
        secret_root = Path(self._policy.secret_root)
        for index, (binding, secret_spec) in enumerate(
            zip(secret_mounts, spec.secret_files, strict=True)
        ):
            expected = (
                secret_root
                / spec.workspace_id
                / str(command.lease.fencing_epoch)
                / f"secret-{index:04d}"
            )
            if (
                binding.host_path != expected
                or binding.mount_path != secret_spec.mount_path
                or binding.mode != secret_spec.mode
                or not binding.host_path.is_absolute()
                or binding.host_path.is_symlink()
                or not binding.host_path.is_file()
                or binding.host_path.stat().st_mode & 0o777 != secret_spec.mode
                or "," in str(binding.host_path)
                or any(character.isspace() for character in str(binding.host_path))
            ):
                raise RuntimePolicyError("materialized secret mount is invalid")

        if self._policy.require_ipc and ipc_mount is None and not recovery:
            raise RuntimePolicyError("Runtime IPC mount is required")
        git_ssh_broker = dict(spec.environment).get("SM_WORKSPACE_GIT_SSH_BROKER") == "1"
        if git_ssh_broker and ipc_mount is None:
            raise RuntimePolicyError("Workspace Git SSH broker requires Runtime IPC")
        if ipc_mount is not None:
            ipc_root = Path(self._policy.ipc_root)
            expected_directory = (
                ipc_root / spec.workspace_id / str(command.lease.fencing_epoch)
            )
            expected_socket = expected_directory / "control.sock"
            try:
                socket_metadata = ipc_mount.host_socket.lstat()
            except FileNotFoundError as error:
                raise RuntimePolicyError("Runtime IPC socket is unavailable") from error
            if (
                ipc_mount.host_directory != expected_directory
                or ipc_mount.host_socket != expected_socket
                or ipc_mount.container_directory != "/run/tenon"
                or ipc_mount.container_socket != "/run/tenon/control.sock"
                or not ipc_mount.host_directory.is_absolute()
                or not ipc_mount.host_directory.is_dir()
                or ipc_mount.host_directory.is_symlink()
                or not stat.S_ISSOCK(socket_metadata.st_mode)
                or ipc_mount.host_socket.is_symlink()
                or "," in str(ipc_mount.host_directory)
                or any(
                    character.isspace()
                    for character in str(ipc_mount.host_directory)
                )
            ):
                raise RuntimePolicyError("Runtime IPC mount is invalid")

        container_name = f"sm-ws-{spec.workspace_id}-{command.lease.fencing_epoch}"
        proxy_memory = min(
            64 * 1024**2,
            max(16 * 1024**2, spec.resources.memory_max_bytes // 8),
        )
        runtime_memory = spec.resources.memory_max_bytes - proxy_memory
        build_cache_bytes = min(
            spec.volume.tmpfs_bytes, spec.resources.memory_max_bytes // 8, 512 * 1024**2
        )
        if runtime_memory < 48 * 1024**2:
            raise RuntimePolicyError("Runtime memory cannot cover the egress proxy")
        proxy_cpu = min(100, max(25, spec.resources.cpu_millicores // 10))
        runtime_cpu = spec.resources.cpu_millicores - proxy_cpu
        if runtime_cpu < 50:
            raise RuntimePolicyError("Runtime CPU cannot cover the egress proxy")
        proxy_pids = min(16, max(4, spec.resources.pids_max // 4))
        runtime_pids = spec.resources.pids_max - proxy_pids
        if runtime_pids < 8:
            raise RuntimePolicyError("Runtime PID limit cannot cover the egress proxy")
        runtime_memory_high = min(
            spec.resources.memory_high_bytes,
            runtime_memory - 1,
            8 * 1024**3,
        )
        # cgroup v2 normalizes memory.high to the kernel page size.  Use one
        # deterministic alignment that is divisible by the supported Linux
        # 4 KiB, 16 KiB and 64 KiB page sizes so the value written by Docker,
        # the Agent verification and cross-architecture plans stay identical.
        runtime_memory_high -= (
            runtime_memory_high % _MEMORY_HIGH_ALIGNMENT_BYTES
        )
        if runtime_memory_high < 1:
            raise RuntimePolicyError("Runtime memory.high cannot be enforced")
        memory_swap = (
            runtime_memory
            if spec.resources.memory_swap_max_bytes == 0
            else runtime_memory
            + spec.resources.memory_swap_max_bytes
        )
        network_name = f"{self._policy.network_name}-{spec.workspace_id}"
        egress_proxy_name = (
            f"sm-egress-{spec.workspace_id}-{command.lease.fencing_epoch}"
        )
        cache_pull_args = ("--pull=never",) if command.require_cached_image else ()
        argv = [
            self._policy.runtime_executable,
            "create",
            *cache_pull_args,
            "--name",
            container_name,
            "--label",
            "sm.workspace.managed=true",
            "--label",
            f"sm.workspace.id={spec.workspace_id}",
            "--label",
            f"sm.owner.user_id={spec.owner_user_id}",
            "--label",
            f"sm.project.id={spec.project_id}",
            "--label",
            f"sm.runtime.epoch={command.lease.fencing_epoch}",
            "--label",
            f"sm.runtime.id={command.lease.runtime_id}",
            "--label",
            f"sm.runtime.placement_version={command.lease.placement_version}",
            "--label",
            f"sm.runtime.spec_sha256={command.spec_sha256}",
            "--label",
            f"sm.runtime.container_port={spec.container_port}",
            "--read-only",
            "--init",
            "--user",
            f"{spec.volume.uid}:{spec.volume.gid}",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            # 进程上限由 cgroup pids 控制器（--pids-limit）承载：按容器作用域
            # 精确计数。不得改用 RLIMIT_NPROC（--ulimit nproc）——它按宿主
            # 真实 UID 全机计数，容器以宿主已占用的 UID（如 1000）启动时，
            # 上限被宿主既有进程占满，init exec 会 EAGAIN 导致容器秒退。
            "--pids-limit",
            str(runtime_pids),
            "--memory",
            str(runtime_memory),
            "--memory-reservation",
            str(runtime_memory_high),
            "--memory-swap",
            str(memory_swap),
            "--cpu-period",
            "100000",
            "--cpu-quota",
            str(runtime_cpu * 100),
            "--cpu-shares",
            str(max(2, spec.resources.cpu_weight)),
            "--ulimit",
            f"nofile={spec.resources.nofile_max}:{spec.resources.nofile_max}",
            "--ulimit",
            (
                f"fsize={spec.volume.single_file_bytes}:"
                f"{spec.volume.single_file_bytes}"
            ),
            "--ulimit",
            "core=0:0",
            "--ulimit",
            "memlock=0:0",
            "--network",
            network_name,
            "--env",
            "HOME=/workspace/home",
            "--env",
            "XDG_CONFIG_HOME=/workspace/home/.config",
            "--env",
            "XDG_DATA_HOME=/workspace/home/.local/share",
            "--env",
            "XDG_CACHE_HOME=/workspace/home/.cache",
            "--env",
            "XDG_RUNTIME_DIR=/workspace/runtime",
            "--env",
            "HTTPS_PROXY=http://sm-egress-proxy:3128",
            "--env",
            "HTTP_PROXY=http://sm-egress-proxy:3128",
            "--env",
            "NO_PROXY=127.0.0.1,localhost",
            "--env",
            f"SM_WORKSPACE_ID={spec.workspace_id}",
            "--env",
            f"SM_WORKSPACE_LEASE_ID={command.lease.lease_id}",
            "--env",
            f"SM_WORKSPACE_FENCING_EPOCH={command.lease.fencing_epoch}",
            "--env",
            "SM_WORKSPACE_IPC_SOCKET=/run/tenon/control.sock",
            "--restart",
            "no",
        ]
        if mount.runtime_tmp_path:
            argv.extend((
                "--mount",
                f"type=bind,src={mount.runtime_tmp_path},dst=/tmp,bind-propagation=rprivate,bind-recursive=disabled",
                "--env", "SM_WORKSPACE_TMP_BIND=1",
            ))
        else:
            argv.extend((
                "--tmpfs",
                f"/tmp:rw,noexec,nosuid,nodev,size={spec.volume.tmpfs_bytes},"
                f"uid={spec.volume.uid},gid={spec.volume.gid},mode=1777",
            ))
        if mount.io_device_path:
            argv.extend((
                "--device-read-bps", f"{mount.io_device_path}:{spec.io.read_bps}",
                "--device-write-bps", f"{mount.io_device_path}:{spec.io.write_bps}",
                "--device-read-iops", f"{mount.io_device_path}:{spec.io.read_iops}",
                "--device-write-iops", f"{mount.io_device_path}:{spec.io.write_iops}",
            ))
        if not recovery:
            cache_root = "/var/cache/tenon-build"
            argv.extend((
                "--tmpfs",
                f"{cache_root}:rw,noexec,nosuid,nodev,size={build_cache_bytes},"
                f"uid={spec.volume.uid},gid={spec.volume.gid},mode=0700",
            ))
            for name, directory in (
                ("PIP_CACHE_DIR", "pip"),
                ("UV_CACHE_DIR", "uv"),
                ("NPM_CONFIG_CACHE", "npm"),
                ("YARN_CACHE_FOLDER", "yarn"),
                ("GOCACHE", "go-build"),
                ("CCACHE_DIR", "ccache"),
            ):
                argv.extend(("--env", f"{name}={cache_root}/{directory}"))
        for name, value in spec.environment:
            argv.extend(("--env", f"{name}={value}"))
        if not recovery and not preview and not self._policy.workspace_trust_enabled:
            # The pinned code-server CLI forwards VSCODE_OPTIONS into the
            # current VS Code Server invocation. This host-owned constant
            # leaves all persisted user settings and image admission intact.
            argv.extend(("--env", "VSCODE_OPTIONS=--disable-workspace-trust"))
        if git_mirror_path:
            mirror_source = self._daemon_git_mirror_path(Path(git_mirror_path))
            argv.extend((
                "--env",
                "SM_WORKSPACE_GIT_MIRROR_PATH=/run/tenon-git-mirror",
                "--mount",
                (
                    "type=bind,"
                    f"src={mirror_source},dst=/run/tenon-git-mirror,readonly"
                ),
            ))
        if mount.docker_volume_name:
            argv.extend((
                "--mount",
                f"type=volume,src={mount.docker_volume_name},dst=/workspace,volume-nocopy",
            ))
        elif recovery:
            argv.extend(("--mount", f"type=bind,src={mount.host_path},dst=/workspace"))
        else:
            for relative_source, destination in (
                ("project", "/workspace/project"),
                ("home", "/workspace/home"),
                ("code-server/config", "/workspace/code-server/config"),
                ("code-server/user-data", "/workspace/code-server/user-data"),
                ("code-server/extensions", "/workspace/code-server/extensions"),
            ):
                argv.extend((
                    "--mount",
                    f"type=bind,src={mount.host_path}/{relative_source},dst={destination}",
                ))
        for binding in secret_mounts:
            if git_ssh_broker and binding.mount_path in {
                "/run/secrets/workspace-git/id_ed25519", "/run/secrets/workspace-git/known_hosts",
            }:
                # 旧绑定 key 只供 Agent 启动镜像同步，不得进入 Workspace 容器。
                continue
            daemon_secret_path = self._daemon_secret_path(binding.host_path)
            argv.extend((
                "--mount",
                (
                    f"type=bind,src={daemon_secret_path},"
                    f"dst={binding.mount_path},readonly"
                ),
            ))
        if ipc_mount is not None:
            if not self._policy.ipc_volume_name:
                raise RuntimePolicyError("runtime IPC volume name is required")
            relative_ipc_directory = ipc_mount.host_directory.relative_to(
                Path(self._policy.ipc_root)
            )
            expected_relative_ipc_directory = Path(
                spec.workspace_id,
                str(command.lease.fencing_epoch),
            )
            if relative_ipc_directory != expected_relative_ipc_directory:
                raise RuntimePolicyError("Runtime IPC volume subpath is invalid")
            argv.extend((
                "--mount",
                (
                    f"type=volume,src={self._policy.ipc_volume_name},"
                    f"dst={ipc_mount.container_directory},readonly,"
                    f"volume-subpath={relative_ipc_directory.as_posix()}"
                ),
            ))
        if not recovery:
            argv.extend(
            (
                "--tmpfs",
                (
                    f"/workspace/runtime:rw,noexec,nosuid,nodev,"
                    f"size={min(spec.volume.tmpfs_bytes, 64 * 1024**2)},"
                    f"uid={spec.volume.uid},gid={spec.volume.gid},mode=700"
                ),
                image_reference,
            )
            )
        else:
            argv.append(image_reference)
        if recovery:
            argv[-1:] = [
                "--label", "sm.workspace.storage_recovery=true",
                "--env", f"SM_STORAGE_RECOVERY_PORT={spec.container_port}",
                "--mount", f"type=bind,src={self._policy.storage_recovery_script},dst=/opt/tenon-storage-recovery.py,readonly",
                "--health-cmd", f"python3 -c 'import urllib.request; urllib.request.urlopen(\"http://127.0.0.1:{spec.container_port}/healthz\",timeout=2)'",
                "--entrypoint", "/usr/bin/env", image_reference, "python3", "-I", "/opt/tenon-storage-recovery.py",
            ]
        proxy_argv = (
            self._policy.runtime_executable,
            "create",
            *cache_pull_args,
            "--name",
            egress_proxy_name,
            "--label",
            "sm.workspace.egress_proxy=true",
            "--label",
            f"sm.workspace.id={spec.workspace_id}",
            "--label",
            f"sm.runtime.epoch={command.lease.fencing_epoch}",
            "--label",
            f"sm.runtime.spec_sha256={command.spec_sha256}",
            "--label",
            f"sm.runtime.container_port={spec.container_port}",
            "--read-only",
            "--init",
            "--user",
            f"{spec.volume.uid}:{spec.volume.gid}",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            str(proxy_pids),
            "--memory",
            str(proxy_memory),
            "--memory-swap",
            str(proxy_memory),
            "--cpu-period",
            "100000",
            "--cpu-quota",
            str(proxy_cpu * 100),
            "--ulimit",
            "nofile=1024:1024",
            "--ulimit",
            "core=0:0",
            "--network",
            network_name,
            "--network-alias",
            "sm-egress-proxy",
            "--publish",
            f"127.0.0.1::{spec.container_port}",
            "--tmpfs",
            (
                f"/tmp:rw,noexec,nosuid,nodev,size={8 * 1024**2},"
                f"uid={spec.volume.uid},gid={spec.volume.gid},mode=700"
            ),
            "--env",
            f"SM_EGRESS_ALLOWED_HOSTS={','.join(spec.network.allowed_hosts)}",
            "--env",
            f"SM_EGRESS_ALLOWED_PORTS={','.join(str(item) for item in spec.network.allowed_ports)}",
            "--env",
            (
                "SM_EGRESS_RAW_CONNECT_TARGETS="
                + self._raw_connect_targets(spec)
            ),
            "--env",
            f"SM_EGRESS_BPS={spec.network.egress_bps}",
            "--env",
            f"SM_EGRESS_MAX_CONNECTIONS={spec.network.max_connections}",
            "--env",
            f"SM_INGRESS_TARGET_HOST={container_name}",
            "--env",
            f"SM_INGRESS_TARGET_PORT={spec.container_port}",
            "--env",
            f"SM_INGRESS_LISTEN_PORT={spec.container_port}",
            "--restart",
            "no",
            # 解释器按 PATH 解析：runtime 镜像基座不同（wolfi 为
            # /usr/bin/python3，官方 python 镜像为 /usr/local/bin/python3），
            # 固定路径会在另一类基座上以 exec format 类错误启动失败。
            "--entrypoint",
            "/usr/bin/env",
            image_reference,
            "python3",
            "/opt/tenon/bin/workspace-egress-proxy",
        )
        # Only this normal workspace’s own egress proxy receives the signed
        # public web capability, never storage recovery, preview or inference.
        if (not recovery and not preview and spec.network.dns_policy == "allowlist"
                and dict(spec.plugin_environment).get("SM_WORKSPACE_PUBLIC_WEB_EGRESS") == "1"):
            proxy_argv = (*proxy_argv[:-3], "--env", "SM_EGRESS_PUBLIC_WEB=1", *proxy_argv[-3:])
        local_git_host_gateway_host = None
        remote_url = dict(spec.environment).get("SM_WORKSPACE_GIT_REMOTE_URL", "")
        parsed_remote = urlsplit(remote_url)
        if (
            self._policy.local_git_host_gateway_host is not None
            and parsed_remote.scheme == "ssh"
            and parsed_remote.hostname == self._policy.local_git_host_gateway_host
        ):
            local_git_host_gateway_host = parsed_remote.hostname
            proxy_argv = (
                *proxy_argv[:-3],
                "--add-host",
                f"{local_git_host_gateway_host}:host-gateway",
                *proxy_argv[-3:],
            )
        local_storage_host_gateway_host = self._policy.local_storage_host_gateway_host
        # Previews deliberately have no storage or network destination.
        if (spec.network.dns_policy == "deny_all"
                and (recovery or dict(spec.environment).get("SM_WORKSPACE_ENV_PREVIEW") == "1")):
            local_storage_host_gateway_host = None
        if local_storage_host_gateway_host is not None:
            if local_storage_host_gateway_host not in spec.network.allowed_hosts:
                raise RuntimePolicyError(
                    "local storage host gateway is outside the egress allowlist"
                )
            if 80 not in spec.network.allowed_ports:
                raise RuntimePolicyError(
                    "local storage host gateway requires port 80 in the egress allowlist"
                )
            proxy_argv = (
                *proxy_argv[:-3],
                "--add-host",
                f"{local_storage_host_gateway_host}:host-gateway",
                *proxy_argv[-3:],
            )
        gateway_hosts = tuple(
            host
            for host in (
                local_git_host_gateway_host,
                local_storage_host_gateway_host,
            )
            if host is not None
        )
        if gateway_hosts:
            proxy_argv = (
                *proxy_argv[:-3],
                # The policy map intentionally resolves the original,
                # allowlisted Git/storage hostname through Docker's stable
                # host gateway name.  A Docker-created proxy does not
                # inherit the Agent container's /etc/hosts entry, so inject
                # the destination name as well as the original hostname.
                # Without this entry, a local Runtime can create a commit
                # but cannot reliably complete its Git SSH push.
                "--add-host",
                "host.docker.internal:host-gateway",
                "--env",
                "SM_EGRESS_HOST_GATEWAY_MAP="
                + ",".join(f"{host}=host.docker.internal" for host in gateway_hosts),
                *proxy_argv[-3:],
            )
        broker_name = None
        broker_argv: tuple[str, ...] = ()
        broker_egress_proxy_name = None
        broker_egress_proxy_argv: tuple[str, ...] = ()
        environment = dict(spec.environment)
        inference_endpoint = environment.get("SM_WORKSPACE_INFERENCE_ENDPOINT")
        inference_hosts = environment.get("SM_WORKSPACE_INFERENCE_EGRESS_HOSTS")
        if inference_endpoint or inference_hosts:
            if (
                inference_endpoint
                != f"http://sm-inference-broker:8181/v1/workspaces/{spec.workspace_id}"
                or broker_ipc_mount is None
            ):
                raise RuntimePolicyError("workspace inference broker plan is incomplete")
            if not isinstance(inference_hosts, str):
                raise RuntimePolicyError("workspace inference egress hosts are invalid")
            allowed_hosts = tuple(item for item in inference_hosts.split(",") if item)
            if not allowed_hosts or len(allowed_hosts) > 64 or len(set(allowed_hosts)) != len(allowed_hosts):
                raise RuntimePolicyError("workspace inference egress hosts are invalid")
            hostname = re.compile(r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")

            def _valid_inference_host(host: str) -> bool:
                """校验推理出口主机名或 IP 的合法性。"""
                if host == host.lower() and hostname.fullmatch(host) is not None:
                    return True
                try:
                    ipaddress.ip_address(host)
                except ValueError:
                    return False
                return True

            if any(not _valid_inference_host(host) for host in allowed_hosts):
                raise RuntimePolicyError("workspace inference egress hosts are invalid")
            # The runtime label makes recovery fail closed: an existing IDE
            # with a missing broker/egress pair is never treated as healthy.
            argv[2:2] = [
                "--label", "sm.workspace.inference_broker_required=true",
            ]
            broker_name = f"sm-inference-broker-{spec.workspace_id}-{command.lease.fencing_epoch}"
            broker_egress_proxy_name = f"sm-inference-egress-{spec.workspace_id}-{command.lease.fencing_epoch}"
            relative_broker_directory = broker_ipc_mount.host_directory.relative_to(Path(self._policy.ipc_root))
            if relative_broker_directory.parent != Path(".") or not relative_broker_directory.name.startswith("b-"):
                raise RuntimePolicyError("broker IPC volume subpath is invalid")
            broker_argv = (
                self._policy.runtime_executable, "create", *cache_pull_args, "--name", broker_name,
                "--label", "sm.workspace.inference_broker=true",
                "--label", f"sm.workspace.id={spec.workspace_id}",
                "--label", f"sm.runtime.epoch={command.lease.fencing_epoch}",
                "--label", f"sm.runtime.spec_sha256={command.spec_sha256}",
                "--read-only", "--init", "--user", "65532:65532", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--pids-limit", "32", "--memory", str(64 * 1024**2),
                "--memory-swap", str(64 * 1024**2), "--network", network_name,
                "--network-alias", "sm-inference-broker", "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=8m,uid=65532,gid=65532,mode=700",
                "--env", "SM_BROKER_LISTEN_PORT=8181", "--env", "SM_BROKER_EGRESS_HOST=sm-inference-egress",
                "--env", "PYTHONPATH=/opt/tenon/python", "--env", f"SM_WORKSPACE_ID={spec.workspace_id}",
                "--env", f"SM_WORKSPACE_LEASE_ID={command.lease.lease_id}", "--env", f"SM_WORKSPACE_FENCING_EPOCH={command.lease.fencing_epoch}",
                "--env", "SM_BROKER_AGENT_SOCKET=/run/tenon/broker/admit.sock",
                "--mount", f"type=volume,src={self._policy.ipc_volume_name},dst={broker_ipc_mount.container_directory},volume-subpath={relative_broker_directory.as_posix()}",
                # The Runtime image health check probes the IDE's 8080 endpoint.
                # Broker and egress companions own different loopback listeners,
                # so inheriting that image-level check leaves healthy processes
                # permanently marked unhealthy.
                "--no-healthcheck",
                "--restart", "no", "--entrypoint", "/usr/bin/env", image_reference,
                "python3", "-m", "workspace_inference_broker.main",
            )
            broker_egress_proxy_argv = (
                self._policy.runtime_executable, "create", *cache_pull_args, "--name", broker_egress_proxy_name,
                "--label", "sm.workspace.inference_egress_proxy=true",
                "--label", f"sm.workspace.id={spec.workspace_id}", "--label", f"sm.runtime.epoch={command.lease.fencing_epoch}",
                "--label", f"sm.runtime.spec_sha256={command.spec_sha256}", "--read-only", "--init", "--user", "65532:65532",
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "16", "--memory", str(32 * 1024**2),
                "--memory-swap", str(32 * 1024**2), "--network", network_name, "--network-alias", "sm-inference-egress",
                "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=8m,uid=65532,gid=65532,mode=700",
                "--env", f"SM_EGRESS_ALLOWED_HOSTS={','.join(allowed_hosts)}", "--env",
                f"SM_EGRESS_ALLOWED_PORTS={','.join(str(port) for port in spec.network.allowed_ports)}",
                "--env", "SM_EGRESS_RAW_CONNECT_TARGETS=", "--env", "SM_EGRESS_BPS=10485760", "--env", "SM_EGRESS_MAX_CONNECTIONS=64",
                # The Broker needs outbound CONNECT only.  It must not expose
                # the IDE ingress relay or require any runtime-container target.
                "--env", "SM_EGRESS_MODE=egress_only",
                "--no-healthcheck",
                "--restart", "no", "--entrypoint", "/usr/bin/env", image_reference, "python3", "/opt/tenon/bin/workspace-egress-proxy",
            )
        return RuntimeLaunchPlan(
            workspace_id=spec.workspace_id,
            runtime_id=command.lease.runtime_id,
            image_reference=image_reference,
            fencing_epoch=command.lease.fencing_epoch,
            placement_version=command.lease.placement_version,
            spec_sha256=command.spec_sha256,
            container_name=container_name,
            network_name=network_name,
            argv=tuple(argv),
            volume_mount=mount,
            container_port=spec.container_port,
            secret_mounts=tuple(secret_mounts),
            ipc_mount=ipc_mount,
            egress_proxy_name=egress_proxy_name,
            egress_proxy_argv=proxy_argv,
            broker_name=broker_name,
            broker_argv=broker_argv,
            broker_egress_proxy_name=broker_egress_proxy_name,
            broker_egress_proxy_argv=broker_egress_proxy_argv,
            local_git_host_gateway_host=local_git_host_gateway_host,
            local_storage_host_gateway_host=local_storage_host_gateway_host,
            memory_high_bytes=runtime_memory_high,
            storage_recovery=recovery,
        )

    @staticmethod
    def _raw_connect_targets(spec) -> str:
        """生成出口代理的原始 CONNECT 目标列表（Git SSH 目标）。"""
        if dict(spec.environment).get("SM_WORKSPACE_GIT_SSH_BROKER") == "1":
            # 新模板的工作区只通过 Agent Git 专用流，不开放容器任意 SSH TCP 转发。
            return ""
        remote = dict(spec.environment).get("SM_WORKSPACE_GIT_REMOTE_URL", "")
        if not remote:
            return ""
        parsed = urlsplit(remote)
        if parsed.scheme != "ssh" or not parsed.hostname:
            return ""
        port = parsed.port or 22
        host = parsed.hostname.lower()
        if (
            host not in spec.network.allowed_hosts
            or port not in spec.network.allowed_ports
        ):
            raise RuntimePolicyError(
                "Workspace Git SSH target is outside the network allowlist"
            )
        # An IPv6 target needs brackets so the proxy can tell its colons apart
        # from the host/port separator.
        return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"

    def _daemon_secret_path(self, source: Path) -> Path:
        """将宿主密钥路径映射为 Daemon 侧可见路径。"""
        return self._daemon_path(
            source,
            local_root=Path(self._policy.secret_root),
            daemon_root=Path(self._policy.daemon_secret_root or self._policy.secret_root),
            label="runtime secret daemon path",
        )

    def _daemon_git_mirror_path(self, source: Path) -> Path:
        """校验 Git 镜像目录安全并映射为 Daemon 侧可见路径。"""
        if not self._policy.git_mirror_root or not self._policy.daemon_git_mirror_root:
            raise RuntimePolicyError("runtime Git mirror roots are unavailable")
        try:
            metadata = source.lstat()
        except FileNotFoundError as error:
            raise RuntimePolicyError("runtime Git mirror is unavailable") from error
        if not source.is_dir() or stat.S_ISLNK(metadata.st_mode):
            raise RuntimePolicyError("runtime Git mirror is invalid")
        return self._daemon_path(
            source,
            local_root=Path(self._policy.git_mirror_root),
            daemon_root=Path(self._policy.daemon_git_mirror_root),
            label="runtime Git mirror daemon path",
        )

    @staticmethod
    def _daemon_path(
        source: Path,
        *,
        local_root: Path,
        daemon_root: Path,
        label: str,
    ) -> Path:
        """将本地根目录下的源路径转换为 Daemon 根目录下的对应路径并校验安全。"""
        try:
            relative = source.relative_to(local_root)
        except ValueError as error:
            raise RuntimePolicyError(f"{label} is outside the trusted root") from error
        result = daemon_root / relative
        if (
            not result.is_absolute()
            or any(part in {".", ".."} for part in result.parts)
            or "," in str(result)
            or any(character.isspace() for character in str(result))
        ):
            raise RuntimePolicyError(f"{label} is invalid")
        return result
