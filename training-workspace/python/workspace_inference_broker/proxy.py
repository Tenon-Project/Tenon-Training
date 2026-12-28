"""Broker 专用 HTTP CONNECT 出站适配器。

Broker 不直接加入可出网网络；其 TLS 上游连接必须通过仅暴露给 Broker
sidecar 的 egress proxy。这里不读取环境代理变量，避免意外回退到直连。
"""
from __future__ import annotations

import asyncio
import ssl
from collections.abc import Awaitable, Callable

from .broker import InferenceBrokerError


# 建立到代理的原始双向流连接的回调类型。
ProxyOpen = Callable[[str, int], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]


def connector(*, host: str, port: int = 3128, open_connection: ProxyOpen | None = None):
    """构造经 egress proxy 建立上游 TLS 连接的连接器。

    Args:
        host: egress proxy 主机名，不得为空或含空白字符。
        port: egress proxy 端口，缺省 3128。
        open_connection: 底层连接回调，缺省使用 asyncio.open_connection。

    Returns:
        异步连接回调，签名为 (target_host, target_port, server_name)。

    Raises:
        ValueError: proxy 主机或端口非法。
    """
    if not isinstance(host, str) or not host or any(character.isspace() for character in host):
        raise ValueError("broker egress proxy host is invalid")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("broker egress proxy port is invalid")
    opener = open_connection or asyncio.open_connection

    async def connect(target_host: str, target_port: int, server_name: str | None):
        """向 proxy 发起 CONNECT 并在 Established 隧道上升级为 TLS。

        Args:
            target_host: 上游推理服务主机名。
            target_port: 上游端口。
            server_name: TLS SNI，必须与 target_host 完全一致。

        Returns:
            已建立 TLS 的双向流读写对象。

        Raises:
            InferenceBrokerError: 目标参数非法、CONNECT 被拒，或连接/握手过程失败。
        """
        if (
            not isinstance(target_host, str) or not target_host
            or type(target_port) is not int or not 1 <= target_port <= 65535
            or server_name != target_host
        ):
            raise InferenceBrokerError("provider egress target is invalid")
        writer: asyncio.StreamWriter | None = None
        try:
            reader, writer = await opener(host, port)
            writer.write(
                f"CONNECT {target_host}:{target_port} HTTP/1.1\r\nHost: {target_host}:{target_port}\r\n\r\n".encode("ascii")
            )
            await writer.drain()
            header = await reader.readuntil(b"\r\n\r\n")
            if len(header) > 16 * 1024 or not header.startswith(b"HTTP/1.1 200 "):
                raise InferenceBrokerError("provider egress was rejected")
            await writer.start_tls(ssl.create_default_context(), server_hostname=target_host)
            return reader, writer
        except InferenceBrokerError:
            if writer is not None:
                writer.close()
            raise
        except (OSError, ssl.SSLError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError):
            if writer is not None:
                writer.close()
            raise InferenceBrokerError("provider egress is unavailable") from None

    return connect


__all__ = ("connector",)
