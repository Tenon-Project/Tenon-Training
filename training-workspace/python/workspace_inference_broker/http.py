"""仅依赖标准库的本地 Inference Broker HTTP 适配器。"""
from __future__ import annotations

import asyncio
from hashlib import sha256
import json
import re
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Awaitable, Callable, Protocol

from .broker import BrokerRequest, InferenceBrokerError


# VS Code Custom Endpoint 使用 provider-compatible URL，而非内部 provider
# 枚举。Broker admission 再将一次性 run 绑定到确切 provider protocol。
_SUPPORTED_ENDPOINTS = frozenset({
    "chat/completions",
    "responses",
    "messages",
})
_MAXIMUM_HEADER_BYTES = 16 * 1024
_MAXIMUM_CAPABILITY_BYTES = 256
_WORKSPACE_ID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
_MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")


class BrokerDispatcher(Protocol):
    async def dispatch(self, request: BrokerRequest) -> bytes: ...
    def dispatch_stream(self, request: BrokerRequest) -> AsyncGenerator[bytes, None]: ...


BrokerAdmissionIssuer = Callable[[str, str, str, str, str, bool], Awaitable[str]]


class InferenceBrokerHttpService:
    """将 loopback HTTP 请求收敛到注入的 ``InferenceBroker`` 实例。"""

    def __init__(
        self,
        *,
        broker: BrokerDispatcher,
        admit: BrokerAdmissionIssuer,
        maximum_body_bytes: int,
    ) -> None:
        if type(maximum_body_bytes) is not int or maximum_body_bytes < 1:
            raise ValueError("maximum body bytes must be a positive integer")
        self._broker = broker
        if not callable(admit):
            raise TypeError("broker admission issuer is invalid")
        self._admit = admit
        self._maximum_body_bytes = maximum_body_bytes
        self._server: asyncio.AbstractServer | None = None

    async def start(self, host: str, port: int) -> asyncio.AbstractServer:
        if self._server is not None:
            raise RuntimeError("inference broker HTTP service is already started")
        self._server = await asyncio.start_server(
            self._accept,
            host,
            port,
            limit=_MAXIMUM_HEADER_BYTES,
        )
        return self._server

    async def close(self) -> None:
        if self._server is None:
            return
        self._server.close()
        await self._server.wait_closed()
        self._server = None

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            response = await self._handle(reader)
        except asyncio.CancelledError:
            raise
        except Exception:
            response = _Response(400, "bad_request", b"invalid HTTP request")
        try:
            if isinstance(response, _StreamResponse):
                await self._write_stream(writer, response)
            else:
                writer.write(response.to_bytes())
                await writer.drain()
        except (ConnectionError, BrokenPipeError):
            # 下游主动关闭时，_write_stream 的 finally 会 aclose Broker 迭代器，
            # 从而触发 client_disconnect 的一次性结算。
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, BrokenPipeError):
                pass

    async def _handle(self, reader: asyncio.StreamReader) -> "_Response | _StreamResponse":
        try:
            raw_headers = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            return _Response(400, "bad_request", b"invalid HTTP request")
        if len(raw_headers) > _MAXIMUM_HEADER_BYTES:
            return _Response(400, "bad_request", b"invalid HTTP request")

        parsed = _parse_headers(raw_headers)
        if parsed is None:
            return _Response(400, "bad_request", b"invalid HTTP request")
        method, target, headers = parsed
        if method != "POST":
            return _Response(405, "method_not_allowed", b"only POST is supported", {"Allow": "POST"})
        endpoint = _endpoint(target)
        if endpoint is None:
            return _Response(404, "not_found", b"endpoint not found")
        if "transfer-encoding" in headers:
            return _Response(400, "bad_request", b"unsupported request framing")

        capability = _parse_bearer_token(headers.get("authorization"))
        if capability is None:
            return _Response(401, "invalid_authorization", b"invalid authorization")
        content_length = _parse_content_length(headers.get("content-length"))
        if content_length is None:
            return _Response(411, "length_required", b"content length is required")
        if content_length > self._maximum_body_bytes:
            return _Response(413, "request_too_large", b"request body too large")
        try:
            body = await reader.readexactly(content_length)
        except asyncio.IncompleteReadError:
            return _Response(400, "bad_request", b"incomplete request body")

        stream = _parse_stream_flag(body)
        if stream is None:
            return _Response(400, "invalid_request", b"request body must be a JSON object")
        model_id = _parse_model_id(body)
        if model_id is None:
            return _Response(400, "invalid_request", b"request model is invalid")
        try:
            run_id = await self._admit(
                endpoint[0], capability, endpoint[1], model_id,
                sha256(body).hexdigest(), stream,
            )
            if not isinstance(run_id, str) or not run_id:
                raise InferenceBrokerError("broker admission is invalid")
            request = BrokerRequest(run_id=run_id, body=body, stream=stream)
            if stream:
                payload = self._broker.dispatch_stream(request)
                if not hasattr(payload, "__anext__") or not hasattr(payload, "aclose"):
                    raise InferenceBrokerError("streaming is unavailable")
                try:
                    # 只预读首个上游 chunk：既不聚合 SSE，也确保客户端在拿到
                    # 200 前 Broker 已进入可由 aclose 回收的生命周期。
                    first_chunk = await anext(payload)
                except StopAsyncIteration:
                    return _Response(200, "", b"", {"Content-Type": "text/event-stream"})
                return _StreamResponse(payload, first_chunk)
            payload = await self._broker.dispatch(request)
        except InferenceBrokerError as error:
            return _broker_error_response(error)
        except asyncio.CancelledError:
            raise
        except Exception:
            return _Response(502, "upstream_error", b"inference upstream is unavailable")
        if type(payload) is not bytes:
            return _Response(502, "upstream_error", b"inference upstream is unavailable")

        response_headers = {"Content-Type": "text/event-stream" if stream else "application/json"}
        return _Response(200, "", payload, response_headers)

    async def _write_stream(self, writer: asyncio.StreamWriter, response: "_StreamResponse") -> None:
        """采用 HTTP chunked 逐块发送，SSE payload 本身不被重写或聚合。"""
        stream = response.stream
        try:
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/event-stream\r\n"
                b"Cache-Control: no-cache\r\n"
                b"Transfer-Encoding: chunked\r\n"
                b"Connection: close\r\n\r\n"
            )
            await writer.drain()
            for chunk in (response.first_chunk,):
                writer.write(f"{len(chunk):X}\r\n".encode("ascii") + chunk + b"\r\n")
                await writer.drain()
            async for chunk in stream:
                writer.write(f"{len(chunk):X}\r\n".encode("ascii") + chunk + b"\r\n")
                await writer.drain()
            writer.write(b"0\r\n\r\n")
            await writer.drain()
        finally:
            await stream.aclose()


class _Response:
    def __init__(self, status: int, code: str, message: bytes, headers: dict[str, str] | None = None) -> None:
        self._status = status
        self._code = code
        self._message = message
        self._headers = headers or {}

    def to_bytes(self) -> bytes:
        if self._status >= 400:
            body = json.dumps(
                {"error": {"code": self._code, "message": self._message.decode("ascii")}},
                separators=(",", ":"),
            ).encode("utf-8")
            headers = {"Content-Type": "application/json", **self._headers}
        else:
            body = self._message
            headers = dict(self._headers)
        headers["Content-Length"] = str(len(body))
        headers["Connection"] = "close"
        status_text = {
            200: "OK", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found",
            405: "Method Not Allowed", 411: "Length Required", 413: "Payload Too Large", 502: "Bad Gateway",
        }[self._status]
        lines = [f"HTTP/1.1 {self._status} {status_text}".encode("ascii")]
        lines.extend(f"{name}: {value}".encode("ascii") for name, value in headers.items())
        return b"\r\n".join(lines) + b"\r\n\r\n" + body


class _StreamResponse:
    def __init__(self, stream: AsyncGenerator[bytes, None], first_chunk: bytes) -> None:
        self.stream = stream
        self.first_chunk = first_chunk


def _parse_headers(raw_headers: bytes) -> tuple[str, str, dict[str, str]] | None:
    try:
        lines = raw_headers[:-4].split(b"\r\n")
        method, target, version = lines[0].decode("ascii").split(" ")
        if version != "HTTP/1.1" or not target.startswith("/") or "?" in target:
            return None
        headers: dict[str, str] = {}
        for line in lines[1:]:
            name, value = line.split(b":", 1)
            normalized_name = name.decode("ascii").lower()
            normalized_value = value.decode("ascii").strip()
            if not normalized_name or normalized_name in headers:
                return None
            headers[normalized_name] = normalized_value
    except (IndexError, UnicodeDecodeError, ValueError):
        return None
    return method, target, headers


def _parse_bearer_token(header: str | None) -> str | None:
    if header is None or not header.startswith("Bearer "):
        return None
    capability = header.removeprefix("Bearer ")
    if not capability or len(capability.encode("ascii", "ignore")) != len(capability) or len(capability) > _MAXIMUM_CAPABILITY_BYTES or any(character.isspace() for character in capability):
        return None
    return capability


def _endpoint(value: str) -> tuple[str, str] | None:
    prefix = "/v1/workspaces/"
    if not value.startswith(prefix):
        return None
    workspace_id, separator, suffix = value[len(prefix):].partition("/")
    if not separator or _WORKSPACE_ID.fullmatch(workspace_id) is None or suffix not in _SUPPORTED_ENDPOINTS:
        return None
    protocol = {
        "chat/completions": "openai_chat",
        "responses": "openai_responses",
        "messages": "anthropic_messages",
    }[suffix]
    return workspace_id, protocol


def _parse_content_length(header: str | None) -> int | None:
    if header is None or not header.isascii() or not header.isdecimal():
        return None
    return int(header)


def _parse_stream_flag(body: bytes) -> bool | None:
    try:
        document = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(document, dict):
        return None
    stream = document.get("stream", False)
    return stream if type(stream) is bool else None


def _parse_model_id(body: bytes) -> str | None:
    try:
        document = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(document, dict):
        return None
    model_id = document.get("model")
    return model_id if type(model_id) is str and _MODEL_ID.fullmatch(model_id) else None


def _broker_error_response(error: InferenceBrokerError) -> _Response:
    if str(error) == "broker request exceeds configured limit":
        return _Response(413, "request_too_large", b"request body too large")
    if str(error) in {"broker admission is expired", "broker credential is unavailable"}:
        return _Response(401, "invalid_authorization", b"invalid authorization")
    return _Response(502, "upstream_error", b"inference upstream is unavailable")
