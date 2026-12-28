"""为「仅面板」托管镜像验收准备隔离数据库夹具（不含运行时宿主）。

该夹具无法验证真实的运行时工作区放置：它只写入既有的签名格式遗留元数据来
演练迁移流程，并为真实的构建器/宿主准入与 Guard HTTP 验收提供资源池范围。
整个过程不需要 Docker 套接字、在线数据库、在线策略或生产凭据。
"""
from __future__ import annotations

import os
import secrets
from pathlib import Path
from uuid import UUID, uuid4


def main():
    """在隔离夹具数据库中创建管理员、资源池与签名格式模板并落盘 JWT。"""
    if os.environ.get("SM_E2E_SQLITE_PATH") != "/runtime-db/panel.sqlite3":
        raise RuntimeError("isolated Panel fixture required")
    import django
    from django.conf import settings
    if (settings.DATABASES["default"]["ENGINE"] != "django.db.backends.sqlite3"
            or str(settings.DATABASES["default"]["NAME"]) != "/runtime-db/panel.sqlite3"):
        raise RuntimeError("refusing non-fixture database")
    django.setup()
    from django.db import transaction
    from django.utils import timezone
    from src.apps.core.runtime_control.models import RuntimePool
    from src.apps.permission_manager.models import PermissionGroup, UserGroupMembership
    from src.apps.plugin.core.database import PluginModelRegistry
    from src.apps.user_manager.models import User
    from src.util.jwtUtils import generate_access_token
    from src.util.passwordUtils import encrypt_password
    from workspace_panel_infra_seed import _enable_and_load

    pool_id = str(UUID(os.environ["SM_E2E_POOL_ID"]))
    base_digest = os.environ["SM_E2E_IMAGE_DIGEST"]
    user_id = int(os.environ.get("SM_E2E_USER_ID", "501"))
    username = "isolated-managed-panel-admin"
    _enable_and_load("training-core")
    _enable_and_load("training-workspace")
    template = PluginModelRegistry.get("training-workspace", "WorkspaceRuntimeTemplateVersion")
    with transaction.atomic():
        if User.objects.filter(pk=user_id).exists() or RuntimePool.objects.filter(pk=pool_id).exists():
            raise RuntimeError("fresh fixture DB identity already exists; do not reuse an unrelated DB")
        password, salt = encrypt_password(secrets.token_urlsafe(30))
        user = User.objects.create(id=user_id, userName=username, realName="Isolated Managed Panel",
                                   password=password, passwordSalt=salt, disable=False, isNewUser=False)
        role, _ = PermissionGroup.objects.get_or_create(key="super_admin", defaults={
            "name": "超级管理员", "name_key": "permission.group.superAdmin", "disable": False, "builtin": True,
        })
        UserGroupMembership.objects.get_or_create(user=user, group=role)
        pool = RuntimePool(id=pool_id, name="isolated-managed-panel-only", target_kind="dedicated_hosts",
            architectures=["x86_64"], security_mode="trusted_single_tenant", storage_mode="node_local",
            allowed_image_digests=[base_digest], cpu_capacity_millicores=4000,
            memory_capacity_bytes=4*1024**3, disk_capacity_bytes=8*1024**3, max_running=2, max_starting=1)
        pool.full_clean()
        pool.save()
        template.objects.create(id=uuid4(), name="signed-format-existing-fixture", version=1,
            image_digest=base_digest, extension_digest="sha256:4bd998b21155b2237d30ba0be0a5cfcfeeebb37047cec103ba588b491005cf09",
            architectures_json=["x86_64"], runtime_defaults_json={
                "cpu_weight":100,"memory_high_percent":80,"memory_swap_max_bytes":0,"pids_max":256,
                "nofile_max":1024,"inodes_logical_limit":10000,"single_file_bytes":1024**3,"tmpfs_bytes":1024**2,
                "uid":1000,"gid":1000,"io":{"read_bps":104857600,"write_bps":52428800,"read_iops":5000,"write_iops":2500},
                "network":{"egress_bps":20971520,"max_connections":64,"dns_policy":"allowlist","allowed_hosts":["panel.example.test"],"allowed_ports":[443]},
                "container_port":8080,"image_pull_policy":"if_not_present","panel_public_url":"https://panel.example.test",
                "panel_ca_secret_ref":"plugin-secret://training-workspace/panel/ca",
            }, config_schema_version=1, volume_schema_version=1, min_gateway_version="1.0.0", min_agent_version="1.0.0",
            min_protocol_version=1, release_key_id="isolated-signed-metadata-fixture", attestation_hash="d"*64,
            verified_at=timezone.now(), sbom_ref="minio-object://isolated-panel-fixture/code-server-v2.sbom.json",
            signature_ref="resource-release://isolated-panel-fixture/code-server-v2", vulnerability_state="clean", rollout_state="active")
    # 为夹具用户签发真实 JWT；只写入隔离的私有数据挂载点。
    # 不得把 Bearer 令牌打印到 Docker 或 shell 日志中。
    token = generate_access_token(user.id, user.userName)
    token_path = Path("/app/data/panel-only-token")
    token_path.write_text(token, encoding="utf-8")
    token_path.chmod(0o600)
    print("ISOLATED_PANEL_SEED ready (no actual Runtime Host)")


if __name__ == "__main__":
    main()
