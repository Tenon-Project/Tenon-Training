from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import os
import signal
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from aiohttp import web
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PublicKey

from .app import GATEWAY_METRICS_KEY, create_gateway_app
from .control import (
    ControlHandshakeStore,
    RuntimePeerCertificateVerifier,
    RuntimeTrustedHostStore,
    TrustedRuntimeHost,
    create_gateway_server_ssl_context,
)
from .limits import GatewayLimitPolicy, PlaneLimitPolicy
from .panel_events import PanelRuntimeEventClient, PanelRuntimeEventRejected
from .public_endpoint import WorkspacePublicEndpoint
from .routes import GatewayRouteRegistry
from .security import GatewayTicketVerifier
from .server import GatewayControlEndpoint
from .upstreams import GatewayTunnelUpstreamResolver


@dataclass(frozen=True)
class GatewayConfig:
    database: Path
    listen_host: str
    listen_port: int
    control_host: str
    control_port: int
    panel_origin: str
    workspace_origin: str
    workspace_url_style: str
    workspace_base_path: str
    panel_workspace_path: str
    session_ttl_seconds: int
    ca_file: Path
    certificate_file: Path
    private_key_file: Path
    public_keys_file: Path
    trusted_hosts_file: Path
    management_secret_file: Path
    panel_runtime_event_url: str


def _integer_env(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name, str(default))
    try:
        value = int(raw)
    except ValueError as error:
        raise ValueError(f"{name} must be an integer") from error
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} is outside the allowed range")
    return value


def _path_env(name: str, default: str, *, must_exist: bool) -> Path:
    path = Path(os.environ.get(name, default))
    if not path.is_absolute():
        raise ValueError(f"{name} must be an absolute path")
    if must_exist and (not path.is_file() or path.is_symlink()):
        raise ValueError(f"{name} must reference a regular file")
    return path


def load_config() -> GatewayConfig:
    return GatewayConfig(
        database=_path_env(
            "WORKSPACE_GATEWAY_DATABASE",
            "/var/lib/workspace-gateway/gateway.sqlite3",
            must_exist=False,
        ),
        listen_host=os.environ.get("WORKSPACE_GATEWAY_LISTEN_HOST", "0.0.0.0"),
        listen_port=_integer_env(
            "WORKSPACE_GATEWAY_LISTEN_PORT", 8080, minimum=1, maximum=65535
        ),
        control_host=os.environ.get("WORKSPACE_GATEWAY_CONTROL_HOST", "0.0.0.0"),
        control_port=_integer_env(
            "WORKSPACE_GATEWAY_CONTROL_PORT", 8443, minimum=1, maximum=65535
        ),
        panel_origin=os.environ.get(
            "WORKSPACE_GATEWAY_PANEL_ORIGIN", "https://panel.example.com"
        ),
        workspace_origin=os.environ.get(
            "WORKSPACE_GATEWAY_WORKSPACE_ORIGIN", "https://workspaces.example.com"
        ),
        workspace_url_style=os.environ.get(
            "WORKSPACE_GATEWAY_WORKSPACE_URL_STYLE", "subdomain"
        ),
        workspace_base_path=os.environ.get(
            "WORKSPACE_GATEWAY_WORKSPACE_BASE_PATH", "/panel/plugins/training"
        ),
        panel_workspace_path=os.environ.get(
            "WORKSPACE_GATEWAY_PANEL_WORKSPACE_PATH",
            "/plugins/training-workspace",
        ),
        session_ttl_seconds=_integer_env(
            "WORKSPACE_GATEWAY_SESSION_TTL_SECONDS",
            # A Workspace defaults to a 12-hour maximum runtime.  The
            # lifecycle-only session must cover that interval so a user who
            # stops a long-running Workspace still receives the terminal page.
            43_200,
            minimum=60,
            maximum=86400,
        ),
        ca_file=_path_env(
            "WORKSPACE_RUNTIME_CA_FILE",
            "/run/secrets/workspace_runtime_ca",
            must_exist=True,
        ),
        certificate_file=_path_env(
            "WORKSPACE_GATEWAY_CERTIFICATE_FILE",
            "/run/secrets/workspace_gateway_certificate",
            must_exist=True,
        ),
        private_key_file=_path_env(
            "WORKSPACE_GATEWAY_PRIVATE_KEY_FILE",
            "/run/secrets/workspace_gateway_private_key",
            must_exist=True,
        ),
        public_keys_file=_path_env(
            "WORKSPACE_TICKET_PUBLIC_KEYS_FILE",
            "/run/secrets/workspace_ticket_public_keys",
            must_exist=True,
        ),
        trusted_hosts_file=_path_env(
            "WORKSPACE_TRUSTED_HOSTS_FILE",
            "/run/secrets/workspace_trusted_hosts",
            must_exist=True,
        ),
        management_secret_file=_path_env(
            "WORKSPACE_GATEWAY_MANAGEMENT_SECRET_FILE",
            "/run/secrets/workspace_control_hmac",
            must_exist=True,
        ),
        panel_runtime_event_url=os.environ.get(
            "WORKSPACE_PANEL_RUNTIME_EVENT_URL",
            "http://django_app:8000/_internal/runtime/events",
        ),
    )


def load_management_secret(path: Path) -> bytes:
    if path.stat().st_size > 512:
        raise ValueError("Gateway management secret exceeds the hard size limit")
    value = path.read_bytes().strip()
    if not 32 <= len(value) <= 256 or any(byte <= 32 or byte == 127 for byte in value):
        raise ValueError("Gateway management secret is invalid")
    return value


def _json_file(path: Path) -> dict[str, object]:
    if path.stat().st_size > 1024 * 1024:
        raise ValueError(f"{path.name} exceeds the hard size limit")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must contain an object")
    return value


def load_public_keys(path: Path) -> dict[str, MLDSA87PublicKey]:
    value = _json_file(path)
    if set(value) != {"schema_version", "keys"} or value["schema_version"] != 1:
        raise ValueError("ticket public key document is invalid")
    entries = value["keys"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= 8:
        raise ValueError("ticket public key list is invalid")
    result: dict[str, MLDSA87PublicKey] = {}
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"key_id", "public_key_base64"}:
            raise ValueError("ticket public key entry is invalid")
        key_id = entry["key_id"]
        encoded = entry["public_key_base64"]
        if not isinstance(key_id, str) or not isinstance(encoded, str) or key_id in result:
            raise ValueError("ticket public key entry is invalid")
        try:
            raw = base64.b64decode(encoded, validate=True)
            result[key_id] = MLDSA87PublicKey.from_public_bytes(raw)
        except (ValueError, TypeError) as error:
            raise ValueError("ticket public key encoding is invalid") from error
    return result


def load_trusted_hosts(path: Path) -> dict[tuple[str, str], TrustedRuntimeHost]:
    value = _json_file(path)
    if set(value) != {"schema_version", "hosts"} or value["schema_version"] != 1:
        raise ValueError("trusted Host document is invalid")
    entries = value["hosts"]
    if not isinstance(entries, list) or len(entries) > 4096:
        raise ValueError("trusted Host list is invalid")
    result: dict[tuple[str, str], TrustedRuntimeHost] = {}
    fields = {
        "host_id",
        "host_instance_id",
        "certificate_fingerprint_sha256",
        "certificate_serial",
        "status",
    }
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != fields:
            raise ValueError("trusted Host entry is invalid")
        host = TrustedRuntimeHost(**entry)
        key = (host.certificate_fingerprint_sha256, host.certificate_serial)
        if key in result:
            raise ValueError("trusted Host certificate is duplicated")
        result[key] = host
    return result


def default_limit_policy() -> GatewayLimitPolicy:
    data = PlaneLimitPolicy(
        workspace_connections=32,
        user_connections=64,
        host_connections=2048,
        new_connections=60,
        http_requests=1200,
        workspace_http_requests=300,
        user_http_requests=600,
        new_connection_window_seconds=10,
        connection_retry_seconds=2,
        connection_pending_bytes=2 * 1024**2,
        workspace_pending_bytes=32 * 1024**2,
        workspace_waiters=64,
        ingress_bytes_per_second=50 * 1024**2,
        egress_bytes_per_second=50 * 1024**2,
        bandwidth_burst_bytes=4 * 1024**2,
    )
    control = PlaneLimitPolicy(
        workspace_connections=4,
        user_connections=16,
        host_connections=4096,
        new_connections=120,
        new_connection_window_seconds=10,
        connection_retry_seconds=1,
        connection_pending_bytes=256 * 1024,
        workspace_pending_bytes=2 * 1024**2,
        workspace_waiters=16,
        ingress_bytes_per_second=4 * 1024**2,
        egress_bytes_per_second=4 * 1024**2,
        bandwidth_burst_bytes=256 * 1024,
    )
    return GatewayLimitPolicy(
        data=data,
        control=control,
        http_request_bytes=8 * 1024**3,
        http_response_header_bytes=64 * 1024,
        websocket_frame_bytes=16 * 1024**2,
        stream_chunk_bytes=64 * 1024,
    )


logger = logging.getLogger(__name__)


async def _deliver_host_heartbeats(control, panel_events, *, clock=lambda: int(time.time())) -> None:
    for session in control.authenticated_sessions:
        try:
            await panel_events.heartbeat({
                "schema_version": 1,
                "host_id": session.host_id,
                "host_instance_id": session.host_instance_id,
                "agent_version": session.agent_version,
                "agent_digest": session.agent_digest,
                "certificate_fingerprint_sha256": session.certificate_fingerprint_sha256,
                "certificate_serial": session.certificate_serial,
                "observed_at": int(clock()),
                **({"capability": session.capability} if session.capability is not None else {}),
            })
        except PanelRuntimeEventRejected as error:
            logger.warning("Runtime Host heartbeat rejected: host=%s code=%s", session.host_id, error.error_code)
            if error.error_code == "capability_report_stale":
                # The current challenge-bound proof was never accepted while
                # fresh. A transient exact-session reconnect obtains a new
                # proof; never rewrite timestamps or bypass Panel attestation.
                try:
                    await asyncio.wait_for(control.request_reauthentication(session), timeout=10)
                except Exception as reconnect_error:
                    logger.warning("Runtime Host proof refresh failed: host=%s type=%s", session.host_id, type(reconnect_error).__name__)
        except Exception as error:
            logger.warning("Runtime Host heartbeat failed: host=%s type=%s", session.host_id, type(error).__name__)


async def run(config: GatewayConfig) -> None:
    config.database.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    static_trusted_hosts = load_trusted_hosts(config.trusted_hosts_file)
    trusted_hosts = RuntimeTrustedHostStore(config.database)
    trusted_hosts.seed(tuple(static_trusted_hosts.values()), now=int(time.time()))
    verifier = GatewayTicketVerifier(public_keys=load_public_keys(config.public_keys_file))
    resolver = GatewayTunnelUpstreamResolver()
    route_registry = GatewayRouteRegistry(config.database)
    management_secret = load_management_secret(config.management_secret_file)
    panel_events = PanelRuntimeEventClient(
        url=config.panel_runtime_event_url,
        secret=management_secret,
    )
    app = create_gateway_app(
        database=config.database,
        ticket_verifier=verifier,
        upstream_resolver=resolver,
        limit_policy=default_limit_policy(),
        public_origin=config.panel_origin,
        session_ttl_seconds=config.session_ttl_seconds,
        workspace_origin=config.workspace_origin,
        workspace_url_style=config.workspace_url_style,
        workspace_base_path=config.workspace_base_path,
        panel_workspace_path=config.panel_workspace_path,
        clock=lambda: int(time.time()),
        management_secret=management_secret,
        trusted_host_store=trusted_hosts,
        traffic_event_handler=panel_events.deliver,
    )

    def trusted_host(fingerprint: str, serial: str) -> TrustedRuntimeHost:
        host = trusted_hosts.resolve(fingerprint, serial)
        if route_registry.is_host_instance_quarantined(
            host_id=host.host_id,
            host_instance_id=host.host_instance_id,
        ):
            raise ValueError("Runtime Host instance is quarantined")
        return host

    async def connected(host_id: str, host_instance_id: str, bindings):
        accepted_bindings = await resolver.reconcile_reconnect_bindings(
            host_id=host_id,
            host_instance_id=host_instance_id,
            bindings=bindings,
        )
        result = await asyncio.to_thread(
            route_registry.reconcile_host_instance,
            host_id=host_id,
            host_instance_id=host_instance_id,
            bindings=tuple(
                {
                    "workspace_id": item.workspace_id,
                    "lease_id": item.lease_id,
                    "fencing_epoch": item.fencing_epoch,
                    "placement_version": item.placement_version,
                }
                for item in accepted_bindings
            ),
            now=int(time.time()),
        )
        accepted = {route.workspace_id for route in result.matched}
        return tuple(
            item
            for item in accepted_bindings
            if item.workspace_id in accepted
        )

    async def disconnected(host_id: str, host_instance_id: str, bindings) -> None:
        # Keep the persistent route during a transient tunnel reconnect.  Proxy
        # resolution still fails closed while no authenticated connection exists;
        # the next registration reconciles missing/stale bindings atomically.
        return None

    control = GatewayControlEndpoint(
        ssl_context=create_gateway_server_ssl_context(
            ca_file=config.ca_file,
            certificate_file=config.certificate_file,
            private_key_file=config.private_key_file,
        ),
        certificate_verifier=RuntimePeerCertificateVerifier(
            ca_certificates_pem=(config.ca_file.read_bytes(),)
        ),
        handshake_store=ControlHandshakeStore(
            config.database.with_name("control.sqlite3"),
            clock=lambda: int(time.time()),
        ),
        trusted_host_resolver=trusted_host,
        upstream_resolver=resolver,
        on_host_connected=connected,
        on_host_disconnected=disconnected,
        runtime_event_handler=panel_events.deliver,
        clock=lambda: int(time.time()),
        maximum_streams_per_host=2048,
        maximum_streams_per_workspace=32,
        maximum_frame_bytes=64 * 1024,
        maximum_window_bytes=4 * 1024**2,
        maximum_pending_bytes_per_stream=2 * 1024**2,
        metrics=app[GATEWAY_METRICS_KEY],
    )
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, config.listen_host, config.listen_port)
    await control.start(config.control_host, config.control_port)
    await site.start()
    async def host_heartbeat_loop() -> None:
        while True:
            await _deliver_host_heartbeats(control, panel_events)
            await asyncio.sleep(30)

    heartbeat_task = asyncio.create_task(host_heartbeat_loop())
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for name in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(name, stopped.set)
    try:
        await stopped.wait()
    finally:
        heartbeat_task.cancel()
        await asyncio.gather(heartbeat_task, return_exceptions=True)
        await control.close()
        await resolver.close()
        await runner.cleanup()


def healthcheck() -> int:
    port = _integer_env(
        "WORKSPACE_GATEWAY_LISTEN_PORT", 8080, minimum=1, maximum=65535
    )
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as response:
            return 0 if response.status == 200 else 1
    except OSError:
        return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Workspace Runtime Gateway")
    parser.add_argument("--healthcheck", action="store_true")
    parser.add_argument("--check-config", action="store_true")
    arguments = parser.parse_args()
    if arguments.healthcheck:
        return healthcheck()
    config = load_config()
    # 启动金丝雀必须与代理实际使用的端点同构（含 url_style/base_path），
    # 否则 base_path + IP origin 部署会被默认 subdomain 规则误杀。
    WorkspacePublicEndpoint(
        config.workspace_origin,
        url_style=config.workspace_url_style,
        base_path=config.workspace_base_path,
    )
    load_public_keys(config.public_keys_file)
    load_trusted_hosts(config.trusted_hosts_file)
    load_management_secret(config.management_secret_file)
    PanelRuntimeEventClient(
        url=config.panel_runtime_event_url,
        secret=load_management_secret(config.management_secret_file),
    )
    if arguments.check_config:
        return 0
    asyncio.run(run(config))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
