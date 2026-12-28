from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest

from test_v3_lifecycle import _host


pytestmark = pytest.mark.unit


def _admin():
    """创建管理员操作者上下文"""
    from backend.dtos import ActorContext

    return ActorContext(user_id=1, username="admin", is_superuser=True)


def _runtime_defaults() -> dict[str, object]:
    """创建运行时默认配置的测试数据"""
    return {
        "cpu_weight": 100,
        "memory_high_percent": 80,
        "memory_swap_max_bytes": 0,
        "pids_max": 256,
        "nofile_max": 1024,
        "inodes_logical_limit": 10000,
        "single_file_bytes": 1024**3,
        "tmpfs_bytes": 1024**2,
        "uid": 1000,
        "gid": 1000,
        "io": {
            "read_bps": 104857600,
            "write_bps": 52428800,
            "read_iops": 5000,
            "write_iops": 2500,
        },
        "network": {
            "egress_bps": 20971520,
            "max_connections": 64,
            "dns_policy": "allowlist",
            "allowed_hosts": ["panel.example.test"],
            "allowed_ports": [443],
        },
        "container_port": 8080,
        "image_pull_policy": "if_not_present",
        "panel_public_url": "https://panel.example.test",
        "panel_ca_secret_ref": "plugin-secret://training-workspace/panel/ca",
    }


def _release(*, version: int = 2, attestation: str = "2") -> dict[str, object]:
    """创建发布版本的测试数据"""
    return {
        "name": "code-server",
        "version": version,
        "image_digest": "sha256:" + "a" * 64,
        "extension_digest": "sha256:" + "b" * 64,
        "architectures": ["x86_64"],
        "runtime_defaults": _runtime_defaults(),
        "config_schema_version": 1,
        "volume_schema_version": 1,
        "min_gateway_version": "1.0.0",
        "min_agent_version": "1.0.0",
        "min_protocol_version": 1,
        "sbom_ref": "minio-object://workspace-sbom/code-server.json",
        "signature_ref": "resource-release://release-key/code-server",
        "release_key_id": "release-key",
        "attestation_hash": attestation * 64,
        "vulnerability_state": "clean",
        "verified_at": datetime(2026, 7, 17, tzinfo=timezone.utc),
    }


def _service(host, release):
    """创建镜像发布服务的测试实例"""
    from backend.repositories import WorkspaceImageRolloutRepository
    from backend.services.image_rollout import WorkspaceImageRolloutService

    return WorkspaceImageRolloutService(
        WorkspaceImageRolloutRepository(host.context().data),
        verify_release=lambda _value: dict(release),
        now=lambda: datetime(2026, 7, 17, 1, tzinfo=timezone.utc),
    )


def _template_row(*, template_id: str, version: int, state: str) -> dict[str, object]:
    """创建模板行数据的测试辅助函数"""
    row = {
        **_release(version=version, attestation=str(version)),
        "id": template_id,
        "repository_version": 1,
        "rollout_state": state,
        "canary_percent": 0,
        "rollback_target_id": None,
        "block_reason": "",
        "blocked_at": None,
        "published_at": datetime(2026, 7, 16, tzinfo=timezone.utc),
        "idempotency_key": f"runtime-template:{version}",
    }
    row["architectures_json"] = row.pop("architectures")
    row["runtime_defaults_json"] = row.pop("runtime_defaults")
    return row


def test_v3_rollout_registration_replays_and_release_version_is_not_cas_version() -> None:
    """验证 v3 发布注册重放且发布版本不是 CAS 版本"""
    from backend.dtos import ActorContext
    from backend.exceptions import WorkspaceForbidden

    host = _host()
    service = _service(host, _release(version=1))

    with pytest.raises(WorkspaceForbidden, match="superuser"):
        service.create_draft(
            ActorContext(user_id=7, username="member", is_superuser=False),
            {"attestation": "signed"},
        )

    draft = service.create_draft(_admin(), {"attestation": "signed"})
    replay = service.create_draft(_admin(), {"attestation": "signed"})
    canary = service.transition(
        _admin(), template_id=draft["id"], target_state="canary",
        canary_percent=100, rollback_target_id="", block_reason="",
    )
    active = service.transition(
        _admin(), template_id=draft["id"], target_state="active",
        canary_percent=0, rollback_target_id="", block_reason="",
    )

    assert replay == draft
    assert canary["version"] == active["version"] == 1
    assert canary["repository_version"] == 2
    assert active["repository_version"] == 3
    assert active["rollout_state"] == "active"
    assert len(host.gateway.declared_v3_models["WorkspaceRuntimeTemplateVersion"].rows) == 1


def test_v3_canary_assigns_only_stable_stopped_workspace_bucket() -> None:
    """验证 v3 金丝雀仅分配稳定的停止工作区分桶"""
    host = _host()
    template_model = host.gateway.declared_v3_models["WorkspaceRuntimeTemplateVersion"]
    old_id = str(uuid4())
    old = {
        **_release(version=1, attestation="1"),
        "id": old_id,
        "architectures_json": ["x86_64"],
        "runtime_defaults_json": {},
        "rollout_state": "active",
        "canary_percent": 0,
        "rollback_target_id": None,
        "block_reason": "",
        "blocked_at": None,
        "published_at": datetime(2026, 7, 16, tzinfo=timezone.utc),
        "repository_version": 1,
        "idempotency_key": "runtime-template:old",
    }
    old.pop("architectures")
    old.pop("runtime_defaults")
    template_model.rows.append(old)
    workspace_ids = [str(UUID(int=index + 1)) for index in range(24)]
    workspace_model = host.gateway.declared_v3_models["Workspace"]
    binding_model = host.gateway.declared_v3_models["WorkspaceImageBinding"]
    for index, workspace_id in enumerate(workspace_ids):
        workspace_model.rows.append({
            "id": workspace_id, "project_id": str(uuid4()), "owner_user_id": 100 + index,
            "name": f"workspace-{index}", "state": "stopped", "desired_state": "stopped",
            "runtime_pool_id": str(uuid4()), "runtime_template_version_id": old_id,
            "resource_class": "cpu-small", "idle_timeout_seconds": 1800,
            "max_runtime_seconds": 43200, "volume_ref": f"workspace-volume://{workspace_id}",
            "storage_logical_bytes": 0, "last_activity_at": None, "last_started_at": None,
            "idle_deadline": None, "max_run_deadline": None, "stopped_at": None,
            "deleted_at": None, "version": 1, "idempotency_key": f"workspace:{index}",
        })
        binding_model.rows.append({
            "id": str(uuid4()), "workspace_id": workspace_id, "current_template_id": old_id,
            "target_template_id": None, "state": "current",
            "current_config_schema_version": 1, "current_volume_schema_version": 1,
            "target_assigned_at": None, "upgrade_deadline": None, "last_error_code": "",
            "version": 1, "idempotency_key": f"binding:{index}",
        })
    service = _service(host, _release())
    draft = service.create_draft(_admin(), {"attestation": "signed"})

    service.transition(
        _admin(), template_id=draft["id"], target_state="canary",
        canary_percent=25, rollback_target_id=old_id, block_reason="",
    )

    expected = {
        workspace_id for workspace_id in workspace_ids
        if int.from_bytes(
            hashlib.sha256(f"{draft['id']}:{workspace_id}".encode("ascii")).digest()[:8],
            "big",
        ) % 10_000 < 2_500
    }
    assigned = {
        row["workspace_id"] for row in binding_model.rows
        if row.get("target_template_id") == draft["id"]
    }
    assert assigned == expected


def test_v3_blocked_release_assigns_and_promotes_verified_rollback_on_start() -> None:
    """验证 v3 阻塞发布在启动时分配并提升已验证回滚"""
    host = _host()
    old_id, blocked_id, workspace_id = (str(uuid4()) for _ in range(3))
    templates = host.gateway.declared_v3_models["WorkspaceRuntimeTemplateVersion"].rows
    templates.extend([
        _template_row(template_id=old_id, version=1, state="active"),
        _template_row(template_id=blocked_id, version=2, state="active"),
    ])
    host.gateway.declared_v3_models["Workspace"].rows.append({
        "id": workspace_id, "project_id": str(uuid4()), "owner_user_id": 7,
        "name": "workspace", "state": "stopped", "desired_state": "stopped",
        "runtime_pool_id": str(uuid4()), "runtime_template_version_id": blocked_id,
        "resource_class": "cpu-small", "idle_timeout_seconds": 1800,
        "max_runtime_seconds": 43200, "volume_ref": f"workspace-volume://{workspace_id}",
        "storage_logical_bytes": 0, "deleted_at": None, "version": 1,
        "idempotency_key": "workspace:blocked-release",
    })
    bindings = host.gateway.declared_v3_models["WorkspaceImageBinding"].rows
    bindings.append({
        "id": str(uuid4()), "workspace_id": workspace_id,
        "current_template_id": blocked_id, "target_template_id": None,
        "state": "current", "current_config_schema_version": 1,
        "current_volume_schema_version": 1, "target_assigned_at": None,
        "upgrade_deadline": None, "last_error_code": "", "version": 1,
        "idempotency_key": "binding:blocked-release",
    })
    service = _service(host, _release(version=3, attestation="3"))

    blocked = service.transition(
        _admin(), template_id=blocked_id, target_state="blocked",
        canary_percent=0, rollback_target_id=old_id,
        block_reason="critical vulnerability",
    )
    resolved = service.resolve_for_start(workspace_id)

    assert blocked["rollout_state"] == "blocked"
    assert blocked["rollback_target_id"] == old_id
    assert resolved["id"] == old_id
    assert bindings[0]["current_template_id"] == old_id
    assert bindings[0]["target_template_id"] is None
    assert host.gateway.declared_v3_models["Workspace"].rows[0][
        "runtime_template_version_id"
    ] == old_id


@pytest.mark.parametrize("has_pending_target", (False, True))
def test_v3_start_promotes_compatible_deprecated_release_to_latest_active(
    has_pending_target: bool,
) -> None:
    """验证 v3 启动将兼容的废弃发布提升到最新活动版本"""
    host = _host()
    old_id, pending_id, active_id, workspace_id = (str(uuid4()) for _ in range(4))
    templates = host.gateway.declared_v3_models[
        "WorkspaceRuntimeTemplateVersion"
    ].rows
    templates.extend([
        _template_row(template_id=old_id, version=1, state="deprecated"),
        _template_row(template_id=pending_id, version=2, state="deprecated"),
        _template_row(template_id=active_id, version=3, state="active"),
    ])
    workspaces = host.gateway.declared_v3_models["Workspace"].rows
    workspaces.append({
        "id": workspace_id,
        "project_id": str(uuid4()),
        "owner_user_id": 7,
        "name": "workspace",
        "state": "stopped",
        "desired_state": "stopped",
        "runtime_pool_id": str(uuid4()),
        "runtime_template_version_id": old_id,
        "resource_class": "cpu-small",
        "idle_timeout_seconds": 1800,
        "max_runtime_seconds": 43200,
        "volume_ref": f"workspace-volume://{workspace_id}",
        "storage_logical_bytes": 0,
        "deleted_at": None,
        "version": 1,
        "idempotency_key": "workspace:pending-release",
    })
    bindings = host.gateway.declared_v3_models["WorkspaceImageBinding"].rows
    bindings.append({
        "id": str(uuid4()),
        "workspace_id": workspace_id,
        "current_template_id": old_id,
        "target_template_id": pending_id if has_pending_target else None,
        "state": "pending_restart" if has_pending_target else "current",
        "current_config_schema_version": 1,
        "current_volume_schema_version": 1,
        "target_assigned_at": (
            datetime(2026, 7, 16, tzinfo=timezone.utc)
            if has_pending_target
            else None
        ),
        "upgrade_deadline": None,
        "last_error_code": "",
        "version": 1,
        "idempotency_key": "binding:pending-release",
    })
    service = _service(host, _release(version=4, attestation="4"))

    resolved = service.resolve_for_start(workspace_id)

    assert resolved["id"] == active_id
    assert bindings[0]["current_template_id"] == active_id
    assert bindings[0]["target_template_id"] is None
    assert workspaces[0]["runtime_template_version_id"] == active_id


def test_v3_release_detail_returns_version_history_and_validated_pool_catalog() -> None:
    """验证 v3 发布详情返回版本历史和已验证池目录"""
    from backend.dtos import ActorContext
    from backend.exceptions import WorkspaceForbidden, WorkspaceProtocolError
    from backend.repositories import WorkspaceImageRolloutRepository
    from backend.services.image_rollout import WorkspaceImageRolloutService

    host = _host()
    selected_id, previous_id = (str(uuid4()) for _ in range(2))
    templates = host.gateway.declared_v3_models[
        "WorkspaceRuntimeTemplateVersion"
    ].rows
    templates.extend([
        _template_row(template_id=selected_id, version=8, state="draft"),
        _template_row(template_id=previous_id, version=7, state="active"),
    ])
    pool_id = str(uuid4())
    received_payloads = []

    def list_pools(payload):
        received_payloads.append(payload)
        return [{
            "id": pool_id,
            "name": "GPU Pool",
            "target_kind": "dedicated_hosts",
            "storage_mode": "shared",
            "architectures": ["x86_64"],
            "health": "healthy",
            "draining": False,
            "available": True,
        }]

    service = WorkspaceImageRolloutService(
        WorkspaceImageRolloutRepository(host.context().data),
        list_runtime_pools=list_pools,
    )
    detail = service.get_release(_admin(), template_id=selected_id)
    catalog = service.list_runtime_pool_catalog(_admin())

    assert detail["release"]["id"] == selected_id
    assert [item["version"] for item in detail["history"]] == [8, 7]
    assert catalog == {"items": ({
        "id": pool_id,
        "name": "GPU Pool",
        "target_kind": "dedicated_hosts",
        "storage_mode": "shared",
        "architectures": ["x86_64"],
        "health": "healthy",
        "draining": False,
        "available": True,
    },)}
    assert received_payloads == [{
        "user_id": 1,
        "username": "admin",
        "is_superuser": True,
    }]

    with pytest.raises(WorkspaceForbidden):
        service.get_release(
            ActorContext(user_id=7, username="member", is_superuser=False),
            template_id=selected_id,
        )

    invalid_service = WorkspaceImageRolloutService(
        WorkspaceImageRolloutRepository(host.context().data),
        list_runtime_pools=lambda _payload: [{"id": pool_id}],
    )
    with pytest.raises(WorkspaceProtocolError, match="fields"):
        invalid_service.list_runtime_pool_catalog(_admin())


def test_v3_release_template_definition_is_persisted_and_strictly_validated() -> None:
    """验证 v3 发布模板定义被持久化且严格验证"""
    from backend.exceptions import WorkspaceProtocolError

    host = _host()
    release = _release(version=9, attestation="9")
    release["template_definition"] = {
        "lifecycle": "persistent",
        "startup_command": "code-server --bind-addr 0.0.0.0:8080",
        "health_check_path": "/healthz",
        "editor": "code-server",
        "code_repository_integration": True,
    }
    service = _service(host, release)

    created = service.create_draft(_admin(), {"attestation": "signed"})

    assert created["template_definition_json"] == release["template_definition"]

    invalid = dict(release)
    invalid["template_definition"] = {
        **release["template_definition"],
        "unexpected": "rejected",
    }
    with pytest.raises(WorkspaceProtocolError, match="definition fields"):
        _service(host, invalid).create_draft(_admin(), {"attestation": "signed"})
