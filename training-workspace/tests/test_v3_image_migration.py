from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest

from test_v3_lifecycle import _host


pytestmark = pytest.mark.unit


def _template(template_id: str, *, version: int, schema: int, state: str) -> dict[str, object]:
    """创建运行时模板版本的测试数据"""
    return {
        "id": template_id, "name": "code-server", "version": version,
        "repository_version": 1, "image_digest": "sha256:" + str(version) * 64,
        "extension_digest": "sha256:" + "a" * 64, "architectures_json": ["x86_64"],
        "runtime_defaults_json": {}, "config_schema_version": schema,
        "volume_schema_version": schema, "min_gateway_version": "1.0.0",
        "min_agent_version": "1.0.0", "min_protocol_version": 1,
        "sbom_ref": "minio-object://sbom/test", "signature_ref": "resource-release://sig/test",
        "release_key_id": "release-key", "attestation_hash": str(version) * 64,
        "verified_at": datetime(2026, 7, 17, tzinfo=timezone.utc),
        "vulnerability_state": "clean", "rollout_state": state, "canary_percent": 0,
        "rollback_target_id": None, "block_reason": "", "blocked_at": None,
        "published_at": datetime(2026, 7, 17, tzinfo=timezone.utc),
        "idempotency_key": f"template:{version}",
    }


def _facts(host):
    """构建镜像迁移的测试事实数据"""
    workspace_id, source_id, target_id = (str(uuid4()) for _ in range(3))
    host.gateway.declared_v3_models["WorkspaceRuntimeTemplateVersion"].rows.extend([
        _template(source_id, version=1, schema=1, state="deprecated"),
        _template(target_id, version=2, schema=2, state="active"),
    ])
    host.gateway.declared_v3_models["Workspace"].rows.append({
        "id": workspace_id, "project_id": str(uuid4()), "owner_user_id": 7,
        "name": "workspace", "state": "stopped", "desired_state": "stopped",
        "runtime_pool_id": str(uuid4()), "runtime_template_version_id": source_id,
        "resource_class": "cpu-small", "idle_timeout_seconds": 1800,
        "max_runtime_seconds": 43200, "volume_ref": f"workspace-volume://{workspace_id}",
        "storage_logical_bytes": 0, "last_activity_at": None, "last_started_at": None,
        "idle_deadline": None, "max_run_deadline": None, "stopped_at": None,
        "deleted_at": None, "version": 1, "idempotency_key": "workspace:migration",
    })
    host.gateway.declared_v3_models["WorkspaceImageBinding"].rows.append({
        "id": str(uuid4()), "workspace_id": workspace_id, "current_template_id": source_id,
        "target_template_id": target_id, "state": "migration_required",
        "current_config_schema_version": 1, "current_volume_schema_version": 1,
        "target_assigned_at": datetime(2026, 7, 17, tzinfo=timezone.utc),
        "upgrade_deadline": None, "last_error_code": "runtime_schema_migration_required",
        "version": 1, "idempotency_key": "binding:migration",
    })
    return workspace_id, source_id, target_id


def test_v3_image_migration_commits_stages_around_external_volume_calls() -> None:
    """验证 v3 镜像迁移在外部卷调用周围提交阶段"""
    from backend.repositories import WorkspaceImageMigrationRepository
    from backend.services.image_migration import WorkspaceImageMigrationService

    host = _host()
    workspace_id, _source_id, _target_id = _facts(host)
    recovery_ref = f"workspace-recovery://{workspace_id}/point"
    service = WorkspaceImageMigrationService(
        WorkspaceImageMigrationRepository(host.context().data),
        create_recovery_point=lambda request: {
            "workspace_id": workspace_id, "recovery_ref": recovery_ref,
            "volume_ref": request["volume_ref"], "git_head": "a" * 40,
            "dirty_hash": "", "extensions": [],
        },
        migrate_volume=lambda request: {
            "workspace_id": workspace_id, "recovery_ref": recovery_ref,
            "volume_ref": request["volume_ref"],
            "target_config_schema_version": 2, "target_volume_schema_version": 2,
            "healthcheck_passed": True,
        },
        restore_recovery_point=lambda _request: pytest.fail("restore must not run"),
        now=lambda: datetime(2026, 7, 17, 1, tzinfo=timezone.utc),
    )

    result = service.process(workspace_id, expected_binding_version=1)

    assert result["workspace"]["runtime_template_version_id"] == result["binding"]["current_template_id"]
    assert result["binding"]["target_template_id"] is None
    assert result["binding"]["state"] == "current"
    assert result["recovery_point"]["state"] == "applied"
    assert result["recovery_point"]["version"] == 4


def test_v3_image_migration_failure_restores_and_persists_retryable_failure() -> None:
    """验证 v3 镜像迁移失败恢复并持久化可重试失败"""
    from backend.exceptions import WorkspaceConflictError
    from backend.repositories import WorkspaceImageMigrationRepository
    from backend.services.image_migration import WorkspaceImageMigrationService

    host = _host()
    workspace_id, _source_id, _target_id = _facts(host)
    recovery_ref = f"workspace-recovery://{workspace_id}/point"
    service = WorkspaceImageMigrationService(
        WorkspaceImageMigrationRepository(host.context().data),
        create_recovery_point=lambda request: {
            "workspace_id": workspace_id, "recovery_ref": recovery_ref,
            "volume_ref": request["volume_ref"], "git_head": "", "dirty_hash": "",
            "extensions": [],
        },
        migrate_volume=lambda _request: (_ for _ in ()).throw(RuntimeError("migration failed")),
        restore_recovery_point=lambda request: {
            "workspace_id": workspace_id, "recovery_ref": recovery_ref,
            "volume_ref": request["volume_ref"], "restored": True,
        },
        now=lambda: datetime(2026, 7, 17, 1, tzinfo=timezone.utc),
    )

    with pytest.raises(WorkspaceConflictError, match="migration failed"):
        service.process(workspace_id, expected_binding_version=1)

    recovery = host.gateway.declared_v3_models["WorkspaceRecoveryPoint"].rows[0]
    binding = host.gateway.declared_v3_models["WorkspaceImageBinding"].rows[0]
    assert recovery["state"] == "restored"
    assert recovery["error_code"] == "runtime_schema_migration_failed"
    assert binding["state"] == "upgrade_failed"
