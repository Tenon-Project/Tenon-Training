"""Workspace Runtime 独立 PKI 能力探测与后量子/高强度签名辅助模块。

供 `workspace_runtime_agent`、`workspace_runtime_gateway` 与 `bootstrap_secrets` 使用，
不依赖 `src.apps.*`，从而可在独立容器 / 宿主机代理进程中直接运行。
"""

from __future__ import annotations

import datetime as dt
from functools import lru_cache
import logging
import os
import ssl
import tempfile

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.mldsa import (
    MLDSA87PrivateKey,
    MLDSA87PublicKey,
)
from cryptography.x509.oid import NameOID

logger = logging.getLogger(__name__)

RUNTIME_PKI_ALGO_MLDSA87 = "ml-dsa-87"
RUNTIME_PKI_ALGO_ECDSA_P384 = "ecdsa-p384"
_WARNED_FALLBACK = False


@lru_cache(maxsize=1)
def runtime_tls_supports_mldsa87() -> bool:
    """探测当前 Python `ssl` 底层 OpenSSL 是否支持加载 ML-DSA-87 TLS 证书链。"""
    private_key = MLDSA87PrivateKey.generate()
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "tenon-pqc-probe")])
    now = dt.datetime.now(dt.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .sign(private_key, None)
    )
    key_pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    cert_pem = certificate.public_bytes(serialization.Encoding.PEM)

    temp_cert_path = ""
    temp_key_path = ""
    try:
        with tempfile.NamedTemporaryFile(mode="wb", suffix=".pem", delete=False) as cert_file:
            cert_file.write(cert_pem)
            temp_cert_path = cert_file.name
        with tempfile.NamedTemporaryFile(mode="wb", suffix=".key", delete=False) as key_file:
            key_file.write(key_pem)
            temp_key_path = key_file.name
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certfile=temp_cert_path, keyfile=temp_key_path)
        return True
    except (ssl.SSLError, OSError, ValueError):
        return False
    finally:
        for path in (temp_cert_path, temp_key_path):
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass


def resolve_runtime_pki_algorithm(*, prefer_pqc: bool = True) -> str:
    """选择当前运行环境可用的最高强度 Runtime mTLS PKI 算法。"""
    global _WARNED_FALLBACK
    if prefer_pqc and runtime_tls_supports_mldsa87():
        return RUNTIME_PKI_ALGO_MLDSA87
    if prefer_pqc and not _WARNED_FALLBACK:
        _WARNED_FALLBACK = True
        logger.warning(
            "Current Python ssl OpenSSL build (%s) does not support ML-DSA-87 TLS cert chains; "
            "falling back to ECDSA-P384 for runtime mTLS PKI.",
            ssl.OPENSSL_VERSION,
        )
    return RUNTIME_PKI_ALGO_ECDSA_P384


def generate_runtime_pki_key(
    algorithm: str | None = None,
) -> MLDSA87PrivateKey | ec.EllipticCurvePrivateKey:
    """生成用于 Runtime CA / mTLS 叶证书签发的非对称私钥。"""
    selected = algorithm or resolve_runtime_pki_algorithm()
    if selected == RUNTIME_PKI_ALGO_MLDSA87:
        return MLDSA87PrivateKey.generate()
    if selected == RUNTIME_PKI_ALGO_ECDSA_P384:
        return ec.generate_private_key(ec.SECP384R1())
    raise ValueError(f"Unsupported runtime PKI algorithm: {selected}")


def signing_hash_algorithm(private_key: object) -> hashes.HashAlgorithm | None:
    """返回 X.509 签发所需的摘要算法。"""
    if isinstance(private_key, MLDSA87PrivateKey):
        return None
    if isinstance(private_key, ec.EllipticCurvePrivateKey) and isinstance(
        private_key.curve, ec.SECP384R1
    ):
        return hashes.SHA384()
    raise ValueError("Unsupported runtime PKI private key type")


def is_allowed_runtime_pki_public_key(key: object) -> bool:
    """校验公钥是否为允许的 Runtime PKI 类型（ML-DSA-87 或 ECDSA-P384）。"""
    if isinstance(key, MLDSA87PublicKey):
        return True
    return isinstance(key, ec.EllipticCurvePublicKey) and isinstance(
        key.curve, ec.SECP384R1
    )


def public_keys_equal(left: object, right: object) -> bool:
    """比较两把公钥的 SubjectPublicKeyInfo DER 编码是否一致。"""
    if not hasattr(left, "public_bytes") or not hasattr(right, "public_bytes"):
        return False
    try:
        return left.public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ) == right.public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    except Exception:
        return False


def verify_x509_certificate_signature(
    issuer_public_key: object,
    certificate: x509.Certificate,
) -> None:
    """验证 X.509 证书签名；拒绝弱算法与无效签名。"""
    if isinstance(issuer_public_key, MLDSA87PublicKey):
        issuer_public_key.verify(
            certificate.signature,
            certificate.tbs_certificate_bytes,
        )
        return
    if isinstance(issuer_public_key, ec.EllipticCurvePublicKey) and isinstance(
        issuer_public_key.curve, ec.SECP384R1
    ):
        hash_alg = certificate.signature_hash_algorithm
        if not isinstance(hash_alg, (hashes.SHA384, hashes.SHA512)):
            raise ValueError("Runtime ECDSA-P384 certificate must use SHA384 or SHA512")
        issuer_public_key.verify(
            certificate.signature,
            certificate.tbs_certificate_bytes,
            ec.ECDSA(hash_alg),
        )
        return
    raise ValueError("Unsupported runtime PKI issuer public key type")
