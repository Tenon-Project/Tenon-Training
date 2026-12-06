#!/usr/bin/env python3
"""Generate the one-time trust material for the Workspace Runtime stack.

The generated directory is intentionally non-rotating and non-overwriting.  A
future certificate rotation command must publish a new trust set explicitly;
silently replacing only part of this directory could split the Gateway, Agent,
and Panel trust domains.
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
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def _certificate_pem(certificate: x509.Certificate) -> bytes:
    return certificate.public_bytes(serialization.Encoding.PEM)


def _build_ca(
    *, now: datetime
):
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
    return (
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")


def _exclusive_write(path: Path, value: bytes, mode: int) -> None:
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
    """Create a complete, isolated Runtime trust set without overwriting files."""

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
