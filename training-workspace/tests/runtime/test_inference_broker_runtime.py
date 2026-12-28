"""校验推理代理 sidecar 运行时把 HTTP 入口、Agent 准入、上游转发与结算串成完整链路。

覆盖三条主线：单条请求经真实组合（而非逐层 mock）完成签发、转发与结算；
结算失败时落盘待重试记录且不含能力令牌；宿主下发 relay 准入时改用票据头
与中转路径转发。
"""

from __future__ import annotations

import asyncio
from hashlib import sha256
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from workspace_inference_broker.agent_ipc_client import AgentBrokerControlClient
from workspace_inference_broker.forwarder import ProviderForwarder
from workspace_inference_broker.http import InferenceBrokerHttpService
from workspace_inference_broker.main import _Runtime


WORKSPACE_ID = "123e4567-e89b-42d3-a456-426614174001"
LEASE_ID = "123e4567-e89b-42d3-a456-426614174003"
RUN_ID = "123e4567-e89b-42d3-a456-426614174005"
CAPABILITY = "c" * 43


class _UpstreamWriter:
    """把上行请求累积到内存缓冲的假上游写入端，用于断言发往上游的报文。"""

    def __init__(self) -> None:
        self.written = bytearray()
        self.closed = False

    def write(self, data: bytes) -> None:
        """追加数据到内存缓冲。"""
        self.written.extend(data)

    async def drain(self) -> None:
        """空实现，保持与 ``asyncio.StreamWriter`` 一致的异步背压接口。"""
        return None

    def close(self) -> None:
        """标记连接已关闭，供断言转发结束或失败时释放连接。"""
        self.closed = True

    async def wait_closed(self) -> None:
        """空实现，保持与 ``asyncio.StreamWriter`` 一致的关闭等待接口。"""
        return None


def _reader(response: bytes) -> asyncio.StreamReader:
    """把给定响应字节一次性喂入 ``StreamReader`` 并标记流结束。"""
    reader = asyncio.StreamReader()
    reader.feed_data(response)
    reader.feed_eof()
    return reader


@pytest.mark.asyncio
async def test_runtime_broker_connects_http_agent_ipc_forwarding_and_settlement(
) -> None:
    """一条请求必须经过实际 sidecar 组合，而不是只分别 mock 每一层。

    验证签发请求携带能力、协议、模型与请求体摘要，上游只收到 Agent 侧凭据
    的 Bearer 头，结算按归一化用量回控制面，且凭据不出现在返回给容器的响应里。
    """

    received: list[dict[str, object]] = []
    # macOS 的 AF_UNIX 路径限制远短于 pytest 临时目录；用随机短名并在 finally
    # 中移除，避免测试主机留下 socket。
    socket_path = Path("/tmp") / f"sm-broker-{uuid4().hex[:16]}.sock"

    async def control_handler(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        request = json.loads(await reader.readline())
        received.append(request)
        payload = request["payload"]
        if request["type"] == "admit":
            data: dict[str, object] = {
                "run_id": RUN_ID,
                "provider_id": "provider-1",
                "protocol": "openai_chat",
                "base_url": "https://api.example.test/v1",
                "egress_policy": "approved-ai",
                "model_id": "gpt-4.1-mini",
                "credential": "user-key-is-agent-only",
                "max_request_bytes": 1024,
                "max_response_bytes": 2048,
                "max_stream_seconds": 30,
                "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat(),
            }
        else:
            assert request["type"] == "settle"
            assert payload == {
                "run_id": RUN_ID,
                "usage": {"input_tokens": 3, "output_tokens": 5, "total_tokens": 8},
                "outcome": "completed",
            }
            data = {"state": "settled"}
        writer.write(
            json.dumps(
                {
                    "workspace_id": WORKSPACE_ID,
                    "lease_id": LEASE_ID,
                    "fencing_epoch": 7,
                    "nonce": request["nonce"],
                    "ok": True,
                    "data": data,
                }
            ).encode("utf-8")
            + b"\n"
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    control_server = await asyncio.start_unix_server(control_handler, path=socket_path)
    upstream_writer = _UpstreamWriter()
    upstream_payload = b'{"id":"chatcmpl-1","usage":{"prompt_tokens":3,"completion_tokens":5}}'

    async def connect(host: str, port: int, server_hostname: str | None) -> tuple[asyncio.StreamReader, _UpstreamWriter]:
        assert (host, port, server_hostname) == ("api.example.test", 443, "api.example.test")
        return _reader(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
            + str(len(upstream_payload)).encode("ascii")
            + b"\r\n\r\n"
            + upstream_payload
        ), upstream_writer

    forwarder = ProviderForwarder(connect=connect)
    client = AgentBrokerControlClient(
        socket_path=socket_path,
        workspace_id=WORKSPACE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
    )
    runtime = _Runtime(client, forwarder, WORKSPACE_ID)
    service = InferenceBrokerHttpService(
        broker=runtime._broker,
        admit=runtime.issue,
        maximum_body_bytes=1024,
    )
    server = await service.start("127.0.0.1", 0)
    try:
        port = server.sockets[0].getsockname()[1]
        request_body = b'{"model":"gpt-4.1-mini","messages":[{"role":"user","content":"hello"}],"stream":false}'
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(
                f"POST /v1/workspaces/{WORKSPACE_ID}/chat/completions HTTP/1.1\r\n".encode()
                + b"Host: sm-inference-broker\r\n"
                + f"Authorization: Bearer {CAPABILITY}\r\n".encode()
                + b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(request_body)}\r\n\r\n".encode()
                + request_body
            )
            await writer.drain()
            response = await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        await service.close()
        control_server.close()
        await control_server.wait_closed()
        socket_path.unlink(missing_ok=True)

    head, response_body = response.split(b"\r\n\r\n", 1)
    assert head.startswith(b"HTTP/1.1 200 OK\r\n")
    assert json.loads(response_body) == {
        "id": "chatcmpl-1",
        "usage": {"prompt_tokens": 3, "completion_tokens": 5},
    }
    assert received[0]["type"] == "admit"
    assert received[0]["payload"] == {
        "capability": CAPABILITY,
        "protocol": "openai_chat",
        "model_id": "gpt-4.1-mini",
        "request_sha256": sha256(request_body).hexdigest(),
        "stream": False,
    }
    assert [request["type"] for request in received] == ["admit", "settle"]
    upstream_request = bytes(upstream_writer.written)
    assert upstream_request.startswith(b"POST /v1/chat/completions HTTP/1.1\r\n")
    assert b"Authorization: Bearer user-key-is-agent-only\r\n" in upstream_request
    assert upstream_request.endswith(request_body)
    assert upstream_writer.closed is True
    assert b"user-key-is-agent-only" not in response


@pytest.mark.asyncio
async def test_runtime_persists_failed_settlement_for_retry(tmp_path: Path) -> None:
    """验证结算失败时把待重试记录落盘（不含能力令牌），补偿成功后清理在途准入。"""
    class Client:
        def __init__(self) -> None:
            self.calls = 0

        async def settle(self, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                raise OSError("control plane unavailable")
            return {"state": "settled"}

    client = Client()
    retry_file = tmp_path / "settlement-retry.jsonl"
    class Forwarder:
        async def forward(self, *_args):
            raise AssertionError("forward must not run")

        async def forward_stream(self, *_args):
            raise AssertionError("forward_stream must not run")

    runtime = _Runtime(client, Forwarder(), WORKSPACE_ID, retry_file)
    # 运行时只为自己签发过的准入持久化失败结算；这里直接注入该私有事实，
    # 以便把重试契约与 HTTP 装配细节隔离开。
    runtime._admissions[RUN_ID] = (
        type("Admission", (), {"run_id": RUN_ID})(),
        "credential",
    )
    await runtime._settle(RUN_ID, {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3}, "upstream_error")
    assert retry_file.exists()
    assert json.loads(retry_file.read_text().strip()) == {
        "run_id": RUN_ID,
        "usage": {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
        "outcome": "upstream_error",
    }
    assert CAPABILITY not in retry_file.read_text()
    await runtime._settle_record(json.loads(retry_file.read_text().strip()))
    assert client.calls == 2
    assert RUN_ID not in runtime._admissions


@pytest.mark.asyncio
async def test_relay_admission_forwards_with_ticket_header(tmp_path) -> None:
    """端到端：宿主下发 relay admission 时，转发用票据头与中转路径。

    验证上行不出现 Bearer 头、路径带中转前缀，且上游响应原样回给容器。
    """
    import asyncio as _asyncio
    import json as _json
    from datetime import datetime as _datetime
    from datetime import timedelta as _timedelta
    from datetime import timezone as _timezone
    from pathlib import Path as _Path
    from uuid import uuid4 as _uuid4

    from workspace_inference_broker.agent_ipc_client import AgentBrokerControlClient
    from workspace_inference_broker.forwarder import ProviderForwarder
    from workspace_inference_broker.http import InferenceBrokerHttpService
    from workspace_inference_broker.main import _Runtime

    socket_path = _Path("/tmp") / f"sm-broker-{_uuid4().hex[:16]}.sock"
    received: list[dict] = []
    relay_ticket = "relay-session-ticket-1"

    async def control_handler(reader, writer):
        request = _json.loads(await reader.readline())
        received.append(request)
        if request["type"] == "admit":
            data = {
                "run_id": RUN_ID,
                "provider_id": "provider-1",
                "protocol": "openai_chat",
                "base_url": "https://panel.internal.test/api/llm/relay/",
                "egress_policy": "approved-ai",
                "model_id": "gpt-4.1-mini",
                "relay": True,
                "max_request_bytes": 1024,
                "max_response_bytes": 2048,
                "max_stream_seconds": 30,
                "expires_at": (
                    _datetime.now(_timezone.utc) + _timedelta(minutes=1)
                ).isoformat(),
                "credential": relay_ticket,
            }
        else:
            data = {"state": "settled"}
        writer.write(
            _json.dumps({
                "workspace_id": WORKSPACE_ID,
                "lease_id": LEASE_ID,
                "fencing_epoch": 7,
                "nonce": request["nonce"],
                "ok": True,
                "data": data,
            }).encode("utf-8") + b"\n"
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    control_server = await _asyncio.start_unix_server(control_handler, path=socket_path)
    upstream_writer = _UpstreamWriter()
    upstream_payload = b'{"id":"chatcmpl-1","usage":{"prompt_tokens":3,"completion_tokens":5}}'

    async def connect(host: str, port: int, server_hostname: str | None):
        assert host == "panel.internal.test"
        return _reader(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
            + str(len(upstream_payload)).encode("ascii")
            + b"\r\n\r\n" + upstream_payload
        ), upstream_writer

    client = AgentBrokerControlClient(
        socket_path=socket_path, workspace_id=WORKSPACE_ID,
        lease_id=LEASE_ID, fencing_epoch=7,
    )
    runtime = _Runtime(client, ProviderForwarder(connect=connect), WORKSPACE_ID)
    service = InferenceBrokerHttpService(broker=runtime._broker, admit=runtime.issue, maximum_body_bytes=1024)
    try:
        server = await service.start("127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        request_body = b'{"model":"gpt-4.1-mini","messages":[{"role":"user","content":"hi"}],"stream":false}'
        reader, writer = await _asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(
                f"POST /v1/workspaces/{WORKSPACE_ID}/chat/completions HTTP/1.1\r\n".encode()
                + f"Authorization: Bearer {CAPABILITY}\r\n".encode()
                + f"Content-Length: {len(request_body)}\r\n\r\n".encode()
                + request_body
            )
            await writer.drain()
            response = await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        control_server.close()
        await service.close()
        await control_server.wait_closed()

    assert not server.is_serving()
    assert upstream_writer.written, "转发器未发送任何数据"
    assert b"X-LLM-Relay-Ticket: relay-session-ticket-1\r\n" in upstream_writer.written
    assert b"POST /api/llm/relay/v1/chat/completions" in upstream_writer.written
    assert b"Authorization: Bearer" not in upstream_writer.written
    # 上游响应原样回给容器；结算（含 total_tokens 归一）走控制面而不是数据面。
    assert upstream_payload in response
