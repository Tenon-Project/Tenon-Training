"""Gateway 进程的入口与装配：读取环境变量配置、加载密钥材料并启动双监听。

启动顺序是先加载受信宿主与票据公钥、构造代理与管理面应用，再启动 mTLS 控制面
与数据面站点，最后拉起宿主心跳循环并等待信号；退出时按序回收心跳任务、控制面、
上游解析器与 HTTP 站点。
"""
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
    """从环境变量加载出的 Gateway 运行配置。"""

    # 主库路径与数据面监听地址。
    database: Path
    listen_host: str
    listen_port: int
    # 控制面监听地址。
    control_host: str
    control_port: int
    # 面板 origin、工作区 origin 与 URL 派生所需的风格与路径配置。
    panel_origin: str
    workspace_origin: str
    workspace_url_style: str
    workspace_base_path: str
    panel_workspace_path: str
    session_ttl_seconds: int
    # CA、服务端证书与私钥、票据公钥、受信宿主与管理密钥的文件路径。
    ca_file: Path
    certificate_file: Path
    private_key_file: Path
    public_keys_file: Path
    trusted_hosts_file: Path
    management_secret_file: Path
    # 面板运行时事件入口 URL。
    panel_runtime_event_url: str


def _integer_env(name: str, default: int, *, minimum: int, maximum: int) -> int:
    """读取整型环境变量并校验其落在闭区间内。

    Args:
        name: 环境变量名。
        default: 未设置时使用的默认值。
        minimum: 允许的最小值。
        maximum: 允许的最大值。

    Returns:
        解析后的整数。

    Raises:
        ValueError: 取值无法解析为整数或越界。
    """
    raw = os.environ.get(name, str(default))
    try:
        value = int(raw)
    except ValueError as error:
        raise ValueError(f"{name} must be an integer") from error
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} is outside the allowed range")
    return value


def _path_env(name: str, default: str, *, must_exist: bool) -> Path:
    """读取路径型环境变量，要求绝对路径并可选校验文件存在。

    Args:
        name: 环境变量名。
        default: 未设置时使用的默认路径。
        must_exist: 是否要求指向已存在的普通文件。

    Returns:
        解析后的路径。

    Raises:
        ValueError: 路径不是绝对路径，或要求存在却不是普通文件（含符号链接）。
    """
    path = Path(os.environ.get(name, default))
    if not path.is_absolute():
        raise ValueError(f"{name} must be an absolute path")
    if must_exist and (not path.is_file() or path.is_symlink()):
        raise ValueError(f"{name} must reference a regular file")
    return path


def load_config() -> GatewayConfig:
    """从环境变量组装 Gateway 运行配置。

    Returns:
        校验后的配置对象。

    Raises:
        ValueError: 任一环境变量取值不合规。
    """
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
            # 工作区默认最长运行 12 小时。仅用于生命周期的会话必须覆盖该区间，
            # 否则用户停止长时间运行的工作区时拿不到终止页面。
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
    """读取管理面共享密钥并校验体积与字节可打印性。

    Args:
        path: 密钥文件路径。

    Returns:
        去除首尾空白后的密钥字节。

    Raises:
        ValueError: 文件超过 512 字节，或密钥长度不在 32 到 256 之间、含控制字符。
    """
    if path.stat().st_size > 512:
        raise ValueError("Gateway management secret exceeds the hard size limit")
    value = path.read_bytes().strip()
    if not 32 <= len(value) <= 256 or any(byte <= 32 or byte == 127 for byte in value):
        raise ValueError("Gateway management secret is invalid")
    return value


def _json_file(path: Path) -> dict[str, object]:
    """读取体积受限的 JSON 文件并要求顶层是对象。

    Args:
        path: JSON 文件路径。

    Returns:
        解析出的字典。

    Raises:
        ValueError: 文件超过 1 MiB 或顶层不是对象。
    """
    if path.stat().st_size > 1024 * 1024:
        raise ValueError(f"{path.name} exceeds the hard size limit")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must contain an object")
    return value


def load_public_keys(path: Path) -> dict[str, MLDSA87PublicKey]:
    """加载票据验签公钥环，逐项校验字段集与 base64 编码。

    Args:
        path: 公钥文档路径。

    Returns:
        密钥 ID 到 ML-DSA-87 公钥的映射。

    Raises:
        ValueError: 文档结构或版本不符、条目数越界、条目字段集不符、密钥 ID 重复
            或公钥编码非法。
    """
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
    """加载静态受信宿主清单，按证书指纹与序列号建索引并拒绝重复。

    Args:
        path: 受信宿主文档路径。

    Returns:
        以证书指纹与序列号为键的受信宿主映射。

    Raises:
        ValueError: 文档结构或版本不符、条目超过 4096 条、条目字段集不符，
            或同一证书指纹与序列号组合重复出现。
    """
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
    """构造数据面与控制面分离的默认限额策略。

    数据面面向浏览器流量，连接与请求配额更宽、带宽更高；控制面面向宿主隧道，
    允许更多宿主连接但每流带宽与待处理字节压得更低。

    Returns:
        含两个平面策略与全局体积上限的限额策略对象。
    """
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
    """为每个已认证会话向面板上报一次宿主心跳。

    Args:
        control: 控制面端点，提供当前已认证会话。
        panel_events: 面板事件客户端。
        clock: 返回当前 Unix 秒的时钟函数。

    被面板判定为能力上报过期时，只对该条精确会话发起一次重连以换取新凭据；
    其他异常仅记警告，不影响其余会话。
    """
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
                # 当前这条绑定挑战的凭据在新鲜状态下从未被接受。临时断开这条
                # 精确会话并重连可以换取新凭据；绝不改写时间戳或绕过面板认证。
                try:
                    await asyncio.wait_for(control.request_reauthentication(session), timeout=10)
                except Exception as reconnect_error:
                    logger.warning("Runtime Host proof refresh failed: host=%s type=%s", session.host_id, type(reconnect_error).__name__)
        except Exception as error:
            logger.warning("Runtime Host heartbeat failed: host=%s type=%s", session.host_id, type(error).__name__)


async def run(config: GatewayConfig) -> None:
    """装配并运行 Gateway：启动控制面与数据面监听，等待信号后有序退出。

    Args:
        config: 已加载的运行配置。
    """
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
        """按证书指纹与序列号解析受信宿主，并拒绝处于隔离态的宿主实例。

        Args:
            fingerprint: 客户端证书的 SHA-256 指纹。
            serial: 客户端证书序列号。

        Returns:
            解析出的受信宿主。

        Raises:
            ValueError: 证书不受信，或对应宿主实例已被隔离。
        """
        host = trusted_hosts.resolve(fingerprint, serial)
        if route_registry.is_host_instance_quarantined(
            host_id=host.host_id,
            host_instance_id=host.host_instance_id,
        ):
            raise ValueError("Runtime Host instance is quarantined")
        return host

    async def connected(host_id: str, host_instance_id: str, bindings):
        """宿主接入回调：先对账重连绑定，再与路由注册表对账并返回被接受的绑定。

        Args:
            host_id: 宿主 ID。
            host_instance_id: 宿主实例 ID。
            bindings: 宿主上报的路由绑定元组。

        Returns:
            既通过对账又被路由注册表接受的绑定元组。
        """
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
        """宿主断开回调：保留持久路由，不在临时断连时立即撤销。

        Args:
            host_id: 宿主 ID。
            host_instance_id: 宿主实例 ID。
            bindings: 断开时的绑定快照，未使用。

        代理解析在没有已认证连接时依然 fail closed；下一次注册会原子地补齐缺失
        或过期的绑定。
        """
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
        """周期循环：每 30 秒为全部已认证会话上报一次心跳。"""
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
    """探测本机数据面健康端点。

    Returns:
        健康时返回 0，否则返回 1。
    """
    port = _integer_env(
        "WORKSPACE_GATEWAY_LISTEN_PORT", 8080, minimum=1, maximum=65535
    )
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as response:
            return 0 if response.status == 200 else 1
    except OSError:
        return 1


def main() -> int:
    """命令行入口：健康检查、配置自检或直接运行 Gateway。

    Returns:
        进程退出码，正常为 0。

    Raises:
        ValueError: 配置自检阶段发现任一项材料或派生规则不合规。
    """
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
