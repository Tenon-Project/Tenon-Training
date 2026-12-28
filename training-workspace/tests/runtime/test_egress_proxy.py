from __future__ import annotations

import asyncio

import pytest


def _client_hello(hostname: str) -> bytes:
    encoded = hostname.encode("ascii")
    server_name = b"\x00" + len(encoded).to_bytes(2, "big") + encoded
    names = len(server_name).to_bytes(2, "big") + server_name
    extension = b"\x00\x00" + len(names).to_bytes(2, "big") + names
    body = (
        b"\x03\x03"
        + b"0" * 32
        + b"\x00"
        + b"\x00\x02\x13\x01"
        + b"\x01\x00"
        + len(extension).to_bytes(2, "big")
        + extension
    )
    handshake = b"\x01" + len(body).to_bytes(3, "big") + body
    return b"\x16\x03\x01" + len(handshake).to_bytes(2, "big") + handshake


@pytest.mark.asyncio
async def test_egress_only_mode_starts_no_ingress_relay(monkeypatch):
    import workspace_runtime_agent.egress_proxy as module

    class StopServer(RuntimeError):
        pass

    class Server:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def serve_forever(self):
            raise StopServer()

    calls = []

    async def start_server(*args, **kwargs):
        calls.append((args, kwargs))
        return Server()

    monkeypatch.setattr(module.asyncio, "start_server", start_server)
    monkeypatch.setattr(module.os, "environ", {
        "SM_EGRESS_MODE": "egress_only",
        "SM_EGRESS_ALLOWED_HOSTS": "api.example.test",
        "SM_EGRESS_ALLOWED_PORTS": "443",
        "SM_EGRESS_RAW_CONNECT_TARGETS": "",
        "SM_EGRESS_BPS": "10485760",
        "SM_EGRESS_MAX_CONNECTIONS": "64",
    })

    with pytest.raises(StopServer):
        await module.run()

    assert len(calls) == 1
    assert calls[0][0][1:3] == ("0.0.0.0", 3128)


@pytest.mark.asyncio
async def test_egress_proxy_rejects_unknown_runtime_mode(monkeypatch):
    import workspace_runtime_agent.egress_proxy as module

    monkeypatch.setattr(module.os, "environ", {
        "SM_EGRESS_MODE": "other",
        "SM_EGRESS_ALLOWED_HOSTS": "api.example.test",
        "SM_EGRESS_ALLOWED_PORTS": "443",
        "SM_EGRESS_RAW_CONNECT_TARGETS": "",
        "SM_EGRESS_BPS": "10485760",
        "SM_EGRESS_MAX_CONNECTIONS": "64",
    })

    with pytest.raises(ValueError, match="SM_EGRESS_MODE"):
        await module.run()


def test_egress_policy_and_connect_request_are_exact_allowlists():
    from workspace_runtime_agent.egress_proxy import (
        EgressPolicy,
        EgressRejected,
        parse_connect_request,
    )

    policy = EgressPolicy.from_environment({
        "SM_EGRESS_ALLOWED_HOSTS": "git.panel.example.com,panel.example.com",
        "SM_EGRESS_ALLOWED_PORTS": "443",
        "SM_EGRESS_RAW_CONNECT_TARGETS": "git.panel.example.com:443",
        "SM_EGRESS_BPS": "20971520",
        "SM_EGRESS_MAX_CONNECTIONS": "256",
    })
    target = parse_connect_request(
        b"CONNECT git.panel.example.com:443 HTTP/1.1\r\n"
        b"Host: git.panel.example.com:443\r\n\r\n",
        policy,
    )
    assert target.host == "git.panel.example.com"
    assert target.port == 443
    assert target.raw_tunnel is True
    tls_target = parse_connect_request(
        b"CONNECT panel.example.com:443 HTTP/1.1\r\n"
        b"Host: panel.example.com:443\r\n\r\n",
        policy,
    )
    assert tls_target.raw_tunnel is False

    with pytest.raises(EgressRejected, match="allowlist"):
        parse_connect_request(
            b"CONNECT metadata.internal:443 HTTP/1.1\r\n"
            b"Host: metadata.internal:443\r\n\r\n",
            policy,
        )
    with pytest.raises(EgressRejected, match="method"):
        parse_connect_request(
            b"GET https://git.panel.example.com/ HTTP/1.1\r\n\r\n",
            policy,
        )
    with pytest.raises(ValueError, match="hosts"):
        EgressPolicy.from_environment({
            "SM_EGRESS_ALLOWED_HOSTS": "*.example.com",
            "SM_EGRESS_ALLOWED_PORTS": "443",
            "SM_EGRESS_RAW_CONNECT_TARGETS": "",
            "SM_EGRESS_BPS": "1",
            "SM_EGRESS_MAX_CONNECTIONS": "1",
        })
    with pytest.raises(ValueError, match="outside the allowlist"):
        EgressPolicy.from_environment({
            "SM_EGRESS_ALLOWED_HOSTS": "git.panel.example.com",
            "SM_EGRESS_ALLOWED_PORTS": "443",
            "SM_EGRESS_RAW_CONNECT_TARGETS": "metadata.internal:443",
            "SM_EGRESS_BPS": "1",
            "SM_EGRESS_MAX_CONNECTIONS": "1",
        })


@pytest.mark.parametrize("host", ("localhost", "workspace-0123456789ab.localhost"))
def test_egress_policy_accepts_only_reserved_loopback_hostnames(host):
    from workspace_runtime_agent.egress_proxy import (
        EgressPolicy,
        parse_connect_request,
        tls_server_name,
    )

    policy = EgressPolicy.from_environment({
        "SM_EGRESS_ALLOWED_HOSTS": host,
        "SM_EGRESS_ALLOWED_PORTS": "443",
        "SM_EGRESS_RAW_CONNECT_TARGETS": "",
        "SM_EGRESS_BPS": "1",
        "SM_EGRESS_MAX_CONNECTIONS": "1",
    })
    target = parse_connect_request(
        f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n".encode(),
        policy,
    )

    assert target.host == host
    assert tls_server_name(_client_hello(host)) == host


def test_tls_client_hello_sni_must_equal_connect_host():
    from workspace_runtime_agent.egress_proxy import EgressRejected, tls_server_name

    assert tls_server_name(_client_hello("git.panel.example.com")) == (
        "git.panel.example.com"
    )
    with pytest.raises(EgressRejected, match="ClientHello"):
        tls_server_name(b"GET / HTTP/1.1\r\n")
    with pytest.raises(EgressRejected, match="server name"):
        tls_server_name(_client_hello("*.example.com"))


def test_egress_policy_accepts_ip_literal_hosts_and_targets():
    """allowlist 与 raw CONNECT 目标接受 IP 字面量（IP 部署没有域名）。"""
    from workspace_runtime_agent.egress_proxy import (
        EgressPolicy,
        EgressRejected,
        parse_connect_request,
    )

    policy = EgressPolicy.from_environment({
        "SM_EGRESS_ALLOWED_HOSTS": "192.168.1.112,10.0.0.8",
        "SM_EGRESS_ALLOWED_PORTS": "18443,2022",
        "SM_EGRESS_RAW_CONNECT_TARGETS": "192.168.1.112:2022",
        "SM_EGRESS_BPS": "20971520",
        "SM_EGRESS_MAX_CONNECTIONS": "256",
    })
    tls_target = parse_connect_request(
        b"CONNECT 192.168.1.112:18443 HTTP/1.1\r\n"
        b"Host: 192.168.1.112:18443\r\n\r\n",
        policy,
    )
    assert tls_target.host == "192.168.1.112"
    assert tls_target.port == 18443
    assert tls_target.raw_tunnel is False
    ssh_target = parse_connect_request(
        b"CONNECT 192.168.1.112:2022 HTTP/1.1\r\n"
        b"Host: 192.168.1.112:2022\r\n\r\n",
        policy,
    )
    assert ssh_target.raw_tunnel is True

    # 未列入 allowlist 的 IP 仍被拒绝。
    with pytest.raises(EgressRejected, match="allowlist"):
        parse_connect_request(
            b"CONNECT 192.168.1.99:18443 HTTP/1.1\r\n"
            b"Host: 192.168.1.99:18443\r\n\r\n",
            policy,
        )


def test_egress_policy_accepts_bracketed_ipv6_targets():
    """IPv6 目标在 CONNECT authority 里使用方括号写法。"""
    from workspace_runtime_agent.egress_proxy import (
        EgressPolicy,
        parse_connect_request,
    )

    policy = EgressPolicy.from_environment({
        "SM_EGRESS_ALLOWED_HOSTS": "::1,fe80::1",
        "SM_EGRESS_ALLOWED_PORTS": "8443",
        "SM_EGRESS_RAW_CONNECT_TARGETS": "[fe80::1]:8443",
        "SM_EGRESS_BPS": "1",
        "SM_EGRESS_MAX_CONNECTIONS": "1",
    })
    target = parse_connect_request(
        b"CONNECT [fe80::1]:8443 HTTP/1.1\r\n"
        b"Host: [fe80::1]:8443\r\n\r\n",
        policy,
    )
    assert target.host == "fe80::1"
    assert target.port == 8443
    assert target.raw_tunnel is True


def test_ip_connect_target_may_have_no_sni_but_named_hello_is_still_bound():
    """IP 目标可以没有 SNI；带 SNI 时仍必须与 CONNECT 主机一致。"""
    from workspace_runtime_agent.egress_proxy import (
        ConnectTarget,
        EgressRejected,
        require_tls_server_name,
        tls_server_name,
    )

    assert tls_server_name(_client_hello("192.168.1.112")) == "192.168.1.112"
    # 无 SNI 的 ClientHello：扩展块为空；记录长度字段是握手消息总长 47。
    no_sni = (
        b"\x16\x03\x01\x00\x2f"
        + b"\x01\x00\x00\x2b"
        + b"\x03\x03"
        + b"0" * 32
        + b"\x00"
        + b"\x00\x02\x13\x01"
        + b"\x01\x00"
        + b"\x00\x00"
    )
    require_tls_server_name(no_sni, ConnectTarget(host="192.168.1.112", port=18443))
    with pytest.raises(EgressRejected, match="no server name"):
        require_tls_server_name(no_sni, ConnectTarget(host="panel.example.test", port=443))
    with pytest.raises(EgressRejected, match="differs"):
        require_tls_server_name(
            _client_hello("192.168.1.99"),
            ConnectTarget(host="192.168.1.112", port=18443),
        )


def test_egress_policy_still_rejects_malformed_hosts():
    """百分号编码、通配符、尾点与大写条目继续被拒绝。"""
    from workspace_runtime_agent.egress_proxy import EgressPolicy

    for hosts in ("*.example.com", "%31%32%37.0.0.1", "192.168.1.112.", "Panel.Example.Test"):
        with pytest.raises(ValueError, match="hosts"):
            EgressPolicy.from_environment({
                "SM_EGRESS_ALLOWED_HOSTS": hosts,
                "SM_EGRESS_ALLOWED_PORTS": "443",
                "SM_EGRESS_RAW_CONNECT_TARGETS": "",
                "SM_EGRESS_BPS": "1",
                "SM_EGRESS_MAX_CONNECTIONS": "1",
            })


def test_host_gateway_map_is_exact_and_allowlisted():
    from workspace_runtime_agent.egress_proxy import EgressPolicy

    policy = EgressPolicy.from_environment({
        "SM_EGRESS_ALLOWED_HOSTS": "storage.localhost",
        "SM_EGRESS_ALLOWED_PORTS": "80",
        "SM_EGRESS_RAW_CONNECT_TARGETS": "",
        "SM_EGRESS_HOST_GATEWAY_MAP": "storage.localhost=host.docker.internal",
        "SM_EGRESS_BPS": "1",
        "SM_EGRESS_MAX_CONNECTIONS": "1",
    })
    assert policy.host_gateway_map == (("storage.localhost", "host.docker.internal"),)

    with pytest.raises(ValueError, match="gateway map"):
        EgressPolicy.from_environment({
            "SM_EGRESS_ALLOWED_HOSTS": "storage.localhost",
            "SM_EGRESS_ALLOWED_PORTS": "80",
            "SM_EGRESS_RAW_CONNECT_TARGETS": "",
            "SM_EGRESS_HOST_GATEWAY_MAP": "metadata.internal=host.docker.internal",
            "SM_EGRESS_BPS": "1",
            "SM_EGRESS_MAX_CONNECTIONS": "1",
        })


def test_mapped_plain_http_forwarding_rewrites_absolute_target():
    from workspace_runtime_agent.egress_proxy import EgressPolicy, EgressRejected, parse_forward_request

    policy = EgressPolicy.from_environment({
        "SM_EGRESS_ALLOWED_HOSTS": "storage.localhost",
        "SM_EGRESS_ALLOWED_PORTS": "80",
        "SM_EGRESS_RAW_CONNECT_TARGETS": "",
        "SM_EGRESS_HOST_GATEWAY_MAP": "storage.localhost=host.docker.internal",
        "SM_EGRESS_BPS": "1",
        "SM_EGRESS_MAX_CONNECTIONS": "1",
    })
    target = parse_forward_request(
        b"PUT http://storage.localhost/s3/health/live?probe=1 HTTP/1.1\r\n"
        b"Host: storage.localhost\r\n"
        b"Content-Length: 4\r\n"
        b"Expect:\r\n"
        b"Proxy-Connection: Keep-Alive\r\n\r\n",
        policy,
    )
    assert target.host == "storage.localhost"
    assert target.port == 80
    assert target.request == (
        b"PUT /s3/health/live?probe=1 HTTP/1.1\r\n"
        b"Host: storage.localhost\r\n"
        b"Content-Length: 4\r\n"
        b"Connection: close\r\n\r\n"
    )
    with pytest.raises(EgressRejected, match="plaintext"):
        parse_forward_request(
            b"PUT http://storage.localhost/s3/health/live HTTP/1.1\r\n"
            b"Host: storage.localhost\r\n\r\n",
            EgressPolicy.from_environment({
                "SM_EGRESS_ALLOWED_HOSTS": "storage.localhost",
                "SM_EGRESS_ALLOWED_PORTS": "80",
                "SM_EGRESS_RAW_CONNECT_TARGETS": "",
                "SM_EGRESS_BPS": "1",
                "SM_EGRESS_MAX_CONNECTIONS": "1",
            }),
        )
    with pytest.raises(ValueError, match="gateway map"):
        EgressPolicy.from_environment({
            "SM_EGRESS_ALLOWED_HOSTS": "storage.localhost",
            "SM_EGRESS_ALLOWED_PORTS": "80",
            "SM_EGRESS_RAW_CONNECT_TARGETS": "",
            "SM_EGRESS_HOST_GATEWAY_MAP": "storage.localhost=metadata.internal",
            "SM_EGRESS_BPS": "1",
            "SM_EGRESS_MAX_CONNECTIONS": "1",
        })


@pytest.mark.asyncio
async def test_exact_raw_connect_target_can_carry_ssh_banner_without_tls_sni():
    from workspace_runtime_agent.egress_proxy import EgressPolicy, EgressProxy

    async def ssh_server(reader, writer):
        writer.write(b"SSH-2.0-tenon-e2e\r\n")
        await writer.drain()
        assert await reader.readexactly(4) == b"ping"
        writer.write(b"pong")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    upstream = await asyncio.start_server(ssh_server, "localhost", 0)
    upstream_port = upstream.sockets[0].getsockname()[1]
    policy = EgressPolicy.from_environment({
        "SM_EGRESS_ALLOWED_HOSTS": "localhost",
        "SM_EGRESS_ALLOWED_PORTS": str(upstream_port),
        "SM_EGRESS_RAW_CONNECT_TARGETS": f"localhost:{upstream_port}",
        "SM_EGRESS_BPS": "1048576",
        "SM_EGRESS_MAX_CONNECTIONS": "4",
    })
    proxy = EgressProxy(policy)
    proxy_server = await asyncio.start_server(proxy.handle, "localhost", 0)
    proxy_port = proxy_server.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("localhost", proxy_port)
    authority = f"localhost:{upstream_port}"
    writer.write(
        (
            f"CONNECT {authority} HTTP/1.1\r\n"
            f"Host: {authority}\r\n\r\n"
        ).encode("ascii")
    )
    await writer.drain()

    assert await reader.readuntil(b"\r\n\r\n") == (
        b"HTTP/1.1 200 Connection Established\r\n\r\n"
    )
    assert await reader.readline() == b"SSH-2.0-tenon-e2e\r\n"
    writer.write(b"ping")
    await writer.drain()
    assert await reader.readexactly(4) == b"pong"

    writer.close()
    await writer.wait_closed()
    proxy_server.close()
    upstream.close()
    await proxy_server.wait_closed()
    await upstream.wait_closed()


@pytest.mark.asyncio
async def test_ingress_relay_propagates_upstream_eof_before_client_closes() -> None:
    """上游结束发送后立即向客户端传递EOF并回收额度。"""
    from workspace_runtime_agent.egress_proxy import IngressRelay, IngressRelayPolicy

    async def upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """真实上游返回响应后关闭连接。"""
        await reader.readexactly(4)
        writer.write(b'pong')
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    target = await asyncio.start_server(upstream, '127.0.0.1', 0)
    relay = IngressRelay(IngressRelayPolicy(target_host='127.0.0.1',
        target_port=target.sockets[0].getsockname()[1], listen_port=8080, maximum_connections=2))
    server = await asyncio.start_server(relay.handle, '127.0.0.1', 0)
    reader, writer = await asyncio.open_connection('127.0.0.1', server.sockets[0].getsockname()[1])
    try:
        writer.write(b'ping')
        await writer.drain()
        assert await asyncio.wait_for(reader.readexactly(4), 1) == b'pong'
        assert await asyncio.wait_for(reader.read(1), 1) == b''
    finally:
        writer.close()
        await writer.wait_closed()
        server.close()
        target.close()
        await server.wait_closed()
        await target.wait_closed()
    for _ in range(100):
        if relay._active == 0:
            break
        await asyncio.sleep(0.01)
    assert relay._active == 0


@pytest.mark.asyncio
async def test_ingress_relay_preserves_response_after_client_half_close() -> None:
    """客户端结束发送后仍可接收完整上游响应。"""
    from workspace_runtime_agent.egress_proxy import IngressRelay, IngressRelayPolicy

    received = []

    async def upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """收到客户端EOF后再返回响应。"""
        received.append(await reader.read())
        writer.write(b'pong')
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    target = await asyncio.start_server(upstream, '127.0.0.1', 0)
    relay = IngressRelay(IngressRelayPolicy(target_host='127.0.0.1',
        target_port=target.sockets[0].getsockname()[1], listen_port=8080, maximum_connections=2))
    server = await asyncio.start_server(relay.handle, '127.0.0.1', 0)
    reader, writer = await asyncio.open_connection('127.0.0.1', server.sockets[0].getsockname()[1])
    try:
        writer.write(b'ping')
        await writer.drain()
        writer.write_eof()
        assert await asyncio.wait_for(reader.read(), 2) == b'pong'
        assert received == [b'ping']
    finally:
        writer.close()
        await writer.wait_closed()
        server.close()
        target.close()
        await server.wait_closed()
        await target.wait_closed()


def test_ingress_relay_policy_accepts_only_compiler_bound_runtime_target():
    from workspace_runtime_agent.egress_proxy import IngressRelayPolicy

    values = {
        "SM_INGRESS_TARGET_HOST": (
            "sm-ws-123e4567-e89b-12d3-a456-426614174001-7"
        ),
        "SM_INGRESS_TARGET_PORT": "8080",
        "SM_INGRESS_LISTEN_PORT": "8080",
    }

    policy = IngressRelayPolicy.from_environment(
        values,
        maximum_connections=32,
    )

    assert policy.target_port == 8080
    assert policy.listen_port == 8080
    assert policy.maximum_connections == 32
    with pytest.raises(ValueError, match="TARGET_HOST"):
        IngressRelayPolicy.from_environment(
            {**values, "SM_INGRESS_TARGET_HOST": "metadata.internal"},
            maximum_connections=32,
        )
    with pytest.raises(ValueError, match="conflicts"):
        IngressRelayPolicy.from_environment(
            {**values, "SM_INGRESS_LISTEN_PORT": "3128"},
            maximum_connections=32,
        )


def test_security_matrix_declares_runtime_egress_as_agent_enforced():
    from scripts.generate_security_matrix import security_matrix

    entry = next(
        item
        for item in security_matrix()
        if item["id"] == "runtime_control.agent_lifecycle_fencing"
    )
    coverage = " ".join(entry["must_cover"])
    assert "network is internal" in coverage
    assert "exact host and TLS SNI" in coverage
    assert "bounded administrator budget" in coverage
    assert "direct and non-allowlisted targets fail closed" in coverage


@pytest.mark.asyncio
async def test_close_path_error_does_not_leak_egress_admission_slot():
    from workspace_runtime_agent.egress_proxy import EgressPolicy, EgressProxy

    class BrokenCloseWriter:
        def __init__(self):
            self.closed = False
            self.writes = []

        def is_closing(self):
            return self.closed

        def write(self, value):
            self.writes.append(value)

        async def drain(self):
            return None

        def close(self):
            self.closed = True

        async def wait_closed(self):
            raise BrokenPipeError("peer reset during close")

    class BrokenRequestReader:
        async def readuntil(self, _separator):
            raise asyncio.IncompleteReadError(partial=b"", expected=4)

    policy = EgressPolicy.from_environment({
        "SM_EGRESS_ALLOWED_HOSTS": "localhost",
        "SM_EGRESS_ALLOWED_PORTS": "80",
        "SM_EGRESS_RAW_CONNECT_TARGETS": "",
        "SM_EGRESS_BPS": "1",
        "SM_EGRESS_MAX_CONNECTIONS": "1",
    })
    proxy = EgressProxy(policy)
    await proxy.handle(BrokenRequestReader(), BrokenCloseWriter())
    await proxy.handle(BrokenRequestReader(), BrokenCloseWriter())
    assert proxy._active == 0


def _public_policy(**overrides):
    from workspace_runtime_agent.egress_proxy import EgressPolicy
    return EgressPolicy.from_environment({
        "SM_EGRESS_ALLOWED_HOSTS": "192.168.1.112",
        "SM_EGRESS_ALLOWED_PORTS": "18443,2222",
        "SM_EGRESS_RAW_CONNECT_TARGETS": "192.168.1.112:2222",
        "SM_EGRESS_BPS": "10485760",
        "SM_EGRESS_MAX_CONNECTIONS": "64",
        "SM_EGRESS_PUBLIC_WEB": "1",
        **overrides,
    })


def test_public_web_grant_is_separate_from_existing_precise_internal_allowlist():
    from workspace_runtime_agent.egress_proxy import EgressRejected, parse_connect_request

    def connect(host, port, policy):
        return parse_connect_request(
            f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode(), policy
        )

    policy = _public_policy()
    for hostname in ("open-vsx.org", "openvsx.eclipsecontent.org", "www.python.org"):
        assert connect(hostname, 443, policy).public_web
        assert not connect(hostname, 443, policy).raw_tunnel
    assert connect("192.168.1.112", 2222, policy).raw_tunnel
    assert not connect("192.168.1.112", 18443, policy).public_web
    for host, port in (
        ("192.168.1.112", 443), ("open-vsx.org", 2222), ("open-vsx.org", 18443),
        ("169.254.169.254", 443), ("127.0.0.1", 443), ("8.8.8.8", 443),
        ("metadata.google.internal", 443), ("x.localhost", 443), ("localhost", 443),
    ):
        with pytest.raises(EgressRejected):
            connect(host, port, policy)
    with pytest.raises(EgressRejected):
        connect("open-vsx.org", 443, _public_policy(SM_EGRESS_PUBLIC_WEB=""))
    with pytest.raises(ValueError):
        _public_policy(SM_EGRESS_MODE="egress_only")
    with pytest.raises(ValueError):
        _public_policy(SM_EGRESS_PUBLIC_WEB="*")
    with pytest.raises(ValueError):
        _public_policy(SM_EGRESS_ALLOWED_HOSTS="", SM_EGRESS_ALLOWED_PORTS="", SM_EGRESS_RAW_CONNECT_TARGETS="")


def test_public_plaintext_http_is_one_bodyless_request_without_upgrade():
    from workspace_runtime_agent.egress_proxy import EgressRejected, parse_forward_request
    policy = _public_policy()
    result = parse_forward_request(b"GET http://example.com/path?q=1 HTTP/1.1\r\nHost: example.com\r\n\r\n", policy)
    assert result.public_web and result.port == 80
    assert result.request.startswith(b"GET /path?q=1 HTTP/1.1\r\n")
    for request in (
        b"POST http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n",
        b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\nHost: other.com\r\n\r\n",
        b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\nTransfer-Encoding: chunked\r\n\r\n",
        b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\nUpgrade: websocket\r\n\r\n",
        b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\nContent-Length: 3\r\n\r\n",
        b"GET http://example.com:0/ HTTP/1.1\r\nHost: example.com\r\n\r\n",
        b"GET http://169.254.169.254/ HTTP/1.1\r\nHost: 169.254.169.254\r\n\r\n",
        b"GET http://example.com/ HTTP/1.1\r\nHost: other.com\r\n\r\n",
    ):
        with pytest.raises(EgressRejected):
            parse_forward_request(request, policy)
    with pytest.raises(EgressRejected):
        parse_forward_request(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n", _public_policy(SM_EGRESS_PUBLIC_WEB=""))


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_ip", ["127.0.0.1", "169.254.169.254", "192.168.1.1", "10.0.0.1", "100.64.0.1",
                                       "224.0.0.1", "168.63.129.16", "::1", "::ffff:10.0.0.1", "fc00::1", "fe80::1", "64:ff9b::a00:1"])
async def test_public_web_dns_mixed_answers_rejected_before_connection(monkeypatch, bad_ip):
    import socket
    from workspace_runtime_agent.egress_proxy import EgressRejected, _open_public_web_connection

    async def resolve(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", 443)),
                (socket.AF_INET6 if ":" in bad_ip else socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (bad_ip, 443))]

    async def connect(*args, **kwargs):
        pytest.fail("mixed public/private DNS must not open any upstream connection")

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    monkeypatch.setattr(asyncio, "open_connection", connect)
    with pytest.raises(EgressRejected, match="non-public"):
        await _open_public_web_connection("example.com", 443)


@pytest.mark.asyncio
async def test_public_web_connection_pins_resolved_numeric_ip(monkeypatch):
    import socket
    from workspace_runtime_agent.egress_proxy import _open_public_web_connection
    lookups, connections = [], []

    async def resolve(host, port, **kwargs):
        lookups.append((host, port))
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", port))]

    async def connect(host, port, **kwargs):
        connections.append((host, port, kwargs))
        return ("reader", "writer")

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    monkeypatch.setattr(asyncio, "open_connection", connect)
    assert await _open_public_web_connection("example.com", 443) == ("reader", "writer")
    assert lookups == [("example.com", 443)]
    assert connections == [("8.8.8.8", 443, {"family": socket.AF_INET, "flags": socket.AI_NUMERICHOST | socket.AI_NUMERICSERV})]
