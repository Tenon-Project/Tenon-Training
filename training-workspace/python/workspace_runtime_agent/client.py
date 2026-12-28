"""Agent 侧到 Workspace Runtime Gateway 的反向隧道控制面客户端。"""
from __future__ import annotations

import asyncio
import platform
import secrets
import ssl

from cryptography import x509
from cryptography.hazmat.primitives import serialization

from workspace_runtime_gateway.control import (
    RuntimePeerCertificateVerifier,
    read_control_wire_message,
    write_control_wire_message,
)

from .tunnel import AgentRuntimeBindingRegistry, AgentTunnelEndpoint
from .enrollment import capability_report


class AgentReverseTunnelClient:
    """建立一次到网关的反向隧道连接：校验网关证书、应答 challenge 并注册绑定。"""

    def __init__(
        self,
        *,
        gateway_host: str,
        gateway_port: int,
        server_hostname: str,
        ssl_context: ssl.SSLContext,
        certificate_verifier: RuntimePeerCertificateVerifier,
        expected_gateway_fingerprint_sha256: str,
        host_id: str,
        host_instance_id: str,
        agent_version: str,
        agent_digest: str,
        bindings: AgentRuntimeBindingRegistry,
        endpoint: AgentTunnelEndpoint,
        clock,
        capability_checks: dict[str, object] | None = None,
        image_preparation_supported: bool = False,
    ) -> None:
        """保存网关连接参数、宿主身份、绑定注册表与隧道端点。

        Args:
            gateway_host: 网关主机名。
            gateway_port: 网关控制端口。
            server_hostname: TLS SNI 与证书校验用的主机名。
            ssl_context: 客户端 TLS 上下文。
            certificate_verifier: 网关证书校验器。
            expected_gateway_fingerprint_sha256: 期望的网关证书指纹。
            host_id: 宿主 ID。
            host_instance_id: 宿主实例 ID。
            agent_version: Agent 版本号。
            agent_digest: Agent 镜像摘要。
            bindings: 运行时绑定注册表。
            endpoint: 隧道数据面端点。
            clock: 时间回调，返回秒级时间戳。
            capability_checks: 能力检查结果；为 None 时不上报能力报告。
            image_preparation_supported: 是否声明支持镜像准备能力。
        """
        self._gateway_host = gateway_host
        self._gateway_port = gateway_port
        self._server_hostname = server_hostname
        self._ssl_context = ssl_context
        self._certificate_verifier = certificate_verifier
        self._expected_gateway_fingerprint = expected_gateway_fingerprint_sha256
        self._host_id = host_id
        self._host_instance_id = host_instance_id
        self._agent_version = agent_version
        self._agent_digest = agent_digest
        self._bindings = bindings
        self._endpoint = endpoint
        self._clock = clock
        self._image_preparation_supported = image_preparation_supported
        self._capability_checks = dict(capability_checks) if capability_checks is not None else None
        self._writer: asyncio.StreamWriter | None = None

    async def run_once(self) -> None:
        """执行一轮完整的控制面握手：连接、验证书、应答 challenge、注册绑定并进入数据面。

        Raises:
            ValueError: 宿主架构不受支持、challenge 非法、网关接受回执与预期不符。
            OSError: 连接或写入失败。
        """
        reader, writer = await asyncio.open_connection(
            self._gateway_host,
            self._gateway_port,
            ssl=self._ssl_context,
            server_hostname=self._server_hostname,
            ssl_handshake_timeout=5,
            limit=128 * 1024,
        )
        self._writer = writer
        try:
            ssl_object = writer.get_extra_info("ssl_object")
            certificate = x509.load_der_x509_certificate(
                ssl_object.getpeercert(binary_form=True)
            )
            self._certificate_verifier.verify_gateway(
                certificate.public_bytes(serialization.Encoding.PEM),
                expected_hostname=self._server_hostname,
                expected_fingerprint_sha256=self._expected_gateway_fingerprint,
            )
            challenge = await read_control_wire_message(reader)
            self._validate_challenge(challenge)
            sent_at = int(self._clock())
            capability = None
            if self._capability_checks is not None:
                architecture = {"amd64": "x86_64", "x86_64": "x86_64", "aarch64": "arm64", "arm64": "arm64",
                                "loongarch64": "loongarch64", "loong64": "loongarch64"}.get(platform.machine().lower())
                if architecture is None:
                    raise ValueError("Runtime Host capability architecture is unsupported")
                capability = capability_report(host_id=self._host_id, host_instance_id=self._host_instance_id,
                    agent_version=self._agent_version, agent_digest=self._agent_digest, architecture=architecture,
                    challenge=challenge["challenge"], storage_modes=("node_local",),
                    reported_at=sent_at, checks=self._capability_checks)
            await write_control_wire_message(
                writer,
                {
                    "schema_version": 1,
                    "protocol": "workspace-runtime-control.v1",
                    "host_id": self._host_id,
                    "host_instance_id": self._host_instance_id,
                    "agent_version": self._agent_version,
                    "agent_digest": self._agent_digest,
                    "challenge": challenge["challenge"],
                    "nonce": secrets.token_urlsafe(32),
                    "sent_at": sent_at,
                    **({"capability": capability} if capability is not None else {}),
                    **({"image_preparation_v1": True} if self._image_preparation_supported else {}),
                },
            )
            await write_control_wire_message(
                writer,
                {
                    "schema_version": 1,
                    "type": "register_bindings",
                    "host_id": self._host_id,
                    "host_instance_id": self._host_instance_id,
                    "bindings": [
                        {
                            "workspace_id": item.workspace_id,
                            "host_id": item.host_id,
                            "host_instance_id": item.host_instance_id,
                            "lease_id": item.lease_id,
                            "fencing_epoch": item.fencing_epoch,
                            "placement_version": item.placement_version,
                            "container_port": item.container_port,
                            "transport": "reverse_tunnel",
                        }
                        for item in self._bindings.snapshot()
                        if item.state == "running"
                    ],
                },
            )
            accepted = await read_control_wire_message(reader)
            if accepted != {
                "schema_version": 1,
                "type": "accepted",
                "host_id": self._host_id,
                "host_instance_id": self._host_instance_id,
            }:
                raise ValueError("Gateway control acceptance differs")
            await self._endpoint.serve(reader, writer)
        finally:
            self._writer = None
            writer.close()
            await writer.wait_closed()

    def _validate_challenge(self, value: object) -> None:
        """校验网关 challenge 消息的字段集合、绑定身份与时间窗。

        Args:
            value: 从控制通道读到的原始消息。

        Raises:
            ValueError: 字段集合不符、schema/类型不符、宿主身份不匹配，或签发时间超出 30 秒漂移窗口。
        """
        if not isinstance(value, dict) or set(value) != {
            "schema_version",
            "type",
            "host_id",
            "host_instance_id",
            "challenge",
            "issued_at",
        }:
            raise ValueError("Gateway challenge fields are invalid")
        if (
            value["schema_version"] != 1
            or value["type"] != "challenge"
            or value["host_id"] != self._host_id
            or value["host_instance_id"] != self._host_instance_id
            or abs(value["issued_at"] - int(self._clock())) > 30
        ):
            raise ValueError("Gateway challenge binding is invalid")

    async def close(self) -> None:
        """主动关闭当前控制连接；未建立连接时直接返回。"""
        writer = self._writer
        self._writer = None
        if writer is not None:
            writer.close()
            await writer.wait_closed()
