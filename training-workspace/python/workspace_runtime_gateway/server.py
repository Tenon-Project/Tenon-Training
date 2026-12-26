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
    pass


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
        if self._server is None or not self._server.sockets:
            raise RuntimeError("Gateway control endpoint is not started")
        return self._server.sockets[0].getsockname()[1]

    @property
    def authenticated_connections(self) -> int:
        return self._authenticated_connections

    @property
    def authenticated_sessions(self):
        return tuple(self._sessions.values())

    async def request_reauthentication(self, session) -> bool:
        """Close only the exact stale-proof tunnel, never a replacement session.

        This is a transient transport disconnect, not route/lease revocation.
        Existing reconnect reconciliation and lease fencing remain authoritative.
        """
        key = (session.host_id, session.host_instance_id)
        if self._sessions.get(key) is not session:
            return False
        connection = self._session_connections.get(session.session_id)
        if connection is None:
            return False
        # The current Agent supports node-local runtime recovery. A shared or
        # unspecified storage capability can fence workloads on disconnect;
        # defer automatic re-auth until its active bindings are drained.
        capability = session.capability or {}
        if connection.bindings_snapshot() and capability.get("storage_modes") != ["node_local"]:
            logger.warning("Runtime Host proof refresh deferred for bound non-node-local host=%s", session.host_id)
            return False
        await connection.close()
        return True

    async def start(self, host: str, port: int) -> None:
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
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._state_executor,
            functools.partial(method, *args, **kwargs),
        )

    async def close(self) -> None:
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
