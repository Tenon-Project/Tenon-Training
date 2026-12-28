"""校验推理代理 HTTP 服务的鉴权、体积上限、路径映射与 SSE 流式转发行为。

在回环地址上真实启动 HTTP 服务，用原始字节请求验证：工作区级能力令牌
鉴权失败即拒绝、超限请求体在派发前拦截、上游失败映射为脱敏错误并按零用量
结算、三条公开路径各自映射到对应协议、旧版无作用域端点与非法模型名被拒。
"""

from __future__ import annotations

import asyncio
import json
import unittest
from datetime import datetime, timedelta, timezone

from workspace_inference_broker import BrokerAdmission, InferenceBroker
from workspace_inference_broker.http import InferenceBrokerHttpService


class _Broker:
    """记录派发请求并返回固定响应的假推理代理。"""

    def __init__(self, payload: bytes = b'{"id":"response-1"}') -> None:
        self.payload = payload
        self.requests = []

    async def dispatch(self, request):
        """记录请求并一次性返回预置响应体。"""
        self.requests.append(request)
        return self.payload

    async def dispatch_stream(self, request):
        """记录请求并按 SSE 事件逐块产出固定分块。"""
        self.requests.append(request)
        yield b'data: {"id":"chunk-1"}\n\n'
        yield b"data: [DONE]\n\n"


class _Admissions:
    """记录准入签发入参并返回固定 run_id 的假准入服务。"""

    def __init__(self) -> None:
        self.requests = []

    async def issue(self, workspace_id, capability, protocol, model_id, request_hash, stream):
        """记录签发入参六元组并返回固定 run_id。"""
        self.requests.append((workspace_id, capability, protocol, model_id, request_hash, stream))
        return "run-1"


class InferenceBrokerHttpServiceTests(unittest.IsolatedAsyncioTestCase):
    """推理代理 HTTP 服务的行为测试集。"""

    async def test_dispatches_authorized_post_to_broker(self) -> None:
        """验证合法能力令牌的请求被正确签发准入、透传请求体并返回 200 与 JSON 响应头。"""
        broker = _Broker()
        admissions = _Admissions()
        status, headers, body = await _serve_and_request(
            InferenceBrokerHttpService(broker=broker, admit=admissions.issue, maximum_body_bytes=1024),
            _post(),
        )

        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "application/json")
        self.assertEqual(body, b'{"id":"response-1"}')
        self.assertEqual(broker.requests[0].run_id, "run-1")
        self.assertEqual(broker.requests[0].body, b'{"model":"model","stream":false}')
        self.assertFalse(broker.requests[0].stream)
        self.assertEqual(admissions.requests[0][0], _WORKSPACE_ID)
        self.assertEqual(admissions.requests[0][1], "workspace-capability")
        self.assertEqual(admissions.requests[0][2], "openai_chat")
        self.assertEqual(admissions.requests[0][3], "model")

    async def test_rejects_invalid_authorization_without_dispatching(self) -> None:
        """验证空白 Bearer 令牌返回 401 且不触发准入签发与上游派发。"""
        broker = _Broker()
        admissions = _Admissions()
        status, _headers, body = await _serve_and_request(
            InferenceBrokerHttpService(broker=broker, admit=admissions.issue, maximum_body_bytes=1024),
            _post(authorization=b"Bearer "),
        )

        self.assertEqual(status, 401)
        self.assertEqual(json.loads(body), {"error": {"code": "invalid_authorization", "message": "invalid authorization"}})
        self.assertEqual(broker.requests, [])
        self.assertEqual(admissions.requests, [])

    async def test_rejects_body_larger_than_http_limit_without_dispatching(self) -> None:
        """验证请求体超过 HTTP 上限时返回 413 且在派发前拦截。"""
        broker = _Broker()
        admissions = _Admissions()
        status, _headers, body = await _serve_and_request(
            InferenceBrokerHttpService(broker=broker, admit=admissions.issue, maximum_body_bytes=15),
            _post(),
        )

        self.assertEqual(status, 413)
        self.assertEqual(json.loads(body)["error"]["code"], "request_too_large")
        self.assertEqual(broker.requests, [])
        self.assertEqual(admissions.requests, [])

    async def test_maps_upstream_failure_without_exposing_its_detail(self) -> None:
        """验证上游异常映射为脱敏的 502 错误，且以零用量按 upstream_error 结算。"""
        settlements = []

        async def resolve_admission(run_id: str) -> BrokerAdmission:
            return _admission(run_id)

        async def resolve_secret(_reference: str) -> str:
            return "secret-value"

        async def forward(*_args):
            raise RuntimeError("upstream returned credential=secret-value")

        async def settle(run_id, usage, state) -> None:
            settlements.append((run_id, dict(usage), state))

        broker = InferenceBroker(
            resolve_admission=resolve_admission,
            resolve_secret=resolve_secret,
            forward=forward,
            settle=settle,
            now=lambda: datetime(2026, 8, 8, tzinfo=timezone.utc),
        )
        status, _headers, body = await _serve_and_request(
            InferenceBrokerHttpService(broker=broker, admit=_Admissions().issue, maximum_body_bytes=1024),
            _post(),
        )

        self.assertEqual(status, 502)
        self.assertEqual(json.loads(body), {"error": {"code": "upstream_error", "message": "inference upstream is unavailable"}})
        self.assertNotIn(b"secret-value", body)
        self.assertEqual(
            settlements,
            [("run-1", {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}, "upstream_error")],
        )

    async def test_preserves_stream_chunks_without_buffering_or_reframing_sse(self) -> None:
        """验证流式请求以 chunked SSE 原样透传分块，不整体缓冲也不重新组帧。"""
        broker = _Broker()
        service = InferenceBrokerHttpService(broker=broker, admit=_Admissions().issue, maximum_body_bytes=1024)
        server = await service.start("127.0.0.1", 0)
        try:
            port = server.sockets[0].getsockname()[1]
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                writer.write(_post(b'{"model":"model","stream":true}'))
                await writer.drain()
                head = await reader.readuntil(b"\r\n\r\n")
                self.assertIn(b"Content-Type: text/event-stream", head)
                self.assertIn(b"Transfer-Encoding: chunked", head)
                self.assertEqual(await _read_chunk(reader), b'data: {"id":"chunk-1"}\n\n')
                self.assertEqual(await _read_chunk(reader), b"data: [DONE]\n\n")
                self.assertEqual(await _read_chunk(reader), b"")
            finally:
                writer.close()
                await writer.wait_closed()
        finally:
            await service.close()
        self.assertTrue(broker.requests[0].stream)

    async def test_maps_the_three_public_provider_paths_to_their_protocols(self) -> None:
        """验证三条公开路径分别映射到 openai_chat、openai_responses 与 anthropic_messages。"""
        for suffix, protocol in (
            ("chat/completions", "openai_chat"),
            ("responses", "openai_responses"),
            ("messages", "anthropic_messages"),
        ):
            with self.subTest(suffix=suffix):
                admissions = _Admissions()
                status, _headers, _body = await _serve_and_request(
                    InferenceBrokerHttpService(broker=_Broker(), admit=admissions.issue, maximum_body_bytes=1024),
                    _post(path=f"/v1/workspaces/{_WORKSPACE_ID}/{suffix}"),
                )
                self.assertEqual(status, 200)
                self.assertEqual(admissions.requests[0][2], protocol)

    async def test_rejects_legacy_unscoped_endpoint_and_missing_or_invalid_model(self) -> None:
        """验证旧版无作用域端点、缺失 model 字段与含空格的 model 名均被拒绝且不派发。"""
        for request in (
            _post(path="/v1/openai_chat"),
            _post(b'{"stream":false}'),
            _post(b'{"model":"has whitespace","stream":false}'),
        ):
            with self.subTest(request=request):
                broker = _Broker()
                admissions = _Admissions()
                status, _headers, body = await _serve_and_request(
                    InferenceBrokerHttpService(broker=broker, admit=admissions.issue, maximum_body_bytes=1024),
                    request,
                )
                self.assertIn(status, {400, 404})
                self.assertEqual(broker.requests, [])
                self.assertEqual(admissions.requests, [])
                self.assertIn(json.loads(body)["error"]["code"], {"invalid_request", "not_found"})


def _admission(run_id: str) -> BrokerAdmission:
    """构造一条过期时间对齐固定时钟的准入记录，供结算路径断言使用。"""
    return BrokerAdmission(
        run_id=run_id,
        provider_id="provider-1",
        protocol="openai_chat",
        base_url="https://api.example.test/v1",
        egress_policy="llm-egress",
        model_id="model",
        credential_ref="plugin-secret://training-workspace/a/b",
        max_request_bytes=1024,
        max_response_bytes=1024,
        max_stream_seconds=2,
        expires_at=datetime(2026, 8, 8, tzinfo=timezone.utc) + timedelta(minutes=1),
    )


_WORKSPACE_ID = "11111111-1111-4111-8111-111111111111"


def _post(
    body: bytes = b'{"model":"model","stream":false}',
    authorization: bytes = b"Bearer workspace-capability",
    path: str = f"/v1/workspaces/{_WORKSPACE_ID}/chat/completions",
) -> bytes:
    """拼装一条原始 HTTP/1.1 POST 请求报文，可分别指定请求体、鉴权头与路径。"""
    return (
        f"POST {path} HTTP/1.1\r\n".encode("ascii")
        + b"Host: broker.test\r\n"
        + b"Authorization: " + authorization + b"\r\n"
        + b"Content-Type: application/json\r\n"
        + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        + body
    )


async def _serve_and_request(service: InferenceBrokerHttpService, request: bytes) -> tuple[int, dict[str, str], bytes]:
    """在随机端口启动服务、发送原始请求并解析出状态码、响应头字典与响应体。"""
    server = await service.start("127.0.0.1", 0)
    try:
        port = server.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(request)
            await writer.drain()
            response = await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        await service.close()
    head, body = response.split(b"\r\n\r\n", 1)
    lines = head.split(b"\r\n")
    headers = {
        name.decode("ascii").lower(): value.decode("ascii").strip()
        for name, value in (line.split(b":", 1) for line in lines[1:])
    }
    return int(lines[0].split()[1]), headers, body


async def _read_chunk(reader: asyncio.StreamReader) -> bytes:
    """按 chunked 编码读取一个分块，遇到结束块返回空字节串。"""
    size = int((await reader.readuntil(b"\r\n"))[:-2], 16)
    if size == 0:
        assert await reader.readexactly(2) == b"\r\n"
        return b""
    body = await reader.readexactly(size)
    assert await reader.readexactly(2) == b"\r\n"
    return body
