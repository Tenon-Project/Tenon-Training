"""标准库实现的受限推理 Provider 转发器。"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
import ipaddress
import json
import ssl
from typing import Protocol, TypeAlias
from urllib.parse import urlsplit

from .broker import BrokerAdmission, InferenceBrokerError


_MAXIMUM_HEADER_BYTES = 16 * 1024
_STREAM_CHUNK_BYTES = 16 * 1024
_PROTOCOL_PATHS = {
    "openai_chat": "chat/completions",
    "openai_responses": "responses",
    "anthropic_messages": "messages",
}

#: 中转模式的协议路径。宿主中转端点是 /api/llm/relay/<path>，按路径识别
#: 客户端协议；契约路径带 v1/ 前缀（与上游供应商 API 一致）。
_RELAY_PROTOCOL_PATHS = {
    "openai_chat": "v1/chat/completions",
    "openai_responses": "v1/responses",
    "anthropic_messages": "v1/messages",
}


class _Writer(Protocol):
    def write(self, data: bytes) -> None: ...
    async def drain(self) -> None: ...
    def close(self) -> None: ...
    async def wait_closed(self) -> None: ...


Connection: TypeAlias = tuple[asyncio.StreamReader, _Writer]
Connect: TypeAlias = Callable[[str, int, str | None], Awaitable[Connection]]


class ProviderForwarder:
    """将已授权请求转发到 admission 指定的 HTTPS Provider。

    ``forward`` 仅处理固定长度 JSON 响应。当前 ``InferenceBroker`` 没有流式
    返回类型，因此流必须使用 ``forward_stream``；后者逐块产出上游字节，不会把
    上游响应整体缓冲为一个伪流。
    """

    def __init__(
        self,
        *,
        connect_timeout_seconds: int = 10,
        read_timeout_seconds: int = 30,
        connect: Connect | None = None,
    ) -> None:
        if (
            type(connect_timeout_seconds) is not int
            or type(read_timeout_seconds) is not int
            or not 1 <= connect_timeout_seconds <= 120
            or not 1 <= read_timeout_seconds <= 120
        ):
            raise ValueError("provider forwarder timeout is invalid")
        self._connect_timeout_seconds = connect_timeout_seconds
        self._read_timeout_seconds = read_timeout_seconds
        self._connect = connect or _connect_tls

    async def forward(
        self,
        admission: BrokerAdmission,
        api_key: str,
        body: bytes,
        stream: bool,
    ) -> tuple[bytes, Mapping[str, int]]:
        """转发非流式 JSON 请求并返回原始 JSON 与规范化 token usage。"""
        target, request = _request_for(admission, api_key, body, stream)
        if stream:
            raise InferenceBrokerError("streaming requires forward_stream")
        try:
            return await asyncio.wait_for(
                self._forward_fixed(target, request, admission.max_response_bytes),
                timeout=admission.max_stream_seconds,
            )
        except InferenceBrokerError:
            raise
        except TimeoutError:
            raise InferenceBrokerError("upstream inference timed out") from None
        except (OSError, ssl.SSLError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError):
            raise InferenceBrokerError("upstream inference failed") from None
        except Exception:
            raise InferenceBrokerError("upstream inference failed") from None

    async def forward_stream(
        self,
        admission: BrokerAdmission,
        api_key: str,
        body: bytes,
        stream: bool = True,
    ) -> AsyncIterator[bytes]:
        """逐块产生流式上游响应；调用方中断迭代时也会关闭 TLS 连接。"""
        target, request = _request_for(admission, api_key, body, stream)
        if not stream:
            raise InferenceBrokerError("streaming request flag is required")
        reader: asyncio.StreamReader | None = None
        writer: _Writer | None = None
        deadline = asyncio.get_running_loop().time() + admission.max_stream_seconds
        try:
            reader, writer = await self._open_and_send(target, request, deadline)
            status, headers = await self._read_headers(reader, deadline)
            _require_success(status)
            transfer_encoding = headers.get("transfer-encoding")
            content_length = headers.get("content-length")
            if transfer_encoding == "chunked" and content_length is None:
                async for chunk in self._chunked_body(reader, admission.max_response_bytes, deadline):
                    yield chunk
                return
            if transfer_encoding is not None:
                raise InferenceBrokerError("upstream response is invalid")
            if content_length is None or not content_length.isdecimal():
                raise InferenceBrokerError("upstream response is invalid")
            remaining = int(content_length)
            if remaining > admission.max_response_bytes:
                raise InferenceBrokerError("upstream response exceeds configured limit")
            while remaining:
                chunk = await self._read_with_deadline(reader.read(min(remaining, _STREAM_CHUNK_BYTES)), deadline)
                if not chunk:
                    raise InferenceBrokerError("upstream response is invalid")
                remaining -= len(chunk)
                yield chunk
        except InferenceBrokerError:
            raise
        except TimeoutError:
            raise InferenceBrokerError("upstream inference timed out") from None
        except (OSError, ssl.SSLError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError):
            raise InferenceBrokerError("upstream inference failed") from None
        except Exception:
            raise InferenceBrokerError("upstream inference failed") from None
        finally:
            if writer is not None:
                writer.close()
                try:
                    await writer.wait_closed()
                except (OSError, ssl.SSLError):
                    pass

    async def _forward_fixed(
        self,
        target: "_Target",
        request: bytes,
        maximum_response_bytes: int,
    ) -> tuple[bytes, Mapping[str, int]]:
        reader, writer = await self._open_and_send(
            target, request, asyncio.get_running_loop().time() + self._read_timeout_seconds
        )
        try:
            status, headers = await self._read_headers(
                reader, asyncio.get_running_loop().time() + self._read_timeout_seconds
            )
            _require_success(status)
            if headers.get("transfer-encoding") is not None:
                raise InferenceBrokerError("upstream response is invalid")
            content_length = headers.get("content-length")
            if content_length is None or not content_length.isdecimal():
                raise InferenceBrokerError("upstream response is invalid")
            body_length = int(content_length)
            if body_length > maximum_response_bytes:
                raise InferenceBrokerError("upstream response exceeds configured limit")
            response = await self._read_with_deadline(
                reader.readexactly(body_length), asyncio.get_running_loop().time() + self._read_timeout_seconds
            )
            if _media_type(headers.get("content-type")) != "application/json":
                raise InferenceBrokerError("upstream response is invalid")
            return response, _usage_from_json(response)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (OSError, ssl.SSLError):
                pass

    async def _open_and_send(self, target: "_Target", request: bytes, deadline: float) -> Connection:
        remaining = self._remaining(deadline)
        reader, writer = await asyncio.wait_for(
            self._connect(target.host, target.port, target.host),
            timeout=min(self._connect_timeout_seconds, remaining),
        )
        writer.write(request)
        await asyncio.wait_for(writer.drain(), timeout=min(self._connect_timeout_seconds, self._remaining(deadline)))
        return reader, writer

    async def _read_headers(self, reader: asyncio.StreamReader, deadline: float) -> tuple[int, dict[str, str]]:
        raw_headers = await self._read_with_deadline(reader.readuntil(b"\r\n\r\n"), deadline)
        if len(raw_headers) > _MAXIMUM_HEADER_BYTES:
            raise InferenceBrokerError("upstream response is invalid")
        try:
            lines = raw_headers[:-4].decode("ascii").split("\r\n")
            version, status_text, _reason = lines[0].split(" ", 2)
            status = int(status_text)
        except (UnicodeDecodeError, ValueError, IndexError):
            raise InferenceBrokerError("upstream response is invalid") from None
        if version != "HTTP/1.1" or not 100 <= status <= 599:
            raise InferenceBrokerError("upstream response is invalid")
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if not line or ":" not in line:
                raise InferenceBrokerError("upstream response is invalid")
            name, value = line.split(":", 1)
            normalized = name.lower()
            if not name.isascii() or not normalized or normalized in headers:
                raise InferenceBrokerError("upstream response is invalid")
            headers[normalized] = value.strip()
        return status, headers

    async def _chunked_body(self, reader: asyncio.StreamReader, maximum_bytes: int, deadline: float) -> AsyncIterator[bytes]:
        delivered = 0
        while True:
            line = await self._read_with_deadline(reader.readuntil(b"\r\n"), deadline)
            try:
                size_text = line[:-2].split(b";", 1)[0]
                chunk_size = int(size_text, 16)
            except ValueError:
                raise InferenceBrokerError("upstream response is invalid") from None
            if chunk_size < 0 or delivered + chunk_size > maximum_bytes:
                raise InferenceBrokerError("upstream response exceeds configured limit")
            if chunk_size == 0:
                trailer = await self._read_with_deadline(reader.readuntil(b"\r\n"), deadline)
                if trailer != b"\r\n":
                    raise InferenceBrokerError("upstream response is invalid")
                return
            chunk = await self._read_with_deadline(reader.readexactly(chunk_size), deadline)
            ending = await self._read_with_deadline(reader.readexactly(2), deadline)
            if ending != b"\r\n":
                raise InferenceBrokerError("upstream response is invalid")
            delivered += chunk_size
            yield chunk

    async def _read_with_deadline(self, operation: Awaitable[object], deadline: float):
        return await asyncio.wait_for(operation, timeout=min(self._read_timeout_seconds, self._remaining(deadline)))

    @staticmethod
    def _remaining(deadline: float) -> float:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise TimeoutError
        return remaining


class _Target(Protocol):
    host: str
    port: int
    path: str


class _ParsedTarget:
    def __init__(self, host: str, port: int, path: str) -> None:
        self.host = host
        self.port = port
        self.path = path


def _request_for(admission: BrokerAdmission, api_key: str, body: bytes, stream: bool) -> tuple[_ParsedTarget, bytes]:
    if not isinstance(admission, BrokerAdmission) or type(body) is not bytes or type(stream) is not bool:
        raise InferenceBrokerError("provider forward request is invalid")
    if len(body) > admission.max_request_bytes:
        raise InferenceBrokerError("broker request exceeds configured limit")
    target = _target_from_admission(admission)
    _validate_api_key(api_key)
    host_header = target.host if target.port == 443 else f"{target.host}:{target.port}"
    if admission.relay:
        # 中转模式：宿主只认一次性/会话票据头，不看 Bearer。凭据位置传的
        # 是宿主签发的会话票据，不是上游 API key——明文 key 从不出宿主。
        auth_header = f"X-LLM-Relay-Ticket: {api_key}"
    else:
        auth_header = f"Authorization: Bearer {api_key}"
    headers = (
        f"POST {target.path} HTTP/1.1\r\n"
        f"Host: {host_header}\r\n"
        f"{auth_header}\r\n"
        "Accept: application/json\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n"
    )
    return target, headers.encode("ascii") + body


def _target_from_admission(admission: BrokerAdmission) -> _ParsedTarget:
    try:
        parsed = urlsplit(admission.base_url)
        port = parsed.port or 443
    except ValueError:
        raise InferenceBrokerError("provider admission URL is invalid") from None
    host = parsed.hostname
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not 1 <= port <= 65535
    ):
        raise InferenceBrokerError("provider admission URL is invalid")
    try:
        ascii_host = host.encode("idna").decode("ascii")
        ipaddress.ip_address(ascii_host.rstrip("."))
    except ValueError:
        pass
    except UnicodeError:
        raise InferenceBrokerError("provider admission URL is invalid") from None
    else:
        # 原契约：目标必须是域名（字面 IP 反而拒绝）——与受限 egress 代理的
        # 域名白名单语义配套。relay 模式目标同样是宿主域名，共用此校验。
        raise InferenceBrokerError("provider admission URL is invalid")
    base_path = parsed.path.rstrip("/")
    if not base_path:
        base_path = ""
    if not base_path.startswith("/") or not base_path.isascii() or any(ord(character) < 32 for character in base_path):
        raise InferenceBrokerError("provider admission URL is invalid")
    protocol_paths = _RELAY_PROTOCOL_PATHS if admission.relay else _PROTOCOL_PATHS
    protocol_path = protocol_paths.get(admission.protocol)
    if protocol_path is None:
        raise InferenceBrokerError("provider admission URL is invalid")
    return _ParsedTarget(ascii_host, port, f"{base_path}/{protocol_path}")


def _validate_api_key(api_key: str) -> None:
    if (
        not isinstance(api_key, str)
        or not api_key
        or len(api_key) > 16 * 1024
        or not api_key.isascii()
        or any(ord(character) < 33 or ord(character) > 126 for character in api_key)
    ):
        raise InferenceBrokerError("provider credential is invalid")


def _require_success(status: int) -> None:
    if 300 <= status < 400:
        raise InferenceBrokerError("upstream redirect is not allowed")
    if not 200 <= status < 300:
        raise InferenceBrokerError("upstream returned an error")


def _media_type(value: str | None) -> str:
    return value.split(";", 1)[0].strip().lower() if value is not None else ""


def _usage_from_json(response: bytes) -> Mapping[str, int]:
    try:
        document = json.loads(response.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise InferenceBrokerError("upstream response is invalid") from None
    if not isinstance(document, dict):
        raise InferenceBrokerError("upstream response is invalid")
    usage = document.get("usage")
    if usage is None:
        return {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    if not isinstance(usage, dict):
        raise InferenceBrokerError("upstream usage is invalid")
    input_tokens = _usage_value(usage, "input_tokens", "prompt_tokens")
    output_tokens = _usage_value(usage, "output_tokens", "completion_tokens")
    calculated_total = input_tokens + output_tokens
    # The control plane treats total_tokens as an invariant rather than a hint.
    # Providers may omit it, but a supplied, conflicting value must never turn a
    # successful upstream response into an invalid accounting record later.
    if "total_tokens" in usage:
        total_tokens = usage["total_tokens"]
        if type(total_tokens) is not int or total_tokens < 0 or total_tokens != calculated_total:
            raise InferenceBrokerError("upstream usage is invalid")
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": calculated_total,
    }


def _usage_value(usage: Mapping[str, object], primary: str, fallback: str) -> int:
    value = usage.get(primary, usage.get(fallback, 0))
    if type(value) is not int or value < 0:
        raise InferenceBrokerError("upstream usage is invalid")
    return value


async def _connect_tls(host: str, port: int, server_hostname: str | None) -> Connection:
    return await asyncio.open_connection(
        host=host,
        port=port,
        ssl=ssl.create_default_context(),
        server_hostname=server_hostname,
        limit=_MAXIMUM_HEADER_BYTES + 1,
    )


__all__ = ("ProviderForwarder",)
