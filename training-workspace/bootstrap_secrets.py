#!/usr/bin/env python3
"""生成 Workspace Runtime 栈的一次性信任材料。

生成目录刻意不做轮转、也不覆盖既有文件。未来的证书轮转命令必须显式发布一套
新的信任集合；只替换本目录中的一部分，会把 Gateway、Agent 与 Panel 的信任域
割裂开。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PrivateKey
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

_PYTHON_ROOT = str((Path(__file__).resolve().parent / "python"))
if _PYTHON_ROOT not in sys.path:
    sys.path.insert(0, _PYTHON_ROOT)

from workspace_runtime_pki import generate_runtime_pki_key, signing_hash_algorithm


_DIGEST: Final = re.compile(r"^sha256:[0-9a-f]{64}$")
_GATEWAY_NAME: Final = re.compile(
    r"^[a-z0-9](?:[a-z0-9._-]{0,251}[a-z0-9])?$"
)
_IMAGE_REFERENCE: Final = re.compile(
    r"^[A-Za-z0-9._-]+(?::[0-9]+)?(?:/[A-Za-z0-9._-]+)+"
    r"@sha256:[0-9a-f]{64}$"
)
_KEY_ID: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# 信任材料的完整产出清单；落盘前后都会与该集合比对，防止漏写或越写。
_OUTPUT_FILES: Final = (
    "ca.pem",
    "ca.key",
    "gateway.pem",
    "gateway.key",
    "agent.pem",
    "agent.key",
    "ticket-private-key.pem",
    "ticket-public-keys.json",
    "trusted-hosts.json",
    "image-catalog.json",
    "control-hmac",
    "ingress-proxy-secret",
    "workspace-runtime.env",
)


def _canonical_uuid(value: str, field: str) -> str:
    """校验字段值是规范形式的 UUID 字符串。

    Args:
        value: 待校验的值。
        field: 字段名，用于错误信息定位。

    Returns:
        规范形式的 UUID 字符串。

    Raises:
        ValueError: 值非字符串、不是 UUID 或未采用规范形式时抛出。
    """
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a canonical UUID")
    try:
        canonical = str(uuid.UUID(value))
    except (AttributeError, TypeError, ValueError) as error:
        raise ValueError(f"{field} must be a canonical UUID") from error
    if canonical != value:
        raise ValueError(f"{field} must be a canonical UUID")
    return canonical


def _validate_inputs(
    *,
    host_id: str,
    host_instance_id: str,
    gateway_server_name: str,
    agent_digest: str,
    image_digest: str,
    image_reference: str,
    ticket_key_id: str,
) -> None:
    """校验引导所需的宿主身份、镜像摘要与密钥标识。

    Args:
        host_id: 宿主标识，须是规范 UUID。
        host_instance_id: 宿主实例标识，须是规范 UUID。
        gateway_server_name: Gateway 的 DNS 风格服务名。
        agent_digest: Runtime Agent 的不可变 sha256 摘要。
        image_digest: 运行时镜像的不可变 sha256 摘要。
        image_reference: 绑定到 image_digest 的镜像仓库引用。
        ticket_key_id: 票据公钥的标识。

    Raises:
        ValueError: 任一入参的形状或取值不符合信任材料生成前提时抛出。
    """
    _canonical_uuid(host_id, "host_id")
    _canonical_uuid(host_instance_id, "host_instance_id")
    if (
        not isinstance(gateway_server_name, str)
        or not _GATEWAY_NAME.fullmatch(gateway_server_name)
        or len(gateway_server_name) > 253
    ):
        raise ValueError("gateway_server_name must be a lowercase DNS-style name")
    if not isinstance(agent_digest, str) or not _DIGEST.fullmatch(agent_digest):
        raise ValueError("agent_digest must be an immutable sha256 digest")
    if not isinstance(image_digest, str) or not _DIGEST.fullmatch(image_digest):
        raise ValueError("image_digest must be an immutable sha256 digest")
    if (
        not isinstance(image_reference, str)
        or not _IMAGE_REFERENCE.fullmatch(image_reference)
        or not image_reference.endswith(f"@{image_digest}")
    ):
        raise ValueError(
            "image_reference must be a repository reference pinned to image_digest"
        )
    if not isinstance(ticket_key_id, str) or not _KEY_ID.fullmatch(ticket_key_id):
        raise ValueError("ticket_key_id is invalid")


def _prepare_output_directory(output_dir: Path) -> tuple[Path, bool]:
    """准备存放信任材料的输出目录，拒绝符号链接与非空目录。

    Args:
        output_dir: 期望的输出目录路径。

    Returns:
        二元组 (目录路径, 是否由本次调用新建)。

    Raises:
        ValueError: 目标路径是符号链接或不是常规目录时抛出。
        FileExistsError: 目录已存在且非空时抛出，避免覆盖既有信任材料。
    """
    target = Path(output_dir).expanduser()
    if target.is_symlink():
        raise ValueError("output_dir cannot be a symbolic link")
    created = False
    try:
        target.mkdir(parents=True, mode=0o700)
        created = True
    except FileExistsError:
        if not target.is_dir() or target.is_symlink():
            raise ValueError("output_dir must be a regular directory") from None
    if not target.is_dir() or target.is_symlink():
        raise ValueError("output_dir must be a regular directory")
    os.chmod(target, 0o700)
    entries = list(target.iterdir())
    if entries:
        names = ", ".join(sorted(item.name for item in entries)[:5])
        raise FileExistsError(
            f"refusing to overwrite non-empty Workspace Runtime secret directory: {names}"
        )
    return target, created


def _private_key_pem(key) -> bytes:
    """把私钥序列化为未加密的 PKCS8 PEM 字节。"""
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def _certificate_pem(certificate: x509.Certificate) -> bytes:
    """把证书序列化为 PEM 字节。"""
    return certificate.public_bytes(serialization.Encoding.PEM)


def _build_ca(
    *, now: datetime
):
    """生成自签名的运行时 CA 密钥与证书，有效期十年。

    Args:
        now: 基准时间，证书生效时间提前五分钟以容忍时钟漂移。

    Returns:
        二元组 (CA 私钥, CA 证书)。
    """
    key = generate_runtime_pki_key()
    subject = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "Workspace Runtime CA")]
    )
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=None,
                decipher_only=None,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
            critical=False,
        )
        .sign(key, algorithm=signing_hash_algorithm(key))
    )
    return key, certificate


def _build_leaf(
    *,
    ca_key,
    ca_certificate: x509.Certificate,
    common_name: str,
    subject_alternative_name: x509.SubjectAlternativeName,
    extended_key_usage: x509.ObjectIdentifier,
    now: datetime,
):
    """由 CA 签发一张短期叶子证书，有效期三十天。

    Args:
        ca_key: 用于签名的 CA 私钥。
        ca_certificate: CA 证书，提供使用者与颁发者信息。
        common_name: 叶子证书的通用名。
        subject_alternative_name: 叶子证书的主题备用名。
        extended_key_usage: 限定用途的扩展密钥用法标识。
        now: 基准时间，证书生效时间提前五分钟以容忍时钟漂移。

    Returns:
        二元组 (叶子私钥, 叶子证书)。
    """
    key = generate_runtime_pki_key()
    certificate = (
        x509.CertificateBuilder()
        .subject_name(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
        )
        .issuer_name(ca_certificate.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=None,
                decipher_only=None,
            ),
            critical=True,
        )
        .add_extension(subject_alternative_name, critical=False)
        .add_extension(
            x509.ExtendedKeyUsage([extended_key_usage]), critical=False
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(
                ca_key.public_key()
            ),
            critical=False,
        )
        .sign(ca_key, algorithm=signing_hash_algorithm(ca_key))
    )
    return key, certificate


def _json_bytes(value: object) -> bytes:
    """把值序列化为键排序、带尾换行的 UTF-8 JSON 字节。"""
    return (
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")


def _exclusive_write(path: Path, value: bytes, mode: int) -> None:
    """以排他方式写入文件并落盘，失败时清理残留文件。

    Args:
        path: 目标文件路径，必须尚不存在。
        value: 待写入的字节内容。
        mode: 文件权限模式。

    Raises:
        FileExistsError: 目标文件已存在时抛出。
        OSError: 写入或权限设置失败时抛出；抛出前会尽力删除半成品文件。
    """
    descriptor = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        mode,
    )
    try:
        with os.fdopen(descriptor, "wb", closefd=True) as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(path, mode)
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        raise


def bootstrap(
    *,
    output_dir: str | Path,
    host_id: str,
    host_instance_id: str,
    gateway_server_name: str,
    agent_digest: str,
    image_digest: str,
    image_reference: str,
    ticket_key_id: str,
) -> dict[str, str]:
    """在不覆盖任何文件的前提下生成一套完整的运行时信任材料。

    依次校验入参、准备输出目录、签发 CA 与 Gateway / Agent 叶子证书、生成
    ML-DSA-87 票据密钥，随后以排他写方式落盘全部信任文件与环境变量清单。
    任一步失败都会回滚本次已写入的文件与新建的目录。

    Args:
        output_dir: 信任材料输出目录。
        host_id: 宿主标识，须是规范 UUID。
        host_instance_id: 宿主实例标识，须是规范 UUID。
        gateway_server_name: Gateway 的服务名，同时作为证书通用名与 SAN。
        agent_digest: Runtime Agent 的不可变 sha256 摘要。
        image_digest: 运行时镜像的不可变 sha256 摘要。
        image_reference: 绑定到 image_digest 的镜像仓库引用。
        ticket_key_id: 票据公钥的标识。

    Returns:
        环境变量名到取值的映射，可直接写入 workspace-runtime.env。

    Raises:
        ValueError: 入参校验失败或输出目录不可用时抛出。
        FileExistsError: 输出目录非空或某个信任文件已存在时抛出。
        OSError: 文件写入或目录同步失败时抛出。
        RuntimeError: 待写入文件集合与声明的产出清单不一致时抛出。
    """
    _validate_inputs(
        host_id=host_id,
        host_instance_id=host_instance_id,
        gateway_server_name=gateway_server_name,
        agent_digest=agent_digest,
        image_digest=image_digest,
        image_reference=image_reference,
        ticket_key_id=ticket_key_id,
    )
    target, created_directory = _prepare_output_directory(Path(output_dir))

    now = datetime.now(UTC).replace(microsecond=0)
    ca_key, ca_certificate = _build_ca(now=now)
    gateway_key, gateway_certificate = _build_leaf(
        ca_key=ca_key,
        ca_certificate=ca_certificate,
        common_name=gateway_server_name,
        subject_alternative_name=x509.SubjectAlternativeName(
            [x509.DNSName(gateway_server_name)]
        ),
        extended_key_usage=ExtendedKeyUsageOID.SERVER_AUTH,
        now=now,
    )
    runtime_uri = (
        "spiffe://tenon/runtime/host/"
        f"{host_id}/instance/{host_instance_id}"
    )
    agent_key, agent_certificate = _build_leaf(
        ca_key=ca_key,
        ca_certificate=ca_certificate,
        common_name=f"workspace-runtime-agent-{host_id}",
        subject_alternative_name=x509.SubjectAlternativeName(
            [x509.UniformResourceIdentifier(runtime_uri)]
        ),
        extended_key_usage=ExtendedKeyUsageOID.CLIENT_AUTH,
        now=now,
    )
    ticket_key = MLDSA87PrivateKey.generate()

    gateway_fingerprint = gateway_certificate.fingerprint(hashes.SHA256()).hex()
    agent_fingerprint = agent_certificate.fingerprint(hashes.SHA256()).hex()
    result = {
        "WORKSPACE_RUNTIME_SECRETS_DIR": str(target.resolve()),
        "WORKSPACE_RUNTIME_PANEL_HOST_ID": host_id,
        "WORKSPACE_RUNTIME_PANEL_HOST_INSTANCE_ID": host_instance_id,
        "WORKSPACE_GATEWAY_SERVER_NAME": gateway_server_name,
        "WORKSPACE_GATEWAY_CERTIFICATE_SHA256": gateway_fingerprint,
        "WORKSPACE_AGENT_CERTIFICATE_SHA256": agent_fingerprint,
        "WORKSPACE_RUNTIME_AGENT_DIGEST": agent_digest,
        "WORKSPACE_RUNTIME_IMAGE_DIGEST": image_digest,
        "WORKSPACE_RUNTIME_IMAGE_REFERENCE": image_reference,
        "WORKSPACE_RUNTIME_TICKET_KEY_ID": ticket_key_id,
    }

    files: dict[str, tuple[bytes, int]] = {
        "ca.pem": (_certificate_pem(ca_certificate), 0o644),
        "ca.key": (_private_key_pem(ca_key), 0o600),
        "gateway.pem": (_certificate_pem(gateway_certificate), 0o644),
        "gateway.key": (_private_key_pem(gateway_key), 0o600),
        "agent.pem": (_certificate_pem(agent_certificate), 0o644),
        "agent.key": (_private_key_pem(agent_key), 0o600),
        "ticket-private-key.pem": (_private_key_pem(ticket_key), 0o600),
        "ticket-public-keys.json": (
            _json_bytes(
                {
                    "schema_version": 1,
                    "keys": [
                        {
                            "key_id": ticket_key_id,
                            "public_key_base64": base64.b64encode(
                                ticket_key.public_key().public_bytes_raw()
                            ).decode("ascii"),
                        }
                    ],
                }
            ),
            0o644,
        ),
        "trusted-hosts.json": (
            _json_bytes(
                {
                    "schema_version": 1,
                    "hosts": [
                        {
                            "host_id": host_id,
                            "host_instance_id": host_instance_id,
                            "certificate_fingerprint_sha256": agent_fingerprint,
                            "certificate_serial": str(agent_certificate.serial_number),
                            "status": "ready",
                        }
                    ],
                }
            ),
            0o644,
        ),
        "image-catalog.json": (
            _json_bytes(
                {
                    "schema_version": 1,
                    "images": [
                        {"digest": image_digest, "reference": image_reference}
                    ],
                }
            ),
            0o644,
        ),
        "control-hmac": (secrets.token_urlsafe(48).encode("ascii") + b"\n", 0o600),
        "ingress-proxy-secret": (secrets.token_urlsafe(48).encode("ascii") + b"\n", 0o600),
        "workspace-runtime.env": (
            "".join(f"{name}={value}\n" for name, value in result.items()).encode(
                "utf-8"
            ),
            0o600,
        ),
    }
    if set(files) != set(_OUTPUT_FILES):
        raise RuntimeError("Workspace Runtime bootstrap output set is incomplete")

    written: list[Path] = []
    try:
        for name in _OUTPUT_FILES:
            path = target / name
            value, mode = files[name]
            _exclusive_write(path, value, mode)
            written.append(path)
        directory_fd = os.open(target, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except BaseException:
        for path in reversed(written):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        if created_directory:
            try:
                target.rmdir()
            except OSError:
                pass
        raise
    return result


def _parser() -> argparse.ArgumentParser:
    """构造命令行参数解析器，定义信任材料生成的输入项与默认值。"""
    parser = argparse.ArgumentParser(
        description="Generate a non-overwriting Workspace Runtime trust set."
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("data/secrets/workspace-runtime"),
    )
    parser.add_argument("--host-id")
    parser.add_argument("--host-instance-id")
    parser.add_argument(
        "--gateway-server-name", default="workspace_runtime_gateway"
    )
    parser.add_argument("--agent-digest", required=True)
    parser.add_argument("--image-digest", required=True)
    parser.add_argument("--image-reference", required=True)
    parser.add_argument("--ticket-key-id", default="runtime-key-1")
    return parser


def main(argv: list[str] | None = None) -> int:
    """命令行入口：解析参数、生成信任材料并把结果以 JSON 输出。

    Args:
        argv: 命令行参数列表，缺省时读取进程参数。

    Returns:
        成功返回 0；入参或文件系统错误以退出码 73 结束进程。
    """
    parser = _parser()
    arguments = parser.parse_args(argv)
    host_id = arguments.host_id or str(uuid.uuid4())
    host_instance_id = arguments.host_instance_id or str(uuid.uuid4())
    try:
        result = bootstrap(
            output_dir=arguments.output_dir,
            host_id=host_id,
            host_instance_id=host_instance_id,
            gateway_server_name=arguments.gateway_server_name,
            agent_digest=arguments.agent_digest,
            image_digest=arguments.image_digest,
            image_reference=arguments.image_reference,
            ticket_key_id=arguments.ticket_key_id,
        )
    except (FileExistsError, OSError, ValueError) as error:
        parser.exit(73, f"error: {error}\n")
    json.dump(result, sys.stdout, ensure_ascii=False, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
