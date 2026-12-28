"""真实 Panel 联调客户端的密码传输契约（ML-KEM-1024 + AES-256-GCM）。"""

from __future__ import annotations

import base64
import os
import re
from collections.abc import Mapping

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.mlkem import MLKEM1024PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

_KEM_PREFIX = "pqc1"
_KEM_ALGORITHM = "ML-KEM-1024+HKDF-SHA384+AES-256-GCM"
_HKDF_INFO = b"tenon.pwd.transport.pqc1"
_KEY_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def encrypted_login_body(
    username: str,
    password: str,
    public_key_payload: Mapping[str, object],
) -> dict[str, str]:
    """使用登录端点公开的 ML-KEM-1024 公钥构造 pqc1 密文请求。"""

    if not isinstance(public_key_payload, Mapping):
        raise ValueError("Panel login public key payload is invalid")
    if public_key_payload.get("envelope_version") != _KEM_PREFIX:
        raise ValueError("Panel login public key envelope version is unsupported")
    if public_key_payload.get("algorithm") != _KEM_ALGORITHM:
        raise ValueError("Panel login public key algorithm is unsupported")
    key_id = public_key_payload.get("key_id")
    encoded_pub = public_key_payload.get("public_key")
    if not isinstance(key_id, str) or not _KEY_ID_RE.fullmatch(key_id):
        raise ValueError("Panel login ML-KEM-1024 key id is invalid")
    if not isinstance(encoded_pub, str) or not encoded_pub:
        raise ValueError("Panel login ML-KEM-1024 key payload is incomplete")
    raw_pub = base64.b64decode(encoded_pub.encode("ascii"), validate=True)
    if len(raw_pub) != 1568:
        raise ValueError("Panel login ML-KEM-1024 public key length is invalid")
    public_key = MLKEM1024PublicKey.from_public_bytes(raw_pub)
    shared_secret, kem_ciphertext = public_key.encapsulate()
    aad = f"{_KEM_PREFIX}.{key_id}".encode("utf-8")
    aes_key = HKDF(
        algorithm=hashes.SHA384(),
        length=32,
        salt=key_id.encode("ascii"),
        info=_HKDF_INFO,
    ).derive(shared_secret)
    nonce = os.urandom(12)
    ciphertext = AESGCM(aes_key).encrypt(nonce, password.encode("utf-8"), aad)

    def _b64u(raw: bytes) -> str:
        """把字节串编码为去掉填充符的 URL-safe base64 片段。

        Args:
            raw: 待编码的原始字节。

        Returns:
            不含 ``=`` 填充的 URL-safe base64 字符串。
        """
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    envelope = f"{_KEM_PREFIX}.{key_id}.{_b64u(kem_ciphertext)}.{_b64u(nonce)}.{_b64u(ciphertext)}"
    return {
        "username": username,
        "encrypted_password": envelope,
        "device_name": "workspace-create-start-e2e",
    }
