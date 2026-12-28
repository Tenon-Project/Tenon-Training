"""工作区部署密钥材料服务。

负责为工作区生成 Ed25519 Git 部署密钥对，并在恢复流程中核对私钥、公钥与
指纹三者是否自洽，避免使用被篡改或错配的密钥材料。
"""
from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass, field

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


@dataclass(frozen=True)
class WorkspaceDeployKeyPair:
    """一对工作区部署密钥及其公钥指纹。"""

    # 私钥 PEM 文本；repr=False 防止密钥内容出现在日志或异常信息中。
    private_key: str = field(repr=False)
    # OpenSSH 格式公钥行，末尾附带用途注释，可交给代码托管平台登记。
    public_key: str
    # 公钥的 SHA256 指纹，形如 "SHA256:<base64>"，用于核对密钥身份。
    fingerprint: str


def generate_workspace_deploy_key_pair(*, comment: str) -> WorkspaceDeployKeyPair:
    """生成一对 Ed25519 工作区部署密钥。

    Args:
        comment: 写入公钥行的注释标识，用于在代码托管平台上辨识密钥用途。

    Returns:
        生成的密钥对，含未加密私钥 PEM 文本、OpenSSH 公钥行与 SHA256 指纹。

    Raises:
        ValueError: 注释为空、超过 120 字符或包含空白字符时抛出。
    """
    normalized_comment = str(comment or "").strip()
    if (
        not normalized_comment
        or len(normalized_comment) > 120
        or any(character.isspace() for character in normalized_comment)
    ):
        raise ValueError("deploy key comment is invalid")
    key = Ed25519PrivateKey.generate()
    private_key = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    public_core = key.public_key().public_bytes(
        encoding=serialization.Encoding.OpenSSH,
        format=serialization.PublicFormat.OpenSSH,
    ).decode("ascii")
    encoded = public_core.split()[1]
    digest = base64.b64encode(
        hashlib.sha256(base64.b64decode(encoded, validate=True)).digest()
    ).decode("ascii").rstrip("=")
    return WorkspaceDeployKeyPair(
        private_key=private_key,
        public_key=f"{public_core} {normalized_comment}",
        fingerprint=f"SHA256:{digest}",
    )


def validate_workspace_deploy_key_pair(private_key: str, public_key: str, fingerprint: str) -> None:
    """核对恢复材料的私钥、公钥和指纹一致性。

    Args:
        private_key: 待校验的 OpenSSH 私钥 PEM 文本。
        public_key: 期望与该私钥配套的 OpenSSH 公钥行。
        fingerprint: 期望的公钥 SHA256 指纹。

    Raises:
        ValueError: 私钥类型或长度非法、算法不是 Ed25519，或公钥、指纹与私钥不匹配时抛出。
    """
    if type(private_key) is not str or len(private_key) > 32768:
        raise ValueError('workspace private key is invalid')
    restored = serialization.load_ssh_private_key(private_key.encode('utf-8'), password=None)
    if not isinstance(restored, Ed25519PrivateKey):
        raise ValueError('workspace private key algorithm is invalid')
    public_core = restored.public_key().public_bytes(encoding=serialization.Encoding.OpenSSH,
        format=serialization.PublicFormat.OpenSSH).decode('ascii')
    if type(public_key) is not str or ' '.join(public_key.split()[:2]) != public_core:
        raise ValueError('workspace public key differs from private key')
    digest = base64.b64encode(hashlib.sha256(base64.b64decode(public_core.split()[1], validate=True)).digest()).decode('ascii').rstrip('=')
    if fingerprint != f'SHA256:{digest}':
        raise ValueError('workspace key fingerprint differs')


__all__ = ["WorkspaceDeployKeyPair", "generate_workspace_deploy_key_pair", "validate_workspace_deploy_key_pair"]
