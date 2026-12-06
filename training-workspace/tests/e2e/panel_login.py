"""真实 Panel 联调客户端的密码传输契约。"""

from __future__ import annotations

import base64

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa


def encrypted_login_body(username: str, password: str, public_key_pem: str) -> dict[str, str]:
    """使用登录端点公开的 RSA 公钥构造 OAEP-SHA256 密文请求。"""

    public_key = serialization.load_pem_public_key(public_key_pem.encode("ascii"))
    if not isinstance(public_key, rsa.RSAPublicKey) or public_key.key_size < 2048:
        raise ValueError("Panel login RSA public key is invalid")
    encrypted = public_key.encrypt(
        password.encode("utf-8"),
        padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None,
        ),
    )
    return {
        "username": username,
        "encrypted_password": base64.b64encode(encrypted).decode("ascii"),
        "device_name": "workspace-create-start-e2e",
    }
