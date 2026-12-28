"""Gateway 内部管理面 API：HMAC 签名的运行时启停、续期、卷操作与宿主信任管理。

每个处理器都先做签名与 nonce 防重放认证，再用字段集精确匹配的 JSON 校验入参，
最后经上游解析器下发到宿主；启动失败会尽力回滚（停运行时或确认运行时缺席），
回滚也失败时隔离宿主实例，并把结果写入启动指标。
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import math
import re
import sqlite3
import time
import uuid
from collections.abc import Mapping
from pathlib import Path

from aiohttp import web

from .image_preparation import RuntimeImagePrepareRequest

from workspace_runtime_contracts import (
    RuntimeStopCommand,
    parse_runtime_start_command,
    parse_runtime_stop_command,
    parse_runtime_stop_notice_command,
)
from workspace_runtime_contracts import (
    RuntimeEnsureAbsentCommand,
    parse_runtime_ensure_absent_command,
)
from workspace_runtime_contracts import (
    parse_runtime_volume_command,
    to_host_runtime_identity,
)

from .routes import (
    GatewayRouteRegistry,
    parse_route_publish_command,
    parse_route_revoke_command,
)
from .control import (
    LeaseRenewalBinding,
    RuntimeTrustedHostStore,
    TrustedRuntimeHost,
)
from .metrics import GatewayMetrics
from .upstreams import RuntimeStopSaveBlocked


logger = logging.getLogger(__name__)


class ManagementAuthenticationError(ValueError):
    """管理面请求的签名、时间戳、nonce 或请求体校验失败。"""

    pass


class ManagementReplayError(RuntimeError):
    """管理面 nonce 被重放。"""

    pass


# nonce 与签名的词形约束。
_NONCE = re.compile(r"^[A-Za-z0-9._:-]{24,128}$")
_SIGNATURE = re.compile(r"^[0-9a-f]{64}$")


class GatewayManagementAuthenticator:
    """管理面请求的 HMAC 认证与 nonce 防重放。"""

    def __init__(self, *, database: str | Path, secret: bytes, clock) -> None:
        """校验共享密钥并建 nonce 表。

        Args:
            database: 用于存放 nonce 的 SQLite 库路径。
            secret: HMAC 共享密钥，至少 32 字节。
            clock: 返回当前 Unix 秒的时钟函数。

        Raises:
            ValueError: 密钥不是字节串或不足 32 字节。
        """
        if not isinstance(secret, bytes) or len(secret) < 32:
            raise ValueError("Gateway management secret must contain at least 32 bytes")
        self._database = str(database)
        self._secret = bytes(secret)
        self._clock = clock
        self._initialize()

    def _connect(self):
        """建立带忙等超时的短连接。

        Returns:
            新建立的 SQLite 连接，调用方负责关闭。
        """
        connection = sqlite3.connect(self._database, timeout=5)
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    def _initialize(self) -> None:
        """幂等地创建 nonce 防重放表。"""
        connection = self._connect()
        try:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS gateway_management_nonces (
                    nonce_hash TEXT PRIMARY KEY,
                    expires_at INTEGER NOT NULL
                )
                """
            )
            connection.commit()
        finally:
            connection.close()

    async def authenticate(self, request: web.Request, body: bytes) -> None:
        """校验时间戳窗口、nonce 词形与 HMAC 签名，通过后再核销 nonce。

        签名输入是「版本 + 方法 + 路径 + 时间戳 + nonce + 请求体摘要」的规范化串。

        Args:
            request: 待认证的请求。
            body: 已读取的请求体字节。

        Raises:
            ManagementAuthenticationError: 时间戳无法解析、超出 30 秒窗口、
                nonce 或签名词形非法，或签名不匹配。
        """
        timestamp_text = request.headers.get("X-SM-Control-Timestamp", "")
        nonce = request.headers.get("X-SM-Control-Nonce", "")
        supplied = request.headers.get("X-SM-Control-Signature", "")
        try:
            timestamp = int(timestamp_text)
        except ValueError as error:
            raise ManagementAuthenticationError("management timestamp is invalid") from error
        now = int(self._clock())
        if abs(now - timestamp) > 30 or not _NONCE.fullmatch(nonce):
            raise ManagementAuthenticationError("management request binding is invalid")
        if not _SIGNATURE.fullmatch(supplied):
            raise ManagementAuthenticationError("management signature is invalid")
        body_digest = hashlib.sha256(body).hexdigest()
        canonical = (
            f"v1\n{request.method}\n{request.path}\n{timestamp}\n{nonce}\n{body_digest}"
        ).encode("utf-8")
        expected = hmac.new(self._secret, canonical, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, supplied):
            raise ManagementAuthenticationError("management signature differs")
        await asyncio.to_thread(self._consume_nonce, nonce, now)

    def _consume_nonce(self, nonce: str, now: int) -> None:
        """在事务内清理过期 nonce 并写入本次 nonce，重复即判为重放。

        Args:
            nonce: 请求携带的 nonce。
            now: 当前 Unix 秒，用于过期清理与 90 秒有效期计算。

        Raises:
            ManagementReplayError: 该 nonce 在有效期内已被使用。
        """
        digest = hashlib.sha256(nonce.encode("utf-8")).hexdigest()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM gateway_management_nonces WHERE expires_at < ?", (now,)
            )
            try:
                connection.execute(
                    "INSERT INTO gateway_management_nonces(nonce_hash, expires_at) VALUES (?, ?)",
                    (digest, now + 90),
                )
            except sqlite3.IntegrityError as error:
                raise ManagementReplayError("management nonce was replayed") from error
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()


class GatewayManagementApi:
    """管理面 HTTP 处理器集合，所有路由都以 HMAC 签名认证。"""

    def __init__(
        self,
        *,
        database,
        resolver,
        secret: bytes,
        clock,
        trusted_host_store: RuntimeTrustedHostStore | None = None,
        metrics: GatewayMetrics | None = None,
        monotonic_clock=time.monotonic,
    ) -> None:
        """初始化路由注册表、上游解析器、认证器与指标注册表。

        Args:
            database: 主库路径，供路由注册表与认证器使用。
            resolver: 上游解析器，负责把指令下发到宿主。
            secret: 管理面 HMAC 共享密钥。
            clock: 返回当前 Unix 秒的时钟函数。
            trusted_host_store: 受信宿主存储；为 None 时信任与吊销端点不可用。
            metrics: 指标注册表，缺省新建一个。
            monotonic_clock: 返回单调递增秒数的时钟，用于耗时测量。

        Raises:
            TypeError: 单调时钟不可调用。
            ValueError: 共享密钥不合规。
        """
        if not callable(monotonic_clock):
            raise TypeError("monotonic_clock must be callable")
        self._routes = GatewayRouteRegistry(database)
        self._resolver = resolver
        self._clock = clock
        self._trusted_hosts = trusted_host_store
        self._metrics = metrics or GatewayMetrics()
        self._monotonic = monotonic_clock
        self._auth = GatewayManagementAuthenticator(
            database=database,
            secret=secret,
            clock=clock,
        )

    async def prepare_image(self, request: web.Request) -> web.Response:
        """准备运行时镜像：隔离态宿主拒绝，下发失败按不可用返回。

        Args:
            request: 已认证的镜像准备请求。

        Returns:
            成功返回镜像准备状态与结果；请求非法返回 400，下游不可用返回 503。
        """
        body = await self._authenticated_body(request)
        try:
            command = RuntimeImagePrepareRequest.parse(json.loads(body))
            if await asyncio.to_thread(self._routes.is_host_instance_quarantined,
                                      host_id=command.host_id, host_instance_id=command.host_instance_id):
                raise ValueError("Host is quarantined")
        except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
            return web.json_response({"code": "invalid_control_request"}, status=400)
        try:
            result = await self._resolver.prepare_image(command)
        except (RuntimeError, ValueError, asyncio.TimeoutError, OSError):
            return web.json_response({"code": "image_prepare_unavailable"}, status=503)
        return web.json_response({"status": "image_preparation", **result})

    async def start(self, request: web.Request) -> web.Response:
        """启动运行时：解析指令与路由、下发启动、发布路由，失败时按阶段回滚。

        回滚有两条路径：路由发布失败时立即停止运行时；其他失败时确认运行时缺席，
        若缺席确认也失败则隔离宿主实例。全过程按启动阶段与模式写入指标。

        Args:
            request: 已认证的启动请求。

        Returns:
            成功返回 running；请求非法返回 400 并附字段级原因；
            启动失败返回 503，并按是否已确认缺席给出不同错误码。
        """
        body = await self._authenticated_body(request)
        metric_host_id: str | None = None
        startup_started = float(self._monotonic())
        startup_metric_finished = False
        startup_default_error_type = "upstream"
        startup_mode = "unknown"
        panel_observations: tuple[tuple[str, float], ...] = ()
        panel_elapsed_seconds = 0.0
        panel_metrics_recorded = False
        runtime_start_attempted = False
        runtime_cleanup_attempted = False
        runtime_absent_confirmed = False
        try:
            payload = self._json(
                body,
                fields={
                    "command",
                    "route",
                    "secret_values_base64",
                    "observability",
                },
            )
            command = parse_runtime_start_command(payload["command"])
            route = parse_route_publish_command(payload["route"])
            metric_host_id = route.host_id
            self._assert_start_binding(command, route)
            panel_observations, panel_elapsed_seconds = self._parse_panel_start(
                payload["observability"]
            )
            secret_values = self._decode_secrets(command, payload["secret_values_base64"])
            runtime_start_attempted = True
            runtime_result = await self._resolver.start_runtime(
                host_id=route.host_id,
                host_instance_id=route.host_instance_id,
                command=command,
                secret_values=secret_values,
            )
            if (
                not isinstance(runtime_result, Mapping)
                or set(runtime_result) != {"startup_mode"}
                or runtime_result["startup_mode"]
                not in {
                    "new_cached",
                    "new_uncached",
                    "hot_restore",
                    "restore_uncached",
                    "idempotent",
                    "unknown",
                }
            ):
                raise RuntimeError("Runtime startup mode is invalid")
            startup_mode = runtime_result["startup_mode"]
            self._record_panel_start(
                route.host_id,
                panel_observations,
                mode=startup_mode,
            )
            panel_metrics_recorded = True
            startup_default_error_type = "internal"
            route_started = float(self._monotonic())
            try:
                await asyncio.to_thread(
                    self._routes.publish,
                    payload["route"],
                    now=int(self._clock()),
                )
            except BaseException as error:
                runtime_cleanup_attempted = True
                self._metrics.observe_startup_phase(
                    host_id=route.host_id,
                    phase="route",
                    mode=startup_mode,
                    result="error",
                    error_type="internal",
                    seconds=max(
                        0.0,
                        float(self._monotonic()) - route_started,
                    ),
                )
                try:
                    await self._resolver.stop_runtime(
                        host_id=route.host_id,
                        host_instance_id=route.host_instance_id,
                        command=RuntimeStopCommand(
                            request_id=str(uuid.uuid4()),
                            idempotency_key=f"rollback:{command.request_id}",
                            lease_id=command.lease.lease_id,
                            workspace_id=command.spec.workspace_id,
                            placement_version=command.lease.placement_version,
                            fencing_epoch=command.lease.fencing_epoch,
                            grace_seconds=0,
                            reason="admin_forced",
                        ),
                    )
                    runtime_absent_confirmed = True
                    self._metrics.startup_rollback(
                        host_id=route.host_id,
                        scope="route",
                        result="success",
                        error_type="none",
                    )
                except BaseException as cleanup_error:
                    self._metrics.startup_rollback(
                        host_id=route.host_id,
                        scope="route",
                        result="error",
                        error_type=self._startup_error_type(
                            cleanup_error,
                            default="upstream",
                        ),
                    )
                    error.add_note(
                        f"Runtime rollback also failed: {type(cleanup_error).__name__}"
                    )
                raise
            self._metrics.observe_startup_phase(
                host_id=route.host_id,
                phase="route",
                mode=startup_mode,
                result="success",
                error_type="none",
                seconds=max(0.0, float(self._monotonic()) - route_started),
            )
            self._metrics.observe_startup_phase(
                host_id=route.host_id,
                phase="ready",
                mode=startup_mode,
                result="success",
                error_type="none",
                seconds=self._ready_duration(
                    panel_elapsed_seconds,
                    startup_started,
                ),
            )
            self._metrics.startup_finished(
                host_id=route.host_id,
                mode=startup_mode,
                result="success",
                error_type="none",
            )
            startup_metric_finished = True
            return web.json_response({"status": "running"})
        except (ValueError, TypeError, KeyError, binascii.Error) as error:
            # 该端点已经过 HMAC 认证，且校验消息刻意写成字段级契约描述，其中不含
            # 任何提交的密钥明文。回传这份有界描述能让控制面调用方区分契约漂移与
            # Gateway 瞬时故障，同时不暴露请求内容或凭据。
            reason = " ".join(str(error).split())[:256]
            return web.json_response(
                {
                    "code": "invalid_control_request",
                    "reason": reason or "runtime start control is invalid",
                },
                status=400,
            )
        except Exception as error:
            if metric_host_id is not None and not startup_metric_finished:
                if runtime_start_attempted and not runtime_cleanup_attempted:
                    runtime_cleanup_attempted = True
                    try:
                        await self._resolver.ensure_runtime_absent(
                            host_id=route.host_id,
                            host_instance_id=route.host_instance_id,
                            command=RuntimeEnsureAbsentCommand(
                                schema_version=1,
                                request_id=str(uuid.uuid4()),
                                workspace_id=command.spec.workspace_id,
                                lease_id=command.lease.lease_id,
                                maximum_fencing_epoch=command.lease.fencing_epoch,
                                placement_version=command.lease.placement_version,
                                reason="panel_reconcile",
                            ),
                        )
                        runtime_absent_confirmed = True
                        self._metrics.startup_rollback(
                            host_id=metric_host_id,
                            scope="gateway_reconcile",
                            result="success",
                            error_type="none",
                        )
                    except BaseException as cleanup_error:
                        self._metrics.startup_rollback(
                            host_id=metric_host_id,
                            scope="gateway_reconcile",
                            result="error",
                            error_type=self._startup_error_type(
                                cleanup_error,
                                default="upstream",
                            ),
                        )
                        error.add_note(
                            "Runtime absence reconciliation also failed: "
                            f"{type(cleanup_error).__name__}"
                        )
                        try:
                            await self._resolver.quarantine_host_instance(
                                host_id=route.host_id,
                                host_instance_id=route.host_instance_id,
                            )
                        except BaseException as quarantine_error:
                            error.add_note(
                                "Runtime Host quarantine also failed: "
                                f"{type(quarantine_error).__name__}"
                            )
                if panel_observations and not panel_metrics_recorded:
                    self._record_panel_start(
                        metric_host_id,
                        panel_observations,
                        mode="unknown",
                    )
                error_type = self._startup_error_type(
                    error,
                    default=startup_default_error_type,
                )
                self._metrics.observe_startup_phase(
                    host_id=metric_host_id,
                    phase="ready",
                    mode=startup_mode,
                    result="error",
                    error_type=error_type,
                    seconds=self._ready_duration(
                        panel_elapsed_seconds,
                        startup_started,
                    ),
                )
                self._metrics.startup_finished(
                    host_id=metric_host_id,
                    mode=startup_mode,
                    result="error",
                    error_type=error_type,
                )
            detail = " ".join(str(error).split())[:256]
            logger.exception(
                "Workspace Runtime start control failed: %s%s",
                type(error).__name__,
                f": {detail}" if detail else "",
            )
            return web.json_response(
                {
                    "code": (
                        "runtime_start_failed_absent"
                        if runtime_absent_confirmed
                        else "runtime_start_failed_ambiguous"
                    )
                },
                status=503,
            )

    def _parse_panel_start(
        self, value: object
    ) -> tuple[tuple[tuple[str, float], ...], float]:
        """校验并归一化面板回传的可观测性数据。

        要求恰有 placement 与 lease 两个阶段、无缓存条目，且面板总耗时不小于
        各阶段之和。

        Args:
            value: 待校验的 observability 对象。

        Returns:
            阶段耗时元组与面板总耗时秒数组成的元组。

        Raises:
            ValueError: 字段集不符、阶段缺失或重复、耗时越界，或总耗时小于阶段之和。
        """
        if not isinstance(value, Mapping) or set(value) != {
            "startup_phases",
            "cache",
            "panel_elapsed_seconds",
        }:
            raise ValueError("Runtime observability fields are invalid")
        phases = value["startup_phases"]
        panel_elapsed = value["panel_elapsed_seconds"]
        if (
            value["cache"] != []
            or not isinstance(phases, list)
            or len(phases) != 2
            or isinstance(panel_elapsed, bool)
            or not isinstance(panel_elapsed, (int, float))
            or not math.isfinite(float(panel_elapsed))
            or not 0 <= panel_elapsed <= 3600
        ):
            raise ValueError("Runtime panel observability is invalid")
        seen: set[str] = set()
        normalized: list[tuple[str, float]] = []
        for item in phases:
            duration = item.get("duration_seconds") if isinstance(item, Mapping) else None
            if (
                not isinstance(item, Mapping)
                or set(item) != {"phase", "duration_seconds"}
                or item["phase"] not in {"placement", "lease"}
                or item["phase"] in seen
                or isinstance(duration, bool)
                or not isinstance(duration, (int, float))
                or not math.isfinite(float(duration))
                or not 0 <= duration <= 3600
            ):
                raise ValueError("Runtime panel startup observation is invalid")
            seen.add(item["phase"])
            normalized.append((item["phase"], float(duration)))
        if seen != {"placement", "lease"}:
            raise ValueError("Runtime panel startup phases are incomplete")
        phase_total = sum(duration for _, duration in normalized)
        if float(panel_elapsed) < phase_total:
            raise ValueError("Runtime panel elapsed duration is incomplete")
        return tuple(normalized), float(panel_elapsed)

    def _record_panel_start(
        self,
        host_id: str,
        observations: tuple[tuple[str, float], ...],
        *,
        mode: str,
    ) -> None:
        """把面板回传的各阶段耗时逐条写入启动阶段指标。

        Args:
            host_id: 宿主 ID。
            observations: 阶段名与耗时秒数组成的元组。
            mode: 启动模式标签。
        """
        for phase, duration in observations:
            self._metrics.observe_startup_phase(
                host_id=host_id,
                phase=phase,
                mode=mode,
                result="success",
                error_type="none",
                seconds=duration,
            )

    def _ready_duration(
        self,
        panel_elapsed_seconds: float,
        gateway_started_at: float,
    ) -> float:
        """用面板耗时加上 Gateway 侧已耗时，算出到就绪的总时长。

        Args:
            panel_elapsed_seconds: 面板侧上报的耗时秒数。
            gateway_started_at: Gateway 侧开始时刻的单调时钟读数。

        Returns:
            非负的总耗时秒数。
        """
        return panel_elapsed_seconds + max(
            0.0,
            float(self._monotonic()) - gateway_started_at,
        )

    @staticmethod
    def _startup_error_type(
        error: BaseException,
        *,
        default: str,
    ) -> str:
        """把异常归类为启动指标使用的错误类型标签。

        Args:
            error: 待归类的异常。
            default: 无法归类时使用的默认标签。

        Returns:
            错误类型标签；超时归为 timeout，连接类异常归为 disconnected。
        """
        if isinstance(error, asyncio.TimeoutError):
            return "timeout"
        if isinstance(error, (ConnectionError, asyncio.IncompleteReadError)):
            return "disconnected"
        return default

    async def stop(self, request: web.Request) -> web.Response:
        """停止运行时：核对指令与路由绑定，先停运行时再吊销路由。

        Args:
            request: 已认证的停止请求。

        Returns:
            成功返回 stopped 与是否存在未保存数据风险；保存被阻止返回 409；
            请求非法返回 400；下游失败返回 503。
        """
        body = await self._authenticated_body(request)
        try:
            payload = self._json(body, fields={"command", "route"})
            command = parse_runtime_stop_command(payload["command"])
            revoke = parse_route_revoke_command(payload["route"])
            if (
                command.workspace_id != revoke.workspace_id
                or command.lease_id != revoke.lease_id
                or command.fencing_epoch != revoke.fencing_epoch
                or command.placement_version != revoke.placement_version
            ):
                raise ValueError("runtime stop and route binding differ")
            route = await asyncio.to_thread(
                self._routes.current_route,
                command.workspace_id,
            )
            route_already_revoked = route is None
            if route_already_revoked:
                revoked = await asyncio.to_thread(
                    self._routes.revoke,
                    payload["route"],
                    now=int(self._clock()),
                )
                route = revoked.route
            elif (
                route.lease_id != revoke.lease_id
                or route.fencing_epoch != revoke.fencing_epoch
                or route.placement_version != revoke.placement_version
                or route.route_version != revoke.route_version
            ):
                raise ValueError("runtime stop and active route binding differ")
            forced_with_unsaved_risk = await self._resolver.stop_runtime(
                host_id=route.host_id,
                host_instance_id=route.host_instance_id,
                command=command,
            )
            if not isinstance(forced_with_unsaved_risk, bool):
                raise TypeError("runtime stop risk status is invalid")
            if not route_already_revoked:
                await asyncio.to_thread(
                    self._routes.revoke,
                    payload["route"],
                    now=int(self._clock()),
                )
            return web.json_response({
                "status": "stopped",
                "forced_with_unsaved_risk": forced_with_unsaved_risk,
            })
        except RuntimeStopSaveBlocked:
            return web.json_response(
                {"code": "runtime_stop_save_blocked"}, status=409
            )
        except (ValueError, TypeError, KeyError):
            return web.json_response({"code": "invalid_control_request"}, status=400)
        except Exception:
            logger.exception("Workspace Runtime stop control failed")
            return web.json_response({"code": "runtime_stop_failed"}, status=503)

    async def stop_notice(self, request: web.Request) -> web.Response:
        """处理停止预警请求，把倒计时通知经隧道转发给 Agent。

        best-effort 语义：Agent 不可达或未回 ack 时返回 notified=false，
        不阻塞后续 reconcile。

        Args:
            request: 已认证的停止预警请求。

        Returns:
            成功返回 notified 与工作区绑定信息；请求非法返回 400；
            下游失败返回 503。
        """
        body = await self._authenticated_body(request)
        try:
            payload = self._json(
                body, fields={"host_id", "host_instance_id", "command"}
            )
            host_id = self._uuid(payload["host_id"], "host_id")
            host_instance_id = self._uuid(
                payload["host_instance_id"],
                "host_instance_id",
            )
            command = parse_runtime_stop_notice_command(
                payload["command"]
            )
            route = await asyncio.to_thread(
                self._routes.current_route,
                command.workspace_id,
            )
            if route is None:
                raise ValueError("runtime stop notice route is unavailable")
            if (
                route.host_id != host_id
                or route.host_instance_id != host_instance_id
                or route.lease_id != command.lease_id
                or route.fencing_epoch != command.fencing_epoch
                or route.placement_version != command.placement_version
            ):
                raise ValueError("runtime stop notice route binding differs")
            notified = await self._resolver.notify_stop_imminent(
                host_id=host_id,
                host_instance_id=host_instance_id,
                command=command,
            )
            if not isinstance(notified, bool):
                raise TypeError("runtime stop notice result is invalid")
            return web.json_response({
                "status": "notified",
                "notified": notified,
                "workspace_id": command.workspace_id,
                "lease_id": command.lease_id,
                "fencing_epoch": command.fencing_epoch,
                "placement_version": command.placement_version,
            })
        except (ValueError, TypeError, KeyError):
            return web.json_response(
                {"code": "invalid_stop_notice_request"}, status=400
            )
        except Exception:
            logger.exception("Workspace Runtime stop notice control failed")
            return web.json_response(
                {"code": "runtime_stop_notice_failed"}, status=503
            )

    async def renew(self, request: web.Request) -> web.Response:
        """续期运行时租约：校验到期时间推进合理且与当前路由绑定一致。

        Args:
            request: 已认证的续期请求。

        Returns:
            成功返回 renewed；请求非法或绑定过期返回 400；下游失败返回 503。
        """
        body = await self._authenticated_body(request)
        try:
            payload = self._json(
                body,
                fields={
                    "resource_id",
                    "lease_id",
                    "fencing_epoch",
                    "placement_version",
                    "previous_expires_at",
                    "expires_at",
                },
            )
            workspace_id = self._uuid(payload["resource_id"], "resource_id")
            lease_id = self._uuid(payload["lease_id"], "lease_id")
            fencing_epoch = self._positive_integer(
                payload["fencing_epoch"], "fencing_epoch"
            )
            placement_version = self._positive_integer(
                payload["placement_version"], "placement_version"
            )
            previous_expires_at = self._positive_integer(
                payload["previous_expires_at"], "previous_expires_at"
            )
            expires_at = self._positive_integer(payload["expires_at"], "expires_at")
            now = int(self._clock())
            if (
                previous_expires_at <= now
                or expires_at <= previous_expires_at
                or expires_at - previous_expires_at > 600
                or expires_at > now + 3600
            ):
                raise ValueError("runtime renewal expiry is invalid")
            route = await asyncio.to_thread(
                self._routes.current_route,
                workspace_id,
            )
            if route is None or (
                route.lease_id != lease_id
                or route.fencing_epoch != fencing_epoch
                or route.placement_version != placement_version
            ):
                raise ValueError("runtime renewal binding is stale")
            binding = LeaseRenewalBinding(
                workspace_id=workspace_id,
                host_id=route.host_id,
                lease_id=lease_id,
                fencing_epoch=fencing_epoch,
                placement_version=placement_version,
                expires_at=float(previous_expires_at),
            )
            await self._resolver.renew_runtime(
                host_id=route.host_id,
                host_instance_id=route.host_instance_id,
                binding=binding,
                expires_at=float(expires_at),
            )
            return web.json_response({"status": "renewed"})
        except (ValueError, TypeError, KeyError):
            return web.json_response({"code": "invalid_control_request"}, status=400)
        except Exception:
            return web.json_response({"code": "runtime_renew_failed"}, status=503)

    async def create_recovery_point(self, request: web.Request) -> web.Response:
        """创建卷恢复点。

        Args:
            request: 已认证的卷操作请求。

        Returns:
            卷操作结果响应。
        """
        return await self._volume_operation(request, "recovery.create")

    async def trust_host(self, request: web.Request) -> web.Response:
        """信任或更新一条运行时宿主证书记录。

        Args:
            request: 已认证的信任请求。

        Returns:
            成功返回 trusted 与宿主标识；请求非法返回 400；
            存储不可用或写入失败返回 503。
        """
        body = await self._authenticated_body(request)
        try:
            if self._trusted_hosts is None:
                raise RuntimeError("trusted Host store is unavailable")
            payload = self._json(
                body,
                fields={
                    "schema_version",
                    "host_id",
                    "host_instance_id",
                    "certificate_fingerprint_sha256",
                    "certificate_serial",
                    "status",
                },
            )
            if payload["schema_version"] != 1:
                raise ValueError("trusted Host schema is invalid")
            host = TrustedRuntimeHost(
                host_id=payload["host_id"],
                host_instance_id=payload["host_instance_id"],
                certificate_fingerprint_sha256=payload[
                    "certificate_fingerprint_sha256"
                ],
                certificate_serial=payload["certificate_serial"],
                status=payload["status"],
            )
            await asyncio.to_thread(
                self._trusted_hosts.trust,
                host,
                now=int(self._clock()),
            )
            return web.json_response(
                {
                    "status": "trusted",
                    "host_id": host.host_id,
                    "host_instance_id": host.host_instance_id,
                }
            )
        except (ValueError, TypeError, KeyError):
            return web.json_response({"code": "invalid_control_request"}, status=400)
        except Exception:
            return web.json_response({"code": "host_trust_failed"}, status=503)

    async def revoke_host_certificate(self, request: web.Request) -> web.Response:
        """吊销宿主证书信任，并立即隔离该宿主实例。

        Args:
            request: 已认证的吊销请求。

        Returns:
            成功返回 revoked 与宿主标识；请求非法返回 400；
            存储不可用或下游失败返回 503。
        """
        body = await self._authenticated_body(request)
        try:
            if self._trusted_hosts is None:
                raise RuntimeError("trusted Host store is unavailable")
            payload = self._json(
                body,
                fields={
                    "schema_version",
                    "host_id",
                    "host_instance_id",
                    "certificate_fingerprint_sha256",
                    "certificate_serial",
                },
            )
            if payload["schema_version"] != 1:
                raise ValueError("trusted Host schema is invalid")
            await asyncio.to_thread(
                self._trusted_hosts.revoke,
                host_id=payload["host_id"],
                host_instance_id=payload["host_instance_id"],
                certificate_fingerprint_sha256=payload[
                    "certificate_fingerprint_sha256"
                ],
                certificate_serial=payload["certificate_serial"],
                now=int(self._clock()),
            )
            await self._resolver.quarantine_host_instance(
                host_id=payload["host_id"],
                host_instance_id=payload["host_instance_id"],
            )
            return web.json_response(
                {
                    "status": "revoked",
                    "host_id": payload["host_id"],
                    "host_instance_id": payload["host_instance_id"],
                }
            )
        except (ValueError, TypeError, KeyError):
            return web.json_response({"code": "invalid_control_request"}, status=400)
        except Exception:
            return web.json_response({"code": "host_revoke_failed"}, status=503)

    async def quarantine_host(self, request: web.Request) -> web.Response:
        """隔离宿主实例：吊销其活跃路由并通知上游停止派发。

        同一 request_id 重复提交要求身份与原因一致。

        Args:
            request: 已认证的隔离请求。

        Returns:
            成功返回 quarantined 与被吊销的路由数；请求非法返回 400；
            下游失败返回 503。
        """
        body = await self._authenticated_body(request)
        try:
            payload = self._json(
                body,
                fields={
                    "schema_version",
                    "request_id",
                    "host_id",
                    "host_instance_id",
                    "reason",
                },
            )
            if payload["schema_version"] != 1:
                raise ValueError("Host quarantine schema is invalid")
            request_id = self._uuid(payload["request_id"], "request_id")
            host_id = self._uuid(payload["host_id"], "host_id")
            host_instance_id = self._uuid(
                payload["host_instance_id"],
                "host_instance_id",
            )
            if payload["reason"] not in {"admin_forced", "security_update"}:
                raise ValueError("Host quarantine reason is invalid")
            revoked = await asyncio.to_thread(
                self._routes.quarantine_host_instance,
                host_id=host_id,
                host_instance_id=host_instance_id,
                reason=payload["reason"],
                request_id=request_id,
                now=int(self._clock()),
            )
            await self._resolver.quarantine_host_instance(
                host_id=host_id,
                host_instance_id=host_instance_id,
            )
            return web.json_response({
                "status": "quarantined",
                "host_id": host_id,
                "host_instance_id": host_instance_id,
                "revoked_route_count": len(revoked),
            })
        except (ValueError, TypeError, KeyError):
            return web.json_response(
                {"code": "invalid_host_quarantine_request"},
                status=400,
            )
        except Exception:
            return web.json_response(
                {"code": "host_quarantine_failed"},
                status=503,
            )

    async def ensure_runtime_absent(
        self,
        request: web.Request,
    ) -> web.Response:
        """确认运行时在指定宿主上缺席，必要时同步吊销活跃路由。

        Args:
            request: 已认证的对账请求。

        Returns:
            缺席确认成功返回 absent 与工作区绑定信息；请求或响应不符返回 400；
            下游失败返回 503。
        """
        body = await self._authenticated_body(request)
        try:
            payload = self._json(
                body,
                fields={"host_id", "host_instance_id", "command"},
            )
            host_id = self._uuid(payload["host_id"], "host_id")
            host_instance_id = self._uuid(
                payload["host_instance_id"],
                "host_instance_id",
            )
            command = parse_runtime_ensure_absent_command(
                payload["command"]
            )
            route = await asyncio.to_thread(
                self._routes.current_route,
                command.workspace_id,
            )
            if route is not None and (
                route.host_id != host_id
                or route.host_instance_id != host_instance_id
                or route.lease_id != command.lease_id
                or route.fencing_epoch != command.maximum_fencing_epoch
                or route.placement_version != command.placement_version
            ):
                raise ValueError("Runtime absence route binding differs")
            result = await self._resolver.ensure_runtime_absent(
                host_id=host_id,
                host_instance_id=host_instance_id,
                command=command,
            )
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
                raise ValueError("Runtime absence response differs")
            if route is not None:
                await asyncio.to_thread(
                    self._routes.revoke,
                    {
                        "schema_version": 1,
                        "resource_id": route.workspace_id,
                        "lease_id": route.lease_id,
                        "fencing_epoch": route.fencing_epoch,
                        "placement_version": route.placement_version,
                        "route_version": route.route_version,
                        # 面板的对账原因对浏览器生命周期端点有实际语义：过期的租约
                        # 可以被重新签发，不能被呈现成用户显式停止。
                        "reason": command.reason,
                        "idempotency_key": (
                            f"absence:{command.request_id}:{route.route_version}"
                        ),
                    },
                    now=int(self._clock()),
                )
            return web.json_response(
                {
                    "status": "absent",
                    "resource_id": command.workspace_id,
                    "maximum_fencing_epoch": command.maximum_fencing_epoch,
                    "absent": True,
                }
            )
        except (ValueError, TypeError, KeyError):
            return web.json_response(
                {"code": "invalid_runtime_absence_request"},
                status=400,
            )
        except Exception:
            return web.json_response(
                {"code": "runtime_absence_failed"},
                status=503,
            )

    async def migrate_volume(self, request: web.Request) -> web.Response:
        """迁移工作区卷到新的存储后端。

        Args:
            request: 已认证的卷操作请求。

        Returns:
            卷操作结果响应。
        """
        return await self._volume_operation(request, "migrate")

    async def restore_recovery_point(self, request: web.Request) -> web.Response:
        """从恢复点还原工作区卷。

        Args:
            request: 已认证的卷操作请求。

        Returns:
            卷操作结果响应。
        """
        return await self._volume_operation(request, "recovery.restore")

    async def delete_recovery_point(self, request: web.Request) -> web.Response:
        """删除指定的卷恢复点。

        Args:
            request: 已认证的卷操作请求。

        Returns:
            卷操作结果响应。
        """
        return await self._volume_operation(request, "recovery.delete")

    async def delete_volume(self, request: web.Request) -> web.Response:
        """删除工作区卷。

        Args:
            request: 已认证的卷操作请求。

        Returns:
            卷操作结果响应。
        """
        return await self._volume_operation(request, "delete")

    async def _volume_operation(
        self,
        request: web.Request,
        operation: str,
    ) -> web.Response:
        """执行卷操作的公共流程：校验绑定、下发指令、核对响应字段并转换身份域。

        Agent 侧结果使用插件域身份 workspace_id（及 workspace-* 引用前缀），返回
        Panel 前必须在宿主边界统一转成 resource_id，否则 Panel 的 gateway_client
        按宿主域字段名校验会拒绝整个响应，使删除等卷操作终态失败。

        Args:
            request: 已认证的卷操作请求。
            operation: 卷操作名，决定期望的响应字段集与状态标签。

        Returns:
            成功返回对应状态与转换后的结果；请求或响应不符返回 400；
            下游失败返回 503。
        """
        body = await self._authenticated_body(request)
        try:
            payload = self._json(
                body,
                fields={
                    "host_id",
                    "host_instance_id",
                    "placement_version",
                    "command",
                },
            )
            host_id = self._uuid(payload["host_id"], "host_id")
            host_instance_id = self._uuid(
                payload["host_instance_id"],
                "host_instance_id",
            )
            placement_version = self._positive_integer(
                payload["placement_version"],
                "placement_version",
            )
            command = parse_runtime_volume_command(
                payload["command"],
                operation=operation,
            )
            if command.placement_version != placement_version:
                raise ValueError("volume command Placement differs")
            result = await self._resolver.volume_operation(
                host_id=host_id,
                host_instance_id=host_instance_id,
                operation=operation,
                command=command,
            )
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
                raise ValueError("volume operation response differs")
            if operation not in {"recovery.create", "delete"} and result["recovery_ref"] != command.recovery_ref:
                raise ValueError("volume recovery response differs")
            status = {
                "recovery.create": "recovery_ready",
                "migrate": "migration_ready",
                "recovery.restore": "restored",
                "recovery.delete": "recovery_deleted",
                "delete": "volume_deleted",
            }[operation]
            # Agent 侧结果沿用插件域身份 workspace_id（及 workspace-* 引用前缀）。
            # 返回 Panel 前必须在宿主边界统一转为 resource_id，否则 Panel 的
            # gateway_client 按宿主域字段名校验会拒绝整个响应，使删除等卷操作
            # 终态失败（两侧单测各自 mock 对端，无法发现该跨层命名契约缺口）。
            panel_result = to_host_runtime_identity(result)
            return web.json_response({"status": status, **dict(panel_result)})
        except (ValueError, TypeError, KeyError):
            return web.json_response(
                {"code": "invalid_volume_control_request"},
                status=400,
            )
        except Exception:
            return web.json_response(
                {"code": "runtime_volume_operation_failed"},
                status=503,
            )

    async def _authenticated_body(self, request: web.Request) -> bytes:
        """读取请求体、校验体积并完成签名认证。

        Args:
            request: 待认证的请求。

        Returns:
            已认证的请求体字节。

        Raises:
            web.HTTPConflict: nonce 重放，返回 409 与 management_replay。
            web.HTTPUnauthorized: 认证失败或请求体为空、超限，返回 401。
        """
        try:
            body = await request.read()
            if not body or len(body) > 96 * 1024:
                raise ManagementAuthenticationError("management body is invalid")
            await self._auth.authenticate(request, body)
            return body
        except ManagementReplayError:
            raise web.HTTPConflict(text='{"code":"management_replay"}', content_type="application/json")
        except ManagementAuthenticationError:
            raise web.HTTPUnauthorized(text='{"code":"management_unauthorized"}', content_type="application/json")

    @staticmethod
    def _json(body: bytes, *, fields: set[str]) -> dict[str, object]:
        """解析 JSON 请求体并要求字段集与白名单精确一致。

        Args:
            body: 请求体字节。
            fields: 允许的字段集合。

        Returns:
            解析出的字典。

        Raises:
            ValueError: 顶层不是对象或字段集不匹配。
        """
        value = json.loads(body)
        if not isinstance(value, dict) or set(value) != fields:
            raise ValueError("management payload fields are invalid")
        return value

    @staticmethod
    def _assert_start_binding(command, route) -> None:
        """断言启动指令的租约与 spec 摘要和路由发布指令逐项一致。

        Args:
            command: 运行时启动指令。
            route: 路由发布指令。

        Raises:
            ValueError: 任一绑定字段不一致。
        """
        lease = command.lease
        if (
            route.workspace_id != command.spec.workspace_id
            or route.host_id != lease.host_id
            or route.lease_id != lease.lease_id
            or route.fencing_epoch != lease.fencing_epoch
            or route.placement_id != lease.placement_id
            or route.placement_version != lease.placement_version
            or route.spec_sha256 != command.spec_sha256
        ):
            raise ValueError("runtime start and route binding differ")

    @staticmethod
    def _decode_secrets(command, value: object) -> dict[str, bytes]:
        """解码 base64 密钥映射，要求与 spec 声明的引用集合一致且总量受限。

        Args:
            command: 运行时启动指令，提供 spec 声明的密钥引用。
            value: 引用到 base64 字符串的映射。

        Returns:
            引用到明文字节的映射。

        Raises:
            ValueError: 映射不是对象、引用集合不一致、编码非法、单项为空或超过
                16 KiB，或总量超过 32 KiB。
        """
        if not isinstance(value, dict):
            raise ValueError("secret values must be an object")
        refs = tuple(item.secret_ref for item in command.spec.secret_files)
        if set(value) != set(refs):
            raise ValueError("secret values differ from Runtime spec")
        result = {}
        total = 0
        for ref in refs:
            encoded = value.get(ref)
            if not isinstance(encoded, str):
                raise ValueError("secret value encoding is invalid")
            raw = base64.b64decode(encoded, validate=True)
            if not raw or len(raw) > 16 * 1024:
                raise ValueError("secret value size is invalid")
            total += len(raw)
            if total > 32 * 1024:
                raise ValueError("secret values exceed total size")
            result[ref] = raw
        return result

    @staticmethod
    def _uuid(value: object, field: str) -> str:
        """校验取值是规范写法的 UUID 字符串。

        Args:
            value: 待校验取值。
            field: 用于错误消息的字段名。

        Returns:
            归一化后的 UUID 字符串。

        Raises:
            ValueError: 取值不是字符串、无法解析或书写不规范。
        """
        if not isinstance(value, str):
            raise ValueError(f"{field} must be a UUID")
        try:
            normalized = str(uuid.UUID(value))
        except (AttributeError, TypeError, ValueError) as error:
            raise ValueError(f"{field} must be a UUID") from error
        if normalized != value:
            raise ValueError(f"{field} must be canonical")
        return normalized

    @staticmethod
    def _positive_integer(value: object, field: str) -> int:
        """校验取值是不小于 1 的整数，显式排除 bool。

        Args:
            value: 待校验取值。
            field: 用于错误消息的字段名。

        Returns:
            原样返回的整数。

        Raises:
            ValueError: 取值是 bool、类型不符或小于 1。
        """
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{field} must be a positive integer")
        return value


__all__ = ["GatewayManagementApi", "GatewayManagementAuthenticator"]
