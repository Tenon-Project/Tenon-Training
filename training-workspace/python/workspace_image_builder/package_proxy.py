"""Builder-only HTTPS CONNECT egress for vetted vendor package hosts.

Run on a dedicated dual-homed proxy, bound only to its internal execution IP.
The BuildKit worker has no direct external/production network route.
"""
from __future__ import annotations

import asyncio
import ipaddress
import os
import socket

from workspace_runtime_agent.egress_proxy import (
    EgressPolicy,
    EgressRejected,
    parse_connect_request,
    require_tls_server_name,
)

# Exact upstream names, not wildcard domains. Operator config may only narrow
# this set. Add a vendor redirect hostname only after separate verification.
VENDOR_HOSTS = frozenset({
    "pypi.org",
    "files.pythonhosted.org",
    "packages.wolfi.dev",
    # Ubuntu official signed package repositories; operator must opt in.
    "archive.ubuntu.com",
    "security.ubuntu.com",
    "ports.ubuntu.com",
    "registry.npmjs.org",
    "open-vsx.org",
})
SCANNER_HOSTS = frozenset({"ghcr.io", "pkg-containers.githubusercontent.com"})
_MAX_HEADERS = 16 * 1024
_MAX_TLS_RECORD = 64 * 1024
_CONNECTIONS = 8
_BYTES_PER_SECOND = 4 * 1024 * 1024


def public_address(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return (
        ip.is_global and not ip.is_multicast and not ip.is_reserved
        and not ip.is_private and not ip.is_loopback and not ip.is_link_local
        and not ip.is_unspecified
        and not (isinstance(ip, ipaddress.IPv6Address)
                 and (ip.ipv4_mapped is not None or ip.scope_id is not None))
    )


async def resolve_public(host: str, port: int, resolver=None) -> tuple[tuple[int, str], ...]:
    """Reject mixed or non-public answers and pin numeric addresses.

    Never resolve the hostname again at connection time (DNS rebinding).
    """
    if host not in VENDOR_HOSTS | SCANNER_HOSTS or port != 443:
        raise EgressRejected("package destination is outside policy")
    if resolver is None:
        resolver = asyncio.get_running_loop().getaddrinfo
    rows = await asyncio.wait_for(
        resolver(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP), 10
    )
    result: list[tuple[int, str]] = []
    for family, _type, _protocol, _canonical, sockaddr in rows:
        if family not in (socket.AF_INET, socket.AF_INET6):
            raise EgressRejected("invalid package DNS answer")
        address = sockaddr[0]
        if not public_address(address):
            raise EgressRejected("package DNS resolves to a non-public address")
        item = family, str(ipaddress.ip_address(address))
        if item not in result:
            result.append(item)
    if not result or len(result) > 32:
        raise EgressRejected("invalid package DNS answer count")
    return tuple(result)


def package_policy(hosts: frozenset[str], profile: str = "packages") -> EgressPolicy:
    allowed = {"packages": VENDOR_HOSTS, "scanner": SCANNER_HOSTS}.get(profile, frozenset())
    if not hosts or not hosts <= allowed:
        raise ValueError("operator package hosts must be an exact vendor subset")
    return EgressPolicy(hosts, frozenset({443}), frozenset(), (), _BYTES_PER_SECOND, _CONNECTIONS)


def parse_package_connect(request: bytes, policy: EgressPolicy):
    # Python 3.11 CONNECT clients legitimately use HTTP/1.0. Normalize only
    # that exact request-line version before the existing strict parser.
    line, sep, rest = request.partition(b"\r\n")
    if sep and line.endswith(b" HTTP/1.0"):
        request = line[:-8] + b"HTTP/1.1" + sep + rest
    return parse_connect_request(request, policy)


class PackageProxy:
    def __init__(self, policy: EgressPolicy):
        self.policy = policy
        self.active = 0
        self.lock = asyncio.Lock()

    async def _connect(self, candidates: tuple[tuple[int, str], ...]):
        for family, address in candidates[:4]:
            try:
                return await asyncio.wait_for(
                    asyncio.open_connection(address, 443, family=family, flags=socket.AI_NUMERICHOST), 5
                )
            except (OSError, asyncio.TimeoutError):
                continue
        raise EgressRejected("package destination unavailable")

    @staticmethod
    async def _pump(reader, writer):
        while chunk := await asyncio.wait_for(reader.read(64 * 1024), 120):
            writer.write(chunk)
            await writer.drain()
            await asyncio.sleep(len(chunk) / _BYTES_PER_SECOND)

    async def handle(self, reader, writer):
        upstream = None
        admitted = False
        tunnel = False
        try:
            async with self.lock:
                if self.active >= _CONNECTIONS:
                    raise EgressRejected("package proxy connection limit")
                self.active += 1
                admitted = True
            request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            if len(request) > _MAX_HEADERS:
                raise EgressRejected("package proxy request too large")
            target = parse_package_connect(request, self.policy)
            candidates = await resolve_public(target.host, target.port)
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            tunnel = True
            header = await asyncio.wait_for(reader.readexactly(5), 10)
            length = int.from_bytes(header[3:5], "big")
            if not 4 <= length <= _MAX_TLS_RECORD:
                raise EgressRejected("invalid TLS record")
            first = header + await asyncio.wait_for(reader.readexactly(length), 10)
            require_tls_server_name(first, target)
            remote_reader, upstream = await self._connect(candidates)
            upstream.write(first)
            await upstream.drain()
            tasks = [asyncio.create_task(self._pump(reader, upstream)),
                     asyncio.create_task(self._pump(remote_reader, writer))]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        except (EgressRejected, asyncio.IncompleteReadError, asyncio.LimitOverrunError,
                asyncio.TimeoutError, OSError):
            if not tunnel:
                try:
                    writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                    await writer.drain()
                except OSError:
                    pass
        finally:
            if upstream is not None:
                upstream.close()
            writer.close()
            if admitted:
                async with self.lock:
                    self.active -= 1


async def main():
    hosts = frozenset(os.environ.get("WORKSPACE_PACKAGE_PROXY_HOSTS", "").split(","))
    bind = ipaddress.ip_address(os.environ["WORKSPACE_PACKAGE_PROXY_BIND"])
    if not bind.is_private or bind.is_loopback or bind.is_link_local or bind.is_unspecified:
        raise ValueError("package proxy must bind an explicit private execution IP")
    proxy = PackageProxy(package_policy(hosts, os.environ.get("WORKSPACE_PACKAGE_PROXY_PROFILE", "packages")))
    server = await asyncio.start_server(proxy.handle, str(bind), 3128, limit=_MAX_HEADERS)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
