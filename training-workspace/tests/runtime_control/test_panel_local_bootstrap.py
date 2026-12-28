"""面板本地运行时引导测试：宿主/证书/资源池的幂等同步与轮换守卫。

覆盖首次创建的确定性、重复同步的无副作用、被篡改信任材料的整体回滚、管理
命令的文件式公钥身份、管理员配置保留，以及 Agent 摘要与静态证书轮换的前置
条件。
"""
from __future__ import annotations

import datetime as dt
import json
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import override_settings


HOST_ID = "123e4567-e89b-12d3-a456-426614174060"
HOST_INSTANCE_ID = "123e4567-e89b-12d3-a456-426614174061"
AGENT_DIGEST = "sha256:" + "a" * 64
ROTATED_AGENT_DIGEST = "sha256:" + "c" * 64
IMAGE_DIGEST = "sha256:" + "b" * 64
ROTATED_IMAGE_DIGEST = "sha256:" + "d" * 64
IMAGE_REFERENCE = f"registry.internal/code-server@{IMAGE_DIGEST}"
NOW = dt.datetime(2026, 7, 14, 12, 0, tzinfo=dt.UTC)


def _secret_set(
    tmp_path,
    *,
    agent_digest=AGENT_DIGEST,
    image_digest=IMAGE_DIGEST,
):
    """生成一套引导密钥材料并返回其目录。

    Args:
        tmp_path: pytest 临时目录。
        agent_digest: Agent 镜像摘要。
        image_digest: 运行时镜像摘要。

    Returns:
        密钥材料所在目录路径。
    """
    from bootstrap_secrets import bootstrap

    target = tmp_path / "runtime"
    bootstrap(
        output_dir=target,
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        gateway_server_name="resource-gateway.internal",
        agent_digest=agent_digest,
        image_digest=image_digest,
        image_reference=f"registry.internal/code-server@{image_digest}",
        ticket_key_id="runtime-key-1",
    )
    return target


def _config(secret_dir, *, agent_digest=AGENT_DIGEST):
    """按密钥目录构造面板本地引导配置。

    Args:
        secret_dir: 密钥材料目录。
        agent_digest: 当前允许的 Agent 摘要。

    Returns:
        面板本地运行时引导配置实例。
    """
    from src.apps.core.runtime_control.panel_local import (
        PanelLocalRuntimeBootstrapConfig,
    )

    return PanelLocalRuntimeBootstrapConfig(
        ca_certificate_file=secret_dir / "ca.pem",
        agent_certificate_file=secret_dir / "agent.pem",
        trusted_hosts_file=secret_dir / "trusted-hosts.json",
        image_catalog_file=secret_dir / "image-catalog.json",
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        architecture="x86_64",
        agent_version="1.0.0",
        agent_digest=agent_digest,
        allowed_agent_digests=frozenset(
            {AGENT_DIGEST, ROTATED_AGENT_DIGEST}
        ),
        display_name="Panel Local Runtime",
        pool_name="Panel Local",
        cpu_capacity_millicores=8000,
        memory_capacity_bytes=16 * 1024**3,
        disk_capacity_bytes=200 * 1024**3,
        max_running=8,
        max_starting=2,
    )


@pytest.mark.django_db(transaction=True)
def test_panel_local_bootstrap_creates_one_ready_host_certificate_and_pool(tmp_path):
    """验证首次同步创建就绪宿主、证书与资源池，重复同步无副作用，心跳可回写能力。"""
    from src.apps.core.runtime_control.models import (
        RuntimeHostStatus,
        RuntimeHost,
        RuntimeHostCertificate,
        RuntimePool,
    )
    from src.apps.core.runtime_control.panel_local import (
        PanelLocalRuntimeBootstrapService,
    )

    before = dt.datetime.now(dt.UTC)
    service = PanelLocalRuntimeBootstrapService(clock=lambda: dt.datetime.now(dt.UTC))
    first = service.sync(_config(_secret_set(tmp_path)))
    second = service.sync(_config(tmp_path / "runtime"))

    assert first["created_host"] is True
    assert first["created_pool"] is True
    assert second == {
        **first,
        "created_host": False,
        "created_pool": False,
        "rotated_agent": False,
        "updated_image_catalog": False,
    }
    assert RuntimeHost.objects.count() == 1
    assert RuntimeHostCertificate.objects.count() == 1
    assert RuntimePool.objects.count() == 1

    host = RuntimeHost.objects.get(pk=HOST_ID)
    assert host.status == RuntimeHostStatus.READY
    assert str(host.host_instance_id) == HOST_INSTANCE_ID
    assert host.capabilities["container"] is True
    assert host.capabilities["non_root"] is True
    assert host.capabilities["cgroup_v2"] is True
    assert host.capabilities["reverse_proxy"] is True
    assert host.capabilities["disk_hard_quota"] is False
    assert before + dt.timedelta(seconds=89) < host.probe_expires_at
    assert host.probe_expires_at <= dt.datetime.now(dt.UTC) + dt.timedelta(seconds=90)
    certificate = RuntimeHostCertificate.objects.get(host=host)
    assert certificate.state == "active"
    assert certificate.fingerprint_sha256 == host.client_cert_sha256

    pool = RuntimePool.objects.get()
    assert pool.target_kind == "panel_local"
    assert pool.security_mode == "trusted_single_tenant"
    assert pool.storage_mode == "node_local"
    assert pool.allowed_image_digests == [IMAGE_DIGEST]
    assert pool.max_running == 8

    from src.apps.core.runtime_control.heartbeat import RuntimeHostHeartbeatService
    now = dt.datetime.now(dt.UTC)
    report = {**host.capabilities, "challenge": "challenge-live-0123456789abcdef0123456789abcdef",
              "reported_at": int(now.timestamp()), "disk_hard_quota": True, "inode_quota": False,
              "storage_backend": "zfs_dataset", "disk_quota_metric": "referenced_bytes"}
    RuntimeHostHeartbeatService(clock=lambda: now).touch({
        "schema_version": 1, "host_id": HOST_ID, "host_instance_id": HOST_INSTANCE_ID,
        "agent_version": host.agent_version, "agent_digest": host.agent_digest,
        "certificate_fingerprint_sha256": host.client_cert_sha256, "certificate_serial": host.certificate_serial,
        "observed_at": int(now.timestamp()), "capability": report,
    })
    service.sync(_config(tmp_path / "runtime"))
    host.refresh_from_db()
    assert host.capabilities == report and int(host.capability_verified_at.timestamp()) == report["reported_at"]


@pytest.mark.django_db(transaction=True)
def test_panel_local_bootstrap_rejects_tampered_trust_without_partial_rows(tmp_path):
    """验证信任材料被篡改时整体拒绝，且不留下任何部分写入的行。"""
    from src.apps.core.runtime_control.models import (
        RuntimeHost,
        RuntimeHostCertificate,
        RuntimePool,
    )
    from src.apps.core.runtime_control.panel_local import (
        PanelLocalRuntimeBootstrapService,
    )

    target = _secret_set(tmp_path)
    trust_file = target / "trusted-hosts.json"
    trust = json.loads(trust_file.read_text(encoding="utf-8"))
    trust["hosts"][0]["certificate_fingerprint_sha256"] = "c" * 64
    trust_file.write_text(json.dumps(trust), encoding="utf-8")

    with pytest.raises(ValueError, match="certificate fingerprint"):
        PanelLocalRuntimeBootstrapService(clock=lambda: dt.datetime.now(dt.UTC)).sync(
            _config(target)
        )

    assert RuntimeHost.objects.count() == 0
    assert RuntimeHostCertificate.objects.count() == 0
    assert RuntimePool.objects.count() == 0


@pytest.mark.django_db(transaction=True)
def test_panel_local_management_command_uses_file_backed_public_identity(tmp_path):
    """验证管理命令按文件式配置同步并绑定客户端证书指纹。"""
    from src.apps.core.runtime_control.models import RuntimeHost

    target = _secret_set(tmp_path)
    configured = override_settings(
        RUNTIME_PANEL_LOCAL_CA_CERTIFICATE_FILE=str(target / "ca.pem"),
        RUNTIME_PANEL_LOCAL_AGENT_CERTIFICATE_FILE=str(
            target / "agent.pem"
        ),
        RUNTIME_PANEL_LOCAL_TRUSTED_HOSTS_FILE=str(
            target / "trusted-hosts.json"
        ),
        RUNTIME_PANEL_LOCAL_IMAGE_CATALOG_FILE=str(
            target / "image-catalog.json"
        ),
        RUNTIME_PANEL_HOST_ID=HOST_ID,
        RUNTIME_PANEL_HOST_INSTANCE_ID=HOST_INSTANCE_ID,
        RUNTIME_PANEL_ARCHITECTURE="x86_64",
        RUNTIME_PANEL_AGENT_VERSION="1.0.0",
        RUNTIME_PANEL_AGENT_DIGEST=AGENT_DIGEST,
        RUNTIME_ALLOWED_AGENT_DIGESTS=(AGENT_DIGEST,),
        RUNTIME_PANEL_HOST_DISPLAY_NAME="Panel Local Runtime",
        RUNTIME_PANEL_POOL_NAME="Panel Local",
        RUNTIME_PANEL_CPU_CAPACITY_MILLICORES=8000,
        RUNTIME_PANEL_MEMORY_CAPACITY_BYTES=16 * 1024**3,
        RUNTIME_PANEL_DISK_CAPACITY_BYTES=200 * 1024**3,
        RUNTIME_PANEL_MAX_RUNNING=8,
        RUNTIME_PANEL_MAX_STARTING=2,
    )
    with configured:
        call_command("sync_panel_local_runtime", verbosity=0)

    assert RuntimeHost.objects.get().client_cert_sha256


@pytest.mark.django_db(transaction=True)
def test_panel_local_resync_preserves_administrator_capacity_and_drain_state(tmp_path):
    """验证重复同步不覆盖管理员设置的容量、标签与排空状态。"""
    from src.apps.core.runtime_control.models import (
        RuntimeHostStatus,
        RuntimeHost,
        RuntimePool,
    )
    from src.apps.core.runtime_control.panel_local import (
        PanelLocalRuntimeBootstrapService,
    )

    target = _secret_set(tmp_path)
    service = PanelLocalRuntimeBootstrapService(clock=lambda: dt.datetime.now(dt.UTC))
    result = service.sync(_config(target))
    host = RuntimeHost.objects.get(pk=result["host_id"])
    pool = RuntimePool.objects.get(pk=result["pool_id"])
    host.display_name = "Admin Renamed Host"
    host.labels = {"resource": "enabled", "admin": "owned"}
    host.max_running = 3
    host.draining = True
    host.drain_reason = "Scheduled maintenance"
    host.status = RuntimeHostStatus.DRAINING
    host.save()
    pool.name = "Admin Renamed Pool"
    pool.max_running = 3
    pool.draining = True
    pool.drain_reason = "Scheduled maintenance"
    pool.save()

    repeated = service.sync(_config(target))

    assert repeated["pool_id"] == str(pool.id)
    host.refresh_from_db()
    pool.refresh_from_db()
    assert host.display_name == "Admin Renamed Host"
    assert host.labels == {"resource": "enabled", "admin": "owned"}
    assert host.max_running == 3
    assert host.status == RuntimeHostStatus.DRAINING
    assert host.drain_reason == "Scheduled maintenance"
    assert pool.name == "Admin Renamed Pool"
    assert pool.max_running == 3
    assert pool.draining is True


@pytest.mark.django_db(transaction=True)
def test_panel_local_resync_rotates_allowed_idle_agent_and_image_catalog(
    tmp_path,
):
    """验证空闲宿主的 Agent 摘要与镜像目录被轮换，并写入对应审计。"""
    from src.apps.core.runtime_control.models import RuntimeHost, RuntimePool
    from src.apps.core.runtime_control.panel_local import (
        PanelLocalRuntimeBootstrapService,
    )

    first_secret_set = _secret_set(tmp_path / "first")
    second_secret_set = _secret_set(
        tmp_path / "second",
        agent_digest=ROTATED_AGENT_DIGEST,
        image_digest=ROTATED_IMAGE_DIGEST,
    )
    service = PanelLocalRuntimeBootstrapService(
        clock=lambda: dt.datetime.now(dt.UTC)
    )
    with patch(
        "src.apps.core.runtime_control.panel_local.write_registered_audit"
    ) as audit:
        service.sync(_config(first_secret_set))
        result = service.sync(
            _config(second_secret_set, agent_digest=ROTATED_AGENT_DIGEST)
        )

    assert result["rotated_agent"] is True
    assert result["updated_image_catalog"] is True
    host = RuntimeHost.objects.get(pk=HOST_ID)
    pool = RuntimePool.objects.get()
    assert host.agent_digest == ROTATED_AGENT_DIGEST
    assert host.capabilities["agent_digest"] == ROTATED_AGENT_DIGEST
    assert pool.allowed_image_digests == [ROTATED_IMAGE_DIGEST]
    assert {
        call.kwargs["action_id"] for call in audit.call_args_list
    } >= {
        "runtime.panel_local.agent_rotated",
        "runtime.panel_local.image_catalog_updated",
    }


@pytest.mark.django_db(transaction=True)
def test_panel_local_resync_rejects_agent_rotation_while_host_is_active(
    tmp_path,
):
    """验证宿主上有活跃资源时拒绝轮换 Agent 摘要，且原摘要保持不变。"""
    from src.apps.core.runtime_control.models import RuntimeHost
    from src.apps.core.runtime_control.panel_local import (
        PanelLocalRuntimeBootstrapService,
    )

    first_secret_set = _secret_set(tmp_path / "first")
    second_secret_set = _secret_set(
        tmp_path / "second",
        agent_digest=ROTATED_AGENT_DIGEST,
        image_digest=ROTATED_IMAGE_DIGEST,
    )
    service = PanelLocalRuntimeBootstrapService(
        clock=lambda: dt.datetime.now(dt.UTC)
    )
    service.sync(_config(first_secret_set))
    RuntimeHost.objects.filter(pk=HOST_ID).update(running_count=1)

    with pytest.raises(ValueError, match="resources are active"):
        service.sync(
            _config(second_secret_set, agent_digest=ROTATED_AGENT_DIGEST)
        )

    host = RuntimeHost.objects.get(pk=HOST_ID)
    assert host.agent_digest == AGENT_DIGEST


@pytest.mark.django_db(transaction=True)
def test_panel_local_resync_rotates_static_certificate_without_rebinding_host(tmp_path):
    """验证静态证书轮换只换证书不重建宿主，且已用密钥集不可回退复用。"""
    from src.apps.core.runtime_control.models import (
        RuntimeHost,
        RuntimeHostCertificate,
    )
    from src.apps.core.runtime_control.panel_local import (
        PanelLocalRuntimeBootstrapService,
    )

    first_secret_set = _secret_set(tmp_path / "first")
    second_secret_set = _secret_set(tmp_path / "second")
    service = PanelLocalRuntimeBootstrapService(clock=lambda: dt.datetime.now(dt.UTC))
    first = service.sync(_config(first_secret_set))
    original = RuntimeHostCertificate.objects.get(state="active")

    repeated = service.sync(_config(second_secret_set))

    assert repeated["host_id"] == first["host_id"]
    assert repeated["pool_id"] == first["pool_id"]
    assert repeated["created_host"] is False
    assert repeated["created_pool"] is False
    assert RuntimeHost.objects.count() == 1
    assert RuntimeHostCertificate.objects.count() == 2
    original.refresh_from_db()
    assert original.state == "revoked"
    assert original.revoked_at is not None
    assert original.revoke_reason == "panel_local_static_rotation"
    replacement = RuntimeHostCertificate.objects.get(state="active")
    assert replacement.fingerprint_sha256 != original.fingerprint_sha256
    assert RuntimeHost.objects.get().client_cert_sha256 == (
        replacement.fingerprint_sha256
    )

    with pytest.raises(ValueError, match="already used"):
        service.sync(_config(first_secret_set))

    replacement.refresh_from_db()
    original.refresh_from_db()
    assert replacement.state == "active"
    assert original.state == "revoked"
