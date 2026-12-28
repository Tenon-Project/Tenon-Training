"""浏览器 E2E 的 HTTPS 证书准备与主机名校验辅助。

校验对外主机名合法性与回环解析，按需签发短期自签证书，或在真实浏览器模式
下从环境变量读取外部证书与私钥并做完整的合法性与匹配性校验。
"""
from __future__ import annotations

import datetime as dt
import ipaddress
import os
import re
import socket
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from cryptography.x509.oid import NameOID


_DNS_LABEL = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def _hostname(value: str) -> str:
    """规范化并校验单个 DNS 主机名。

    Args:
        value: 待校验的主机名原文。

    Returns:
        小写规范化后的主机名。

    Raises:
        RuntimeError: 主机名为空、含首尾空白、超长、含路径或端口分隔符，
            或任一标签不符合 DNS 标签规则时。
    """
    hostname = value.strip().lower()
    if (
        not hostname
        or hostname != value
        or len(hostname) > 253
        or "/" in hostname
        or ":" in hostname
        or any(not _DNS_LABEL.fullmatch(label) for label in hostname.split("."))
    ):
        raise RuntimeError("Codex browser E2E public host is invalid")
    return hostname


def _regular_file(path_value: str, *, label: str, maximum: int) -> Path:
    """校验给定路径是普通绝对文件且大小在上限内。

    Args:
        path_value: 文件系统路径原文。
        label: 出错信息中用于标识该文件的名称。
        maximum: 允许的最大字节数。

    Returns:
        校验通过的 Path 对象。

    Raises:
        RuntimeError: 路径不是绝对路径、不是普通文件、是符号链接或大小越界时。
    """
    path = Path(path_value)
    if not path.is_absolute() or not path.is_file() or path.is_symlink():
        raise RuntimeError(f"Codex browser E2E {label} file is invalid")
    if not 1 <= path.stat().st_size <= maximum:
        raise RuntimeError(f"Codex browser E2E {label} file size is invalid")
    return path


def _dns_name_matches(pattern: str, hostname: str) -> bool:
    """判断证书 DNS SAN 模式是否覆盖目标主机名。

    仅接受完全相等或形如 ``*.example.com`` 的单级通配匹配，且通配符只允许
    出现在最左侧标签，避免匹配到多级子域。

    Args:
        pattern: 证书中的 DNS SAN 名称模式。
        hostname: 需要被覆盖的目标主机名。

    Returns:
        匹配成功返回 True，否则返回 False。
    """
    candidate = pattern.strip().lower()
    if "*" not in candidate:
        return candidate == hostname
    if not candidate.startswith("*.") or candidate.count("*") != 1:
        return False
    suffix = candidate[2:]
    return (
        bool(suffix)
        and hostname.endswith("." + suffix)
        and hostname.count(".") == suffix.count(".") + 1
    )


def _require_loopback_browser_host(hostname: str) -> None:
    """断言主机名可解析且全部解析结果都指向回环地址。

    Args:
        hostname: 待校验的主机名。

    Raises:
        RuntimeError: 主机名非法、无法解析，或解析结果中存在非回环地址时。
    """
    hostname = _hostname(hostname)
    try:
        addresses = {
            ipaddress.ip_address(result[4][0])
            for result in socket.getaddrinfo(
                hostname,
                443,
                type=socket.SOCK_STREAM,
            )
        }
    except (OSError, ValueError) as error:
        raise RuntimeError("Codex browser E2E public host cannot be resolved") from error
    if not addresses or any(not address.is_loopback for address in addresses):
        raise RuntimeError("Codex browser E2E public host must resolve only to loopback")


def _write_self_signed_https_certificate(
    directory: Path,
    hostnames: tuple[str, ...],
) -> tuple[Path, Path]:
    if not hostnames:
        raise RuntimeError("Codex browser E2E certificate requires a hostname")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostnames[0])])
    now = dt.datetime.now(dt.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(hostname) for hostname in hostnames]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    certificate_path = directory / "nginx.pem"
    private_key_path = directory / "nginx.key"
    certificate_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    private_key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    certificate_path.chmod(0o644)
    private_key_path.chmod(0o600)
    return certificate_path, private_key_path


def _resolve_browser_https_certificate(
    directory: Path,
    hostname: str,
    *,
    use_codex_browser: bool,
    additional_hostnames: tuple[str, ...] = (),
) -> tuple[Path, Path]:
    """准备 nginx 使用的证书与私钥文件，返回两者在目标目录中的路径。

    非真实浏览器模式直接签发覆盖全部主机名的短期自签证书；真实浏览器模式
    则从环境变量读取外部证书与私钥，并逐项校验其为绝对普通文件、私钥权限
    收敛、非自签、处于有效期、SAN 覆盖全部主机名且公钥与私钥配对。

    Args:
        directory: 证书与私钥的输出目录。
        hostname: 主主机名。
        use_codex_browser: 是否使用真实浏览器（决定证书来源）。
        additional_hostnames: 额外需要被 SAN 覆盖的主机名。

    Returns:
        ``(证书路径, 私钥路径)`` 二元组。

    Raises:
        RuntimeError: 主机名或 TLS 材料任一校验不通过时。
    """
    required_hostnames = tuple(
        dict.fromkeys((_hostname(hostname), *(_hostname(value) for value in additional_hostnames)))
    )
    if not use_codex_browser:
        return _write_self_signed_https_certificate(directory, required_hostnames)

    certificate_path = _regular_file(
        os.environ.get("WORKSPACE_RUNTIME_BROWSER_TLS_CERTIFICATE_FILE", ""),
        label="certificate",
        maximum=1024 * 1024,
    )
    private_key_path = _regular_file(
        os.environ.get("WORKSPACE_RUNTIME_BROWSER_TLS_PRIVATE_KEY_FILE", ""),
        label="private key",
        maximum=64 * 1024,
    )
    if private_key_path.stat().st_mode & 0o077:
        raise RuntimeError("Codex browser E2E private key permissions are too broad")

    certificate_bytes = certificate_path.read_bytes()
    private_key_bytes = private_key_path.read_bytes()
    try:
        certificate = x509.load_pem_x509_certificate(certificate_bytes)
        private_key = load_pem_private_key(private_key_bytes, password=None)
    except (TypeError, ValueError) as error:
        raise RuntimeError("Codex browser E2E TLS material is invalid") from error
    if certificate.issuer == certificate.subject:
        raise RuntimeError("Codex browser E2E certificate is self-signed")
    now = dt.datetime.now(dt.UTC)
    if not certificate.not_valid_before_utc <= now < certificate.not_valid_after_utc:
        raise RuntimeError("Codex browser E2E certificate is not currently valid")
    try:
        names = certificate.extensions.get_extension_for_class(
            x509.SubjectAlternativeName
        ).value.get_values_for_type(x509.DNSName)
    except x509.ExtensionNotFound as error:
        raise RuntimeError("Codex browser E2E certificate has no DNS SAN") from error
    for required_hostname in required_hostnames:
        if not any(_dns_name_matches(name, required_hostname) for name in names):
            raise RuntimeError(
                "Codex browser E2E certificate does not cover "
                f"{required_hostname}"
            )
    certificate_public_key = certificate.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    private_public_key = private_key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    if certificate_public_key != private_public_key:
        raise RuntimeError("Codex browser E2E certificate and private key differ")

    target_certificate = directory / "nginx.pem"
    target_private_key = directory / "nginx.key"
    target_certificate.write_bytes(certificate_bytes)
    target_private_key.write_bytes(private_key_bytes)
    target_certificate.chmod(0o644)
    target_private_key.chmod(0o600)
    return target_certificate, target_private_key


__all__ = [
    "_dns_name_matches",
    "_require_loopback_browser_host",
    "_resolve_browser_https_certificate",
]
