"""环境版本在真实启动操作中的固定、架构和完成边界。"""
from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest

from test_environment import config
from test_v3_image_rollout import _template_row
from test_v3_lifecycle import _host


def _fixture():
    """构建环境版本启动操作的测试夹具数据"""
    host = _host()
    rows = host.gateway.declared_v3_models
    old, arm, x86, workspace, operation, project, pool, r1, r2, build = (str(uuid4()) for _ in range(10))
    old_template = _template_row(template_id=old, version=1, state="active")
    old_template["architectures_json"] = ["arm64", "x86_64"]
    rows["WorkspaceRuntimeTemplateVersion"].rows.append(old_template)
    for arch, aid, char, version in (("arm64", arm, "c", 2), ("x86_64", x86, "d", 3)):
        row = _template_row(template_id=aid, version=version, state="active")
        row.update(architectures_json=[arch], image_digest="sha256:" + char * 64, signature_ref="", release_key_id="", attestation_hash=None)
        rows["WorkspaceRuntimeTemplateVersion"].rows.append(row)
        rows["WorkspaceEnvAttempt"].rows.append({"id": str(uuid4()), "build_id": build, "arch": arch, "artifact_id": aid,
                                               "state": "succeeded", "image_digest": row["image_digest"], "version": 1})
        for rid in (r1, r2):
            rows["WorkspaceEnvTarget"].rows.append({"id": str(uuid4()), "revision_id": rid, "arch": arch,
                "artifact_id": aid, "source_revision_id": r1, "selection": "built" if rid == r1 else "reused",
                "image_digest": row["image_digest"], "version": 1})
    recipe = config()
    recipe["architectures"] = ["arm64", "x86_64"]
    rows["WorkspaceEnvRevision"].rows.extend([
        {"id": r1, "seq": 1, "kind": "apply", "build_id": build, "config_json": recipe, "version": 1},
        {"id": r2, "seq": 2, "kind": "resources", "build_id": None,
         "config_json": {**recipe, "resources": {**recipe["resources"], "memory_bytes": 4 << 30}}, "version": 1},
    ])
    rows["WorkspaceEnvHead"].rows.append({"id": str(uuid4()), "scope": "global", "active_revision_id": r1,
        "draft_seq": 1, "draft_hash": "a" * 64, "draft_json": recipe, "version": 1})
    rows["Workspace"].rows.append({"id": workspace, "project_id": project, "owner_user_id": 7,
        "runtime_pool_id": pool, "runtime_template_version_id": old, "state": "starting", "desired_state": "running",
        "idle_timeout_seconds": 900, "max_runtime_seconds": 7200, "deleted_at": None, "version": 4})
    rows["WorkspaceImageBinding"].rows.append({"id": str(uuid4()), "workspace_id": workspace,
        "current_template_id": old, "target_template_id": None, "state": "current", "current_config_schema_version": 1,
        "current_volume_schema_version": 1, "active_revision_id": None, "pending_revision_id": None, "version": 1})
    rows["WorkspaceOperation"].rows.append({"id": operation, "workspace_id": workspace, "actor_user_id": 7,
        "kind": "start", "state": "running", "expected_workspace_version": 2, "request_json": {}, "version": 1, "attempts": 1})
    rows["WorkspaceReservation"].rows.append({"id": str(uuid4()), "workspace_id": workspace,
        "operation_id": operation, "disk_bytes": 20 << 30, "disk_inodes": 10000, "cpu_millicores": 1000,
        "memory_bytes": 2 << 30, "version": 1})
    return host, rows, workspace, operation, old, arm, r1, r2


def test_start_freezes_revision_and_promotes_only_after_ready():
    """验证启动冻结版本且仅在就绪后提升"""
    from backend.repositories import WorkspaceImageRolloutRepository, WorkspaceLifecycleRepository
    host, rows, workspace, operation, old, arm, r1, r2 = _fixture()
    repo = WorkspaceImageRolloutRepository(host.context().data)
    def resolve():
        return repo.resolve_for_start(workspace, operation_id=operation, pool_architectures=("x86_64", "arm64"),
                                      placement_architecture="arm64")
    assert resolve()["id"] == arm
    assert rows["Workspace"].rows[0]["runtime_template_version_id"] == old
    assert rows["WorkspaceImageBinding"].rows[0]["pending_revision_id"] == r1
    assert rows["WorkspaceOperation"].rows[0]["artifact_id"] == arm
    assert rows["WorkspaceOperation"].rows[0]["arch"] == "arm64"
    assert rows["WorkspaceReservation"].rows[0]["memory_bytes"] == 8 << 30
    rows["WorkspaceEnvHead"].rows[0]["active_revision_id"] = r2
    assert resolve()["id"] == arm
    assert rows["WorkspaceOperation"].rows[0]["env_revision_id"] == r1
    assert rows["WorkspaceReservation"].rows[0]["memory_bytes"] == 8 << 30
    result = WorkspaceLifecycleRepository(host.context().data).complete_operation(
        kind="start", target_state="running", operation_id=operation, workspace_id=workspace,
        expected_version=4, result={"runtime_ready": True}, now=datetime.now(timezone.utc))
    assert result["workspace"]["state"] == "running"
    assert rows["WorkspaceImageBinding"].rows[0]["active_revision_id"] == r1
    assert rows["WorkspaceImageBinding"].rows[0]["pending_revision_id"] is None
    assert rows["Workspace"].rows[0]["runtime_template_version_id"] == arm


def test_start_rejects_incompatible_placement_architecture():
    """验证启动拒绝不兼容的放置架构"""
    from backend.repositories import WorkspaceImageRolloutRepository
    host, rows, workspace, operation, old, _arm, _r1, _r2 = _fixture()
    repo = WorkspaceImageRolloutRepository(host.context().data)
    with pytest.raises(ValueError, match="架构"):
        repo.resolve_for_start(workspace, operation_id=operation, placement_architecture="loongarch64",
                               pool_architectures=("x86_64", "arm64"))
    assert rows["Workspace"].rows[0]["runtime_template_version_id"] == old
    assert rows["WorkspaceImageBinding"].rows[0]["target_template_id"] is None
    assert rows["WorkspaceOperation"].rows[0].get("env_revision_id") is None


@pytest.mark.parametrize("measured_at,accepted", [
    ("2026-12-23T05:52:26Z", True),
    ("2026-12-23T13:52:26+08:00", True),
    ("2026-12-23T05:12:41Z", False),
    ("2026-12-23T05:12:40Z", False),
    ("not-a-datetime", False),
    ("2026-12-23T05:52:26", False),
    (None, False),
])
def test_stopped_zfs_workspace_start_uses_sdk_wire_timestamp(measured_at, accepted):
    """验证事务性启动检查与访问相同的规范化测量值"""
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceConflict, WorkspaceLifecycleService

    host, rows, workspace, operation, _old, _arm, revision, _r2 = _fixture()
    row = rows["Workspace"].rows[0]
    row.update(
        state="stopped", desired_state="stopped", last_started_at="2026-12-23T05:16:16Z",
        storage_measured_at=measured_at, storage_usage_generation=38,
        storage_logical_bytes=3389012, storage_physical_bytes=4984832,
        storage_inodes=177, storage_status="within_limit", volume_capacity_bytes=20 << 30,
    )
    rows["WorkspaceOperation"].rows[0]["state"] = "succeeded"
    rows["WorkspaceReservation"].rows[0]["state"] = "released"
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        clock=lambda: datetime(2026, 12, 23, 6, 27, tzinfo=timezone.utc),
    )
    kwargs = dict(
        workspace_id=workspace, project_id=row["project_id"], actor_user_id=7,
        expected_version=4, operation_id=str(uuid4()), idempotency_key="restart-zfs-wire-timestamp",
        environment_revision=revision, desired_disk_bytes=20 << 30,
        storage_quota_metric="referenced_bytes",
        storage_backend_verified_at=int(datetime(2026, 12, 23, 5, 12, 41, tzinfo=timezone.utc).timestamp()),
    )
    if not accepted:
        with pytest.raises(WorkspaceConflict, match="referenced storage usage is from a previous backend"):
            service.request_start(**kwargs)
        assert len(rows["WorkspaceOperation"].rows) == 1
        assert rows["Workspace"].rows[0]["state"] == "stopped"
    else:
        result = service.request_start(**kwargs)
        assert result["workspace"]["state"] == "queued"
        assert result["operation"]["id"] == kwargs["operation_id"]
        assert result["operation"]["request_json"]["storage_quota_metric"] == "referenced_bytes"
