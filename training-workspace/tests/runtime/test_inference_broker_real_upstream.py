"""用真实 TLS 上游跑通推理代理全链路：HTTP 入口、Agent 准入、上游转发与用量结算。

在临时目录生成自签证书并把测试域名解析到回环地址，启动真实 TLS 上游服务与
Unix socket 控制面，验证凭据只以 Bearer 头上行、响应体原样返回，且用量按
completed 结局结算回控制面。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import socket
import ssl
from uuid import uuid4

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from workspace_inference_broker.agent_ipc_client import AgentBrokerControlClient
from workspace_inference_broker.forwarder import ProviderForwarder
from workspace_inference_broker.http import InferenceBrokerHttpService
from workspace_inference_broker.main import _Runtime


WORKSPACE_ID = "123e4567-e89b-42d3-a456-426614174001"
LEASE_ID = "123e4567-e89b-42d3-a456-426614174003"
RUN_ID = "123e4567-e89b-42d3-a456-426614174005"
CAPABILITY = "r" * 43
UPSTREAM_HOST = "inference-upstream.test"


def _write_tls_identity(directory: Path) -> tuple[Path, Path]:
    """为测试上游域名生成自签证书与私钥并落盘。

    Args:
        directory: 证书与私钥的存放目录。

    Returns:
        证书路径与私钥路径的二元组；私钥权限收紧为 0600。
    """
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, UPSTREAM_HOST)])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(UPSTREAM_HOST)]), critical=False)
        .sign(key, hashes.SHA256())
    )
    certificate_path = directory / "upstream.pem"
    key_path = directory / "upstream.key"
    certificate_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    key_path.chmod(0o600)
    return certificate_path, key_path


@pytest.mark.asyncio
async def test_broker_real_tls_upstream_forward_and_usage_settlement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验证经真实 TLS 上游完成一次推理请求，凭据以 Bearer 头上行且用量结算回控制面。"""
    certificate_path, key_path = _write_tls_identity(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate_path))
    original_getaddrinfo = socket.getaddrinfo

    def resolve_test_upstream(host: str, *args: object, **kwargs: object):
        if host == UPSTREAM_HOST:
            return original_getaddrinfo("127.0.0.1", *args, **kwargs)
        return original_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve_test_upstream)
    received_upstream: list[bytes] = []

    async def upstream_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            content_length = int(next(line.split(b":", 1)[1] for line in headers.splitlines() if line.lower().startswith(b"content-length:")))
            received_upstream.append(headers + await reader.readexactly(content_length))
            payload = b'{"id":"real-tls-1","usage":{"prompt_tokens":3,"completion_tokens":5}}'
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                + str(len(payload)).encode("ascii")
                + b"\r\nConnection: close\r\n\r\n"
                + payload
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    tls_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls_context.load_cert_chain(certificate_path, key_path)
    upstream_server = await asyncio.start_server(upstream_handler, "127.0.0.1", 0, ssl=tls_context)
    upstream_port = int(upstream_server.sockets[0].getsockname()[1])
    socket_path = Path("/tmp") / f"sm-real-broker-{uuid4().hex[:16]}.sock"
    settled: list[dict[str, object]] = []

    async def control_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = json.loads(await reader.readline())
        if request["type"] == "admit":
            data = {
                "run_id": RUN_ID,
                "provider_id": "provider-real-tls",
                "protocol": "openai_chat",
                "base_url": f"https://{UPSTREAM_HOST}:{upstream_port}/v1",
                "egress_policy": "real-tls-test",
                "model_id": "gpt-4.1-mini",
                "credential": "upstream-key",
                "max_request_bytes": 4096,
                "max_response_bytes": 4096,
                "max_stream_seconds": 30,
                "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat(),
            }
        else:
            assert request["type"] == "settle"
            settled.append(request["payload"])
            data = {"state": "settled"}
        writer.write(json.dumps({"workspace_id": WORKSPACE_ID, "lease_id": LEASE_ID, "fencing_epoch": 7, "nonce": request["nonce"], "ok": True, "data": data}).encode() + b"\n")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    control_server = await asyncio.start_unix_server(control_handler, path=socket_path)
    client = AgentBrokerControlClient(socket_path=socket_path, workspace_id=WORKSPACE_ID, lease_id=LEASE_ID, fencing_epoch=7)
    runtime = _Runtime(client, ProviderForwarder(), WORKSPACE_ID)
    service = InferenceBrokerHttpService(broker=runtime._broker, admit=runtime.issue, maximum_body_bytes=4096)
    http_server = await service.start("127.0.0.1", 0)
    try:
        port = int(http_server.sockets[0].getsockname()[1])
        body = b'{"model":"gpt-4.1-mini","messages":[{"role":"user","content":"hello"}],"stream":false}'
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            f"POST /v1/workspaces/{WORKSPACE_ID}/chat/completions HTTP/1.1\r\n".encode()
            + f"Authorization: Bearer {CAPABILITY}\r\nContent-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
        await writer.drain()
        response = await reader.read()
        writer.close()
        await writer.wait_closed()
    finally:
        await service.close()
        control_server.close()
        await control_server.wait_closed()
        upstream_server.close()
        await upstream_server.wait_closed()
        socket_path.unlink(missing_ok=True)

    assert response.startswith(b"HTTP/1.1 200 OK\r\n")
    assert json.loads(response.split(b"\r\n\r\n", 1)[1])["id"] == "real-tls-1"
    assert len(received_upstream) == 1
    assert b"Authorization: Bearer upstream-key\r\n" in received_upstream[0]
    assert settled == [{"run_id": RUN_ID, "usage": {"input_tokens": 3, "output_tokens": 5, "total_tokens": 8}, "outcome": "completed"}]
