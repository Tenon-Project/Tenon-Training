"""真实 Panel 联调客户端的密码传输契约（ML-KEM-1024 + AES-256-GCM）。"""

from __future__ import annotations

import base64
import os
from collections.abc import Mapping

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.mlkem import MLKEM1024PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

_KEM_PREFIX = "pqc1"
_HKDF_INFO = b"tenon.password.kem.v1"


def encrypted_login_body(
    username: str,
    password: str,
    public_key_payload: Mapping[str, object],
) -> dict[str, str]:
    """使用登录端点公开的 ML-KEM-1024 公钥构造 pqc1 密文请求。"""

    if not isinstance(public_key_payload, Mapping):
        raise ValueError("Panel login public key payload is invalid")
    if public_key_payload.get("algorithm") != "ML-KEM-1024":
        raise ValueError("Panel login public key algorithm must be ML-KEM-1024")
    key_id = public_key_payload.get("key_id")
    encoded_pub = public_key_payload.get("public_key")
    if not isinstance(key_id, str) or not key_id or not isinstance(encoded_pub, str) or not encoded_pub:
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
        salt=kem_ciphertext,
        info=_HKDF_INFO,
    ).derive(shared_secret)
    nonce = os.urandom(12)
    ciphertext = AESGCM(aes_key).encrypt(nonce, password.encode("utf-8"), aad)

    def _b64u(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    envelope = f"{_KEM_PREFIX}.{key_id}.{_b64u(kem_ciphertext)}.{_b64u(nonce)}.{_b64u(ciphertext)}"
    return {
        "username": username,
        "encrypted_password": envelope,
        "device_name": "workspace-create-start-e2e",
    }
