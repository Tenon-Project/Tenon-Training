#!/usr/bin/env python3
"""把工作区 Git 的 SSH 流量经 sm-egress-proxy 的 CONNECT 隧道转发到指定主机端口。"""
from __future__ import annotations

import os
import re
import socket
import sys
import threading


_HOSTNAME = re.compile(
    r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
)
# CONNECT 响应头的硬上限，超出即判定对端异常。
_MAXIMUM_PROXY_RESPONSE_BYTES = 4096
# 双向转发的单块读写长度。
_CHUNK_BYTES = 64 * 1024


def _target() -> tuple[str, int]:
    """从命令行解析并校验隧道目标主机与端口。

    Returns:
        二元组 (主机名, 端口)。

    Raises:
        ValueError: 参数个数不符、主机名不合规或端口越界时抛出。
    """
    if len(sys.argv) != 3:
        raise ValueError("SSH proxy requires one host and one port")
    host, port_text = sys.argv[1], sys.argv[2]
    if (
        host != host.lower()
        or not (_HOSTNAME.fullmatch(host) or host == "localhost")
        or not port_text.isascii()
        or not port_text.isdigit()
    ):
        raise ValueError("SSH proxy target is invalid")
    port = int(port_text)
    if str(port) != port_text or not 1 <= port <= 65535:
        raise ValueError("SSH proxy target is invalid")
    return host, port


def _proxy_connect(host: str, port: int) -> tuple[socket.socket, bytes]:
    """通过 sm-egress-proxy 建立到目标的 CONNECT 隧道。

    Args:
        host: 隧道目标主机名。
        port: 隧道目标端口。

    Returns:
        二元组 (已建立隧道的连接, 响应头之后残留的字节)。

    Raises:
        ConnectionError: 对端提前关闭、响应超过硬上限或未返回 200 时抛出。
        OSError: 建连失败时抛出。
    """
    connection = socket.create_connection(("sm-egress-proxy", 3128), timeout=10)
    authority = f"{host}:{port}"
    connection.sendall(
        (
            f"CONNECT {authority} HTTP/1.1\r\n"
            f"Host: {authority}\r\n"
            "Connection: keep-alive\r\n\r\n"
        ).encode("ascii")
    )
    response = bytearray()
    while b"\r\n\r\n" not in response:
        chunk = connection.recv(_CHUNK_BYTES)
        if not chunk:
            raise ConnectionError("SSH proxy closed before CONNECT response")
        response.extend(chunk)
        if len(response) > _MAXIMUM_PROXY_RESPONSE_BYTES:
            raise ConnectionError("SSH proxy response exceeds the hard limit")
    header, remainder = bytes(response).split(b"\r\n\r\n", 1)
    if not header.startswith(b"HTTP/1.1 200 "):
        raise ConnectionError("SSH proxy rejected the CONNECT target")
    connection.settimeout(None)
    return connection, remainder


def _copy_stdin(connection: socket.socket) -> None:
    """在后台线程中把标准输入持续写入隧道，输入结束即半关闭连接。"""
    try:
        while data := os.read(sys.stdin.fileno(), _CHUNK_BYTES):
            connection.sendall(data)
        connection.shutdown(socket.SHUT_WR)
    except (BrokenPipeError, ConnectionError, OSError):
        pass


def main() -> int:
    """建立隧道并把标准输入输出与隧道双向对接。

    Returns:
        正常结束时返回 0。

    Raises:
        ValueError: 隧道目标非法时抛出。
        ConnectionError: CONNECT 握手被拒或对端异常时抛出。
        OSError: 读写标准流或隧道失败时抛出。
    """
    host, port = _target()
    connection, remainder = _proxy_connect(host, port)
    if remainder:
        os.write(sys.stdout.fileno(), remainder)
    sender = threading.Thread(
        target=_copy_stdin,
        args=(connection,),
        name="workspace-git-ssh-input",
        daemon=True,
    )
    sender.start()
    try:
        while data := connection.recv(_CHUNK_BYTES):
            os.write(sys.stdout.fileno(), data)
    finally:
        connection.close()
        sender.join(timeout=1)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ConnectionError, OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(70) from error
