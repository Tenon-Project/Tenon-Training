from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

E2E_ROOT = Path(__file__).resolve().parent / "e2e"
if str(E2E_ROOT) not in sys.path:
    sys.path.insert(0, str(E2E_ROOT))

import browser_tls
from browser_tls import (
    _dns_name_matches,
    _require_loopback_browser_host,
    _resolve_browser_https_certificate,
)


def _write_certificate_set(
    tmp_path,
    *,
    hostname: str,
    self_signed: bool = False,
    additional_hostnames: tuple[str, ...] = (),
):
    now = dt.datetime.now(dt.UTC)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "E2E Test CA")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)])
    leaf = (
        x509.CertificateBuilder()
        .subject_name(leaf_name)
        .issuer_name(leaf_name if self_signed else ca.subject)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName(hostname), *(x509.DNSName(value) for value in additional_hostnames)]
            ),
            critical=False,
        )
        .sign(leaf_key if self_signed else ca_key, hashes.SHA256())
    )
    certificate_path = tmp_path / "source-chain.pem"
    certificate_path.write_bytes(
        leaf.public_bytes(serialization.Encoding.PEM)
        + ca.public_bytes(serialization.Encoding.PEM)
    )
    private_key_path = tmp_path / "source.key"
    private_key_path.write_bytes(
        leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    private_key_path.chmod(0o600)
    return certificate_path, private_key_path


def test_codex_browser_tls_uses_validated_external_certificate(monkeypatch, tmp_path):
    hostname = "workspace.browser.example.test"
    workspace_host = "ws-00000000000000000000000000000000.workspaces.browser.example.test"
    certificate_path, private_key_path = _write_certificate_set(
        tmp_path,
        hostname=hostname,
        additional_hostnames=("*.workspaces.browser.example.test",),
    )
    output = tmp_path / "output"
    output.mkdir()
    monkeypatch.setenv(
        "WORKSPACE_RUNTIME_BROWSER_TLS_CERTIFICATE_FILE",
        str(certificate_path),
    )
    monkeypatch.setenv(
        "WORKSPACE_RUNTIME_BROWSER_TLS_PRIVATE_KEY_FILE",
        str(private_key_path),
    )

    copied_certificate, copied_key = _resolve_browser_https_certificate(
        output,
        hostname,
        use_codex_browser=True,
        additional_hostnames=(workspace_host,),
    )

    assert copied_certificate.read_bytes() == certificate_path.read_bytes()
    assert copied_key.read_bytes() == private_key_path.read_bytes()
    assert copied_key.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize(
    ("pattern", "hostname", "expected"),
    (
        ("workspace.browser.example.test", "workspace.browser.example.test", True),
        ("*.browser.example.test", "workspace.browser.example.test", True),
        ("*.browser.example.test", "deep.workspace.browser.example.test", False),
        ("work*.browser.example.test", "workspace.browser.example.test", False),
    ),
)
def test_browser_tls_dns_san_matching_is_single_label_only(
    pattern,
    hostname,
    expected,
):
    assert _dns_name_matches(pattern, hostname) is expected


def test_codex_browser_host_must_resolve_only_to_loopback(monkeypatch):
    monkeypatch.setattr(
        browser_tls.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [
            (2, 1, 6, "", ("127.0.0.1", 443)),
            (30, 1, 6, "", ("::1", 443, 0, 0)),
        ],
    )
    _require_loopback_browser_host("workspace.browser.example.test")

    monkeypatch.setattr(
        browser_tls.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [(2, 1, 6, "", ("192.0.2.10", 443))],
    )
    with pytest.raises(RuntimeError, match="loopback"):
        _require_loopback_browser_host("workspace.browser.example.test")


@pytest.mark.parametrize(
    ("hostname", "self_signed", "message"),
    (
        ("other.browser.example.test", False, "does not cover"),
        ("workspace.browser.example.test", True, "self-signed"),
    ),
)
def test_codex_browser_tls_rejects_untrusted_or_wrong_identity(
    monkeypatch,
    tmp_path,
    hostname,
    self_signed,
    message,
):
    certificate_path, private_key_path = _write_certificate_set(
        tmp_path,
        hostname="workspace.browser.example.test",
        self_signed=self_signed,
    )
    monkeypatch.setenv(
        "WORKSPACE_RUNTIME_BROWSER_TLS_CERTIFICATE_FILE",
        str(certificate_path),
    )
    monkeypatch.setenv(
        "WORKSPACE_RUNTIME_BROWSER_TLS_PRIVATE_KEY_FILE",
        str(private_key_path),
    )

    with pytest.raises(RuntimeError, match=message):
        _resolve_browser_https_certificate(
            tmp_path,
            hostname,
            use_codex_browser=True,
        )
