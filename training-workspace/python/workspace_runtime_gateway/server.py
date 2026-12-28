"""Gateway 控制面端点：mTLS 双向认证、挑战应答握手与反向隧道路由绑定。

端点强制要求客户端证书，用证书指纹与序列号定位受信宿主，再签发一次性挑战完成
认证；认证通过后解析宿主上报的路由绑定并与本地对账，建立多路复用隧道连接。
所有会话状态操作都下放到有界线程池，避免阻塞事件循环。
"""
from __future__ import annotations

import asyncio
import functools
import logging
import ssl
import time
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable, Mapping

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization

from .control import (
    ControlHandshakeStore,
    RuntimePeerCertificateVerifier,
    TrustedRuntimeHost,
    parse_control_hello,
    read_control_wire_message,
    write_control_wire_message,
)
from .tunnel import RuntimeRouteBinding
from .metrics import GatewayMetrics
from .upstreams import GatewayHostTunnelConnection, GatewayTunnelUpstreamResolver


logger = logging.getLogger(__name__)


class GatewayControlProtocolError(ValueError):
    """控制面协议报文不合规。"""

    pass


# 宿主上报路由绑定条目允许的字段集合，字段集必须精确匹配。
_REGISTRATION_FIELDS = frozenset(
    {
        "workspace_id",
        "host_id",
        "host_instance_id",
        "lease_id",
        "fencing_epoch",
        "placement_version",
        "container_port",
        "transport",
    }
)


class GatewayControlEndpoint:
    """控制面 TLS 服务端：握手认证、会话登记与隧道连接生命周期管理。"""

    def __init__(
        self,
        *,
        ssl_context: ssl.SSLContext,
        certificate_verifier: RuntimePeerCertificateVerifier,
        handshake_store: ControlHandshakeStore,
        trusted_host_resolver: Callable[[str, str], TrustedRuntimeHost],
        upstream_resolver: GatewayTunnelUpstreamResolver,
        on_host_connected,
        on_host_disconnected,
        runtime_event_handler,
        clock,
        maximum_streams_per_host: int,
        maximum_streams_per_workspace: int,
        maximum_frame_bytes: int,
        maximum_window_bytes: int,
        maximum_pending_bytes_per_stream: int,
        metrics: GatewayMetrics | None = None,
    ) -> None:
        """校验 SSL 上下文并冻结各项并发与体积上限。

        Args:
            ssl_context: 服务端 SSL 上下文，必须启用客户端证书校验。
            certificate_verifier: 节点证书校验器，负责从证书推导宿主身份。
            handshake_store: 挑战签发与会话认证的握手存储。
            trusted_host_resolver: 按证书指纹与序列号解析受信宿主。
            upstream_resolver: 隧道上游解析器，负责连接接入与摘除。
            on_host_connected: 宿主接入回调，接收身份与绑定并返回对账后的绑定。
            on_host_disconnected: 宿主断开回调。
            runtime_event_handler: 运行时事件投递回调。
            clock: 返回当前 Unix 秒的时钟函数。
            maximum_streams_per_host: 单宿主最大流数。
            maximum_streams_per_workspace: 单工作区最大流数。
            maximum_frame_bytes: 单帧最大字节数。
            maximum_window_bytes: 单流窗口最大字节数。
            maximum_pending_bytes_per_stream: 单流待发送字节上限。
            metrics: 指标注册表，缺省新建一个。

        Raises:
            ValueError: SSL 上下文未启用客户端证书校验。
        """
        if ssl_context.verify_mode != ssl.CERT_REQUIRED:
            raise ValueError("Gateway control endpoint requires client certificates")
        self._ssl_context = ssl_context
        self._verifier = certificate_verifier
        self._handshakes = handshake_store
        self._trusted_host_resolver = trusted_host_resolver
        self._resolver = upstream_resolver
        self._on_host_connected = on_host_connected
        self._on_host_disconnected = on_host_disconnected
        self._runtime_event_handler = runtime_event_handler
        self._clock = clock
        self._metrics = metrics or GatewayMetrics()
        self._limits = {
            "maximum_streams_per_host": maximum_streams_per_host,
            "maximum_streams_per_workspace": maximum_streams_per_workspace,
            "maximum_frame_bytes": maximum_frame_bytes,
            "maximum_window_bytes": maximum_window_bytes,
            "maximum_pending_bytes_per_stream": maximum_pending_bytes_per_stream,
        }
        self._server: asyncio.AbstractServer | None = None
        self._connections: set[GatewayHostTunnelConnection] = set()
        self._sessions = {}
        self._session_connections: dict[str, GatewayHostTunnelConnection] = {}
        self._authenticated_connections = 0
        self._state_executor = ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="workspace-control-state"
        )

    @property
    def port(self) -> int:
        """监听端口号。

        Returns:
            实际监听的端口。

        Raises:
            RuntimeError: 端点尚未启动或无监听套接字。
        """
        if self._server is None or not self._server.sockets:
            raise RuntimeError("Gateway control endpoint is not started")
        return self._server.sockets[0].getsockname()[1]

    @property
    def authenticated_connections(self) -> int:
        """当前已认证且存活的隧道连接数。"""
        return self._authenticated_connections

    @property
    def authenticated_sessions(self):
        """当前所有已认证会话对象。"""
        return tuple(self._sessions.values())

    async def request_reauthentication(self, session) -> bool:
        """只关闭凭据已过期那一条隧道，绝不误关已接管的替代会话。

        这是传输层的临时断连，不是路由或租约吊销；重连对账与租约 fencing
        仍然是最终裁决依据。

        Args:
            session: 待刷新凭据的会话对象。

        Returns:
            实际关闭了连接时返回 True；会话已被替代或暂缓刷新时返回 False。
        """
        key = (session.host_id, session.host_instance_id)
        if self._sessions.get(key) is not session:
            return False
        connection = self._session_connections.get(session.session_id)
        if connection is None:
            return False
        # 当前 Agent 支持节点本地运行时恢复；共享或未声明的存储能力会在断连时
        # 对工作负载做 fencing，因此把自动重认证推迟到其活跃绑定排空之后。
        capability = session.capability or {}
        if connection.bindings_snapshot() and capability.get("storage_modes") != ["node_local"]:
            logger.warning("Runtime Host proof refresh deferred for bound non-node-local host=%s", session.host_id)
            return False
        await connection.close()
        return True

    async def start(self, host: str, port: int) -> None:
        """在指定地址启动控制面 TLS 监听。

        Args:
            host: 监听地址。
            port: 监听端口，0 表示由系统分配。

        Raises:
            RuntimeError: 端点已启动。
        """
        if self._server is not None:
            raise RuntimeError("Gateway control endpoint is already started")
        self._server = await asyncio.start_server(
            self._accept,
            host,
            port,
            ssl=self._ssl_context,
            ssl_handshake_timeout=5,
            limit=128 * 1024,
        )

    async def _accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """处理一条入站控制连接：证书校验、挑战认证、绑定对账并进入隧道服务。

        无论成功或失败，都按当前阶段登记连接与隧道指标，并在 finally 中清理
        连接、会话与上游解析器的注册状态。

        Args:
            reader: 连接读取流。
            writer: 连接写入流。
        """
        connection = None
        identity = None
        bindings = ()
        started_at = time.monotonic()
        metric_host_id = "unassigned"
        metric_active = False
        metric_result = "error"
        metric_error_type = "authentication"
        try:
            ssl_object = writer.get_extra_info("ssl_object")
            if ssl_object is None:
                raise GatewayControlProtocolError("TLS is required")
            certificate_der = ssl_object.getpeercert(binary_form=True)
            certificate = x509.load_der_x509_certificate(certificate_der)
            fingerprint = certificate.fingerprint(hashes.SHA256()).hex()
            serial = str(certificate.serial_number)
            trusted = self._trusted_host_resolver(fingerprint, serial)
            identity = self._verifier.verify_agent(
                certificate.public_bytes(serialization.Encoding.PEM), trusted
            )
            metric_host_id = identity.host_id
            challenge = await self._run_state(
                self._handshakes.issue_challenge,
                host_id=identity.host_id,
                host_instance_id=identity.host_instance_id,
                ttl_seconds=60,
            )
            await write_control_wire_message(
                writer,
                {
                    "schema_version": 1,
                    "type": "challenge",
                    "host_id": identity.host_id,
                    "host_instance_id": identity.host_instance_id,
                    "challenge": challenge,
                    "issued_at": int(self._clock()),
                },
            )
            hello = parse_control_hello(await read_control_wire_message(reader))
            session = await self._run_state(
                self._handshakes.authenticate, hello, identity
            )
            metric_error_type = "protocol"
            registration = await read_control_wire_message(reader)
            bindings = self._parse_registration(registration, identity)
            reconciled = await self._on_host_connected(
                identity.host_id,
                identity.host_instance_id,
                bindings,
            )
            if (
                not isinstance(reconciled, tuple)
                or any(
                    not isinstance(item, RuntimeRouteBinding)
                    for item in reconciled
                )
                or any(item not in bindings for item in reconciled)
            ):
                raise GatewayControlProtocolError(
                    "Runtime reconciled bindings are invalid"
                )
            bindings = reconciled
            connection = GatewayHostTunnelConnection(
                reader=reader,
                writer=writer,
                host_id=identity.host_id,
                host_instance_id=identity.host_instance_id,
                runtime_event_handler=self._runtime_event_handler,
                image_preparation_supported=session.image_preparation_v1,
                metrics=self._metrics,
                **self._limits,
            )
            for binding in bindings:
                connection.register_binding(binding)
            await write_control_wire_message(
                writer,
                {
                    "schema_version": 1,
                    "type": "accepted",
                    "host_id": identity.host_id,
                    "host_instance_id": identity.host_instance_id,
                },
            )
            await self._resolver.attach(connection)
            self._connections.add(connection)
            self._sessions[(identity.host_id, identity.host_instance_id)] = session
            self._session_connections[session.session_id] = connection
            self._authenticated_connections += 1
            self._metrics.connection_started(
                host_id=identity.host_id,
                protocol="tunnel",
            )
            if session.reconnected:
                self._metrics.tunnel_reconnected(
                    host_id=identity.host_id,
                    result="accepted",
                )
            metric_active = True
            metric_result = "closed"
            metric_error_type = "disconnected"
            await connection.serve()
        except (
            asyncio.IncompleteReadError,
            ConnectionError,
            ValueError,
            ssl.SSLError,
        ) as error:
            logger.exception(
                "Workspace Runtime control tunnel ended: %s: %s",
                type(error).__name__,
                " ".join(str(error).split())[:256],
            )
            if not metric_active:
                self._metrics.connection_rejected(
                    host_id=metric_host_id,
                    protocol="tunnel",
                    error_type=metric_error_type,
                )
            else:
                metric_result = "error"
        finally:
            if metric_active:
                self._metrics.connection_finished(
                    host_id=metric_host_id,
                    protocol="tunnel",
                    result=metric_result,
                    error_type=metric_error_type,
                    duration_seconds=max(0.0, time.monotonic() - started_at),
                )
                self._metrics.tunnel_disconnected(
                    host_id=metric_host_id,
                    result=metric_result,
                    error_type=metric_error_type,
                )
            if connection is not None:
                self._connections.discard(connection)
                session_key = (connection.host_id, connection.host_instance_id)
                if self._sessions.get(session_key) is session:
                    self._sessions.pop(session_key, None)
                if self._session_connections.get(session.session_id) is connection:
                    self._session_connections.pop(session.session_id, None)
                if metric_active:
                    self._authenticated_connections -= 1
                try:
                    await self._on_host_disconnected(
                        connection.host_id,
                        connection.host_instance_id,
                        connection.bindings_snapshot(),
                    )
                finally:
                    try:
                        await self._resolver.detach(
                            connection.host_id,
                            connection.host_instance_id,
                            expected_connection=connection,
                        )
                    except Exception:
                        await connection.close()
            else:
                writer.close()
                await writer.wait_closed()

    @staticmethod
    def _parse_registration(value: object, identity) -> tuple[RuntimeRouteBinding, ...]:
        """解析并校验宿主上报的路由绑定，要求身份与传输方式逐项一致。

        Args:
            value: 待解析的注册报文。
            identity: 由客户端证书推导出的宿主身份。

        Returns:
            校验通过的路由绑定元组。

        Raises:
            GatewayControlProtocolError: 字段集不符、协议版本或类型不符、身份不一致、
                绑定列表非法或超过 1024 条。
        """
        if not isinstance(value, Mapping) or set(value) != {
            "schema_version",
            "type",
            "host_id",
            "host_instance_id",
            "bindings",
        }:
            raise GatewayControlProtocolError("Runtime registration fields are invalid")
        if value["schema_version"] != 1 or value["type"] != "register_bindings":
            raise GatewayControlProtocolError("Runtime registration protocol is invalid")
        if (
            value["host_id"] != identity.host_id
            or value["host_instance_id"] != identity.host_instance_id
        ):
            raise GatewayControlProtocolError("Runtime registration identity differs")
        entries = value["bindings"]
        if not isinstance(entries, list) or len(entries) > 1024:
            raise GatewayControlProtocolError("Runtime binding list is invalid")
        parsed = []
        for entry in entries:
            if not isinstance(entry, Mapping) or set(entry) != _REGISTRATION_FIELDS:
                raise GatewayControlProtocolError("Runtime binding fields are invalid")
            binding = RuntimeRouteBinding(**entry)
            if (
                binding.host_id != identity.host_id
                or binding.host_instance_id != identity.host_instance_id
                or binding.transport != "reverse_tunnel"
            ):
                raise GatewayControlProtocolError("Runtime binding identity differs")
            parsed.append(binding)
        return tuple(parsed)

    async def _run_state(self, method, *args, **kwargs):
        """把阻塞的会话状态操作下放到有界线程池执行。

        Args:
            method: 待执行的同步方法。
            *args: 位置参数。
            **kwargs: 关键字参数。

        Returns:
            方法的返回值。
        """
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._state_executor,
            functools.partial(method, *args, **kwargs),
        )

    async def close(self) -> None:
        """停止监听、关闭全部隧道连接并回收状态线程池。"""
        server = self._server
        self._server = None
        if server is not None:
            server.close()
            await server.wait_closed()
        connections = tuple(self._connections)
        self._connections.clear()
        await asyncio.gather(
            *(connection.close() for connection in connections),
            return_exceptions=True,
        )
        await asyncio.to_thread(
            self._state_executor.shutdown,
            wait=True,
            cancel_futures=True,
        )
