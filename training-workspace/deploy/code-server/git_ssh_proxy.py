#!/usr/bin/env python3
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
_MAXIMUM_PROXY_RESPONSE_BYTES = 4096
_CHUNK_BYTES = 64 * 1024


def _target() -> tuple[str, int]:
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
    try:
        while data := os.read(sys.stdin.fileno(), _CHUNK_BYTES):
            connection.sendall(data)
        connection.shutdown(socket.SHUT_WR)
    except (BrokenPipeError, ConnectionError, OSError):
        pass


def main() -> int:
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
