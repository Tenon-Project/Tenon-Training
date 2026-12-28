"""校验浏览器 HTTPS 证书链的校验边界：SAN 匹配、回环解析与不可信身份拒绝。

覆盖：外部证书按原样复制且私钥权限收紧、DNS SAN 通配只允许单层标签、浏览器
主机名只能解析到回环地址，以及域名不覆盖或自签证书被拒。
"""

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
    """在临时目录生成一套测试用证书链与私钥文件。

    Args:
        tmp_path: pytest 提供的临时目录。
        hostname: 叶子证书主域名，同时写入 SAN。
        self_signed: 为真时叶子证书自签，否则由内置测试 CA 签发。
        additional_hostnames: 追加到叶子证书 SAN 的额外域名。

    Returns:
        tuple[Path, Path]: (证书链 PEM 路径, 私钥 PEM 路径)，私钥权限为 0600。
    """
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
    """验证通过校验的外部证书按字节原样复制，且复制出的私钥不放宽权限。"""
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
    """验证 SAN 通配只匹配单层标签，多级子域与前缀通配均不匹配。"""
    assert _dns_name_matches(pattern, hostname) is expected


def test_codex_browser_host_must_resolve_only_to_loopback(monkeypatch):
    """验证浏览器主机名解析结果全部为回环地址时放行，出现公网地址即拒绝。"""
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
    """验证 SAN 不覆盖目标域名或证书为自签时拒绝提供浏览器 HTTPS 证书。"""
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
