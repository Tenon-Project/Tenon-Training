"""Agent 隧道端点：反向隧道多路复用、控制消息路由与 Runtime 事件回传。"""

from __future__ import annotations

from .image_preparation import RuntimeImagePreparationError

import asyncio
import base64
import binascii
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime

from workspace_runtime_gateway.tunnel import (
    RuntimeRouteBinding,
    TunnelMultiplexer,
    TunnelStreamRejected,
    TunnelStreamOpen,
    TunnelStreamRegistry,
)

from workspace_runtime_contracts import (
    RuntimeImagePrepareRequest,
    parse_runtime_start_command,
    parse_runtime_stop_command,
    parse_runtime_stop_notice_command,
)
from workspace_runtime_contracts import (
    parse_runtime_ensure_absent_command,
)
from workspace_runtime_contracts import (
    parse_runtime_volume_command,
)

from .control import RuntimeLeaseWatchdog
from .ipc import RuntimeEventRejected, RuntimeIpcBinding, RuntimeIpcError, RuntimeIpcUnavailable
from .runtime import (
    AgentRuntimeSecretBundleStore,
    RuntimeLifecycleResult,
    RuntimePolicyError,
    RuntimeStartupFailureObservation,
    RuntimeStopSaveBlocked,
)


logger = logging.getLogger(__name__)


class AgentTunnelBindingError(ValueError):
    """Agent 隧道绑定错误。"""

    pass


class AgentControlMessageError(ValueError):
    """Agent 控制消息错误。"""

    pass


@dataclass(frozen=True)
class AgentRuntimeBinding:
    """Agent 侧 Runtime 绑定：工作区、租约、端口与状态。"""

    workspace_id: str
    host_id: str
    host_instance_id: str
    lease_id: str
    fencing_epoch: int
    placement_version: int
    container_port: int
    state: str
    local_port: int | None = None


@dataclass(frozen=True)
class AgentRuntimeEventBinding:
    """Agent 侧 Runtime 事件绑定：租约与版本围栏。"""

    workspace_id: str
    host_id: str
    host_instance_id: str
    lease_id: str
    fencing_epoch: int
    placement_version: int


def _validate_extension_receipt_action(payload: object) -> None:
    """只接受安装器发出的有界且字段精确的扩展回执信封。"""
    if (not isinstance(payload, Mapping) or set(payload) != {"name", "input"}
            or payload["name"] != "extension_receipt"
            or not isinstance(payload["input"], Mapping)
            or set(payload["input"]) != {"receipt"}):
        raise RuntimeIpcError("Workspace extension receipt action is invalid")
    receipt = payload["input"]["receipt"]
    if (not isinstance(receipt, Mapping)
            or set(receipt) != {"schema_version", "state", "manifest_revision", "applied_at", "extensions"}
            or type(receipt["schema_version"]) is not int or receipt["schema_version"] != 1
            or receipt["state"] != "applied"
            or type(receipt["manifest_revision"]) is not int
            or not 0 <= receipt["manifest_revision"] <= 2**63 - 1
            or type(receipt["applied_at"]) is not str or not 1 <= len(receipt["applied_at"]) <= 64
            or not isinstance(receipt["extensions"], list) or len(receipt["extensions"]) > 32):
        raise RuntimeIpcError("Workspace extension receipt fields are invalid")
    try:
        applied_at = datetime.fromisoformat(receipt["applied_at"])
        if applied_at.utcoffset() is None:
            raise ValueError("timestamp must be timezone aware")
    except ValueError as error:
        raise RuntimeIpcError("Workspace extension receipt timestamp is invalid") from error
    extension_ids: set[str] = set()
    installation_ids: set[str] = set()
    required = {"extension_id", "version", "sha256"}
    for item in receipt["extensions"]:
        if (not isinstance(item, Mapping) or set(item) not in (required, required | {"installation_id"})
                or type(item["extension_id"]) is not str
                or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}\.[a-z0-9][a-z0-9-]{0,63}", item["extension_id"])
                or item["extension_id"] in extension_ids
                or type(item["version"]) is not str or len(item["version"]) > 64
                or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", item["version"])
                or type(item["sha256"]) is not str or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"])):
            raise RuntimeIpcError("Workspace extension receipt entry is invalid")
        extension_ids.add(item["extension_id"])
        if "installation_id" in item:
            installation_id = item["installation_id"]
            try:
                canonical = str(uuid.UUID(installation_id))
                if canonical != installation_id or installation_id in installation_ids:
                    raise ValueError("installation identity differs")
            except (AttributeError, TypeError, ValueError) as error:
                raise RuntimeIpcError("Workspace extension receipt installation is invalid") from error
            installation_ids.add(installation_id)


@dataclass(frozen=True)
class _PendingRuntimeEvent:
    """待响应的 Runtime 事件：绑定、事件类型与结果 future。"""

    binding: AgentRuntimeEventBinding
    event_type: str
    future: asyncio.Future


class AgentRuntimeBindingRegistry:
    """Agent Runtime 绑定注册表：登记、刷新与解析隧道绑定。"""

    def __init__(self) -> None:
        """初始化绑定注册表。"""

        self._bindings: dict[str, AgentRuntimeBinding] = {}

    def register(self, binding: AgentRuntimeBinding) -> None:
        """校验并登记 Runtime 绑定（fencing epoch 单调）。"""

        for field, value in (
            ("workspace_id", binding.workspace_id),
            ("host_id", binding.host_id),
            ("host_instance_id", binding.host_instance_id),
            ("lease_id", binding.lease_id),
        ):
            if str(uuid.UUID(value)) != value:
                raise AgentTunnelBindingError(f"{field} is invalid")
        if binding.fencing_epoch < 1 or binding.placement_version < 1:
            raise AgentTunnelBindingError("Runtime binding version is invalid")
        if not 1 <= binding.container_port <= 65535:
            raise AgentTunnelBindingError("Runtime binding port is invalid")
        if binding.local_port is not None and not 1 <= binding.local_port <= 65535:
            raise AgentTunnelBindingError("Runtime local port is invalid")
        if binding.state not in {"starting", "running", "stopping"}:
            raise AgentTunnelBindingError("Runtime binding state is invalid")
        current = self._bindings.get(binding.workspace_id)
        if current is not None and current != binding:
            if binding.fencing_epoch <= current.fencing_epoch:
                raise AgentTunnelBindingError("Runtime binding fencing epoch is stale")
        self._bindings[binding.workspace_id] = binding

    def unregister(self, workspace_id: str, *, fencing_epoch: int) -> None:
        """按 fencing epoch 注销 Runtime 绑定。"""

        workspace = str(uuid.UUID(workspace_id))
        current = self._bindings.get(workspace)
        if current is None:
            return
        if fencing_epoch < current.fencing_epoch:
            raise AgentTunnelBindingError("Runtime unregistration epoch is stale")
        self._bindings.pop(workspace, None)

    def refresh_local_port(
        self,
        expected: AgentRuntimeBinding,
        local_port: int,
    ) -> AgentRuntimeBinding:
        """刷新绑定的本地端口并返回新绑定。"""

        if (
            isinstance(local_port, bool)
            or not isinstance(local_port, int)
            or not 1 <= local_port <= 65535
        ):
            raise AgentTunnelBindingError("Runtime local port is invalid")
        current = self._bindings.get(expected.workspace_id)
        identity_matches = current is not None and (
            current.workspace_id == expected.workspace_id
            and current.host_id == expected.host_id
            and current.host_instance_id == expected.host_instance_id
            and current.lease_id == expected.lease_id
            and current.fencing_epoch == expected.fencing_epoch
            and current.placement_version == expected.placement_version
            and current.container_port == expected.container_port
            and current.state == expected.state
        )
        if not identity_matches:
            raise AgentTunnelBindingError("Runtime port refresh binding is stale")
        updated = replace(current, local_port=local_port)
        self._bindings[current.workspace_id] = updated
        return updated

    def resolve_command(self, command: TunnelStreamOpen) -> AgentRuntimeBinding:
        """解析隧道命令对应的绑定并校验围栏。"""

        binding = self._bindings.get(command.workspace_id)
        if binding is None or binding.state != "running":
            raise AgentTunnelBindingError("Runtime binding is unavailable")
        if command.fencing_epoch != binding.fencing_epoch:
            raise AgentTunnelBindingError("tunnel command fencing epoch is stale")
        if (
            command.lease_id != binding.lease_id
            or command.placement_version != binding.placement_version
        ):
            raise AgentTunnelBindingError("tunnel command lease binding differs")
        if command.container_port != binding.container_port:
            raise AgentTunnelBindingError("tunnel command port differs")
        if (
            command.host_id != binding.host_id
            or command.host_instance_id != binding.host_instance_id
        ):
            raise AgentTunnelBindingError("tunnel command Host binding differs")
        return binding

    def route(self, workspace_id: str) -> RuntimeRouteBinding | None:
        """返回工作区的 Runtime 路由绑定（仅 running）。"""

        binding = self._bindings.get(workspace_id)
        if binding is None or binding.state != "running":
            return None
        return RuntimeRouteBinding(
            workspace_id=binding.workspace_id,
            host_id=binding.host_id,
            host_instance_id=binding.host_instance_id,
            lease_id=binding.lease_id,
            fencing_epoch=binding.fencing_epoch,
            placement_version=binding.placement_version,
            container_port=binding.container_port,
            transport="reverse_tunnel",
        )

    def snapshot(self) -> tuple[AgentRuntimeBinding, ...]:
        """按工作区 ID 排序返回绑定快照。"""

        return tuple(
            sorted(self._bindings.values(), key=lambda item: item.workspace_id)
        )


def encode_lease_renewal(
    *,
    host_id: str,
    host_instance_id: str,
    workspace_id: str,
    lease_id: str,
    fencing_epoch: int,
    placement_version: int,
    expires_at: int,
) -> bytes:
    """编码租约续期控制消息。"""

    return json.dumps(
        {
            "schema_version": 1,
            "type": "lease_renew",
            "host_id": host_id,
            "host_instance_id": host_instance_id,
            "workspace_id": workspace_id,
            "lease_id": lease_id,
            "fencing_epoch": fencing_epoch,
            "placement_version": placement_version,
            "expires_at": expires_at,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def encode_heartbeat(
    *, host_id: str, host_instance_id: str, sent_at: int
) -> bytes:
    """编码心跳控制消息。"""

    return json.dumps(
        {
            "schema_version": 1,
            "type": "heartbeat",
            "host_id": host_id,
            "host_instance_id": host_instance_id,
            "sent_at": sent_at,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def encode_runtime_stop(
    value: object, *, host_id: str, host_instance_id: str
) -> bytes:
    """编码 Runtime 停止控制消息。"""

    command = parse_runtime_stop_command(value)
    return json.dumps(
        {
            "schema_version": 1,
            "type": "runtime_stop",
            "host_id": host_id,
            "host_instance_id": host_instance_id,
            "command": {
                "request_id": command.request_id,
                "idempotency_key": command.idempotency_key,
                "lease_id": command.lease_id,
                "workspace_id": command.workspace_id,
                "placement_version": command.placement_version,
                "fencing_epoch": command.fencing_epoch,
                "grace_seconds": command.grace_seconds,
                "reason": command.reason,
            },
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _encode_runtime_result(
    *,
    operation: str,
    host_id: str,
    host_instance_id: str,
    request_id: str,
    workspace_id: str,
    lease_id: str,
    fencing_epoch: int,
    placement_version: int,
    runtime_id: str,
    container_port: int,
    state: str,
    forced_with_unsaved_risk: bool = False,
    error_code: str | None = None,
    reused: bool = False,
    startup_observations=(),
    cache_observations=(),
    failure_observation: RuntimeStartupFailureObservation | None = None,
) -> bytes:
    """编码 Runtime 生命周期结果控制消息。"""

    if failure_observation is None:
        observability = {
            "startup_phases": [
                item.to_dict() for item in startup_observations
            ],
            "cache": [item.to_dict() for item in cache_observations],
            "failure": None,
            "rollback": None,
        }
    else:
        observability = failure_observation.to_dict()
    return json.dumps(
        {
            "schema_version": 1,
            "type": "runtime_result",
            "operation": operation,
            "host_id": host_id,
            "host_instance_id": host_instance_id,
            "request_id": request_id,
            "workspace_id": workspace_id,
            "lease_id": lease_id,
            "fencing_epoch": fencing_epoch,
            "placement_version": placement_version,
            "runtime_id": runtime_id,
            "container_port": container_port,
            "state": state,
            "forced_with_unsaved_risk": forced_with_unsaved_risk,
            "error_code": error_code,
            "reused": reused,
            "observability": observability,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _encode_volume_result(
    *,
    operation: str,
    host_id: str,
    host_instance_id: str,
    command,
    ok: bool,
    result: Mapping[str, object] | None,
    error_code: str | None,
) -> bytes:
    """编码卷操作结果控制消息。"""

    return json.dumps(
        {
            "schema_version": 1,
            "type": "volume_result",
            "operation": operation,
            "host_id": host_id,
            "host_instance_id": host_instance_id,
            "request_id": command.request_id,
            "workspace_id": command.workspace_id,
            "ok": ok,
            "result": dict(result) if result is not None else None,
            "error_code": error_code,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _encode_runtime_absence_result(
    *,
    host_id: str,
    host_instance_id: str,
    command,
    absent: bool,
    error_code: str | None,
) -> bytes:
    """编码 Runtime 缺席检查结果控制消息。"""

    return json.dumps(
        {
            "schema_version": 1,
            "type": "runtime_absence_result",
            "host_id": host_id,
            "host_instance_id": host_instance_id,
            "request_id": command.request_id,
            "workspace_id": command.workspace_id,
            "maximum_fencing_epoch": command.maximum_fencing_epoch,
            "absent": absent,
            "error_code": error_code,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _encode_runtime_stop_notice_result(
    *,
    host_id: str,
    host_instance_id: str,
    command,
    notified: bool,
    error_code: str | None = None,
) -> bytes:
    """编码 runtime_stop_notice 控制消息结果。

    :param host_id: 宿主 ID。
    :param host_instance_id: 宿主实例 ID。
    :param command: ``RuntimeStopNoticeCommand`` 实例。
    :param notified: 通知是否送达扩展端。
    :param error_code: 失败错误码（成功时为 None）。
    :returns: JSON 编码后的控制消息响应。
    """
    return json.dumps(
        {
            "schema_version": 1,
            "type": "runtime_stop_notice_result",
            "host_id": host_id,
            "host_instance_id": host_instance_id,
            "request_id": command.request_id,
            "workspace_id": command.workspace_id,
            "lease_id": command.lease_id,
            "fencing_epoch": command.fencing_epoch,
            "placement_version": command.placement_version,
            "countdown_seconds": command.countdown_seconds,
            "reason": command.reason,
            "cancellable": command.cancellable,
            "notified": notified,
            "error_code": error_code,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


class AgentControlMessageRouter:
    """Agent 控制消息路由器：解析宿主下行控制消息并回调生命周期。"""

    _RENEW_FIELDS = frozenset(
        {
            "schema_version",
            "type",
            "host_id",
            "host_instance_id",
            "workspace_id",
            "lease_id",
            "fencing_epoch",
            "placement_version",
            "expires_at",
        }
    )
    _HEARTBEAT_FIELDS = frozenset(
        {
            "schema_version",
            "type",
            "host_id",
            "host_instance_id",
            "sent_at",
        }
    )
    _STOP_FIELDS = frozenset(
        {
            "schema_version",
            "type",
            "host_id",
            "host_instance_id",
            "command",
        }
    )
    _START_FIELDS = frozenset(set(_STOP_FIELDS) | {"secret_bundle"})
    _VOLUME_FIELDS = frozenset(set(_STOP_FIELDS) | {"operation"})
    _ABSENCE_FIELDS = _STOP_FIELDS
    _STOP_NOTICE_FIELDS = _STOP_FIELDS

    def __init__(
        self,
        *,
        host_id: str,
        host_instance_id: str,
        watchdog: RuntimeLeaseWatchdog,
        bindings: AgentRuntimeBindingRegistry,
        start_runtime: Callable[[object], Awaitable[RuntimeLifecycleResult]],
        stop_runtime: Callable[[object], Awaitable[RuntimeLifecycleResult]],
        ensure_runtime_absent: Callable[[object], Awaitable[Mapping[str, object]]]
        | None = None,
        take_start_failure: Callable[
            [str], RuntimeStartupFailureObservation | None
        ]
        | None = None,
        create_recovery_point: Callable[[object], Awaitable[Mapping[str, object]]]
        | None = None,
        migrate_volume: Callable[[object], Awaitable[Mapping[str, object]]]
        | None = None,
        restore_recovery_point: Callable[[object], Awaitable[Mapping[str, object]]]
        | None = None,
        delete_recovery_point: Callable[[object], Awaitable[Mapping[str, object]]]
        | None = None,
        delete_volume: Callable[[object], Awaitable[Mapping[str, object]]] | None = None,
        heartbeat: Callable[[str, str, int], Awaitable[None]] | None = None,
        persist_lease_renewal: Callable[[object], Awaitable[None]] | None = None,
        secret_bundles: AgentRuntimeSecretBundleStore | None = None,
        notify_stop_imminent: Callable[..., Awaitable[bool]] | None = None,
        prepare_image: Callable[[str, str], Awaitable[object]] | None = None,
    ) -> None:
        """初始化控制消息路由器及其生命周期回调。"""

        self._watchdog = watchdog
        self._host_id = host_id
        self._host_instance_id = host_instance_id
        self._bindings = bindings
        self._start_runtime = start_runtime
        self._stop_runtime = stop_runtime
        self._ensure_runtime_absent = ensure_runtime_absent
        self._take_start_failure = take_start_failure
        self._create_recovery_point = create_recovery_point
        self._migrate_volume = migrate_volume
        self._restore_recovery_point = restore_recovery_point
        self._delete_recovery_point = delete_recovery_point
        self._delete_volume = delete_volume
        self._heartbeat = heartbeat
        self._persist_lease_renewal = persist_lease_renewal
        self._secret_bundles = secret_bundles or AgentRuntimeSecretBundleStore()
        self._notify_stop_imminent = notify_stop_imminent
        self._prepare_image = prepare_image

    async def control_connected(self) -> None:
        """控制通道恢复连接时通知看门狗。"""

        await self._watchdog.control_restored()

    async def control_disconnected(self) -> None:
        """控制通道断开时通知看门狗。"""

        await self._watchdog.control_disconnected()

    async def handle_host(self, data: bytes) -> bytes | None:
        """解析宿主下行控制消息并分派处理。"""

        try:
            payload = json.loads(data)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise AgentControlMessageError("control message is invalid JSON") from error
        if not isinstance(payload, Mapping):
            raise AgentControlMessageError("control message must be an object")
        message_type = payload.get("type")
        if message_type == "image_prepare":
            try:
                request = RuntimeImagePrepareRequest.parse_wire(payload)
            except ValueError as error:
                raise AgentControlMessageError("Runtime image preparation request invalid") from error
            self._require_host_identity(payload)
            if self._prepare_image is None:
                result = request.result_wire(state="failed", error_code="image_prepare_unavailable")
            else:
                try:
                    status = await self._prepare_image(request.image_digest, request.architecture)
                    if status.image_digest != request.image_digest or status.architecture != request.architecture:
                        raise AgentControlMessageError("Runtime image preparation response identity differs")
                    result = request.result_wire(state=status.state, error_code=status.error_code)
                except RuntimeImagePreparationError as error:
                    result = request.result_wire(state="failed", error_code=error.code)
            return json.dumps(result, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if message_type == "lease_renew":
            self._require_fields(payload, self._RENEW_FIELDS, "lease renewal")
            self._require_host_identity(payload)
            current = self._watchdog.get(payload["workspace_id"])
            if (
                payload["lease_id"] != current.lease_id
                or payload["fencing_epoch"] != current.fencing_epoch
                or payload["placement_version"] != current.placement_version
            ):
                raise AgentControlMessageError("lease renewal binding differs")
            renewed = self._watchdog.renew(
                workspace_id=payload["workspace_id"],
                lease_id=payload["lease_id"],
                fencing_epoch=payload["fencing_epoch"],
                placement_version=payload["placement_version"],
                expires_at=payload["expires_at"],
            )
            if self._persist_lease_renewal is not None:
                await self._persist_lease_renewal(renewed)
            return None
        if message_type == "heartbeat":
            self._require_fields(payload, self._HEARTBEAT_FIELDS, "heartbeat")
            self._require_host_identity(payload)
            sent_at = payload["sent_at"]
            if isinstance(sent_at, bool) or not isinstance(sent_at, int) or sent_at < 1:
                raise AgentControlMessageError("heartbeat sent_at is invalid")
            if self._heartbeat is not None:
                await self._heartbeat(
                    payload["host_id"], payload["host_instance_id"], sent_at
                )
            return None
        if message_type == "runtime_start":
            self._require_fields(payload, self._START_FIELDS, "runtime start")
            self._require_host_identity(payload)
            start = parse_runtime_start_command(payload["command"])
            if start.lease.host_id != self._host_id:
                raise AgentControlMessageError("runtime start Host binding differs")
            try:
                secret_values = self._decode_secret_bundle(
                    start,
                    payload["secret_bundle"],
                )
                await self._secret_bundles.stage(start, secret_values)
            except RuntimePolicyError as error:
                raise AgentControlMessageError(
                    "runtime start secret bundle is invalid"
                ) from error
            runtime_started = time.monotonic()
            try:
                result = await self._start_runtime(start)
            except Exception as error:
                failure_observation = (
                    self._take_start_failure(start.request_id)
                    if self._take_start_failure is not None
                    else None
                )
                if failure_observation is None:
                    if isinstance(error, asyncio.TimeoutError):
                        error_type = "timeout"
                    elif isinstance(error, ConnectionError):
                        error_type = "disconnected"
                    elif isinstance(error, RuntimePolicyError):
                        error_type = "admission"
                    elif isinstance(error, (RuntimeIpcError, RuntimeIpcUnavailable)):
                        error_type = "upstream"
                    else:
                        error_type = "internal"
                    failure_observation = RuntimeStartupFailureObservation(
                        startup_observations=(),
                        cache_observations=(),
                        failed_phase=None,
                        failure_duration_seconds=max(
                            0.0,
                            time.monotonic() - runtime_started,
                        ),
                        error_type=error_type,
                        rollback_result=None,
                        rollback_error_type=None,
                    )
                # RuntimePolicyError messages are fixed, non-secret policy
                # diagnostics owned by this module.  Other exception messages
                # can contain command output or upstream data, so only their
                # type is logged.  Never log the command or secret bundle.
                error_detail = (
                    str(error)
                    if isinstance(error, RuntimePolicyError)
                    else type(error).__name__
                )
                logger.warning(
                    "Runtime start failed workspace_id=%s request_id=%s "
                    "error_type=%s error_detail=%s failed_phase=%s",
                    start.spec.workspace_id,
                    start.request_id,
                    type(error).__name__,
                    error_detail,
                    failure_observation.failed_phase,
                )
                return _encode_runtime_result(
                    operation="start",
                    host_id=self._host_id,
                    host_instance_id=self._host_instance_id,
                    request_id=start.request_id,
                    workspace_id=start.spec.workspace_id,
                    lease_id=start.lease.lease_id,
                    fencing_epoch=start.lease.fencing_epoch,
                    placement_version=start.lease.placement_version,
                    runtime_id=start.lease.runtime_id,
                    container_port=start.spec.container_port,
                    state="failed",
                    error_code="runtime_start_failed",
                    failure_observation=failure_observation,
                )
            finally:
                await self._secret_bundles.discard(start.request_id)
            if (
                not isinstance(result, RuntimeLifecycleResult)
                or result.workspace_id != start.spec.workspace_id
                or result.runtime_id != start.lease.runtime_id
                or result.fencing_epoch != start.lease.fencing_epoch
                or result.state != "running"
                or result.container_port != start.spec.container_port
                or result.local_port is None
            ):
                raise AgentControlMessageError("runtime start result differs")
            binding = AgentRuntimeBinding(
                workspace_id=start.spec.workspace_id,
                host_id=self._host_id,
                host_instance_id=self._host_instance_id,
                lease_id=start.lease.lease_id,
                fencing_epoch=start.lease.fencing_epoch,
                placement_version=start.lease.placement_version,
                container_port=start.spec.container_port,
                state="running",
                local_port=result.local_port,
            )
            self._bindings.register(binding)
            try:
                self._watchdog.register(
                    workspace_id=start.spec.workspace_id,
                    lease_id=start.lease.lease_id,
                    fencing_epoch=start.lease.fencing_epoch,
                    placement_version=start.lease.placement_version,
                    storage_mode=start.spec.volume.storage_mode,
                    expires_at=start.lease.expires_at,
                )
            except BaseException:
                self._bindings.unregister(
                    start.spec.workspace_id,
                    fencing_epoch=start.lease.fencing_epoch,
                )
                raise
            return _encode_runtime_result(
                operation="start",
                host_id=self._host_id,
                host_instance_id=self._host_instance_id,
                request_id=start.request_id,
                workspace_id=start.spec.workspace_id,
                lease_id=start.lease.lease_id,
                fencing_epoch=start.lease.fencing_epoch,
                placement_version=start.lease.placement_version,
                runtime_id=start.lease.runtime_id,
                container_port=start.spec.container_port,
                state="running",
                forced_with_unsaved_risk=False,
                reused=result.reused,
                startup_observations=result.startup_observations,
                cache_observations=result.cache_observations,
            )
        if message_type == "runtime_stop":
            self._require_fields(payload, self._STOP_FIELDS, "runtime stop")
            self._require_host_identity(payload)
            stop = parse_runtime_stop_command(payload["command"])
            current = self._watchdog.get(stop.workspace_id)
            route = self._bindings.route(stop.workspace_id)
            if route is None:
                raise AgentControlMessageError("runtime stop route is unavailable")
            if (
                stop.lease_id != current.lease_id
                or stop.fencing_epoch != current.fencing_epoch
                or stop.placement_version != current.placement_version
            ):
                raise AgentControlMessageError("runtime stop binding differs")
            try:
                result = await self._stop_runtime(stop)
            except RuntimeStopSaveBlocked as error:
                watched = self._watchdog.get(stop.workspace_id)
                if (
                    self._bindings.route(stop.workspace_id) != route
                    or watched.lease_id != stop.lease_id
                    or watched.fencing_epoch != stop.fencing_epoch
                    or watched.placement_version != stop.placement_version
                    or not self._watchdog.can_report_stop_refusal(watched)
                    or stop.reason not in {"user_requested", "idle_timeout"}
                ):
                    raise AgentControlMessageError("runtime stop refusal binding differs")
                return _encode_runtime_result(
                    operation="stop",
                    host_id=self._host_id,
                    host_instance_id=self._host_instance_id,
                    request_id=stop.request_id,
                    workspace_id=stop.workspace_id,
                    lease_id=stop.lease_id,
                    fencing_epoch=stop.fencing_epoch,
                    placement_version=stop.placement_version,
                    runtime_id=error.runtime_id,
                    container_port=route.container_port,
                    state="failed",
                    error_code="runtime_stop_save_blocked",
                )
            if (
                not isinstance(result, RuntimeLifecycleResult)
                or result.workspace_id != stop.workspace_id
                or result.fencing_epoch != stop.fencing_epoch
                or result.state != "stopped"
                or result.container_id is not None
            ):
                raise AgentControlMessageError("runtime stop result differs")
            logger.warning(
                "Workspace Runtime stop control phase=lifecycle_complete workspace=%s request_id=%s",
                stop.workspace_id,
                stop.request_id,
            )
            self._bindings.unregister(
                stop.workspace_id,
                fencing_epoch=stop.fencing_epoch,
            )
            self._watchdog.unregister(
                workspace_id=stop.workspace_id,
                fencing_epoch=stop.fencing_epoch,
            )
            logger.warning(
                "Workspace Runtime stop control phase=bindings_unregistered workspace=%s request_id=%s",
                stop.workspace_id,
                stop.request_id,
            )
            return _encode_runtime_result(
                operation="stop",
                host_id=self._host_id,
                host_instance_id=self._host_instance_id,
                request_id=stop.request_id,
                workspace_id=stop.workspace_id,
                lease_id=stop.lease_id,
                fencing_epoch=stop.fencing_epoch,
                placement_version=stop.placement_version,
                runtime_id=result.runtime_id,
                container_port=route.container_port,
                state="stopped",
                forced_with_unsaved_risk=result.forced_with_unsaved_risk,
                reused=result.reused,
            )
        if message_type == "runtime_stop_notice":
            self._require_fields(
                payload, self._STOP_NOTICE_FIELDS, "runtime stop notice"
            )
            self._require_host_identity(payload)
            command = parse_runtime_stop_notice_command(
                payload["command"]
            )
            current = self._watchdog.get(command.workspace_id)
            if (
                command.lease_id != current.lease_id
                or command.fencing_epoch != current.fencing_epoch
                or command.placement_version != current.placement_version
            ):
                raise AgentControlMessageError(
                    "runtime stop notice binding differs"
                )
            if self._notify_stop_imminent is None:
                return _encode_runtime_stop_notice_result(
                    host_id=self._host_id,
                    host_instance_id=self._host_instance_id,
                    command=command,
                    notified=False,
                    error_code="stop_notice_unavailable",
                )
            try:
                notified = await self._notify_stop_imminent(
                    workspace_id=command.workspace_id,
                    lease_id=command.lease_id,
                    fencing_epoch=command.fencing_epoch,
                    placement_version=command.placement_version,
                    reason=command.reason,
                    countdown_seconds=command.countdown_seconds,
                )
            except Exception:
                notified = False
            return _encode_runtime_stop_notice_result(
                host_id=self._host_id,
                host_instance_id=self._host_instance_id,
                command=command,
                notified=bool(notified),
            )
        if message_type == "runtime_ensure_absent":
            self._require_fields(
                payload,
                self._ABSENCE_FIELDS,
                "runtime absence",
            )
            self._require_host_identity(payload)
            try:
                command = parse_runtime_ensure_absent_command(
                    payload["command"]
                )
            except ValueError as error:
                raise AgentControlMessageError(
                    "runtime absence command is invalid"
                ) from error
            route = self._bindings.route(command.workspace_id)
            if route is not None and (
                route.fencing_epoch > command.maximum_fencing_epoch
                or route.placement_version > command.placement_version
            ):
                raise AgentControlMessageError(
                    "runtime absence cannot remove a newer binding"
                )
            try:
                watched = self._watchdog.get(command.workspace_id)
            except ValueError:
                watched = None
            if watched is not None and (
                watched.fencing_epoch > command.maximum_fencing_epoch
                or watched.placement_version > command.placement_version
            ):
                raise AgentControlMessageError(
                    "runtime absence cannot remove a newer watched lease"
                )
            if self._ensure_runtime_absent is None:
                return _encode_runtime_absence_result(
                    host_id=self._host_id,
                    host_instance_id=self._host_instance_id,
                    command=command,
                    absent=False,
                    error_code="runtime_absence_unavailable",
                )
            try:
                result = await self._ensure_runtime_absent(command)
                if (
                    not isinstance(result, Mapping)
                    or set(result)
                    != {
                        "workspace_id",
                        "maximum_fencing_epoch",
                        "absent",
                    }
                    or result["workspace_id"] != command.workspace_id
                    or result["maximum_fencing_epoch"]
                    != command.maximum_fencing_epoch
                    or result["absent"] is not True
                ):
                    raise AgentControlMessageError(
                        "runtime absence result differs"
                    )
            except AgentControlMessageError:
                raise
            except Exception:
                return _encode_runtime_absence_result(
                    host_id=self._host_id,
                    host_instance_id=self._host_instance_id,
                    command=command,
                    absent=False,
                    error_code="runtime_absence_failed",
                )
            if route is not None:
                self._bindings.unregister(
                    command.workspace_id,
                    fencing_epoch=command.maximum_fencing_epoch,
                )
            if watched is not None:
                self._watchdog.unregister(
                    workspace_id=command.workspace_id,
                    fencing_epoch=watched.fencing_epoch,
                )
            return _encode_runtime_absence_result(
                host_id=self._host_id,
                host_instance_id=self._host_instance_id,
                command=command,
                absent=True,
                error_code=None,
            )
        if message_type == "volume_operation":
            self._require_fields(payload, self._VOLUME_FIELDS, "volume operation")
            self._require_host_identity(payload)
            operation = payload["operation"]
            if operation not in {
                "recovery.create",
                "migrate",
                "recovery.restore",
                "recovery.delete",
                "delete",
            }:
                raise AgentControlMessageError(
                    "volume operation is unsupported"
                )
            try:
                command = parse_runtime_volume_command(
                    payload["command"],
                    operation=operation,
                )
            except ValueError as error:
                raise AgentControlMessageError(
                    "volume operation command is invalid"
                ) from error
            if self._bindings.route(command.workspace_id) is not None:
                raise AgentControlMessageError(
                    "Runtime must be absent before volume operation"
                )
            try:
                self._watchdog.get(command.workspace_id)
            except ValueError:
                pass
            else:
                raise AgentControlMessageError(
                    "Runtime lease must be absent before volume operation"
                )
            callback = {
                "recovery.create": self._create_recovery_point,
                "migrate": self._migrate_volume,
                "recovery.restore": self._restore_recovery_point,
                "recovery.delete": self._delete_recovery_point,
                "delete": self._delete_volume,
            }[operation]
            if callback is None:
                return _encode_volume_result(
                    operation=operation,
                    host_id=self._host_id,
                    host_instance_id=self._host_instance_id,
                    command=command,
                    ok=False,
                    result=None,
                    error_code="volume_operation_unavailable",
                )
            try:
                result = await callback(command)
                expected = {
                    "recovery.create": {
                        "workspace_id",
                        "recovery_ref",
                        "volume_ref",
                        "git_head",
                        "dirty_hash",
                        "extensions",
                    },
                    "migrate": {
                        "workspace_id",
                        "recovery_ref",
                        "volume_ref",
                        "target_config_schema_version",
                        "target_volume_schema_version",
                        "healthcheck_passed",
                    },
                    "recovery.restore": {
                        "workspace_id",
                        "recovery_ref",
                        "volume_ref",
                        "restored",
                    },
                    "recovery.delete": {
                        "workspace_id",
                        "recovery_ref",
                        "volume_ref",
                        "deleted",
                    },
                    "delete": {"workspace_id", "volume_ref", "deleted"},
                }[operation]
                if (
                    not isinstance(result, Mapping)
                    or set(result) != expected
                    or result["workspace_id"] != command.workspace_id
                    or result["volume_ref"] != command.volume_ref
                ):
                    raise AgentControlMessageError(
                        "volume operation result differs"
                    )
            except AgentControlMessageError:
                raise
            except Exception:
                return _encode_volume_result(
                    operation=operation,
                    host_id=self._host_id,
                    host_instance_id=self._host_instance_id,
                    command=command,
                    ok=False,
                    result=None,
                    error_code="volume_operation_failed",
                )
            return _encode_volume_result(
                operation=operation,
                host_id=self._host_id,
                host_instance_id=self._host_instance_id,
                command=command,
                ok=True,
                result=result,
                error_code=None,
            )
        raise AgentControlMessageError("control message type is unsupported")

    @staticmethod
    def _decode_secret_bundle(start, value: object) -> dict[str, bytes]:
        """解码并校验 Runtime 启动的密钥包。"""

        if not isinstance(value, list) or len(value) > 32:
            raise RuntimePolicyError("runtime secret bundle must be a bounded array")
        expected_refs = tuple(item.secret_ref for item in start.spec.secret_files)
        if len(value) != len(expected_refs):
            raise RuntimePolicyError("runtime secret bundle differs from Runtime spec")
        decoded: dict[str, bytes] = {}
        total = 0
        for index, entry in enumerate(value):
            if not isinstance(entry, Mapping) or set(entry) != {
                "secret_ref",
                "content_base64",
            }:
                raise RuntimePolicyError("runtime secret bundle entry is invalid")
            ref = entry["secret_ref"]
            encoded = entry["content_base64"]
            if ref != expected_refs[index] or not isinstance(encoded, str):
                raise RuntimePolicyError("runtime secret bundle binding differs")
            try:
                content = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error) as error:
                raise RuntimePolicyError(
                    "runtime secret bundle encoding is invalid"
                ) from error
            if not content or len(content) > 16 * 1024:
                raise RuntimePolicyError("runtime secret bundle value is invalid")
            total += len(content)
            if total > 32 * 1024:
                raise RuntimePolicyError(
                    "runtime secret bundle exceeds total size limit"
                )
            decoded[ref] = content
        return decoded

    @staticmethod
    def _require_fields(
        payload: Mapping[str, object], expected: frozenset[str], label: str
    ) -> None:
        """校验控制消息字段集合与 schema 版本。"""

        if (
            set(payload) != expected
            or payload.get("schema_version") != 1
        ):
            raise AgentControlMessageError(f"{label} fields are invalid")

    def _require_host_identity(self, payload: Mapping[str, object]) -> None:
        """校验控制消息的宿主身份。"""

        if (
            payload.get("host_id") != self._host_id
            or payload.get("host_instance_id") != self._host_instance_id
        ):
            raise AgentControlMessageError("Host control identity differs")


@dataclass
class _UpstreamConnection:
    """到本地 Runtime 上游的原始 TCP 连接与泵任务。"""

    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    pump_task: asyncio.Task | None = None


class AgentTunnelEndpoint:
    """Agent 隧道端点：多路复用反向隧道、控制消息与 Runtime 事件。"""

    _RUNTIME_EVENT_RESULT_FIELDS = frozenset(
        {
            "schema_version",
            "type",
            "host_id",
            "host_instance_id",
            "workspace_id",
            "lease_id",
            "fencing_epoch",
            "placement_version",
            "event_type",
            "nonce",
            "ok",
            "data",
            "error_code",
        }
    )

    def __init__(
        self,
        *,
        bindings: AgentRuntimeBindingRegistry,
        control_router: AgentControlMessageRouter,
        maximum_streams_per_host: int,
        maximum_streams_per_workspace: int,
        maximum_frame_bytes: int,
        maximum_window_bytes: int,
        maximum_pending_bytes_per_stream: int,
        connect_timeout_seconds: float = 5,
        runtime_upstream_host: str = "127.0.0.1",
        runtime_upstream_host_resolver=None,
        runtime_upstream_port_resolver=None,
        runtime_upstream_allowed_hosts: frozenset[str] | None = None,
        clock_milliseconds=None,
        refresh_runtime_port=None,
    ) -> None:
        """初始化隧道端点：限额、上游解析与连接状态。"""

        if maximum_pending_bytes_per_stream < maximum_frame_bytes:
            raise ValueError("pending-byte limit must hold at least one frame")
        self._bindings = bindings
        self._control_router = control_router
        self._host_limit = maximum_streams_per_host
        self._workspace_limit = maximum_streams_per_workspace
        self._frame_limit = maximum_frame_bytes
        self._window_limit = maximum_window_bytes
        self._pending_limit = maximum_pending_bytes_per_stream
        self._connect_timeout = connect_timeout_seconds
        self._refresh_slots = asyncio.Semaphore(min(8, maximum_streams_per_host))
        default_allowed_hosts = frozenset({"127.0.0.1", "host.docker.internal"})
        allowed_hosts = (
            default_allowed_hosts
            if runtime_upstream_allowed_hosts is None
            else runtime_upstream_allowed_hosts
        )
        if (
            not isinstance(allowed_hosts, frozenset)
            or not allowed_hosts
            or any(not isinstance(host, str) or not host for host in allowed_hosts)
        ):
            raise ValueError("Runtime upstream allowed hosts are invalid")
        if runtime_upstream_host not in allowed_hosts:
            raise ValueError("Runtime upstream host is invalid")
        if runtime_upstream_host_resolver is not None and not callable(
            runtime_upstream_host_resolver
        ):
            raise TypeError("Runtime upstream host resolver is invalid")
        if runtime_upstream_port_resolver is not None and not callable(
            runtime_upstream_port_resolver
        ):
            raise TypeError("Runtime upstream port resolver is invalid")
        self._runtime_upstream_host = runtime_upstream_host
        self._runtime_upstream_host_resolver = runtime_upstream_host_resolver
        self._runtime_upstream_port_resolver = runtime_upstream_port_resolver
        self._runtime_upstream_allowed_hosts = allowed_hosts
        if refresh_runtime_port is not None and not callable(refresh_runtime_port):
            raise TypeError("Runtime port refresh callback must be callable")
        self._refresh_runtime_port = refresh_runtime_port
        self._clock_milliseconds = clock_milliseconds or (
            lambda: int(time.time() * 1000)
        )
        self._connection_lock = asyncio.Lock()
        self._active_connections = 0
        self._multiplexer: TunnelMultiplexer | None = None
        self._connected_event = asyncio.Event()
        self._pending_runtime_events: dict[str, _PendingRuntimeEvent] = {}

    async def send_runtime_event(
        self,
        binding: RuntimeIpcBinding | AgentRuntimeEventBinding,
        event_type: str,
        payload: object,
        nonce: str,
        deadline: int,
    ) -> object:
        """经反向隧道发送 Runtime 事件并等待结果。"""

        if event_type not in {"activity", "action", "volume_usage"}:
            raise RuntimeIpcError("Runtime event type is unsupported")
        event_binding = self._event_binding(binding, event_type=event_type, payload=payload)
        try:
            normalized_nonce = str(uuid.UUID(nonce))
        except (AttributeError, TypeError, ValueError) as error:
            raise RuntimeIpcError("Runtime event nonce is invalid") from error
        now = self._now_milliseconds()
        if (
            normalized_nonce != nonce
            or isinstance(deadline, bool)
            or not isinstance(deadline, int)
            or not now <= deadline <= now + 30_000
        ):
            raise RuntimeIpcError("Runtime event deadline is invalid")
        multiplexer = self._multiplexer
        if multiplexer is None or self._active_connections != 1:
            try:
                await asyncio.wait_for(
                    self._connected_event.wait(),
                    timeout=max(0.001, (deadline - now) / 1000),
                )
            except asyncio.TimeoutError as error:
                raise RuntimeIpcUnavailable(
                    "Runtime control tunnel is unavailable"
                ) from error
            multiplexer = self._multiplexer
        if multiplexer is None or self._active_connections != 1:
            raise RuntimeIpcUnavailable("Runtime control tunnel is unavailable")
        # An Agent-originated receipt is a live-route action, not the offline
        # accounting re-delivery exception. A reconnect wait may have crossed a
        # lease rotation or writer stop; repeat the exact route fence.
        if isinstance(binding, AgentRuntimeEventBinding) and event_type == "action":
            event_binding = self._event_binding(binding, event_type=event_type, payload=payload)
        if nonce in self._pending_runtime_events:
            raise RuntimeIpcError("Runtime event nonce is already pending")
        future = asyncio.get_running_loop().create_future()
        self._pending_runtime_events[nonce] = _PendingRuntimeEvent(
            binding=event_binding,
            event_type=event_type,
            future=future,
        )
        message = {
            "schema_version": 1,
            "type": "runtime_event",
            "host_id": event_binding.host_id,
            "host_instance_id": event_binding.host_instance_id,
            "workspace_id": event_binding.workspace_id,
            "lease_id": event_binding.lease_id,
            "fencing_epoch": event_binding.fencing_epoch,
            "placement_version": event_binding.placement_version,
            "event_type": event_type,
            "nonce": nonce,
            "deadline": deadline,
            "payload": payload,
        }
        try:
            encoded = json.dumps(
                message,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            if len(encoded) > self._frame_limit:
                raise RuntimeIpcError("Runtime event exceeds tunnel frame limit")
            await multiplexer.send_control(encoded)
            timeout = max(0.001, (deadline - now) / 1000)
            return await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError as error:
            raise RuntimeIpcUnavailable("Runtime event response timed out") from error
        finally:
            self._pending_runtime_events.pop(nonce, None)

    def _event_binding(
        self,
        binding: RuntimeIpcBinding | AgentRuntimeEventBinding,
        *,
        event_type: str,
        payload: object = None,
    ) -> AgentRuntimeEventBinding:
        """归一化 Runtime 事件绑定并校验围栏。"""

        if isinstance(binding, RuntimeIpcBinding):
            route = self._bindings.route(binding.workspace_id)
            if route is None or (
                route.lease_id != binding.lease_id
                or route.fencing_epoch != binding.fencing_epoch
                or route.placement_version != binding.placement_version
            ):
                raise RuntimeIpcUnavailable("Runtime event binding is stale")
            normalized = AgentRuntimeEventBinding(
                workspace_id=route.workspace_id,
                host_id=route.host_id,
                host_instance_id=route.host_instance_id,
                lease_id=route.lease_id,
                fencing_epoch=route.fencing_epoch,
                placement_version=route.placement_version,
            )
        elif isinstance(binding, AgentRuntimeEventBinding):
            if event_type == "volume_usage":
                # Accounting may retry after route removal; Panel validates
                # the retained historical lease independently.
                normalized = binding
            elif event_type == "action" and isinstance(payload, Mapping) and payload.get("name") == "extension_receipt":
                _validate_extension_receipt_action(payload)
                route = self._bindings.route(binding.workspace_id)
                if (route is None or route.workspace_id != binding.workspace_id
                        or route.host_id != binding.host_id or route.host_instance_id != binding.host_instance_id
                        or route.lease_id != binding.lease_id or route.fencing_epoch != binding.fencing_epoch
                        or route.placement_version != binding.placement_version
                        or binding.host_id != self._control_router._host_id
                        or binding.host_instance_id != self._control_router._host_instance_id):
                    raise RuntimeIpcUnavailable("Runtime event binding is stale")
                normalized = binding
            else:
                raise RuntimeIpcUnavailable("Runtime event binding is stale")
        else:
            raise TypeError("binding must be a Runtime event binding")
        for value in (
            normalized.workspace_id,
            normalized.host_id,
            normalized.host_instance_id,
            normalized.lease_id,
        ):
            try:
                canonical = str(uuid.UUID(value))
            except (AttributeError, TypeError, ValueError) as error:
                raise RuntimeIpcError("Runtime event binding is invalid") from error
            if canonical != value:
                raise RuntimeIpcError("Runtime event binding is invalid")
        if (
            isinstance(normalized.fencing_epoch, bool)
            or not isinstance(normalized.fencing_epoch, int)
            or normalized.fencing_epoch < 1
            or isinstance(normalized.placement_version, bool)
            or not isinstance(normalized.placement_version, int)
            or normalized.placement_version < 1
        ):
            raise RuntimeIpcError("Runtime event binding is invalid")
        return normalized

    def _now_milliseconds(self) -> int:
        """读取当前毫秒时间戳。"""

        value = self._clock_milliseconds()
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise RuntimeIpcError("Runtime event clock is invalid")
        return value

    async def serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """为一条控制连接启动多路复用会话。"""

        async with self._connection_lock:
            self._active_connections += 1
            if self._active_connections == 1:
                await self._control_router.control_connected()
        upstreams: dict[str, _UpstreamConnection] = {}
        multiplexer = None

        async def opened(command: TunnelStreamOpen) -> None:
            """新数据流打开时建立到本地 Runtime 的上游连接。"""

            binding = self._bindings.resolve_command(command)
            if command.plane == "control":
                raise AgentTunnelBindingError(
                    "Workspace-scoped control streams are unsupported"
                )
            async def connect() -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
                """连接身份围栏内的当前 Runtime 端口。"""
                upstream_host = self._runtime_upstream_host
                if self._runtime_upstream_host_resolver is not None:
                    upstream_host = self._runtime_upstream_host_resolver(binding)
                if upstream_host not in self._runtime_upstream_allowed_hosts:
                    raise AgentTunnelBindingError("Runtime upstream host is invalid")
                upstream_port = binding.local_port or binding.container_port
                if self._runtime_upstream_port_resolver is not None:
                    upstream_port = self._runtime_upstream_port_resolver(binding)
                if (
                    isinstance(upstream_port, bool)
                    or not isinstance(upstream_port, int)
                    or not 1 <= upstream_port <= 65535
                ):
                    raise AgentTunnelBindingError("Runtime upstream port is invalid")
                return await asyncio.wait_for(
                    asyncio.open_connection(
                        upstream_host,
                        upstream_port,
                    ),
                    timeout=self._connect_timeout,
                )

            async def refresh() -> int:
                """在主机并发预算内读取当前 Runtime 端口。"""
                async with self._refresh_slots:
                    return await self._refresh_runtime_port(binding)

            if self._refresh_runtime_port is not None:
                try:
                    local_port = await asyncio.wait_for(
                        refresh(), timeout=self._connect_timeout
                    )
                    binding = self._bindings.refresh_local_port(binding, local_port)
                except Exception as error:
                    raise TunnelStreamRejected(
                        "Runtime upstream is temporarily unavailable"
                    ) from error
            try:
                upstream_reader, upstream_writer = await connect()
            except (OSError, asyncio.TimeoutError) as initial_error:
                if self._refresh_runtime_port is None:
                    raise TunnelStreamRejected(
                        "Runtime upstream is temporarily unavailable"
                    ) from initial_error
                try:
                    local_port = await asyncio.wait_for(
                        refresh(), timeout=self._connect_timeout
                    )
                    binding = self._bindings.refresh_local_port(binding, local_port)
                    upstream_reader, upstream_writer = await connect()
                except Exception as error:
                    raise TunnelStreamRejected(
                        "Runtime upstream is temporarily unavailable"
                    ) from error
            try:
                if self._bindings.resolve_command(command) != binding:
                    raise AgentTunnelBindingError("Runtime binding changed during connection")
            except AgentTunnelBindingError as error:
                upstream_writer.close()
                try:
                    await asyncio.wait_for(upstream_writer.wait_closed(), timeout=self._connect_timeout)
                except (OSError, asyncio.TimeoutError):
                    upstream_writer.transport.abort()
                raise TunnelStreamRejected("Runtime upstream is temporarily unavailable") from error
            connection = _UpstreamConnection(upstream_reader, upstream_writer)
            upstreams[command.stream_id] = connection

            async def pump() -> None:
                """把上游数据泵回多路复用器。"""

                try:
                    while data := await upstream_reader.read(self._frame_limit):
                        await multiplexer.send_data(command.stream_id, data)
                finally:
                    await multiplexer.close_stream(command.stream_id)

            connection.pump_task = asyncio.create_task(pump())

        async def received(command: TunnelStreamOpen, data: bytes) -> None:
            """下行数据写入上游连接（背压校验）。"""

            connection = upstreams.get(command.stream_id)
            if connection is None:
                raise AgentTunnelBindingError("data stream has no local Runtime")
            if connection.writer.transport.get_write_buffer_size() + len(data) > self._pending_limit:
                raise AgentTunnelBindingError("Runtime stream pending-byte limit exceeded")
            connection.writer.write(data)
            await connection.writer.drain()

        async def closed(command: TunnelStreamOpen) -> None:
            """数据流关闭时关闭上游连接与泵任务。"""

            connection = upstreams.pop(command.stream_id, None)
            if connection is None:
                return
            connection.writer.close()
            await connection.writer.wait_closed()
            task = connection.pump_task
            if task is not None and task is not asyncio.current_task() and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        registry = TunnelStreamRegistry(
            route_resolver=self._bindings.route,
            maximum_streams_per_host=self._host_limit,
            maximum_streams_per_workspace=self._workspace_limit,
            maximum_control_streams_per_host=max(1, min(8, self._host_limit)),
            maximum_window_bytes=self._window_limit,
            maximum_frame_bytes=self._frame_limit,
        )
        async def received_control(data: bytes) -> None:
            """处理控制通道下行消息并回送响应。"""

            response = await self._control_router.handle_host(data)
            if response is not None:
                try:
                    response_type = json.loads(response).get("operation")
                except (UnicodeDecodeError, json.JSONDecodeError):
                    response_type = None
                if response_type == "stop":
                    logger.warning("Workspace Runtime stop control phase=response_ready")
                await multiplexer.send_control(response)
                if response_type == "stop":
                    logger.warning("Workspace Runtime stop control phase=response_sent")

        async def received_runtime_event_result(data: bytes) -> bool:
            """控制通道快路径：Runtime 事件结果。"""

            return await self._handle_runtime_event_result(data)

        multiplexer = TunnelMultiplexer(
            reader=reader,
            writer=writer,
            registry=registry,
            on_data=received,
            on_open=opened,
            on_close=closed,
            on_control=received_control,
            on_control_fast_path=received_runtime_event_result,
            maximum_frame_bytes=self._frame_limit,
            maximum_pending_bytes_per_stream=self._pending_limit,
        )
        self._multiplexer = multiplexer
        self._connected_event.set()
        try:
            await multiplexer.serve()
        finally:
            try:
                await multiplexer.close()
            finally:
                if self._multiplexer is multiplexer:
                    self._multiplexer = None
                    self._connected_event.clear()
                pending = tuple(self._pending_runtime_events.values())
                self._pending_runtime_events.clear()
                for item in pending:
                    if not item.future.done():
                        item.future.set_exception(
                            RuntimeIpcUnavailable("Runtime control tunnel disconnected")
                        )
                async with self._connection_lock:
                    self._active_connections -= 1
                    if self._active_connections == 0:
                        await self._control_router.control_disconnected()

    async def _handle_runtime_event_result(self, data: bytes) -> bool:
        """校验 Runtime 事件结果并唤醒等待的 future。"""

        try:
            payload = json.loads(data)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return False
        if not isinstance(payload, Mapping) or payload.get("type") != "runtime_event_result":
            return False
        if set(payload) != self._RUNTIME_EVENT_RESULT_FIELDS:
            raise AgentControlMessageError("Runtime event result fields are invalid")
        nonce = payload["nonce"]
        pending = self._pending_runtime_events.get(nonce)
        if pending is None:
            raise AgentControlMessageError("Runtime event result has no pending request")
        binding = pending.binding
        if (
            payload["schema_version"] != 1
            or payload["host_id"] != binding.host_id
            or payload["host_instance_id"] != binding.host_instance_id
            or payload["workspace_id"] != binding.workspace_id
            or payload["lease_id"] != binding.lease_id
            or payload["fencing_epoch"] != binding.fencing_epoch
            or payload["placement_version"] != binding.placement_version
            or payload["event_type"] != pending.event_type
            or not isinstance(payload["ok"], bool)
            or (payload["ok"] and payload["error_code"] is not None)
            or (not payload["ok"] and not isinstance(payload["error_code"], str))
        ):
            raise AgentControlMessageError("Runtime event result binding differs")
        if payload["ok"]:
            if not pending.future.done():
                pending.future.set_result(payload["data"])
        elif not pending.future.done():
            pending.future.set_exception(
                RuntimeEventRejected(payload['error_code'])
            )
        return True
