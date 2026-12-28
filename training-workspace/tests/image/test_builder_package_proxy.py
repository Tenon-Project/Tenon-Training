import asyncio
import socket

import pytest
from workspace_image_builder.package_proxy import package_policy, parse_package_connect, public_address, resolve_public
from workspace_runtime_agent.egress_proxy import EgressRejected


@pytest.mark.parametrize("address", ["127.0.0.1", "192.168.1.112", "10.0.0.1", "169.254.169.254",
                                     "100.64.0.1", "224.0.0.1", "::1", "fc00::1", "::ffff:8.8.8.8"])
def test_non_public_addresses_denied(address):
    assert not public_address(address)


def test_only_exact_vendor_and_tls_port():
    policy = package_policy(frozenset({"pypi.org"}))
    for version in ("1.0", "1.1"):
        assert parse_package_connect(
            f"CONNECT pypi.org:443 HTTP/{version}\r\nHost: pypi.org:443\r\n\r\n".encode(), policy
        ).host == "pypi.org"
    for target in ("192.168.1.112:443", "pypi.org.attacker.example:443", "pypi.org:80"):
        with pytest.raises(EgressRejected):
            parse_package_connect(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode(), policy)
    with pytest.raises(ValueError):
        package_policy(frozenset({"attacker.example"}))


def _dns(*addresses):
    async def lookup(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (a, 443))
                for a in addresses]
    return lookup


def test_every_dns_answer_must_be_public_and_connection_uses_numbers():
    assert asyncio.run(resolve_public("pypi.org", 443, _dns("151.101.0.223"))) == (
        (socket.AF_INET, "151.101.0.223"),)
    with pytest.raises(EgressRejected):
        asyncio.run(resolve_public("pypi.org", 443, _dns("151.101.0.223", "192.168.1.112")))


def test_scanner_proxy_is_separate_from_package_allowlist():
    with pytest.raises(ValueError):
        package_policy(frozenset({"ghcr.io"}))
    with pytest.raises(ValueError):
        package_policy(frozenset({"pypi.org"}), "scanner")
    assert package_policy(frozenset({"ghcr.io"}), "scanner").allowed_hosts == frozenset({"ghcr.io"})


@pytest.mark.parametrize("host", ["archive.ubuntu.com", "security.ubuntu.com", "ports.ubuntu.com"])
def test_ubuntu_only_exact_opt_in_https_package_origins(host):
    restricted = package_policy(frozenset({"pypi.org"}))
    allowed = package_policy(frozenset({host}))
    request = f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n".encode()
    with pytest.raises(EgressRejected):
        parse_package_connect(request, restricted)
    assert parse_package_connect(request, allowed).host == host
    for target in (f"{host}:80", f"{host}.attacker.example:443", "mirror.ubuntu.com:443"):
        with pytest.raises(EgressRejected):
            parse_package_connect(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode(), allowed)
    assert asyncio.run(resolve_public(host, 443, _dns("91.189.91.82"))) == ((socket.AF_INET, "91.189.91.82"),)
    with pytest.raises(EgressRejected):
        asyncio.run(resolve_public(host, 443, _dns("91.189.91.82", "192.168.1.112")))
    with pytest.raises(ValueError):
        package_policy(frozenset({host}), "scanner")
