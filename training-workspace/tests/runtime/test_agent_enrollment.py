"""运行时宿主注册测试：CSR 契约、证书落盘、安全能力门与面板 CA 校验。"""
from __future__ import annotations

import datetime as dt
import ssl
import stat

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from workspace_runtime_pki import (
    generate_runtime_pki_key,
    public_keys_equal,
    signing_hash_algorithm,
)
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


HOST_ID = "123e4567-e89b-12d3-a456-426614174050"
HOST_INSTANCE_ID = "123e4567-e89b-12d3-a456-426614174051"
AGENT_DIGEST = "sha256:" + "a" * 64
NOW = dt.datetime(2026, 7, 14, 12, 0, tzinfo=dt.UTC)


def _sign_agent(csr_pem: str):
    """用临时自签 CA 为 Agent CSR 签发客户端证书。

    Args:
        csr_pem: Agent 生成的 CSR PEM 文本。

    Returns:
        ``(CA 证书, Agent 客户端证书)`` 二元组，Agent 证书带 CLIENT_AUTH 用途
        并继承 CSR 中的 SAN。
    """
    ca_key = generate_runtime_pki_key()
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Runtime Test CA")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(NOW - dt.timedelta(days=1))
        .not_valid_after(NOW + dt.timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(ca_key, algorithm=signing_hash_algorithm(ca_key))
    )
    csr = x509.load_pem_x509_csr(csr_pem.encode())
    san = csr.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    certificate = (
        x509.CertificateBuilder()
        .subject_name(csr.subject)
        .issuer_name(ca.subject)
        .public_key(csr.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(NOW - dt.timedelta(minutes=1))
        .not_valid_after(NOW + dt.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(san, critical=False)
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]),
            critical=False,
        )
        .sign(ca_key, algorithm=signing_hash_algorithm(ca_key))
    )
    return ca, certificate


def test_agent_builds_host_bound_csr_and_active_probe_contract():
    """验证 CSR 绑定宿主身份与 SPIFFE URI，能力上报使用 runtime.v1 契约。"""
    from workspace_runtime_agent.enrollment import (
        build_enrollment_csr,
        capability_report,
    )

    private_key, csr_pem = build_enrollment_csr(HOST_ID, HOST_INSTANCE_ID)
    csr = x509.load_pem_x509_csr(csr_pem)
    assert csr.is_signature_valid
    assert public_keys_equal(csr.public_key(), private_key.public_key())
    assert csr.subject == x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, f"runtime-agent-{HOST_ID}")]
    )
    san = csr.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.UniformResourceIdentifier) == [
        "spiffe://tenon/runtime/host/"
        f"{HOST_ID}/instance/{HOST_INSTANCE_ID}"
    ]
    report = capability_report(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        agent_version="1.0.0",
        agent_digest=AGENT_DIGEST,
        architecture="x86_64",
        challenge="challenge-token-abcdefghijklmnopqrstuvwxyz",
        storage_modes=("node_local",),
        reported_at=int(NOW.timestamp()),
        checks={
            "container": True,
            "non_root": True,
            "cgroup_v2": True,
            "disk_hard_quota": True,
            "inode_quota": True,
            "io_limit": True,
            "network_namespace": True,
            "reverse_proxy": True,
            "reverse_tunnel": True,
        },
    )
    assert report["contract"] == "runtime.v1"
    assert report["disk_hard_quota"] is True


def test_agent_enrollment_uses_https_and_writes_non_overwriting_secret_bundle(tmp_path):
    """验证注册走 HTTPS、密钥文件权限 0600、令牌不落盘，且拒绝覆盖与明文连接。"""
    from workspace_runtime_agent.enrollment import enroll_runtime_host

    enrollment = {
        "host_id": HOST_ID,
        "host_instance_id": HOST_INSTANCE_ID,
        "architecture": "x86_64",
        "storage_modes": ["node_local"],
        "token": "wrte_" + "t" * 43,
        "challenge": "challenge-token-abcdefghijklmnopqrstuvwxyz",
        "expires_at": "2026-07-14T12:10:00+00:00",
    }
    calls = []

    def exchange(url, payload):
        """记录调用参数并返回伪造的注册响应，含签发好的证书材料。"""
        calls.append((url, payload))
        ca, certificate = _sign_agent(payload["csr_pem"])
        return {
            "data": {
                "host_id": HOST_ID,
                "host_instance_id": HOST_INSTANCE_ID,
                "certificate_pem": certificate.public_bytes(
                    serialization.Encoding.PEM
                ).decode(),
                "ca_certificate_pem": ca.public_bytes(
                    serialization.Encoding.PEM
                ).decode(),
                "certificate_expires_at": certificate.not_valid_after_utc.isoformat(),
                "gateway_server_name": "workspace-gateway.internal",
                "gateway_control_host": "runtime.panel.example.com",
                "gateway_certificate_sha256": certificate.fingerprint(
                    hashes.SHA256()
                ).hex(),
                "gateway_control_port": 8443,
            }
        }

    output = tmp_path / "runtime-agent"
    result = enroll_runtime_host(
        panel_url="https://panel.example.com",
        enrollment=enrollment,
        agent_version="1.0.0",
        agent_digest=AGENT_DIGEST,
        output_dir=output,
        exchange=exchange,
        checks={
            "container": True,
            "non_root": True,
            "cgroup_v2": True,
            "disk_hard_quota": True,
            "inode_quota": True,
            "io_limit": True,
            "network_namespace": True,
            "reverse_proxy": True,
            "reverse_tunnel": True,
        },
        clock=lambda: NOW,
    )

    assert calls[0][0] == "https://panel.example.com/api/runtime/enroll"
    assert calls[0][1]["token"] == enrollment["token"]
    assert set(path.name for path in output.iterdir()) == {
        "ca.pem",
        "agent.pem",
        "agent.key",
        "workspace-runtime.env",
    }
    assert stat.S_IMODE((output / "agent.key").stat().st_mode) == 0o600
    assert enrollment["token"] not in (output / "workspace-runtime.env").read_text()
    assert result["WORKSPACE_RUNTIME_HOST_ID"] == HOST_ID
    assert result["WORKSPACE_GATEWAY_HOST"] == "runtime.panel.example.com"
    with pytest.raises(FileExistsError, match="refusing to overwrite"):
        enroll_runtime_host(
            panel_url="https://panel.example.com",
            enrollment=enrollment,
            agent_version="1.0.0",
            agent_digest=AGENT_DIGEST,
            output_dir=output,
            exchange=exchange,
            checks={key: True for key in (
                "container", "non_root", "cgroup_v2", "disk_hard_quota",
                "inode_quota", "io_limit", "network_namespace",
                "reverse_proxy", "reverse_tunnel",
            )},
            clock=lambda: NOW,
        )
    with pytest.raises(ValueError, match="HTTPS"):
        enroll_runtime_host(
            panel_url="http://panel.example.com",
            enrollment=enrollment,
            agent_version="1.0.0",
            agent_digest=AGENT_DIGEST,
            output_dir=tmp_path / "insecure",
            exchange=exchange,
            checks={key: True for key in (
                "container", "non_root", "cgroup_v2", "disk_hard_quota",
                "inode_quota", "io_limit", "network_namespace",
                "reverse_proxy", "reverse_tunnel",
            )},
            clock=lambda: NOW,
        )


def test_hostile_runtime_mode_refuses_to_start_when_hard_isolation_drifted():
    from workspace_runtime_agent.enrollment import require_security_capabilities

    complete = {key: True for key in (
        "container", "non_root", "cgroup_v2", "disk_hard_quota",
        "inode_quota", "io_limit", "network_namespace", "reverse_proxy",
        "reverse_tunnel",
    )}
    require_security_capabilities("hostile_multi_tenant", complete)
    require_security_capabilities(
        "trusted_single_tenant", {**complete, "disk_hard_quota": False}
    )
    with pytest.raises(ValueError, match="base capability"):
        require_security_capabilities(
            "trusted_single_tenant", {**complete, "cgroup_v2": False}
        )
    with pytest.raises(ValueError, match="hard isolation"):
        require_security_capabilities(
            "hostile_multi_tenant", {**complete, "io_limit": False}
        )
    with pytest.raises(ValueError, match="security mode"):
        require_security_capabilities("disabled", complete)


def test_agent_enrollment_accepts_explicit_panel_ca_without_disable_verify(tmp_path):
    from workspace_runtime_agent.enrollment import create_panel_ssl_context

    ca_key = generate_runtime_pki_key()
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Panel Test CA")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(NOW - dt.timedelta(days=1))
        .not_valid_after(NOW + dt.timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(ca_key, algorithm=signing_hash_algorithm(ca_key))
    )
    ca_file = tmp_path / "panel-ca.pem"
    ca_file.write_bytes(ca.public_bytes(serialization.Encoding.PEM))

    context = create_panel_ssl_context(ca_file)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True

    link = tmp_path / "panel-ca-link.pem"
    link.symlink_to(ca_file)
    with pytest.raises(ValueError, match="regular file"):
        create_panel_ssl_context(link)
