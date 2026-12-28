from __future__ import annotations
from src.tests.plugin_modules import resolve_plugin_dir

import os
import uuid
from datetime import timedelta
from pathlib import Path

import django


os.environ.setdefault(
    "DJANGO_SETTINGS_MODULE",
    "workspace_panel_settings",
)
django.setup()


def _runtime_placement_identity_fields(workspace_id: str) -> dict[str, str]:
    """构造 RuntimePlacement 使用的中性资源身份字段。"""

    return {
        "resource_id": workspace_id,
        "storage_location_ref": f"resource-volume://{workspace_id}",
    }


def _runtime_lease_identity_fields(workspace_id: str) -> dict[str, str]:
    """构造 RuntimeLease 使用的中性资源身份字段。"""

    return {"resource_id": workspace_id}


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


def _enable_and_load(plugin_id: str):
    from src.apps.plugin.core.manager import PermissionNotApprovedError
    from src.apps.plugin.core.manager import plugin_manager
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
        # Loader 解析后的有效 manifest 可能补充 API v2 数据能力；必须审批
        # 这份持久化契约后再重试，不能让直连种子与完整控制面种子产生差异。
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


def main() -> None:
    from django.db import transaction
    from django.utils import timezone

    from src.apps.core.runtime_control.models import (
        RuntimeHostKind,
        RuntimeHostStatus,
        RuntimeLeaseState,
        RuntimePoolHealth,
        RuntimePoolTargetKind,
        RuntimeSecurityMode,
        RuntimeStorageMode,
        RuntimePlacement,
        RuntimeHost,
        RuntimeLease,
        RuntimePool,
        RuntimePoolHostMembership,
    )
    from src.apps.permission_manager.models import PermissionGroup, UserGroupMembership
    from src.apps.plugin.core.database import PluginModelRegistry
    from src.apps.user_manager.models import User
    from src.util.passwordUtils import encrypt_password

    workspace_id = _canonical_uuid("SM_E2E_WORKSPACE_ID")
    project_id = _canonical_uuid("SM_E2E_PROJECT_ID")
    pool_id = _canonical_uuid("SM_E2E_POOL_ID")
    host_id = _canonical_uuid("SM_E2E_HOST_ID")
    host_instance_id = _canonical_uuid("SM_E2E_HOST_INSTANCE_ID")
    placement_id = _canonical_uuid("SM_E2E_PLACEMENT_ID")
    lease_id = _canonical_uuid("SM_E2E_LEASE_ID")
    user_id = int(_required("SM_E2E_USER_ID"))
    username = _required("SM_E2E_USERNAME")
    password = _required("SM_E2E_PASSWORD")
    image_digest = _required("SM_E2E_IMAGE_DIGEST")
    agent_digest = _required("SM_E2E_AGENT_DIGEST")
    spec_sha256 = _required("SM_E2E_SPEC_SHA256")
    if user_id < 1:
        raise RuntimeError("SM_E2E_USER_ID must be positive")

    training_core = _enable_and_load("training-core")
    workspace_plugin = _enable_and_load("training-workspace")
    if training_core is None or workspace_plugin is None:
        raise RuntimeError("workspace plugins failed to load")

    password_hash, password_salt = encrypt_password(password)
    now = timezone.now()
    with transaction.atomic():
        user, _ = User.objects.update_or_create(
            id=user_id,
            defaults={
                "userName": username,
                "realName": "Workspace Browser E2E",
                "email": "workspace-browser-e2e@example.test",
                "password": password_hash,
                "passwordSalt": password_salt,
                "disable": False,
                "isNewUser": False,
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

        pool = RuntimePool.objects.create(
            id=pool_id,
            name=f"browser-e2e-{pool_id[:8]}",
            enabled=True,
            target_kind=RuntimePoolTargetKind.DEDICATED_HOSTS,
            architectures=["x86_64"],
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
            display_name=f"browser-e2e-{host_id[:8]}",
            host_kind=RuntimeHostKind.DEDICATED,
            host_instance_id=host_instance_id,
            status=RuntimeHostStatus.READY,
            architecture="x86_64",
            labels={"workspace": "enabled"},
            storage_modes=[RuntimeStorageMode.NODE_LOCAL],
            agent_version="1.0.0",
            agent_digest=agent_digest,
            control_endpoint_ref=f"runtime-control://{host_id}",
            tunnel_endpoint_ref=f"runtime-tunnel://{host_id}",
            capability_verified_at=now,
            probe_expires_at=now + timedelta(minutes=10),
            last_seen_at=now,
            cpu_capacity_millicores=8000,
            memory_capacity_bytes=16 * 1024**3,
            disk_capacity_bytes=100 * 1024**3,
            allocated_cpu_millicores=2000,
            allocated_memory_bytes=2 * 1024**3,
            allocated_disk_bytes=4 * 1024**3,
            max_running=4,
            max_starting=2,
            running_count=1,
        )
        RuntimePoolHostMembership.objects.create(pool=pool, host=host)
        placement = RuntimePlacement.objects.create(
            id=placement_id,
            # Runtime control owns a neutral resource identity.  The Workspace
            # plugin translates this to workspace_id at its Port boundary, so
            # this direct data-plane seed must not retain the pre-migration
            # core field name.
            **_runtime_placement_identity_fields(workspace_id),
            owner_plugin_id="training-workspace",
            pool=pool,
            host=host,
            target_kind=RuntimePoolTargetKind.DEDICATED_HOSTS,
            host_instance_id=host_instance_id,
            architecture="x86_64",
            storage_mode=RuntimeStorageMode.NODE_LOCAL,
            image_digest=image_digest,
            security_profile_version=1,
            proxy_endpoint_ref=f"runtime-endpoint://{host_id}/{workspace_id}",
            version=1,
            is_current=True,
        )
        RuntimeLease.objects.create(
            id=lease_id,
            **_runtime_lease_identity_fields(workspace_id),
            placement=placement,
            placement_version=1,
            host=host,
            runtime_id=f"runtime-e2e-{workspace_id[:8]}",
            holder_gateway_id="gateway-e2e",
            fencing_epoch=1,
            state=RuntimeLeaseState.ACTIVE,
            idempotency_key=f"panel-browser-e2e:{workspace_id}",
            spec_sha256=spec_sha256,
            config_version=1,
            allocated_cpu_millicores=2000,
            allocated_memory_bytes=2 * 1024**3,
            allocated_disk_bytes=4 * 1024**3,
            capacity_running=True,
            issued_at=now,
            renewed_at=now,
            # 直连数据面测试在 Agent 启动前可能需要构建插件隔离环境；短租约
            # 会在真实启动动作之前自然到期，无法验证运行时本身。
            expires_at=now + timedelta(minutes=15),
        )

        Workspace = PluginModelRegistry.get("training-workspace", "Workspace")
        WorkspaceReservation = PluginModelRegistry.get(
            "training-workspace", "WorkspaceReservation"
        )
        WorkspaceRuntimeBinding = PluginModelRegistry.get(
            "training-workspace", "WorkspaceRuntimeBinding"
        )
        if (
            Workspace is None
            or WorkspaceReservation is None
            or WorkspaceRuntimeBinding is None
        ):
            raise RuntimeError("workspace runtime seed models are unavailable")
        Workspace.objects.create(
            id=workspace_id,
            project_id=project_id,
            owner_user_id=user_id,
            name="browser-e2e",
            state="running",
            desired_state="running",
            runtime_pool_id=pool_id,
            runtime_template_version_id=uuid.uuid4(),
            resource_class="standard-2c4g",
            volume_ref=f"workspace-volume://{workspace_id}",
            version=3,
            last_activity_at=now,
            last_started_at=now,
            idle_deadline=now + timedelta(minutes=30),
            max_run_deadline=now + timedelta(hours=1),
        )
        WorkspaceReservation.objects.create(
            id=uuid.uuid4(),
            workspace_id=workspace_id,
            pool_id=pool_id,
            operation_id=uuid.uuid4(),
            state="reserved",
            cpu_millicores=2000,
            memory_bytes=2 * 1024**3,
            disk_bytes=4 * 1024**3,
            disk_inodes=100_000,
            expires_at=now + timedelta(minutes=15),
        )
        WorkspaceRuntimeBinding.objects.create(
            id=uuid.uuid4(),
            workspace_id=workspace_id,
            pool_id=pool_id,
            placement_id=placement_id,
            lease_id=lease_id,
            runtime_operation_id=None,
            pool_name=pool.name,
            pool_target_kind=RuntimePoolTargetKind.DEDICATED_HOSTS.value,
            pool_storage_mode=RuntimeStorageMode.NODE_LOCAL.value,
            placement_version=1,
            runtime_state="active",
            sync_version=1,
            synced_at=now,
        )

    print(
        {
            "workspace_id": workspace_id,
            "project_id": project_id,
            "lease_id": lease_id,
            "user_id": user_id,
        }
    )


if __name__ == "__main__":
    main()
