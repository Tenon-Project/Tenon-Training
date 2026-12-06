from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass, field

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


@dataclass(frozen=True)
class WorkspaceDeployKeyPair:
    private_key: str = field(repr=False)
    public_key: str
    fingerprint: str


def generate_workspace_deploy_key_pair(*, comment: str) -> WorkspaceDeployKeyPair:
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
    """核对恢复材料的私钥、公钥和指纹一致性。"""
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
