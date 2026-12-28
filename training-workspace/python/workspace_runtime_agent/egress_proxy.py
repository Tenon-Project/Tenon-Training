#!/usr/bin/env python3
from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import socket
from dataclasses import dataclass
from typing import Mapping
from urllib.parse import urlsplit


_HOSTNAME = re.compile(
    r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
)
_MAXIMUM_HEADER_BYTES = 16 * 1024
_MAXIMUM_TLS_RECORD_BYTES = 64 * 1024
_CHUNK_BYTES = 64 * 1024
_INGRESS_TARGET = re.compile(r"^sm-ws-[0-9a-f-]{36}-[1-9][0-9]*$")
# Public-web grants are separate from the administrator’s explicit host×port
# allowlist, and never make a literal IP, local hostname or raw tunnel public.
def _public_web_hostname(host: str) -> bool:
    return (
        _HOSTNAME.fullmatch(host) is not None
        and _ip_text(host) is None
        and not host.endswith((".localhost", ".local", ".internal", ".test", ".invalid", ".example"))
    )



class EgressRejected(ValueError):
    pass


def _valid_hostname(value: str) -> bool:
    # RFC 6761 reserves localhost and every name below .localhost for
    # loopback.  They never expand the proxy's reach beyond its own container,
    # but must remain valid in loopback-only development Runtime templates.
    return (
        value == "localhost"
        or value.endswith(".localhost")
        or _HOSTNAME.fullmatch(value) is not None
    )


def _ip_text(value: str) -> str | None:
    """Return the canonical form of an IP literal, or ``None``.

    Bracketed spelling (``[fe80::1]``) is accepted because that is how an IPv6
    address appears inside a ``host:port`` authority.
    """
    try:
        return str(ipaddress.ip_address(value.strip("[]")))
    except ValueError:
        return None


def _valid_host(value: str) -> bool:
    return _valid_hostname(value) or _ip_text(value) is not None


def _normalize_host(value: str) -> str:
    canonical = _ip_text(value)
    return canonical if canonical is not None else value


def _split_authority(value: str) -> tuple[str, str] | None:
    """Split a ``host:port`` authority, keeping IPv6 literals intact.

    An IPv6 address contains its own colons, so the plain ``rsplit`` rule only
    works for hostnames and dotted-quad addresses; a bracketed IPv6 literal is
    split on the closing bracket instead.
    """
    if value.startswith("["):
        host, separator, port_text = value.partition("]:")
        if not separator:
            return None
        return f"{host}]", port_text
    if value.count(":") != 1:
        return None
    host, port_text = value.rsplit(":", 1)
    return host, port_text


@dataclass(frozen=True)
class EgressPolicy:
    allowed_hosts: frozenset[str]
    allowed_ports: frozenset[int]
    raw_connect_targets: frozenset["ConnectTarget"]
    host_gateway_map: tuple[tuple[str, str], ...]
    bytes_per_second: int
    maximum_connections: int
    public_web: bool = False

    @classmethod
    def from_environment(cls, environment: Mapping[str, str]) -> "EgressPolicy":
        fields = {
            "SM_EGRESS_ALLOWED_HOSTS",
            "SM_EGRESS_ALLOWED_PORTS",
            "SM_EGRESS_RAW_CONNECT_TARGETS",
            "SM_EGRESS_BPS",
            "SM_EGRESS_MAX_CONNECTIONS",
        }
        values = {}
        for field in fields:
            value = environment.get(field)
            if not isinstance(value, str) or value != value.strip():
                raise ValueError(f"{field} is invalid")
            values[field] = value
        hosts = tuple(item for item in values["SM_EGRESS_ALLOWED_HOSTS"].split(",") if item)
        if len(hosts) > 128 or len(set(hosts)) != len(hosts):
            raise ValueError("egress allowed hosts are invalid")
        normalized_hosts: list[str] = []
        for host in hosts:
            if host != host.lower() or not _valid_host(host):
                raise ValueError("egress allowed hosts are invalid")
            normalized_hosts.append(_normalize_host(host))
        hosts = tuple(normalized_hosts)
        if len(set(hosts)) != len(hosts):
            raise ValueError("egress allowed hosts are invalid")
        ports = cls._integers(
            values["SM_EGRESS_ALLOWED_PORTS"],
            field="egress allowed ports",
            minimum=1,
            maximum=65535,
            maximum_items=128,
            allow_empty=True,
        )
        bps = cls._integer(
            values["SM_EGRESS_BPS"],
            field="egress BPS",
            minimum=1,
            maximum=10 * 1024**3,
        )
        connections = cls._integer(
            values["SM_EGRESS_MAX_CONNECTIONS"],
            field="egress maximum connections",
            minimum=1,
            maximum=65535,
        )
        if bool(hosts) != bool(ports):
            raise ValueError("egress host and port allowlists must both be empty or non-empty")
        raw_targets = cls._targets(
            values["SM_EGRESS_RAW_CONNECT_TARGETS"],
            allowed_hosts=frozenset(hosts),
            allowed_ports=frozenset(ports),
        )
        host_gateway_map = cls._host_gateway_map(
            environment.get("SM_EGRESS_HOST_GATEWAY_MAP", ""),
            allowed_hosts=frozenset(hosts),
        )
        public_web = environment.get("SM_EGRESS_PUBLIC_WEB", "")
        if public_web not in {"", "1"} or (
            public_web == "1" and (not hosts or environment.get("SM_EGRESS_MODE") == "egress_only")
        ):
            raise ValueError("SM_EGRESS_PUBLIC_WEB is invalid")
        return cls(
            allowed_hosts=frozenset(hosts),
            allowed_ports=frozenset(ports),
            raw_connect_targets=frozenset(raw_targets),
            host_gateway_map=host_gateway_map,
            bytes_per_second=bps,
            maximum_connections=connections,
            public_web=public_web == "1",
        )

    @staticmethod
    def _integer(value: str, *, field: str, minimum: int, maximum: int) -> int:
        if not value.isascii() or not value.isdigit():
            raise ValueError(f"{field} is invalid")
        parsed = int(value)
        if str(parsed) != value or not minimum <= parsed <= maximum:
            raise ValueError(f"{field} is invalid")
        return parsed

    @classmethod
    def _integers(
        cls,
        value: str,
        *,
        field: str,
        minimum: int,
        maximum: int,
        maximum_items: int,
        allow_empty: bool,
    ) -> tuple[int, ...]:
        if not value:
            if allow_empty:
                return ()
            raise ValueError(f"{field} is invalid")
        entries = value.split(",")
        if len(entries) > maximum_items:
            raise ValueError(f"{field} is invalid")
        parsed = tuple(
            cls._integer(item, field=field, minimum=minimum, maximum=maximum)
            for item in entries
        )
        if len(set(parsed)) != len(parsed):
            raise ValueError(f"{field} is invalid")
        return parsed

    @classmethod
    def _targets(
        cls,
        value: str,
        *,
        allowed_hosts: frozenset[str],
        allowed_ports: frozenset[int],
    ) -> tuple["ConnectTarget", ...]:
        if not value:
            return ()
        entries = value.split(",")
        if len(entries) > 8 or len(set(entries)) != len(entries):
            raise ValueError("egress raw CONNECT targets are invalid")
        targets: list[ConnectTarget] = []
        for entry in entries:
            authority = _split_authority(entry)
            if authority is None:
                raise ValueError("egress raw CONNECT targets are invalid")
            host, port_text = authority
            if host != host.lower() or not _valid_host(host):
                raise ValueError("egress raw CONNECT targets are invalid")
            host = _normalize_host(host)
            port = cls._integer(
                port_text,
                field="egress raw CONNECT port",
                minimum=1,
                maximum=65535,
            )
            if host not in allowed_hosts or port not in allowed_ports:
                raise ValueError("egress raw CONNECT target is outside the allowlist")
            targets.append(ConnectTarget(host=host, port=port))
        return tuple(targets)

    @classmethod
    def _host_gateway_map(
        cls,
        value: str,
        *,
        allowed_hosts: frozenset[str],
    ) -> tuple[tuple[str, str], ...]:
        """Parse exact local gateway overrides without widening the allowlist.

        Docker's resolver treats every ``*.localhost`` name as loopback even
        when an explicit ``--add-host`` entry exists.  The compiler therefore
        may ask the proxy to connect a specific, already-allowlisted hostname
        through Docker's host gateway while preserving the original hostname
        for TLS SNI and SSH policy checks.  The destination is deliberately
        restricted to Docker's documented host gateway name; this is a local
        adapter, not a general DNS override.
        """
        if not value:
            return ()
        entries = value.split(",")
        if len(entries) > 8 or len(set(entries)) != len(entries):
            raise ValueError("egress host gateway map is invalid")
        mappings: list[tuple[str, str]] = []
        for entry in entries:
            if entry.count("=") != 1:
                raise ValueError("egress host gateway map is invalid")
            host, destination = entry.split("=", 1)
            if (
                host not in allowed_hosts
                or host != host.lower()
                or not _valid_hostname(host)
                or destination != "host.docker.internal"
            ):
                raise ValueError("egress host gateway map is invalid")
            mappings.append((host, destination))
        return tuple(mappings)


@dataclass(frozen=True)
class ConnectTarget:
    host: str
    port: int
    raw_tunnel: bool = False
    public_web: bool = False


@dataclass(frozen=True)
class ForwardTarget:
    host: str
    port: int
    request: bytes
    public_web: bool = False


def parse_forward_request(request: bytes, policy: EgressPolicy) -> ForwardTarget:
    """Parse one explicitly mapped local HTTP proxy request.

    Existing explicitly mapped local development storage requests are
    preserved. Opted-in public web allows only GET/HEAD on plaintext port 80,
    with a validated public DNS destination; other methods can use HTTPS.
    """
    if not isinstance(request, bytes) or not request.endswith(b"\r\n\r\n"):
        raise EgressRejected("proxy request framing is invalid")
    if len(request) > _MAXIMUM_HEADER_BYTES or b"\x00" in request:
        raise EgressRejected("proxy request exceeds the hard limit")
    try:
        text = request.decode("ascii")
    except UnicodeDecodeError as error:
        raise EgressRejected("proxy request must be ASCII") from error
    lines = text[:-4].split("\r\n")
    if not lines or len(lines) > 64:
        raise EgressRejected("proxy request headers are invalid")
    parts = lines[0].split(" ")
    if len(parts) != 3 or parts[2] != "HTTP/1.1":
        raise EgressRejected("proxy method must be HTTP/1.1")
    method, absolute_url = parts[0], parts[1]
    if not re.fullmatch(r"[A-Z]{1,12}", method):
        raise EgressRejected("proxy method is invalid")
    parsed = urlsplit(absolute_url)
    if (
        parsed.scheme != "http"
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or parsed.hostname is None
    ):
        raise EgressRejected("proxy URL is invalid")
    host = parsed.hostname.lower()
    if not _valid_hostname(host):
        raise EgressRejected("proxy host is invalid")
    try:
        port = parsed.port if parsed.port is not None else 80
    except ValueError as error:
        raise EgressRejected("proxy port is invalid") from error
    mapped_local = (
        host in policy.allowed_hosts and port in policy.allowed_ports
        and port == 80 and host in dict(policy.host_gateway_map)
    )
    public_web = not mapped_local and policy.public_web and port == 80 and _public_web_hostname(host)
    if not mapped_local and not public_web:
        raise EgressRejected("plaintext proxy target is outside the mapped allowlist")
    if public_web and method not in {"GET", "HEAD"}:
        raise EgressRejected("public plaintext HTTP permits GET/HEAD only")
    headers: list[tuple[str, str]] = []
    host_header: str | None = None
    for line in lines[1:]:
        if ":" not in line or line[0].isspace():
            raise EgressRejected("proxy request headers are invalid")
        name, value = line.split(":", 1)
        key = name.lower()
        normalized = value.strip()
        if (
            not name
            or any(existing.lower() == key for existing, _ in headers)
            or (not normalized and key != "expect")
            or any(ord(character) < 32 or ord(character) == 127 for character in line)
        ):
            raise EgressRejected("proxy request headers are invalid")
        if key == "expect" and not normalized:
            # curl uses an empty Expect header to disable 100-continue.  It is
            # safe to discard this hop-by-hop hint; forwarding an empty header
            # only makes strict HTTP upstreams reject the request.
            continue
        if public_web and (
            key in {"upgrade", "transfer-encoding", "proxy-authorization"}
            or (key == "content-length" and normalized != "0")
            or (key == "connection" and normalized.lower() not in {"close", "keep-alive"})
        ):
            raise EgressRejected("public plaintext HTTP does not permit a body or protocol upgrade")
        if key == "host":
            host_header = normalized.lower()
        if key not in {"proxy-connection", "connection"}:
            headers.append((name, normalized))
    expected_host = host if port == 80 else f"{host}:{port}"
    if host_header != expected_host and not (public_web and host_header == f"{host}:80"):
        raise EgressRejected("proxy Host header differs")
    path = parsed.path or "/"
    if not path.startswith("/"):
        raise EgressRejected("proxy path is invalid")
    if parsed.query:
        path += "?" + parsed.query
    outbound = "\r\n".join(
        [f"{method} {path} HTTP/1.1"]
        + [f"{name}: {value}" for name, value in headers]
        + ["Connection: close"]
        + ["", ""]
    ).encode("ascii")
    return ForwardTarget(host=host, port=port, request=outbound, public_web=public_web)


def parse_connect_request(request: bytes, policy: EgressPolicy) -> ConnectTarget:
    if not isinstance(request, bytes) or not request.endswith(b"\r\n\r\n"):
        raise EgressRejected("proxy request framing is invalid")
    if len(request) > _MAXIMUM_HEADER_BYTES or b"\x00" in request:
        raise EgressRejected("proxy request exceeds the hard limit")
    try:
        text = request.decode("ascii")
    except UnicodeDecodeError as error:
        raise EgressRejected("proxy request must be ASCII") from error
    lines = text[:-4].split("\r\n")
    if not lines or len(lines) > 64:
        raise EgressRejected("proxy request headers are invalid")
    parts = lines[0].split(" ")
    if len(parts) != 3 or parts[0] != "CONNECT" or parts[2] != "HTTP/1.1":
        raise EgressRejected("proxy method must be CONNECT over HTTP/1.1")
    authority = parts[1]
    parsed_authority = _split_authority(authority)
    if parsed_authority is None:
        raise EgressRejected("CONNECT authority is invalid")
    host, port_text = parsed_authority
    if host != host.lower() or not _valid_host(host):
        raise EgressRejected("CONNECT host is invalid")
    host = _normalize_host(host)
    try:
        port = EgressPolicy._integer(
            port_text,
            field="CONNECT port",
            minimum=1,
            maximum=65535,
        )
    except ValueError as error:
        raise EgressRejected("CONNECT port is invalid") from error
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" not in line or line[0].isspace():
            raise EgressRejected("proxy request headers are invalid")
        name, value = line.split(":", 1)
        key = name.lower()
        normalized = value.strip()
        if (
            not name
            or key in headers
            or not normalized
            or any(ord(character) < 32 or ord(character) == 127 for character in line)
        ):
            raise EgressRejected("proxy request headers are invalid")
        headers[key] = normalized
    if headers.get("host", authority).lower() != authority:
        raise EgressRejected("CONNECT Host header differs")
    if host not in policy.allowed_hosts or port not in policy.allowed_ports:
        if policy.public_web and port == 443 and _public_web_hostname(host):
            return ConnectTarget(host=host, port=port, public_web=True)
        raise EgressRejected("CONNECT target is outside the allowlist")
    target = ConnectTarget(host=host, port=port)
    return ConnectTarget(
        host=host,
        port=port,
        raw_tunnel=target in policy.raw_connect_targets,
    )


def tls_server_name(record: bytes) -> str | None:
    """Return the TLS ClientHello SNI, or ``None`` when the client sent none.

    Clients connecting to an IP literal legitimately omit SNI, so the caller
    decides whether an absent name is acceptable for the CONNECT target.
    """
    try:
        if len(record) < 9 or record[0] != 22:
            raise EgressRejected("first tunnel payload is not a TLS ClientHello")
        record_length = int.from_bytes(record[3:5], "big")
        if record_length != len(record) - 5 or record_length > _MAXIMUM_TLS_RECORD_BYTES:
            raise EgressRejected("TLS ClientHello record length is invalid")
        handshake = memoryview(record)[5:]
        if handshake[0] != 1 or int.from_bytes(handshake[1:4], "big") != len(handshake) - 4:
            raise EgressRejected("first tunnel payload is not a TLS ClientHello")
        cursor = 4 + 2 + 32
        session_length = handshake[cursor]
        cursor += 1 + session_length
        cipher_length = int.from_bytes(handshake[cursor : cursor + 2], "big")
        cursor += 2 + cipher_length
        compression_length = handshake[cursor]
        cursor += 1 + compression_length
        extensions_length = int.from_bytes(handshake[cursor : cursor + 2], "big")
        cursor += 2
        extensions_end = cursor + extensions_length
        if extensions_end != len(handshake):
            raise EgressRejected("TLS ClientHello extensions are invalid")
        while cursor < extensions_end:
            extension_type = int.from_bytes(handshake[cursor : cursor + 2], "big")
            extension_length = int.from_bytes(handshake[cursor + 2 : cursor + 4], "big")
            cursor += 4
            extension = handshake[cursor : cursor + extension_length]
            cursor += extension_length
            if extension_type != 0:
                continue
            names_length = int.from_bytes(extension[0:2], "big")
            if names_length != len(extension) - 2 or len(extension) < 5:
                raise EgressRejected("TLS server name extension is invalid")
            if extension[2] != 0:
                raise EgressRejected("TLS server name type is invalid")
            name_length = int.from_bytes(extension[3:5], "big")
            if name_length != len(extension) - 5:
                raise EgressRejected("TLS server name extension is invalid")
            name = bytes(extension[5:]).decode("ascii").lower()
            if not _valid_host(name):
                raise EgressRejected("TLS server name is invalid")
            return name
    except (IndexError, UnicodeDecodeError) as error:
        raise EgressRejected("TLS ClientHello is malformed") from error
    return None


def require_tls_server_name(record: bytes, target: "ConnectTarget") -> None:
    """Bind the ClientHello to the CONNECT target that was already allowlisted.

    A hostname target must present SNI equal to that hostname.  An IP-literal
    target may arrive without SNI because that is what standard clients do for
    IP addresses, but a name is then checked against the address so a tunnel
    cannot be re-purposed for a different host.
    """
    server_name = tls_server_name(record)
    if server_name is None:
        if _ip_text(target.host) is None:
            raise EgressRejected("TLS ClientHello has no server name")
        return
    if server_name != target.host:
        raise EgressRejected("TLS server name differs from CONNECT host")


async def _open_public_web_connection(host: str, port: int):
    """Resolve once, reject non-public answers and connect to the numeric IP.

    This check is scoped to the new grant; explicitly allowed local Panel and
    Git destinations are unaffected.
    """
    if not _public_web_hostname(host) or port not in {80, 443}:
        raise EgressRejected("invalid public web destination")
    loop = asyncio.get_running_loop()
    addresses = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM,
                                       proto=socket.IPPROTO_TCP)
    if not addresses:
        raise EgressRejected("Public web DNS returned no addresses")
    candidates = []
    for family, _, _, _, sockaddr in addresses:
        if family not in (socket.AF_INET, socket.AF_INET6):
            raise EgressRejected("Public web DNS returned an unsupported address")
        address = ipaddress.ip_address(sockaddr[0])
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        blocked_ipv6 = isinstance(address, ipaddress.IPv6Address) and (
            address.is_site_local or address.sixtofour is not None or address.teredo is not None
            or address in ipaddress.IPv6Network("64:ff9b::/96")
            or address in ipaddress.IPv6Network("64:ff9b:1::/48")
        )
        # Azure fabric reports this address as globally routable, but within
        # an Azure host it is a platform-only endpoint. It must not be reached
        # through the generic public DNS grant.
        if (not address.is_global or address.is_multicast or address.is_reserved
                or address.is_loopback or blocked_ipv6 or str(address) == "168.63.129.16"):
            raise EgressRejected("Public web DNS returned a non-public address")
        candidates.append((family, sockaddr[0]))
    last_error = None
    for family, address in dict.fromkeys(candidates):
        try:
            return await asyncio.open_connection(
                address, port, family=family,
                flags=socket.AI_NUMERICHOST | socket.AI_NUMERICSERV,
            )
        except OSError as error:
            last_error = error
    raise EgressRejected("Public web endpoint unavailable") from last_error


class EgressProxy:
    def __init__(self, policy: EgressPolicy) -> None:
        self._policy = policy
        self._active = 0
        self._lock = asyncio.Lock()

    async def handle(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        upstream_writer: asyncio.StreamWriter | None = None
        admitted = False
        try:
            async with self._lock:
                if self._active >= self._policy.maximum_connections:
                    raise EgressRejected("egress connection limit reached")
                self._active += 1
                admitted = True
            request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            if request.startswith(b"CONNECT "):
                target = parse_connect_request(request, self._policy)
                connect_host = dict(self._policy.host_gateway_map).get(
                    target.host,
                    target.host,
                )
                connection = (
                    _open_public_web_connection(target.host, target.port)
                    if target.public_web
                    else asyncio.open_connection(connect_host, target.port)
                )
                upstream_reader, upstream_writer = await asyncio.wait_for(connection, 10)
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                if target.raw_tunnel:
                    await asyncio.gather(
                        self._pump(reader, upstream_writer, limited=True),
                        self._pump(upstream_reader, writer, limited=False),
                    )
                    return
                header = await asyncio.wait_for(reader.readexactly(5), 10)
                length = int.from_bytes(header[3:5], "big")
                if length < 4 or length > _MAXIMUM_TLS_RECORD_BYTES:
                    raise EgressRejected("TLS ClientHello record length is invalid")
                first_record = header + await asyncio.wait_for(reader.readexactly(length), 10)
                require_tls_server_name(first_record, target)
                await self._write_limited(upstream_writer, first_record)
                await asyncio.gather(
                    self._pump(reader, upstream_writer, limited=True),
                    self._pump(upstream_reader, writer, limited=False),
                )
                return
            target = parse_forward_request(request, self._policy)
            if target.public_web:
                upstream_reader, upstream_writer = await asyncio.wait_for(
                    _open_public_web_connection(target.host, target.port), 10,
                )
                await self._write_limited(upstream_writer, target.request)
                # Exactly one bodyless public HTTP request; never relay more
                # client bytes after headers or permit plaintext raw tunnels.
                await self._pump(upstream_reader, writer, limited=False)
                return
            connect_host = dict(self._policy.host_gateway_map)[target.host]
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(connect_host, target.port),
                10,
            )
            await self._write_limited(upstream_writer, target.request)
            await asyncio.gather(
                self._pump(reader, upstream_writer, limited=True),
                self._pump(upstream_reader, writer, limited=False),
            )
        except (EgressRejected, asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError, OSError):
            if not writer.is_closing():
                writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                try:
                    await writer.drain()
                except (ConnectionError, OSError):
                    pass
        finally:
            try:
                if upstream_writer is not None:
                    upstream_writer.close()
                    try:
                        await upstream_writer.wait_closed()
                    except (ConnectionError, OSError):
                        # The peer may have already reset the connection.  A
                        # close-path error must not leak the admission slot.
                        pass
                writer.close()
                try:
                    await writer.wait_closed()
                except (ConnectionError, OSError):
                    pass
            finally:
                if admitted:
                    async with self._lock:
                        self._active -= 1

    async def _pump(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        limited: bool,
    ) -> None:
        while True:
            data = await asyncio.wait_for(reader.read(_CHUNK_BYTES), 300)
            if not data:
                return
            if limited:
                await self._write_limited(writer, data)
            else:
                writer.write(data)
                await writer.drain()

    async def _write_limited(self, writer: asyncio.StreamWriter, data: bytes) -> None:
        writer.write(data)
        await writer.drain()
        await asyncio.sleep(len(data) / self._policy.bytes_per_second)


@dataclass(frozen=True)
class IngressRelayPolicy:
    target_host: str
    target_port: int
    listen_port: int
    maximum_connections: int

    @classmethod
    def from_environment(
        cls, environment: Mapping[str, str], *, maximum_connections: int
    ) -> "IngressRelayPolicy":
        target_host = environment.get("SM_INGRESS_TARGET_HOST", "")
        if _INGRESS_TARGET.fullmatch(target_host) is None:
            raise ValueError("SM_INGRESS_TARGET_HOST is invalid")
        target_port = EgressPolicy._integer(
            environment.get("SM_INGRESS_TARGET_PORT", ""),
            field="SM_INGRESS_TARGET_PORT",
            minimum=1,
            maximum=65535,
        )
        listen_port = EgressPolicy._integer(
            environment.get("SM_INGRESS_LISTEN_PORT", ""),
            field="SM_INGRESS_LISTEN_PORT",
            minimum=1,
            maximum=65535,
        )
        if listen_port == 3128:
            raise ValueError("SM_INGRESS_LISTEN_PORT conflicts with egress proxy")
        return cls(
            target_host=target_host,
            target_port=target_port,
            listen_port=listen_port,
            maximum_connections=maximum_connections,
        )


class IngressRelay:
    """Bounded raw TCP ingress to the one compiler-bound Runtime container."""

    def __init__(self, policy: IngressRelayPolicy) -> None:
        self._policy = policy
        self._active = 0
        self._lock = asyncio.Lock()

    async def handle(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        upstream_writer: asyncio.StreamWriter | None = None
        admitted = False
        try:
            async with self._lock:
                if self._active >= self._policy.maximum_connections:
                    return
                self._active += 1
                admitted = True
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(
                    self._policy.target_host,
                    self._policy.target_port,
                ),
                10,
            )
            await asyncio.gather(
                self._pump(reader, upstream_writer),
                self._pump(upstream_reader, writer),
            )
        except (asyncio.TimeoutError, ConnectionError, OSError):
            pass
        finally:
            try:
                if upstream_writer is not None:
                    upstream_writer.close()
                    try:
                        await upstream_writer.wait_closed()
                    except (ConnectionError, OSError):
                        pass
                writer.close()
                try:
                    await writer.wait_closed()
                except (ConnectionError, OSError):
                    pass
            finally:
                if admitted:
                    async with self._lock:
                        self._active -= 1

    @staticmethod
    async def _pump(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        while data := await asyncio.wait_for(reader.read(_CHUNK_BYTES), 300):
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
            await writer.drain()
        else:
            writer.close()


async def run() -> None:
    policy = EgressPolicy.from_environment(os.environ)
    mode = os.environ.get("SM_EGRESS_MODE", "ingress_and_egress")
    if mode not in {"ingress_and_egress", "egress_only"}:
        raise ValueError("SM_EGRESS_MODE is invalid")
    ingress_policy = IngressRelayPolicy.from_environment(
        os.environ,
        maximum_connections=policy.maximum_connections,
    ) if mode == "ingress_and_egress" else None
    proxy = EgressProxy(policy)
    egress_server = await asyncio.start_server(
        proxy.handle,
        "0.0.0.0",
        3128,
        limit=_MAXIMUM_HEADER_BYTES,
        backlog=min(policy.maximum_connections, 4096),
    )
    if ingress_policy is None:
        async with egress_server:
            await egress_server.serve_forever()
        return
    relay = IngressRelay(ingress_policy)
    ingress_server = await asyncio.start_server(
        relay.handle,
        "0.0.0.0",
        ingress_policy.listen_port,
        limit=_CHUNK_BYTES,
        backlog=min(policy.maximum_connections, 4096),
    )
    async with egress_server, ingress_server:
        await asyncio.gather(
            egress_server.serve_forever(),
            ingress_server.serve_forever(),
        )


if __name__ == "__main__":
    asyncio.run(run())


__all__ = [
    "ConnectTarget",
    "EgressPolicy",
    "EgressProxy",
    "EgressRejected",
    "ForwardTarget",
    "IngressRelay",
    "IngressRelayPolicy",
    "parse_connect_request",
    "parse_forward_request",
    "require_tls_server_name",
    "tls_server_name",
]
