"""验证真实功能编排与产品登录页使用相同的 ML-KEM-1024 密码加密契约。"""

from __future__ import annotations

import base64

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.mlkem import MLKEM1024PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .panel_login import encrypted_login_body


def _b64u_decode(segment: str) -> bytes:
    """把去掉填充符的 URL-safe base64 片段还原为原始字节。

    Args:
        segment: 不含 ``=`` 填充的 URL-safe base64 字符串。

    Returns:
        解码后的原始字节。
    """
    padding_len = (-len(segment)) % 4
    return base64.urlsafe_b64decode(segment + "=" * padding_len)


def test_login_ciphertext_round_trip_and_no_plaintext() -> None:
    """密文可以按服务端 ML-KEM-1024 契约解密，请求不含明文密码字段。"""

    private_key = MLKEM1024PrivateKey.generate()
    public_payload = {
        "algorithm": "ML-KEM-1024+HKDF-SHA384+AES-256-GCM",
        "envelope_version": "pqc1",
        "key_id": "test-kem-key",
        "public_key": base64.b64encode(private_key.public_key().public_bytes_raw()).decode("ascii"),
    }
    body = encrypted_login_body("runtime-e2e", "训练密文测试", public_payload)
    assert set(body) == {"username", "encrypted_password", "device_name"}
    assert body["username"] == "runtime-e2e"
    parts = body["encrypted_password"].split(".")
    assert len(parts) == 5 and parts[0] == "pqc1" and parts[1] == "test-kem-key"
    shared_secret = private_key.decapsulate(_b64u_decode(parts[2]))
    aes_key = HKDF(
        algorithm=hashes.SHA384(),
        length=32,
        salt=b"test-kem-key",
        info=b"tenon.pwd.transport.pqc1",
    ).derive(shared_secret)
    plaintext = AESGCM(aes_key).decrypt(
        _b64u_decode(parts[3]),
        _b64u_decode(parts[4]),
        b"pqc1.test-kem-key",
    )
    assert plaintext.decode("utf-8") == "训练密文测试"
    assert encrypted_login_body("runtime-e2e", "训练密文测试", public_payload) != body


@pytest.mark.parametrize("kind", ("invalid", "wrong_algorithm", "bad_key_size", "wrong_version"))
def test_login_rejects_unusable_public_keys(kind: str) -> None:
    """非法或降级公钥不能使编排退回明文认证或弱算法。"""

    if kind == "invalid":
        payload = "unusable"
    elif kind == "wrong_algorithm":
        payload = {
            "algorithm": "RSA-OAEP-2048", "envelope_version": "pqc1",
            "key_id": "test-kem-key", "public_key": "AA==",
        }
    elif kind == "wrong_version":
        payload = {
            "algorithm": "ML-KEM-1024+HKDF-SHA384+AES-256-GCM", "envelope_version": "pqc2",
            "key_id": "test-kem-key", "public_key": "AA==",
        }
    else:
        payload = {
            "algorithm": "ML-KEM-1024+HKDF-SHA384+AES-256-GCM",
            "envelope_version": "pqc1",
            "key_id": "test-kem-key",
            "public_key": base64.b64encode(b"short").decode("ascii"),
        }
    with pytest.raises(ValueError):
        encrypted_login_body("runtime-e2e", "not-a-live-password", payload)  # type: ignore[arg-type]
