"""验证真实功能编排与产品登录页使用相同的密码加密契约。"""

from __future__ import annotations

import base64

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

from .panel_login import encrypted_login_body


def test_login_ciphertext_round_trip_and_no_plaintext() -> None:
    """密文可以按服务端契约解密，请求不含明文密码字段。"""

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode("ascii")
    body = encrypted_login_body("runtime-e2e", "训练密文测试", public_key)
    assert set(body) == {"username", "encrypted_password", "device_name"}
    assert body["username"] == "runtime-e2e"
    assert private_key.decrypt(
        base64.b64decode(body["encrypted_password"], validate=True),
        padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None,
        ),
    ).decode("utf-8") == "训练密文测试"
    assert encrypted_login_body("runtime-e2e", "训练密文测试", public_key) != body


@pytest.mark.parametrize("kind", ("invalid", "wrong_algorithm", "weak_rsa"))
def test_login_rejects_unusable_public_keys(kind: str) -> None:
    """非法公钥不能使编排退回明文认证。"""

    if kind == "invalid":
        public_key = "unusable"
    else:
        key = (
            ed25519.Ed25519PrivateKey.generate().public_key()
            if kind == "wrong_algorithm"
            else rsa.generate_private_key(public_exponent=65537, key_size=1024).public_key()
        )
        public_key = key.public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        ).decode("ascii")
    with pytest.raises(ValueError):
        encrypted_login_body("runtime-e2e", "not-a-live-password", public_key)
