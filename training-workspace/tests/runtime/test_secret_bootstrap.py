"""校验运行时密钥自举生成的完整证书链、清单文件、权限收紧与不覆盖语义。

验证一次自举产出全套 CA/网关/Agent 证书与票据密钥、可信主机与镜像目录清单，
私钥与共享密钥权限为 0600，票据公钥与私钥数学一致，重复自举拒绝覆盖，
可变或畸形身份输入在生成前即被拒绝。
"""

from __future__ import annotations

import base64
import json
import stat

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization


HOST_ID = "123e4567-e89b-12d3-a456-426614174004"
HOST_INSTANCE_ID = "123e4567-e89b-12d3-a456-426614174005"
AGENT_DIGEST = "sha256:" + "a" * 64
IMAGE_DIGEST = "sha256:" + "b" * 64
IMAGE_REFERENCE = f"registry.internal/code-server@{IMAGE_DIGEST}"


def test_bootstrap_generates_complete_non_overwriting_runtime_secret_set(tmp_path):
    """验证自举产出完整证书链与清单、私钥权限收紧，且拒绝覆盖已有输出目录。"""
    from bootstrap_secrets import bootstrap

    target = tmp_path / "workspace-runtime"
    result = bootstrap(
        output_dir=target,
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        gateway_server_name="workspace_runtime_gateway",
        agent_digest=AGENT_DIGEST,
        image_digest=IMAGE_DIGEST,
        image_reference=IMAGE_REFERENCE,
        ticket_key_id="runtime-key-1",
    )

    expected = {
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
    }
    assert {item.name for item in target.iterdir()} == expected
    assert result["WORKSPACE_RUNTIME_PANEL_HOST_ID"] == HOST_ID
    assert result["WORKSPACE_RUNTIME_PANEL_HOST_INSTANCE_ID"] == HOST_INSTANCE_ID
    assert result["WORKSPACE_GATEWAY_SERVER_NAME"] == "workspace_runtime_gateway"
    assert len(result["WORKSPACE_GATEWAY_CERTIFICATE_SHA256"]) == 64

    ca = x509.load_pem_x509_certificate((target / "ca.pem").read_bytes())
    gateway = x509.load_pem_x509_certificate((target / "gateway.pem").read_bytes())
    agent = x509.load_pem_x509_certificate((target / "agent.pem").read_bytes())
    assert gateway.issuer == ca.subject
    assert agent.issuer == ca.subject

    public_keys = json.loads((target / "ticket-public-keys.json").read_text())
    assert public_keys["schema_version"] == 1
    assert public_keys["keys"][0]["key_id"] == "runtime-key-1"
    raw_public = base64.b64decode(public_keys["keys"][0]["public_key_base64"])
    private_key = serialization.load_pem_private_key(
        (target / "ticket-private-key.pem").read_bytes(), password=None
    )
    assert raw_public == private_key.public_key().public_bytes_raw()

    hosts = json.loads((target / "trusted-hosts.json").read_text())
    assert hosts == {
        "schema_version": 1,
        "hosts": [
            {
                "host_id": HOST_ID,
                "host_instance_id": HOST_INSTANCE_ID,
                "certificate_fingerprint_sha256": result[
                    "WORKSPACE_AGENT_CERTIFICATE_SHA256"
                ],
                "certificate_serial": str(agent.serial_number),
                "status": "ready",
            }
        ],
    }
    assert json.loads((target / "image-catalog.json").read_text()) == {
        "schema_version": 1,
        "images": [{"digest": IMAGE_DIGEST, "reference": IMAGE_REFERENCE}],
    }

    for name in (
        "ca.key",
        "gateway.key",
        "agent.key",
        "ticket-private-key.pem",
        "control-hmac",
        "ingress-proxy-secret",
    ):
        assert stat.S_IMODE((target / name).stat().st_mode) == 0o600

    with pytest.raises(FileExistsError, match="refusing to overwrite"):
        bootstrap(
            output_dir=target,
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            gateway_server_name="workspace_runtime_gateway",
            agent_digest=AGENT_DIGEST,
            image_digest=IMAGE_DIGEST,
            image_reference=IMAGE_REFERENCE,
            ticket_key_id="runtime-key-1",
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("gateway_server_name", "https://gateway.invalid"),
        ("agent_digest", "sha256:short"),
        ("image_reference", "registry.internal/code-server:latest"),
        ("ticket_key_id", "bad key id"),
    ],
)
def test_bootstrap_rejects_mutable_or_malformed_identity_inputs(tmp_path, field, value):
    """验证可变或畸形的身份输入（网关名、摘要长度、镜像标签、密钥 id）在生成前即被拒绝。"""
    from bootstrap_secrets import bootstrap

    arguments = {
        "output_dir": tmp_path / field,
        "host_id": HOST_ID,
        "host_instance_id": HOST_INSTANCE_ID,
        "gateway_server_name": "workspace_runtime_gateway",
        "agent_digest": AGENT_DIGEST,
        "image_digest": IMAGE_DIGEST,
        "image_reference": IMAGE_REFERENCE,
        "ticket_key_id": "runtime-key-1",
    }
    arguments[field] = value
    with pytest.raises(ValueError):
        bootstrap(**arguments)
