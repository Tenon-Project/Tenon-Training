"""校验上游推理服务转发器的端点选择、尺寸上限、错误脱敏与中转鉴权头策略。

以自注入的 ``connect`` 回调替代真实 TLS 连接，逐条验证：按准入协议选择
端点路径、直连模式使用 Bearer 头而中转模式改用宿主票据头、请求与响应
超出字节上限时在缓存前失败、重定向与上游错误不回显响应体、流式转发
按 chunked 逐块产出而不整体缓冲。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from workspace_inference_broker import BrokerAdmission, InferenceBrokerError, ProviderForwarder


def _admission(**changes: object) -> BrokerAdmission:
    """构造一条完整的推理准入记录，允许按关键字覆盖任意字段。

    Args:
        **changes: 需要覆盖的准入字段，未给出的字段使用默认值。

    Returns:
        填充完毕的 ``BrokerAdmission`` 实例。
    """
    values: dict[str, object] = {
        "run_id": "run-1",
        "provider_id": "provider-1",
        "protocol": "openai_chat",
        "base_url": "https://api.example.test/v1",
        "egress_policy": "llm-egress",
        "model_id": "model",
        "credential_ref": "plugin-secret://training-workspace/a/b",
        "max_request_bytes": 1024,
        "max_response_bytes": 1024,
        "max_stream_seconds": 5,
        "expires_at": datetime.now(timezone.utc) + timedelta(minutes=1),
    }
    values.update(changes)
    return BrokerAdmission(**values)  # type: ignore[arg-type]


class _Writer:
    """把写入内容累积到内存字节缓冲的假流写入端，用于断言请求报文。"""

    def __init__(self) -> None:
        self.written = bytearray()
        self.closed = False

    def write(self, data: bytes) -> None:
        """追加数据到内存缓冲，不落盘也不走网络。"""
        self.written.extend(data)

    async def drain(self) -> None:
        """空实现，保持与 ``asyncio.StreamWriter`` 一致的异步背压接口。"""
        return None

    def close(self) -> None:
        """标记连接已关闭，供断言转发器在结束或失败时释放连接。"""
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
async def test_forward_posts_json_to_protocol_endpoint_with_bearer_auth_and_usage() -> None:
    """验证请求以 Bearer 头发往协议端点、携带正确 Content-Length，并把上游用量归一化为三元组。"""
    writer = _Writer()
    calls: list[tuple[str, int, str | None]] = []

    async def connect(host: str, port: int, server_hostname: str | None) -> tuple[asyncio.StreamReader, _Writer]:
        calls.append((host, port, server_hostname))
        return _reader(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 60\r\n\r\n"
            b'{"id":"x","usage":{"prompt_tokens":3,"completion_tokens":4}}'
        ), writer

    forwarder = ProviderForwarder(connect=connect)

    payload, usage = await forwarder.forward(
        _admission(), "secret-api-key", b'{"model":"model"}', False
    )

    assert payload == b'{"id":"x","usage":{"prompt_tokens":3,"completion_tokens":4}}'
    assert usage == {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7}
    assert calls == [("api.example.test", 443, "api.example.test")]
    request = bytes(writer.written)
    assert request.startswith(b"POST /v1/chat/completions HTTP/1.1\r\n")
    assert b"Authorization: Bearer secret-api-key\r\n" in request
    assert b"Content-Type: application/json\r\n" in request
    assert b"Content-Length: 17\r\n" in request
    assert writer.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("protocol", "endpoint"),
    [
        ("openai_chat", b"/v1/chat/completions"),
        ("openai_responses", b"/v1/responses"),
        ("anthropic_messages", b"/v1/messages"),
    ],
)
async def test_forward_selects_only_the_admitted_provider_endpoint(protocol: str, endpoint: bytes) -> None:
    """验证转发路径严格由准入协议决定，不接受调用方自选端点。"""
    writer = _Writer()

    async def connect(_host: str, _port: int, _server_hostname: str | None) -> tuple[asyncio.StreamReader, _Writer]:
        return _reader(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"
        ), writer

    payload, usage = await ProviderForwarder(connect=connect).forward(
        _admission(protocol=protocol), "key", b"{}", False
    )

    assert payload == b"{}"
    assert usage == {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    assert bytes(writer.written).startswith(b"POST " + endpoint + b" HTTP/1.1\r\n")


@pytest.mark.asyncio
async def test_forward_rejects_conflicting_provider_total_token_usage() -> None:
    """验证上游 total_tokens 与分项之和冲突时判为用量非法并关闭连接。"""
    writer = _Writer()
    response_body = b'{"usage":{"prompt_tokens":3,"completion_tokens":4,"total_tokens":1}}'

    async def connect(_host: str, _port: int, _server_hostname: str | None) -> tuple[asyncio.StreamReader, _Writer]:
        return _reader(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
            + str(len(response_body)).encode("ascii")
            + b"\r\n\r\n"
            + response_body
        ), writer

    with pytest.raises(InferenceBrokerError, match="usage is invalid"):
        await ProviderForwarder(connect=connect).forward(_admission(), "key", b"{}", False)
    assert writer.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base_url",
    [
        "http://api.example.test/v1",
        "https://user:pass@api.example.test/v1",
        "https://127.0.0.1/v1",
        "https://[::1]/v1",
        "https://api.example.test/v1?target=elsewhere",
    ],
)
async def test_forward_rejects_unsafe_admission_urls_without_connecting(base_url: str) -> None:
    """验证明文 HTTP、内嵌凭据、回环地址与带查询串的目标地址均被拒绝且不发起连接。"""
    async def connect(*_args: object) -> Connection:
        pytest.fail("unsafe URL must not connect")

    with pytest.raises(InferenceBrokerError, match="invalid"):
        await ProviderForwarder(connect=connect).forward(_admission(base_url=base_url), "key", b"{}", False)


@pytest.mark.asyncio
async def test_forward_rejects_oversized_requests_and_responses_before_buffering() -> None:
    """验证请求体超限在连接前拦截，响应声明长度超限在缓冲前拦截并关闭连接。"""
    async def no_connect(*_args: object) -> Connection:
        pytest.fail("oversized request must not connect")

    with pytest.raises(InferenceBrokerError, match="request exceeds"):
        await ProviderForwarder(connect=no_connect).forward(
            _admission(max_request_bytes=1), "key", b"{}", False
        )

    writer = _Writer()

    async def connect(_host: str, _port: int, _server_hostname: str | None) -> tuple[asyncio.StreamReader, _Writer]:
        return _reader(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n"
        ), writer

    with pytest.raises(InferenceBrokerError, match="response exceeds"):
        await ProviderForwarder(connect=connect).forward(_admission(max_response_bytes=8), "key", b"{}", False)
    assert writer.closed is True


@pytest.mark.asyncio
async def test_forward_does_not_follow_upstream_errors_or_leak_credential_or_body() -> None:
    """验证不跟随重定向，且异常信息不含凭据与请求体内容。"""
    writer = _Writer()

    async def connect(_host: str, _port: int, _server_hostname: str | None) -> tuple[asyncio.StreamReader, _Writer]:
        return _reader(
            b"HTTP/1.1 302 Found\r\nLocation: https://other.example/\r\nContent-Length: 0\r\n\r\n"
        ), writer

    secret = "secret-api-key"
    body = b'{"sensitive":"request-body"}'
    with pytest.raises(InferenceBrokerError, match="redirect is not allowed") as error:
        await ProviderForwarder(connect=connect).forward(_admission(), secret, body, False)
    assert secret not in str(error.value)
    assert body.decode() not in str(error.value)
    assert writer.closed is True


@pytest.mark.asyncio
async def test_forward_maps_non_redirect_upstream_errors_without_exposing_response_body() -> None:
    """验证非重定向的上游错误统一映射为泛化错误，不回显上游响应体。"""
    writer = _Writer()

    async def connect(_host: str, _port: int, _server_hostname: str | None) -> tuple[asyncio.StreamReader, _Writer]:
        return _reader(
            b"HTTP/1.1 502 Bad Gateway\r\nContent-Type: text/plain\r\nContent-Length: 18\r\n\r\nprovider secret error"
        ), writer

    with pytest.raises(InferenceBrokerError, match="upstream returned an error") as error:
        await ProviderForwarder(connect=connect).forward(_admission(), "key", b"{}", False)
    assert "provider secret error" not in str(error.value)
    assert writer.closed is True


@pytest.mark.asyncio
async def test_forward_stream_yields_upstream_chunks_without_whole_response_buffering() -> None:
    """验证流式转发按 chunked 分块逐块产出，不整体缓冲响应且结束时关闭连接。"""
    writer = _Writer()

    async def connect(_host: str, _port: int, _server_hostname: str | None) -> tuple[asyncio.StreamReader, _Writer]:
        return _reader(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"5\r\nfirst\r\n6\r\nsecond\r\n0\r\n\r\n"
        ), writer

    stream = ProviderForwarder(connect=connect).forward_stream(_admission(), "key", b'{"stream":true}')
    assert hasattr(stream, "__aiter__")
    assert [chunk async for chunk in stream] == [b"first", b"second"]
    assert bytes(writer.written).startswith(b"POST /v1/chat/completions HTTP/1.1\r\n")
    assert writer.closed is True


@pytest.mark.asyncio
async def test_relay_mode_uses_ticket_header_and_v1_path() -> None:
    """中转模式：鉴权头换成宿主票据头，协议路径带 v1/ 前缀，允许域名目标。"""
    writer = _Writer()

    async def connect(_host: str, _port: int, _server_hostname: str | None) -> tuple[asyncio.StreamReader, _Writer]:
        return _reader(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"
        ), writer

    payload, _usage = await ProviderForwarder(connect=connect).forward(
        _admission(
            relay=True,
            base_url="https://panel.internal.test/api/llm/relay",
            credential_ref="ticket-abc",
        ),
        "relay-session-ticket",
        b"{}",
        False,
    )

    assert payload == b"{}"
    written = bytes(writer.written)
    assert written.startswith(b"POST /api/llm/relay/v1/chat/completions HTTP/1.1\r\n")
    assert b"X-LLM-Relay-Ticket: relay-session-ticket\r\n" in written
    assert b"Authorization: Bearer" not in written


@pytest.mark.asyncio
async def test_relay_mode_stream_keeps_ticket_header() -> None:
    """流式中转同样走票据头。"""
    writer = _Writer()

    async def connect(_host: str, _port: int, _server_hostname: str | None) -> tuple[asyncio.StreamReader, _Writer]:
        return _reader(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"5\r\nfirst\r\n0\r\n\r\n"
        ), writer

    stream = ProviderForwarder(connect=connect).forward_stream(
        _admission(
            relay=True,
            base_url="https://panel.internal.test/api/llm/relay",
            credential_ref="ticket-abc",
        ),
        "relay-session-ticket",
        b'{"stream":true}',
    )
    assert [chunk async for chunk in stream] == [b"first"]
    written = bytes(writer.written)
    assert b"X-LLM-Relay-Ticket: relay-session-ticket\r\n" in written


@pytest.mark.asyncio
async def test_direct_mode_still_uses_bearer_header() -> None:
    """直连模式行为不变：Bearer 头 + 无 v1 前缀路径。"""
    writer = _Writer()

    async def connect(_host: str, _port: int, _server_hostname: str | None) -> tuple[asyncio.StreamReader, _Writer]:
        return _reader(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"
        ), writer

    await ProviderForwarder(connect=connect).forward(
        _admission(base_url="https://api.example.test/v1"), "sk-upstream", b"{}", False,
    )

    written = bytes(writer.written)
    assert written.startswith(b"POST /v1/chat/completions HTTP/1.1\r\n")
    assert b"Authorization: Bearer sk-upstream\r\n" in written
    assert b"X-LLM-Relay-Ticket" not in written
