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


# 响应头允许的最大字节数，超出即判定上游响应非法。
_MAXIMUM_HEADER_BYTES = 16 * 1024
# 流式转发时单块读取的字节数。
_STREAM_CHUNK_BYTES = 16 * 1024
# 直连上游模式下各协议对应的 API 路径。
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
    """写入侧连接能力协议，用于在测试中替换真实 StreamWriter。"""

    def write(self, data: bytes) -> None:
        """写入字节到连接缓冲。"""
        ...
    async def drain(self) -> None:
        """等待缓冲写入完成。"""
        ...
    def close(self) -> None:
        """关闭连接写入侧。"""
        ...
    async def wait_closed(self) -> None:
        """等待连接完全关闭。"""
        ...


# 已建立的连接与建立连接的回调类型。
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
        """保存连接与读取超时，并确定底层连接实现。

        Args:
            connect_timeout_seconds: 建连超时秒数，取值 1 到 120。
            read_timeout_seconds: 读取超时秒数，取值 1 到 120。
            connect: 连接回调，缺省使用直连 TLS 实现。

        Raises:
            ValueError: 任一超时不是 1 到 120 的整数。
        """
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
        """转发非流式 JSON 请求并返回原始 JSON 与规范化 token usage。

        Args:
            admission: 本次请求的准入记录。
            api_key: 上游凭据；中转模式下为宿主签发的会话票据。
            body: 原始请求体。
            stream: 流式标记，此处必须为 False。

        Returns:
            上游原始响应体与规范化用量字典。

        Raises:
            InferenceBrokerError: 请求为流式、超时、连接或 TLS 失败、状态码非 2xx、
                响应超限或类型不符，或用量字段非法。
        """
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
        """逐块产生流式上游响应；调用方中断迭代时也会关闭 TLS 连接。

        Args:
            admission: 本次请求的准入记录。
            api_key: 上游凭据；中转模式下为宿主签发的会话票据。
            body: 原始请求体。
            stream: 流式标记，此处必须为 True。

        Yields:
            上游逐块返回的原始字节。

        Raises:
            InferenceBrokerError: 流式标记缺失、超时、连接或 TLS 失败、状态码非 2xx、
                分块编码非法、响应超限或提前断流。
        """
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
        """按 Content-Length 读取定长 JSON 响应并解析用量，无论成败都关闭连接。

        Args:
            target: 已解析的上游目标。
            request: 完整的 HTTP 请求字节。
            maximum_response_bytes: 响应体字节上限。

        Returns:
            原始响应体与规范化用量字典。

        Raises:
            InferenceBrokerError: 状态码非 2xx、传输编码非法、Content-Length 缺失或
                超限、Content-Type 非 JSON，或响应体无法解析为 JSON 对象。
        """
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
        """在建连超时与整体截止时间的较小窗口内建立连接并写出请求。

        Args:
            target: 已解析的上游目标。
            request: 完整的 HTTP 请求字节。
            deadline: 事件循环时间基准的整体截止时间。

        Returns:
            已写出请求的双向流连接。

        Raises:
            TimeoutError: 建连或写出超过允许的窗口。
        """
        remaining = self._remaining(deadline)
        reader, writer = await asyncio.wait_for(
            self._connect(target.host, target.port, target.host),
            timeout=min(self._connect_timeout_seconds, remaining),
        )
        writer.write(request)
        await asyncio.wait_for(writer.drain(), timeout=min(self._connect_timeout_seconds, self._remaining(deadline)))
        return reader, writer

    async def _read_headers(self, reader: asyncio.StreamReader, deadline: float) -> tuple[int, dict[str, str]]:
        """读取并严格校验 HTTP/1.1 响应头。

        Args:
            reader: 上游读取流。
            deadline: 整体截止时间。

        Returns:
            状态码与键名已小写化的响应头字典。

        Raises:
            InferenceBrokerError: 响应头超限、无法按 ASCII 解析、版本非 HTTP/1.1、
                状态码越界，或存在非法/重复的头字段。
        """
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
        """按 chunked 传输编码逐块产出响应体，并强制总量上限。

        Args:
            reader: 上游读取流。
            maximum_bytes: 累计字节上限。
            deadline: 整体截止时间。

        Yields:
            每个分块的原始字节。

        Raises:
            InferenceBrokerError: 分块长度无法解析为十六进制、累计超限，或分块结尾
                与终止块之后的 trailer 不是 CRLF。
        """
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
        """在读取超时与整体截止时间的较小窗口内等待一次读操作。"""
        return await asyncio.wait_for(operation, timeout=min(self._read_timeout_seconds, self._remaining(deadline)))

    @staticmethod
    def _remaining(deadline: float) -> float:
        """返回距整体截止时间的剩余秒数。

        Raises:
            TimeoutError: 已过期或恰好到期。
        """
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise TimeoutError
        return remaining


class _Target(Protocol):
    """上游目标的结构协议：主机、端口与请求路径。"""

    host: str
    port: int
    path: str


class _ParsedTarget:
    """由准入记录解析出的不可变上游目标。"""

    def __init__(self, host: str, port: int, path: str) -> None:
        """保存已校验的主机、端口与路径。"""
        self.host = host
        self.port = port
        self.path = path


def _request_for(admission: BrokerAdmission, api_key: str, body: bytes, stream: bool) -> tuple[_ParsedTarget, bytes]:
    """构造发往上游的完整 HTTP 请求字节。

    Args:
        admission: 准入记录，决定目标地址、鉴权方式与请求体上限。
        api_key: 上游凭据或中转票据。
        body: 原始请求体。
        stream: 流式标记。

    Returns:
        解析后的目标与请求头拼的请求体字节。

    Raises:
        InferenceBrokerError: 参数类型不符、请求体超限、凭据非法或准入 URL 非法。
    """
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
    """把准入记录中的 base_url 解析为受约束的上游目标。

    目标必须是域名而非字面 IP，与受限 egress 代理的域名白名单语义配套。

    Args:
        admission: 准入记录。

    Returns:
        含 ASCII 化主机、端口与拼接协议路径的目标对象。

    Raises:
        InferenceBrokerError: URL 无法解析、scheme 非 HTTPS、带凭据/查询/片段、
            端口越界、主机是字面 IP、基础路径非法，或协议不在映射表中。
    """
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
    """校验凭据是非空、可放入 HTTP 头的纯 ASCII 可打印字符串。

    Args:
        api_key: 上游凭据或中转票据。

    Raises:
        InferenceBrokerError: 凭据为空、超过 16 KiB、含非 ASCII 字符或控制字符。
    """
    if (
        not isinstance(api_key, str)
        or not api_key
        or len(api_key) > 16 * 1024
        or not api_key.isascii()
        or any(ord(character) < 33 or ord(character) > 126 for character in api_key)
    ):
        raise InferenceBrokerError("provider credential is invalid")


def _require_success(status: int) -> None:
    """要求上游状态码落在 2xx，并明确拒绝重定向。

    Args:
        status: 上游返回的状态码。

    Raises:
        InferenceBrokerError: 状态码为 3xx（不允许跳转）或非 2xx。
    """
    if 300 <= status < 400:
        raise InferenceBrokerError("upstream redirect is not allowed")
    if not 200 <= status < 300:
        raise InferenceBrokerError("upstream returned an error")


def _media_type(value: str | None) -> str:
    """从 Content-Type 头中取出小写的主类型，缺省返回空串。"""
    return value.split(";", 1)[0].strip().lower() if value is not None else ""


def _usage_from_json(response: bytes) -> Mapping[str, int]:
    """从上游 JSON 响应中解析并规范化 token 用量。

    Args:
        response: 上游原始响应体。

    Returns:
        含 input_tokens、output_tokens、total_tokens 的字典；上游未给出 usage 时全为 0。

    Raises:
        InferenceBrokerError: 响应无法解析为 JSON 对象、usage 类型非法、
            token 数为负，或上游给出的 total_tokens 与计算值冲突。
    """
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
    # 控制面把 total_tokens 当作不变量而非提示。上游可以省略该字段，但一旦
    # 给出且与计算值冲突，就必须在此拦下——否则一次成功的上游响应会在后续
    # 变成一条非法的计量记录。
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
    """按主键与兼容别名取一个非负整数 token 计数。

    Args:
        usage: 上游 usage 字典。
        primary: 首选键名。
        fallback: 兼容别名键名。

    Returns:
        取到的非负整数，缺失时按 0 处理。

    Raises:
        InferenceBrokerError: 取到的值不是整数或为负数。
    """
    value = usage.get(primary, usage.get(fallback, 0))
    if type(value) is not int or value < 0:
        raise InferenceBrokerError("upstream usage is invalid")
    return value


async def _connect_tls(host: str, port: int, server_hostname: str | None) -> Connection:
    """使用默认信任库建立到上游的 TLS 连接。

    Args:
        host: 上游主机名。
        port: 上游端口。
        server_hostname: TLS SNI 与证书校验用的主机名。

    Returns:
        已建立 TLS 的双向流连接。
    """
    return await asyncio.open_connection(
        host=host,
        port=port,
        ssl=ssl.create_default_context(),
        server_hostname=server_hostname,
        limit=_MAXIMUM_HEADER_BYTES + 1,
    )


__all__ = ("ProviderForwarder",)
