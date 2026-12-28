from __future__ import annotations
from src.tests.plugin_modules import resolve_plugin_dir

import os
import json
import re
import secrets
import time
import uuid
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

import django
from src.plugin_sdk import CreateRecord


os.environ.setdefault(
    "DJANGO_SETTINGS_MODULE",
    "workspace_panel_settings",
)
django.setup()


WORKSPACE_PUBLIC_URL_STYLE = "base_path"
WORKSPACE_PUBLIC_BASE_PATH = "/panel/plugins/training"


def _required(name: str) -> str:
    value = str(os.environ.get(name) or "").strip()
    if not value:
        raise RuntimeError(f"missing {name}")
    return value


def _canonical_uuid(name: str) -> str:
    value = _required(name)
    normalized = str(uuid.UUID(value))
    if normalized != value:
        raise RuntimeError(f"{name} must be a canonical UUID")
    return value


def _positive_int(name: str) -> int:
    value = int(_required(name))
    if value < 1:
        raise RuntimeError(f"{name} must be positive")
    return value


def _scm_provider_configuration() -> tuple[str, dict[str, str]]:
    provider_id = _required("SM_E2E_SCM_PROVIDER_ID")
    if not re.fullmatch(r"[a-z][a-z0-9-]{1,62}", provider_id):
        raise RuntimeError("SM_E2E_SCM_PROVIDER_ID is invalid")
    try:
        raw_settings = json.loads(_required("SM_E2E_SCM_PROVIDER_SETTINGS_JSON"))
    except json.JSONDecodeError as error:
        raise RuntimeError("SM_E2E_SCM_PROVIDER_SETTINGS_JSON is invalid") from error
    if not isinstance(raw_settings, dict) or not raw_settings:
        raise RuntimeError("SM_E2E_SCM_PROVIDER_SETTINGS_JSON must be a nonempty object")
    settings: dict[str, str] = {}
    for key, value in raw_settings.items():
        if not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9_]{1,62}", key):
            raise RuntimeError("SCM Provider setting key is invalid")
        if not isinstance(value, str) or not value:
            raise RuntimeError("SCM Provider setting value is invalid")
        settings[key] = value
    return provider_id, settings


def _enable_and_load(plugin_id: str):
    from src.apps.plugin.core.manager import PermissionNotApprovedError, plugin_manager
    from src.apps.plugin.permissions import get_manifest_approval_ids

    plugin_dir = resolve_plugin_dir(plugin_id)
    manifest = plugin_manager._loader.load_manifest(str(plugin_dir))
    record = plugin_manager._sync_manifest_to_db(
        manifest,
        plugin_dir.name,
        sandbox_disabled=False,
    )
    record.approved_permissions = get_manifest_approval_ids(manifest)
    record.status = "enabled"
    record.sandbox_confirmed = True
    record.save(
        update_fields=[
            "approved_permissions",
            "status",
            "sandbox_confirmed",
            "updated_at",
        ]
    )
    try:
        return plugin_manager.load_plugin(plugin_id)
    except PermissionNotApprovedError as error:
        record.refresh_from_db()
        effective_manifest = record.manifest
        if not isinstance(effective_manifest, dict):
            raise RuntimeError("effective plugin manifest is unavailable") from error
        effective_approvals = get_manifest_approval_ids(effective_manifest)
        if not set(error.unapproved).issubset(effective_approvals):
            raise RuntimeError(
                "plugin requested approvals outside its effective manifest"
            ) from error
        record.approved_permissions = effective_approvals
        record.status = "enabled"
        record.save(update_fields=["approved_permissions", "status", "updated_at"])
        return plugin_manager.load_plugin(plugin_id)


def _runtime_defaults(
    *,
    panel_origin: str,
    panel_host: str,
    panel_port: int,
    runtime_uid: int,
    runtime_gid: int,
    panel_ca_secret_ref: str,
    scm_ssh_host: str,
    scm_ssh_port: int,
):
    parsed_origin = urlsplit(str(panel_origin).rstrip("/"))
    if parsed_origin.port is None and panel_port != (
        443 if parsed_origin.scheme == "https" else 80
    ):
        panel_origin = f"{str(panel_origin).rstrip('/')}:{panel_port}"
    allowed_hosts = [panel_host]
    if scm_ssh_host not in allowed_hosts:
        allowed_hosts.append(scm_ssh_host)
    allowed_ports = [panel_port]
    if scm_ssh_port not in allowed_ports:
        allowed_ports.append(scm_ssh_port)
    return {
        "cpu_weight": 100,
        "memory_high_percent": 75,
        "memory_swap_max_bytes": 0,
        "pids_max": 256,
        "nofile_max": 4096,
        "inodes_logical_limit": 100_000,
        "single_file_bytes": 128 * 1024**2,
        "tmpfs_bytes": 256 * 1024**2,
        "uid": runtime_uid,
        "gid": runtime_gid,
        "io": {
            "read_bps": 100 * 1024**2,
            "write_bps": 50 * 1024**2,
            "read_iops": 5000,
            "write_iops": 2500,
        },
        "network": {
            "egress_bps": 20 * 1024**2,
            "max_connections": 64,
            "dns_policy": "allowlist",
            "allowed_hosts": allowed_hosts,
            "allowed_ports": allowed_ports,
        },
        "container_port": 8080,
        "image_pull_policy": "if_not_present",
        "panel_public_url": panel_origin,
        "panel_ca_secret_ref": panel_ca_secret_ref,
    }


def _secret_ref(value: object) -> str:
    if isinstance(value, dict):
        return str(value.get("secret_ref") or "")
    try:
        secret_ref = value.secret_ref
    except AttributeError:
        return ""
    return str(secret_ref or "")


def main() -> None:
    from django.db import transaction
    from django.utils import timezone

    from src.apps.core.runtime_control.models import (
        RuntimeHostKind,
        RuntimeHostStatus,
        RuntimePoolHealth,
        RuntimePoolTargetKind,
        RuntimeSecurityMode,
        RuntimeStorageMode,
        RuntimeHost,
        RuntimeHostCertificate,
        RuntimePool,
        RuntimePoolHostMembership,
    )
    from src.apps.permission_manager.models import PermissionGroup, UserGroupMembership
    from src.apps.plugin.core.database import PluginModelRegistry
    from src.apps.user_manager.models import User
    from src.util.passwordUtils import encrypt_password

    project_id = _canonical_uuid("SM_E2E_PROJECT_ID")
    pool_id = _canonical_uuid("SM_E2E_POOL_ID")
    host_id = _canonical_uuid("SM_E2E_HOST_ID")
    host_instance_id = _canonical_uuid("SM_E2E_HOST_INSTANCE_ID")
    template_id = _canonical_uuid("SM_E2E_TEMPLATE_ID")
    user_id = _positive_int("SM_E2E_USER_ID")
    username = _required("SM_E2E_USERNAME")
    password = _required("SM_E2E_PASSWORD")
    image_digest = _required("SM_E2E_IMAGE_DIGEST")
    runtime_arch = os.environ.get("SM_E2E_RUNTIME_ARCH", "x86_64")
    if runtime_arch == "amd64":
        runtime_arch = "x86_64"
    if runtime_arch not in {"x86_64", "arm64", "loongarch64"}:
        raise RuntimeError("E2E runtime architecture invalid")
    agent_digest = _required("SM_E2E_AGENT_DIGEST")
    agent_certificate_sha256 = _required("SM_E2E_AGENT_CERTIFICATE_SHA256")
    if not re.fullmatch(r"[0-9a-f]{64}", agent_certificate_sha256):
        raise RuntimeError("SM_E2E_AGENT_CERTIFICATE_SHA256 is invalid")
    agent_certificate_serial = _required("SM_E2E_AGENT_CERTIFICATE_SERIAL")
    if not re.fullmatch(r"[1-9][0-9]{0,79}", agent_certificate_serial):
        raise RuntimeError("SM_E2E_AGENT_CERTIFICATE_SERIAL is invalid")
    panel_origin = _required("SM_E2E_PANEL_ORIGIN")
    panel_host = _required("SM_E2E_PANEL_HOST")
    panel_port = _positive_int("SM_E2E_PANEL_PORT")
    runtime_uid = _positive_int("SM_E2E_RUNTIME_UID")
    runtime_gid = _positive_int("SM_E2E_RUNTIME_GID")
    service_token = _required("SM_E2E_GITEA_SERVICE_TOKEN")
    service_token_id = _positive_int("SM_E2E_GITEA_SERVICE_TOKEN_ID")
    panel_ca_file = Path(_required("SM_E2E_PANEL_CA_FILE"))
    panel_ca = panel_ca_file.read_text(encoding="ascii")
    if "-----BEGIN CERTIFICATE-----" not in panel_ca:
        raise RuntimeError("Panel E2E CA file is invalid")

    scm_provider_id, scm_provider_settings = _scm_provider_configuration()
    scm_provider_adapter = _enable_and_load(scm_provider_id)
    training_core_adapter = _enable_and_load("training-core")
    training_workspace_adapter = _enable_and_load("training-workspace")
    if (
        scm_provider_adapter is None
        or training_core_adapter is None
        or training_workspace_adapter is None
    ):
        raise RuntimeError("workspace integration plugins failed to load")
    scm_provider = scm_provider_adapter.sdk_service
    training_workspace = training_workspace_adapter.sdk_service

    for key, value in scm_provider_settings.items():
        scm_provider.set_setting(key, value)
        if scm_provider.get_setting(key) != value:
            raise RuntimeError(
                f"SCM Provider setting {key} was not persisted: "
                f"expected={value!r} actual={scm_provider.get_setting(key)!r}"
            )
    scm_ssh_host = str(scm_provider.get_setting("ssh_domain", "")).strip()
    scm_ssh_port = int(scm_provider.get_setting("ssh_port", 443))
    if not scm_ssh_host or scm_ssh_port != 443:
        raise RuntimeError("SCM SSH public endpoint must use configured standard 443")

    if (
        os.environ.get("WORKSPACE_RUNTIME_PORTABLE_E2E") == "1"
        and os.environ.get("SM_WORKSPACE_E2E_ALLOW_LOOPBACK_HTTP") == "1"
    ):
        from src.apps.plugin.core.definitions import update_plugin_settings

        changed = update_plugin_settings(
            {
                "plugin.training-workspace": {
                    "workspace_public_origin": os.environ.get(
                        "SM_E2E_WORKSPACE_PUBLIC_ORIGIN",
                        "https://workspaces.example.test",
                    ),
                    "workspace_public_url_style": WORKSPACE_PUBLIC_URL_STYLE,
                    "workspace_public_base_path": WORKSPACE_PUBLIC_BASE_PATH,
                    "allow_portable_e2e_http": True,
                },
            },
            require_enabled=False,
        )
        expected_changes = {
            "plugin.training-workspace.allow_portable_e2e_http",
            "plugin.training-workspace.workspace_public_origin",
            "plugin.training-workspace.workspace_public_url_style",
            "plugin.training-workspace.workspace_public_base_path",
        }
        if not set(changed) <= expected_changes:
            raise RuntimeError("Portable E2E workspace settings were not persisted")
        if training_workspace.get_setting("allow_portable_e2e_http") is not True:
            raise RuntimeError("Portable E2E HTTP Git setting read-back differs")
        if (
            training_workspace.get_setting("workspace_public_origin")
            != os.environ.get(
                "SM_E2E_WORKSPACE_PUBLIC_ORIGIN",
                "https://workspaces.example.test",
            )
        ):
            raise RuntimeError("Workspace public origin setting read-back differs")
        if (
            training_workspace.get_setting("workspace_public_url_style")
            != WORKSPACE_PUBLIC_URL_STYLE
            or training_workspace.get_setting("workspace_public_base_path")
            != WORKSPACE_PUBLIC_BASE_PATH
        ):
            raise RuntimeError("Workspace public path settings read-back differs")
    else:
        from src.apps.plugin.core.definitions import update_plugin_settings

        changed = update_plugin_settings(
            {
                "plugin.training-workspace": {
                    "workspace_public_origin": os.environ.get(
                        "SM_E2E_WORKSPACE_PUBLIC_ORIGIN",
                        "https://workspaces.example.test",
                    ),
                    "workspace_public_url_style": WORKSPACE_PUBLIC_URL_STYLE,
                    "workspace_public_base_path": WORKSPACE_PUBLIC_BASE_PATH,
                },
            },
            require_enabled=False,
        )
        expected_changes = {
            "plugin.training-workspace.workspace_public_origin",
            "plugin.training-workspace.workspace_public_url_style",
            "plugin.training-workspace.workspace_public_base_path",
        }
        if not set(changed) <= expected_changes:
            raise RuntimeError("Workspace public origin setting was not persisted")
        if (
            training_workspace.get_setting("workspace_public_url_style")
            != WORKSPACE_PUBLIC_URL_STYLE
            or training_workspace.get_setting("workspace_public_base_path")
            != WORKSPACE_PUBLIC_BASE_PATH
        ):
            raise RuntimeError("Workspace public path settings read-back differs")

    stored_ca = training_workspace.host_store_secret(
        "runtime-ca",
        "panel-public-ca",
        panel_ca,
        metadata={"purpose": "workspace_panel_public_ca"},
    )
    panel_ca_secret_ref = _secret_ref(stored_ca)
    if not panel_ca_secret_ref:
        raise RuntimeError("Panel E2E CA was not stored")

    password_hash, password_salt = encrypt_password(password)
    now = timezone.now()
    capability = {
        "schema_version": 1,
        "contract": "runtime.v1",
        "host_id": host_id,
        "host_instance_id": host_instance_id,
        "agent_version": "1.0.0",
        "agent_digest": agent_digest,
        "architecture": runtime_arch,
        "challenge": "workspace-create-start-e2e-capability",
        "reported_at": int(time.time()),
        "container": True,
        "non_root": True,
        "cgroup_v2": True,
        # Docker Desktop portable preview has no verified shared ext4 bind.
        # Seed the genuine unsupported capability, never fake hard capacity.
        "disk_hard_quota": os.environ.get("SM_E2E_PREVIEW_EXPECT_REFUSAL") != "1",
        "inode_quota": True,
        "io_limit": True,
        "network_namespace": True,
        "reverse_proxy": True,
        "reverse_tunnel": True,
        "storage_modes": ["node_local"],
    }

    with transaction.atomic():
        user, _ = User.objects.update_or_create(
            id=user_id,
            defaults={
                "userName": username,
                "realName": "Workspace Create Start E2E",
                "email": "workspace-create-start-e2e@example.test",
                "password": password_hash,
                "passwordSalt": password_salt,
                "disable": False,
                "isNewUser": False,
                # The browser handoff signs in the same dedicated E2E account
                # after the control-plane client has obtained its API token.
                # Keep the fixture aligned with the product default instead of
                # inheriting a stale one-device cap for the fixed user id.
                "maxLoginDevices": 3,
            },
        )
        role, _ = PermissionGroup.objects.get_or_create(
            key="super_admin",
            defaults={
                "name": "超级管理员(super_admin)",
                "name_key": "permission.group.superAdmin",
                "disable": False,
                "builtin": True,
            },
        )
        UserGroupMembership.objects.get_or_create(user=user, group=role)

        UserResourcePool = PluginModelRegistry.get(
            "training-core", "UserResourcePool"
        )
        UserResourcePool.objects.update_or_create(
            user_id=user_id,
            defaults={
                "total_gpu_hours_per_month": Decimal("100"),
                "cpu_cores_limit": 8,
                "cpu_model": "x86_64",
                "memory_gb_limit": Decimal("16"),
                "storage_gb_limit": Decimal("100"),
                "runner_kind_limit": "docker",
                "last_reset_at": now,
                "used_this_cycle": Decimal("0"),
                "reserved_this_cycle": Decimal("0"),
            },
        )

        Project = PluginModelRegistry.get("training-core", "Project")
        ProjectMember = PluginModelRegistry.get("training-core", "ProjectMember")
        Project.objects.update_or_create(
            id=project_id,
            defaults={
                "name": "Workspace Create Start E2E",
                "slug": f"workspace-e2e-{project_id[:8]}",
                "description": "Real Panel Workspace create/start integration",
                "owner_user_id": user_id,
                "budget_source_user_id": user_id,
                "pool_total_gpu_hours": Decimal("100"),
                "pool_used_gpu_hours": Decimal("0"),
                "pool_reserved_gpu_hours": Decimal("0"),
                "archived": False,
                "over_committed": False,
                "created_by_id": user_id,
            },
        )
        # This is a direct ORM fixture, not the public create-project API.
        # Simulate a project old enough for actual missed-event backfill.
        Project.objects.filter(pk=project_id).update(created_at=now - timedelta(minutes=6))
        ProjectMember.objects.update_or_create(
            project_id=project_id,
            user_id=user_id,
            defaults={"role": "owner"},
        )

        pool = RuntimePool.objects.create(
            id=pool_id,
            name=f"create-start-e2e-{pool_id[:8]}",
            enabled=True,
            target_kind=RuntimePoolTargetKind.DEDICATED_HOSTS,
            architectures=[runtime_arch],
            label_selector={"workspace": "enabled"},
            security_mode=RuntimeSecurityMode.TRUSTED_SINGLE_TENANT,
            storage_mode=RuntimeStorageMode.NODE_LOCAL,
            allowed_image_digests=[image_digest],
            cpu_capacity_millicores=8000,
            memory_capacity_bytes=16 * 1024**3,
            disk_capacity_bytes=100 * 1024**3,
            max_running=4,
            max_starting=2,
            health=RuntimePoolHealth.HEALTHY,
        )
        host = RuntimeHost.objects.create(
            id=host_id,
            display_name=f"create-start-e2e-{host_id[:8]}",
            host_kind=RuntimeHostKind.DEDICATED,
            host_instance_id=host_instance_id,
            status=RuntimeHostStatus.READY,
            architecture=runtime_arch,
            labels={"workspace": "enabled"},
            capabilities=capability,
            storage_modes=[RuntimeStorageMode.NODE_LOCAL],
            agent_version="1.0.0",
            agent_digest=agent_digest,
            control_endpoint_ref=f"runtime-control://{host_id}",
            tunnel_endpoint_ref=f"runtime-tunnel://{host_id}",
            client_cert_sha256=agent_certificate_sha256,
            certificate_serial=agent_certificate_serial,
            capability_verified_at=now,
            probe_expires_at=now + timedelta(minutes=10),
            last_seen_at=now,
            cpu_capacity_millicores=8000,
            memory_capacity_bytes=16 * 1024**3,
            disk_capacity_bytes=100 * 1024**3,
            max_running=4,
            max_starting=2,
        )
        RuntimeHostCertificate.objects.create(
            host=host,
            host_instance_id=host_instance_id,
            fingerprint_sha256=agent_certificate_sha256,
            certificate_serial=agent_certificate_serial,
            state="active",
            issued_at=now - timedelta(minutes=5),
            expires_at=now + timedelta(days=30),
        )
        RuntimePoolHostMembership.objects.create(pool=pool, host=host)

        Template = PluginModelRegistry.get(
            "training-workspace", "WorkspaceRuntimeTemplateVersion"
        )
        Template.objects.create(
            id=template_id,
            name="code-server",
            version=1,
            image_digest=image_digest,
            extension_digest="sha256:" + "c" * 64,
            architectures_json=[runtime_arch],
            runtime_defaults_json=_runtime_defaults(
                panel_origin=panel_origin,
                panel_host=panel_host,
                panel_port=panel_port,
                runtime_uid=runtime_uid,
                runtime_gid=runtime_gid,
                panel_ca_secret_ref=panel_ca_secret_ref,
                scm_ssh_host=scm_ssh_host,
                scm_ssh_port=scm_ssh_port,
            ),
            config_schema_version=1,
            volume_schema_version=1,
            release_key_id="workspace-e2e-release-key",
            attestation_hash="d" * 64,
            verified_at=now,
            sbom_ref="minio-object://workspace-e2e/code-server-sbom.json",
            signature_ref="resource-release://workspace-e2e-release-key/code-server-v1",
            vulnerability_state="clean",
            rollout_state="active",
            published_at=now,
        )

    # The full create/start flow intentionally submits an explicit Pool.  Seed
    # the same administrator-selectable policy used by the settings UI after
    # the Pool exists, so this fixture does not silently rely on the plugin's
    # default (selection disabled, no default Pool configured).
    from src.apps.plugin.core.definitions import update_plugin_settings

    policy_changed = update_plugin_settings(
        {
            "plugin.training-workspace": {
                "allowed_runtime_target_kinds": ["dedicated_hosts"],
                "default_runtime_pool_id": pool_id,
                "allow_project_pool_selection": True,
            },
        },
        require_enabled=False,
    )
    expected_policy_changes = {
        "plugin.training-workspace.allowed_runtime_target_kinds",
        "plugin.training-workspace.default_runtime_pool_id",
        "plugin.training-workspace.allow_project_pool_selection",
    }
    if not set(policy_changed) <= expected_policy_changes:
        raise RuntimeError("Workspace Runtime Pool policy was not persisted")
    if (
        training_workspace.get_setting("default_runtime_pool_id") != pool_id
        or training_workspace.get_setting("allow_project_pool_selection") is not True
    ):
        raise RuntimeError("Workspace Runtime Pool policy read-back differs")

    stored = scm_provider.host_store_secret(
        "service",
        "gitea-service-token",
        service_token,
        metadata={"purpose": "workspace_create_start_e2e"},
    )
    service_token_ref = _secret_ref(stored)
    if not service_token_ref:
        raise RuntimeError("Gitea service token was not stored")
    sso_secret_ref = _secret_ref(scm_provider.host_store_secret(
        "sso",
        "ticket-signing-key",
        secrets.token_urlsafe(48),
        metadata={"purpose": "workspace_create_start_e2e"},
    ))
    if not sso_secret_ref:
        raise RuntimeError("Gitea SSO signing secret was not stored")
    bootstrap_repository = scm_provider_adapter._sdk_context.data.repository(
        "GiteaProviderBootstrap"
    )
    bootstrap_repository.create(
        CreateRecord({
            "provider_key": "default",
            "requested_by_user_id": user_id,
            "bootstrap_username": "sm-bootstrap-admin-e2e",
            "bootstrap_password_secret_ref": "",
            "bootstrap_token_id": None,
            "bootstrap_token_name": "workspace-e2e-bootstrap",
            "service_username": "sm-scm-service",
            "service_password_secret_ref": "",
            "service_token_secret_ref": service_token_ref,
            "service_token_id": service_token_id,
            "service_token_name": "workspace-e2e-provider",
            "state": "completed",
            "attempts": 1,
            "error_code": "",
            "completed_at": now,
        }),
        idempotency_key=f"workspace-e2e-provider-{project_id}",
    )

    # This disposable fixture completed migrations, explicit host grants,
    # administrator, provider and project initialization. Register the same
    # installation state as the existing independent browser seed.
    from src.apps.install.api.install_state import mark_system_installed
    mark_system_installed()

    print(
        {
            "project_id": project_id,
            "pool_id": pool_id,
            "template_id": template_id,
            "user_id": user_id,
        }
    )


if __name__ == "__main__":
    main()
