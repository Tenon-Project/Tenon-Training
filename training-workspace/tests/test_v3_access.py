from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from test_v3_lifecycle import _host


pytestmark = pytest.mark.unit


def _actor(user_id: int, *, superuser: bool = False):
    from backend.dtos import ActorContext

    return ActorContext(
        user_id=user_id,
        username=f"user-{user_id}",
        is_superuser=superuser,
    )


def test_v3_access_preserves_dependency_outages_for_create_and_resize(monkeypatch) -> None:
    from backend.repositories import WorkspaceAccessRepository, WorkspaceLifecycleRepository
    from backend.services.access import WorkspaceAccessService
    from backend.services.lifecycle import WorkspaceLifecycleService
    from src.plugin_sdk.errors import PluginUnavailableError

    host = _host()
    project_id, workspace_id, pool_id, template_id = (str(uuid4()) for _ in range(4))
    repository = WorkspaceAccessRepository(host.context().data)
    service = WorkspaceAccessService(
        repository,
        lifecycle=WorkspaceLifecycleService(
            WorkspaceLifecycleRepository(host.context().data)
        ),
        resolve_project_role=lambda _actor, _project: "admin",
        list_runtime_pools=lambda _actor: [
            {
                "id": pool_id,
                "name": "runtime",
                "target_kind": "panel_local",
                "storage_mode": "node_local",
                "architectures": ["x86_64"],
                "health": "healthy",
                "draining": False,
                "available": True,
            }
        ],
        require_code_access=lambda _project, _user: 1,
    )

    def unavailable(*args, **kwargs):
        raise PluginUnavailableError("database unavailable")

    monkeypatch.setattr(WorkspaceAccessRepository, "get_available_template", unavailable)
    with pytest.raises(PluginUnavailableError, match="database unavailable"):
        service.create_workspace(
            _actor(7),
            project_id=project_id,
            value={
                "name": "workspace",
                "runtime_pool_id": pool_id,
                "runtime_template_version_id": template_id,
                "resource_class": "cpu-small",
                "repository_name": "workspace",
                "idempotency_key": "workspace-create:unavailable",
                "cpu_millicores": 1000,
                "memory_bytes": 1024,
                "disk_bytes": 4096,
            },
        )

    monkeypatch.setattr(WorkspaceAccessRepository, "resize", unavailable)
    with pytest.raises(PluginUnavailableError, match="database unavailable"):
        service.resize_workspace(
            _actor(7),
            project_id=project_id,
            workspace_id=workspace_id,
            expected_version=1,
            idempotency_key="workspace-resize:unavailable",
            disk_bytes=8192,
            disk_inodes=8192,
            reason="capacity",
        )


def test_project_web_entry_requires_project_access_and_validates_provider_url() -> None:
    from backend.exceptions import WorkspaceForbidden, WorkspaceProtocolError, WorkspaceValidationError
    from backend.services.access import WorkspaceAccessService

    project_id = str(uuid4())
    calls = []
    service = WorkspaceAccessService(
        None,
        lifecycle=None,
        resolve_project_role=lambda actor, _project: (
            "member" if actor.user_id == 7 else (_ for _ in ()).throw(WorkspaceForbidden("denied"))
        ),
        list_runtime_pools=lambda _actor: [],
        resolve_project_web_entry=lambda actor, value: (
            calls.append((actor.user_id, value))
            or {"url": f"/plugins/provider?project_id={value}"}
        ),
        require_code_access=lambda _project, _user: 1,
    )

    assert service.project_web_entry(_actor(7), project_id=project_id) == {
        "url": f"/plugins/provider?project_id={project_id}",
    }
    assert calls == [(7, project_id)]
    with pytest.raises(WorkspaceForbidden):
        service.project_web_entry(_actor(8), project_id=project_id)

    denied_superuser_calls = []
    denied_superuser = WorkspaceAccessService(
        None,
        lifecycle=None,
        resolve_project_role=lambda _actor, _project: (
            _ for _ in ()
        ).throw(WorkspaceForbidden("project not found")),
        list_runtime_pools=lambda _actor: [],
        resolve_project_web_entry=lambda actor, value: denied_superuser_calls.append(
            (actor.user_id, value)
        ),
        require_code_access=lambda _project, _user: 1,
    )
    with pytest.raises(WorkspaceForbidden, match="project not found"):
        denied_superuser.project_web_entry(
            _actor(1, superuser=True),
            project_id=project_id,
        )
    assert denied_superuser_calls == []

    invalid = WorkspaceAccessService(
        None,
        lifecycle=None,
        resolve_project_role=lambda _actor, _project: "member",
        list_runtime_pools=lambda _actor: [],
        resolve_project_web_entry=lambda _actor, _project: {"url": "javascript:alert(1)"},
        require_code_access=lambda _project, _user: 1,
    )
    with pytest.raises(WorkspaceProtocolError, match="URL"):
        invalid.project_web_entry(_actor(7), project_id=project_id)


def test_v3_access_conceals_other_owner_and_lists_only_declared_template_shape() -> None:
    from backend.repositories import WorkspaceAccessRepository, WorkspaceLifecycleRepository
    from backend.services.access import WorkspaceAccessService
    from backend.services.lifecycle import WorkspaceLifecycleService

    host = _host()
    project_id, workspace_id, other_workspace_id, pool_id, template_id = (
        str(uuid4()) for _ in range(5)
    )
    workspace_rows = host.gateway.declared_v3_models["Workspace"].rows
    base = {
        "project_id": project_id,
        "name": "workspace",
        "state": "stopped",
        "desired_state": "stopped",
        "runtime_pool_id": pool_id,
        "runtime_template_version_id": template_id,
        "resource_class": "cpu-small",
        "repository_name": "workspace",
        "idle_timeout_seconds": 1800,
        "max_runtime_seconds": 43200,
        "volume_ref": "workspace-volume://one",
        "storage_logical_bytes": 0,
        "storage_physical_bytes": 0,
        "storage_inodes": 0,
        "storage_usage_generation": 0,
        "storage_measured_at": None,
        "storage_status": "unknown",
        "storage_over_limit_since": None,
        "last_activity_at": None,
        "last_started_at": None,
        "idle_deadline": None,
        "max_run_deadline": None,
        "stopped_at": datetime(2026, 7, 17, tzinfo=timezone.utc),
        "deleted_at": None,
        "version": 1,
        "idempotency_key": "workspace:seed",
    }
    workspace_rows.extend([
        {
            "id": workspace_id,
            "owner_user_id": 7,
            **{
                **base,
                "name": "private-editor-7",
                "resource_class": "private-editor-default",
                "repository_name": "editor-7",
            },
        },
        {
            "id": other_workspace_id,
            "owner_user_id": 8,
            **{**base, "name": "other", "volume_ref": "workspace-volume://other", "idempotency_key": "workspace:other"},
        },
    ])
    host.gateway.declared_v3_models["WorkspaceReservation"].rows.extend([
        {
            "id": str(uuid4()), "workspace_id": workspace_id, "pool_id": pool_id,
            "operation_id": str(uuid4()), "state": "reserved", "cpu_millicores": 1000,
            "memory_bytes": 1024, "disk_bytes": 4096, "disk_inodes": 4096,
            "expires_at": datetime(2026, 7, 18, tzinfo=timezone.utc), "released_at": None,
            "version": 1, "idempotency_key": "reservation:one",
        },
        {
            "id": str(uuid4()), "workspace_id": other_workspace_id, "pool_id": pool_id,
            "operation_id": str(uuid4()), "state": "reserved", "cpu_millicores": 1000,
            "memory_bytes": 1024, "disk_bytes": 8192, "disk_inodes": 8192,
            "expires_at": datetime(2026, 7, 18, tzinfo=timezone.utc), "released_at": None,
            "version": 1, "idempotency_key": "reservation:other",
        },
    ])
    host.gateway.declared_v3_models["WorkspaceRuntimeTemplateVersion"].rows.append({
        "id": template_id,
        "name": "code-server",
        "version": 3,
        "repository_version": 1,
        "image_digest": "sha256:" + "a" * 64,
        "extension_digest": "",
        "architectures_json": ["x86_64"],
        "runtime_defaults_json": {},
        "config_schema_version": 1,
        "volume_schema_version": 1,
        "min_gateway_version": "1.0.0",
        "min_agent_version": "1.0.0",
        "min_protocol_version": 1,
        "sbom_ref": "minio-object://sbom/test",
        "signature_ref": "resource-release://signature/test",
        "release_key_id": "release-key",
        "attestation_hash": "b" * 64,
        "verified_at": datetime(2026, 7, 17, tzinfo=timezone.utc),
        "vulnerability_state": "clean",
        "rollout_state": "active",
        "canary_percent": 100,
        "rollback_target_id": None,
        "block_reason": "",
        "blocked_at": None,
        "published_at": datetime(2026, 7, 17, tzinfo=timezone.utc),
    })
    repository = WorkspaceAccessRepository(host.context().data)
    service = WorkspaceAccessService(
        repository,
        lifecycle=WorkspaceLifecycleService(WorkspaceLifecycleRepository(host.context().data)),
        resolve_project_role=lambda actor, _project: "admin" if actor.user_id == 9 else "member",
        list_runtime_pools=lambda _actor: [],
        require_code_access=lambda _project, _user: 1,
    )

    member_rows = service.list_workspaces(_actor(7), project_id=project_id)
    admin_rows = service.list_workspaces(_actor(9), project_id=project_id)
    private_editor = service.get_private_editor(_actor(7), project_id=project_id)
    templates = service.list_runtime_templates(_actor(7), project_id=project_id)
    diagnostics = service.diagnostics(
        _actor(9), project_id=project_id, workspace_id=workspace_id
    )

    assert [row["id"] for row in member_rows] == [workspace_id]
    assert {row["id"] for row in admin_rows} == {workspace_id, other_workspace_id}
    assert member_rows[0]["disk_quota_bytes"] == 4096
    assert member_rows[0]["disk_quota_inodes"] == 4096
    assert member_rows[0]["storage_freshness"] == "unknown"
    assert private_editor["workspace"]["id"] == workspace_id
    assert set(private_editor["workspace"]) == {
        "id", "name", "state", "version", "last_activity_at",
    }
    assert templates == ({
        "id": template_id,
        "name": "code-server",
        "version": 3,
        "architectures": ["x86_64"],
        "rollout_state": "active",
    },)
    assert diagnostics["workspace"]["id"] == workspace_id
    assert diagnostics["runtime"] == {
        "pool_name": "",
        "target_kind": "",
        "binding_state": "unbound",
        "placement_available": False,
        "synced_at": None,
    }
    assert diagnostics["traffic"]["window_count"] == 0
    assert "estimated_cost_microunits" not in diagnostics["traffic"]
    assert diagnostics["latest_operation"] is None

    from backend.exceptions import WorkspaceNotFound

    with pytest.raises(WorkspaceNotFound):
        service.get_workspace(_actor(7), project_id=project_id, workspace_id=other_workspace_id)


def test_v3_access_admin_workspace_aggregate_deduplicates_projects_and_keeps_catalogs(monkeypatch) -> None:
    from backend.exceptions import WorkspaceValidationError
    from backend.services.access import WorkspaceAccessService

    project_a, project_b = (str(uuid4()) for _ in range(2))
    calls = []
    service = WorkspaceAccessService(
        None,
        lifecycle=None,
        resolve_project_role=lambda _actor, _project: "admin",
        list_runtime_pools=lambda _actor: [],
        require_code_access=lambda _project, _user: 1,
    )

    def list_templates(actor, *, project_id):
        calls.append(("templates", actor.user_id, project_id))
        return ({"id": "template-1", "name": "Runtime", "version": 1},)

    def list_pools(actor, *, project_id):
        calls.append(("pools", actor.user_id, project_id))
        return ({"id": "pool-1", "name": "Pool"},)

    def list_workspaces(actor, *, project_id):
        calls.append(("workspaces", actor.user_id, project_id))
        return ({"id": f"workspace-{project_id}"},)

    monkeypatch.setattr(service, "list_runtime_templates", list_templates)
    monkeypatch.setattr(service, "list_pools", list_pools)
    monkeypatch.setattr(service, "list_workspaces", list_workspaces)

    result = service.list_admin_workspaces(
        _actor(9, superuser=True),
        projects=(
            {"id": project_a, "name": "Project A"},
            {"id": project_a, "name": "Duplicate"},
            {"id": project_b, "name": "Project B"},
        ),
    )

    assert result["projects"] == [
        {"id": project_a, "name": "Project A"},
        {"id": project_b, "name": "Project B"},
    ]
    assert result["templates"] == ({"id": "template-1", "name": "Runtime", "version": 1},)
    assert result["runtime_pools"] == ({"id": "pool-1", "name": "Pool"},)
    assert result["items"] == [
        {"id": f"workspace-{project_a}", "project_id": project_a, "project_name": "Project A"},
        {"id": f"workspace-{project_b}", "project_id": project_b, "project_name": "Project B"},
    ]
    assert calls == [
        ("templates", 9, project_a),
        ("pools", 9, project_a),
        ("workspaces", 9, project_a),
        ("workspaces", 9, project_b),
    ]

    with pytest.raises(WorkspaceValidationError, match="projects must be a tuple"):
        service.list_admin_workspaces(_actor(9), projects=[])


def test_v3_access_admin_workspace_aggregate_and_diagnostics_reject_member() -> None:
    from backend.exceptions import WorkspaceForbidden
    from backend.services.access import WorkspaceAccessService

    project_id = str(uuid4())
    service = WorkspaceAccessService(
        None,
        lifecycle=None,
        resolve_project_role=lambda _actor, _project: "member",
        list_runtime_pools=lambda _actor: [],
        require_code_access=lambda _project, _user: 1,
    )

    with pytest.raises(WorkspaceForbidden, match="administration"):
        service.list_admin_workspaces(
            _actor(7),
            projects=({"id": project_id, "name": "Project"},),
        )
    with pytest.raises(WorkspaceForbidden, match="administration"):
        service.diagnostics(
            _actor(7),
            project_id=project_id,
            workspace_id=str(uuid4()),
        )


def test_v3_access_traffic_summary_uses_bounded_pages() -> None:
    from backend.repositories import WorkspaceAccessRepository

    host = _host()
    project_id, workspace_id, pool_id, lease_id = (str(uuid4()) for _ in range(4))
    model = host.gateway.declared_v3_models["WorkspaceTrafficUsage"]
    for index in range(501):
        model.rows.append({
            "id": str(uuid4()), "workspace_id": workspace_id, "project_id": project_id,
            "owner_user_id": 7, "pool_id": pool_id, "lease_id": lease_id,
            "fencing_epoch": 1, "placement_version": 1, "protocol": "https",
            "window_started_at": datetime(2026, 7, 17, tzinfo=timezone.utc),
            "window_ended_at": datetime(2026, 7, 17, 0, 1, tzinfo=timezone.utc),
            "ingress_bytes": 2, "egress_bytes": 3, "peak_connections": index % 4,
            "active_milliseconds": 5, "rate_limit_events": 0,
            "backpressure_milliseconds": 0, "abnormal_disconnects": 0,
            "http_429_count": 0, "http_503_count": 0,
            "websocket_close_1009_count": 0, "websocket_close_1013_count": 0,
            "aborted_uploads": 0, "estimated_cost_microunits": 7,
            "idempotency_key": f"traffic:{index}",
        })

    summary = WorkspaceAccessRepository(host.context().data).traffic_summary(
        workspace_id=workspace_id, project_id=project_id
    )

    assert summary["window_count"] == 501
    assert summary["ingress_bytes"] == 1002
    assert summary["egress_bytes"] == 1503
    assert summary["peak_connections"] == 3
    assert summary["estimated_cost_microunits"] == 3507


def test_v3_access_resize_activity_and_operation_history_are_role_scoped() -> None:
    from backend.exceptions import WorkspaceForbidden
    from backend.repositories import WorkspaceAccessRepository, WorkspaceLifecycleRepository
    from backend.services.access import WorkspaceAccessService
    from backend.services.lifecycle import WorkspaceLifecycleService

    host = _host()
    now = datetime(2026, 7, 17, 12, tzinfo=timezone.utc)
    project_id, workspace_id, pool_id, template_id = (str(uuid4()) for _ in range(4))
    models = host.gateway.declared_v3_models
    models["Workspace"].rows.append({
        "id": workspace_id, "project_id": project_id, "owner_user_id": 7,
        "name": "workspace", "state": "idle", "desired_state": "running",
        "runtime_pool_id": pool_id, "runtime_template_version_id": template_id,
        "resource_class": "cpu-small", "idle_timeout_seconds": 1800,
        "max_runtime_seconds": 43200, "volume_ref": "workspace-volume://access",
        "storage_logical_bytes": 1024, "storage_physical_bytes": 2048,
        "storage_inodes": 10, "storage_usage_generation": 1,
        "storage_measured_at": now - timedelta(minutes=1),
        "storage_status": "within_limit", "storage_over_limit_since": None,
        "last_activity_at": now - timedelta(minutes=1),
        "idle_deadline": now + timedelta(minutes=4),
        "max_run_deadline": now + timedelta(hours=2),
        "stopped_at": None, "deleted_at": None, "version": 3,
        "idempotency_key": "workspace:access",
    })
    models["WorkspaceReservation"].rows.append({
        "id": str(uuid4()), "workspace_id": workspace_id, "pool_id": pool_id,
        "operation_id": str(uuid4()), "state": "active", "disk_bytes": 4096,
        "disk_inodes": 100,
        "released_at": None, "version": 1,
    })
    models["WorkspaceOperation"].rows.append({
        "id": str(uuid4()), "workspace_id": workspace_id, "actor_user_id": 7,
        "kind": "start", "state": "succeeded", "attempts": 1,
        "request_json": {"secret": "must-not-leak"},
        "result_json": {"job_id": "job-1", "internal": "must-not-leak"},
        "error_code": "", "error_message": "", "version": 1,
        "created_at": now, "updated_at": now,
    })
    service = WorkspaceAccessService(
        WorkspaceAccessRepository(host.context().data),
        lifecycle=WorkspaceLifecycleService(
            WorkspaceLifecycleRepository(host.context().data)
        ),
        resolve_project_role=lambda actor, _project: "admin" if actor.user_id == 9 else "member",
        list_runtime_pools=lambda _actor: [],
        clock=lambda: now,
        require_code_access=lambda _project, _user: 1,
    )

    with pytest.raises(WorkspaceForbidden, match="administration"):
        service.resize_workspace(
            _actor(7), project_id=project_id, workspace_id=workspace_id,
            expected_version=3, idempotency_key="resize:member",
            disk_bytes=8192, disk_inodes=200, reason="capacity",
        )

    activity = service.report_activity(
        _actor(7), project_id=project_id, workspace_id=workspace_id, now=now
    )
    assert activity["state"] == "running"
    assert activity["max_run_deadline"] == now + timedelta(hours=2)
    models["Workspace"].rows[0]["state"] = "stopped"
    models["Workspace"].rows[0]["desired_state"] = "stopped"
    resized = service.resize_workspace(
        _actor(9), project_id=project_id, workspace_id=workspace_id,
        expected_version=4, idempotency_key="resize:admin",
        disk_bytes=8192, disk_inodes=200, reason="capacity",
    )
    replayed = service.resize_workspace(
        _actor(9), project_id=project_id, workspace_id=workspace_id,
        expected_version=4, idempotency_key="resize:admin",
        disk_bytes=8192, disk_inodes=200, reason="capacity",
    )
    operations = service.list_operations(
        _actor(7), project_id=project_id, workspace_id=workspace_id, limit=20
    )

    assert resized["workspace"]["disk_quota_bytes"] == 8192
    assert resized["_replayed"] is False
    assert replayed["_replayed"] is True
    operation_results = {operation["kind"]: operation["result"] for operation in operations}
    assert operation_results == {"start": {"job_id": "job-1"}, "resize": {}}
    assert all("request_json" not in operation for operation in operations)


def test_v3_access_create_accepts_only_available_sanitized_compatible_pool() -> None:
    from backend.exceptions import WorkspaceForbidden, WorkspaceProtocolError, WorkspaceValidationError
    from backend.repositories import WorkspaceAccessRepository, WorkspaceLifecycleRepository
    from backend.services.access import WorkspaceAccessService
    from backend.services.lifecycle import WorkspaceLifecycleService

    host = _host()
    now = datetime(2026, 7, 17, 12, tzinfo=timezone.utc)
    project_id, pool_id, template_id = (str(uuid4()) for _ in range(3))
    pool = {
        "id": pool_id, "name": "shared-cpu", "target_kind": "dedicated_hosts",
        "storage_mode": "shared", "architectures": ["x86_64"], "health": "healthy",
        "draining": False, "available": True,
    }
    host.gateway.declared_v3_models["WorkspaceRuntimeTemplateVersion"].rows.append({
        "id": template_id, "name": "code-server", "version": 1,
        "repository_version": 1, "image_digest": "sha256:" + "a" * 64,
        "extension_digest": "sha256:" + "b" * 64,
        "architectures_json": ["x86_64"],
        "runtime_defaults_json": {"inodes_logical_limit": 4096},
        "config_schema_version": 2, "volume_schema_version": 3,
        "attestation_hash": "c" * 64,
        "signature_ref": "resource-release://release-key/code-server",
        "sbom_ref": "minio-object://workspace-sbom/code-server.json",
        "verified_at": now, "vulnerability_state": "clean", "rollout_state": "active",
    })
    pools = [pool]
    service = WorkspaceAccessService(
        WorkspaceAccessRepository(host.context().data),
        lifecycle=WorkspaceLifecycleService(
            WorkspaceLifecycleRepository(host.context().data), clock=lambda: now
        ),
        resolve_project_role=lambda _actor, _project: "admin",
        list_runtime_pools=lambda _actor: pools,
        clock=lambda: now,
        require_code_access=lambda _project, _user: 1,
    )
    request = {
        "name": "workspace", "runtime_pool_id": pool_id,
        "runtime_template_version_id": template_id, "resource_class": "cpu-small",
        "repository_name": "workspace", "idempotency_key": "workspace-create:access",
        "cpu_millicores": 1000, "memory_bytes": 1024, "disk_bytes": 4096,
    }

    created = service.create_workspace(_actor(7), project_id=project_id, value=request)

    assert created["workspace"]["owner_user_id"] == 7
    assert created["workspace"]["idle_timeout_seconds"] == 1800
    assert created["workspace"]["runtime_template_version_id"] == template_id
    assert host.gateway.declared_v3_models["WorkspaceImageBinding"].rows[0][
        "current_volume_schema_version"
    ] == 3

    configured = service.create_workspace(
        _actor(7), project_id=project_id,
        value={
            **request,
            "name": "short-afk",
            "idempotency_key": "workspace-create:short-afk",
            "idle_timeout_seconds": 600,
        },
    )
    assert configured["workspace"]["idle_timeout_seconds"] == 600

    with pytest.raises(WorkspaceValidationError, match="idle_timeout_seconds"):
        service.create_workspace(
            _actor(7), project_id=project_id,
            value={
                **request,
                "name": "invalid-afk",
                "idempotency_key": "workspace-create:invalid-afk",
                "idle_timeout_seconds": 59,
            },
        )

    pools[0] = {**pool, "architectures": ["loongarch64"]}
    with pytest.raises(WorkspaceForbidden, match="template"):
        service.create_workspace(
            _actor(7), project_id=project_id,
            value={**request, "name": "incompatible", "idempotency_key": "workspace-create:incompatible"},
        )
    pools[0] = {**pool, "host_id": str(uuid4())}
    with pytest.raises(WorkspaceProtocolError, match="fields"):
        service.list_pools(_actor(7), project_id=project_id)


def test_v3_access_runtime_pool_policy_filters_targets_and_defaults_members() -> None:
    from backend.dtos import RuntimePoolPolicy
    from backend.exceptions import WorkspaceForbidden
    from backend.repositories import WorkspaceAccessRepository, WorkspaceLifecycleRepository
    from backend.services.access import WorkspaceAccessService
    from backend.services.lifecycle import WorkspaceLifecycleService

    host = _host()
    project_id, default_pool_id, forbidden_pool_id, template_id = (
        str(uuid4()) for _ in range(4)
    )
    now = datetime(2026, 7, 17, 12, tzinfo=timezone.utc)
    host.gateway.declared_v3_models["WorkspaceRuntimeTemplateVersion"].rows.append({
        "id": template_id,
        "name": "code-server",
        "version": 1,
        "repository_version": 1,
        "image_digest": "sha256:" + "a" * 64,
        "extension_digest": "",
        "architectures_json": ["x86_64"],
        "runtime_defaults_json": {"inodes_logical_limit": 4096},
        "config_schema_version": 1,
        "volume_schema_version": 1,
        "attestation_hash": "c" * 64,
        "signature_ref": "resource-release://release-key/code-server",
        "sbom_ref": "minio-object://workspace-sbom/code-server.json",
        "verified_at": now,
        "vulnerability_state": "clean",
        "rollout_state": "active",
    })
    pools = [
        {
            "id": default_pool_id,
            "name": "default-node",
            "target_kind": "fixed_node",
            "storage_mode": "node_local",
            "architectures": ["x86_64"],
            "health": "healthy",
            "draining": False,
            "available": True,
        },
        {
            "id": forbidden_pool_id,
            "name": "panel-local",
            "target_kind": "panel_local",
            "storage_mode": "node_local",
            "architectures": ["x86_64"],
            "health": "healthy",
            "draining": False,
            "available": True,
        },
    ]
    roles = {7: "member", 9: "admin"}
    from backend.services.editor_repository import EditorRepository
    selected_repository = EditorRepository.parse({'project_id': project_id, 'repository_id': str(uuid4()),
        'user_id': 7, 'membership_version': 1, 'name': 'classifier', 'url': 'ssh://git@git.example.test/team/classifier.git',
        'web_url': 'https://git.example.test/team/classifier', 'default_branch': 'main'}, project_id=project_id, user_id=7)
    service = WorkspaceAccessService(
        WorkspaceAccessRepository(host.context().data),
        lifecycle=WorkspaceLifecycleService(
            WorkspaceLifecycleRepository(host.context().data),
            clock=lambda: now,
        ),
        resolve_project_role=lambda actor, _project: roles[actor.user_id],
        resolve_editor_repository=lambda _project, _user, _repository: selected_repository,
        list_runtime_pools=lambda _actor: pools,
        runtime_pool_policy=RuntimePoolPolicy(
            allowed_target_kinds=frozenset({"fixed_node"}),
            default_pool_id=default_pool_id,
            allow_project_pool_selection=True,
        ),
        clock=lambda: now,
        require_code_access=lambda _project, _user: 1,
    )
    request = {
        "name": "workspace",
        "runtime_template_version_id": template_id,
        "resource_class": "cpu-small",
        "repository_name": "workspace",
        "idempotency_key": "workspace-create:policy",
        "cpu_millicores": 1000,
        "memory_bytes": 1024,
        "disk_bytes": 4096,
    }

    catalog = service.pool_catalog(_actor(7), project_id=project_id)
    created = service.create_workspace(
        _actor(7),
        project_id=project_id,
        value=request,
    )

    assert catalog == {
        "items": (pools[0],),
        "selection_allowed": False,
        "default_pool_id": default_pool_id,
        "allowed_target_kinds": ["fixed_node"],
    }
    assert created["workspace"]["runtime_pool_id"] == default_pool_id

    with pytest.raises(WorkspaceForbidden, match="administration"):
        service.create_workspace(
            _actor(7),
            project_id=project_id,
            value={
                **request,
                "name": "member-selected",
                "repository_name": "member-selected",
                "idempotency_key": "workspace-create:member-selected",
                "runtime_pool_id": default_pool_id,
            },
        )
    with pytest.raises(WorkspaceForbidden, match="unavailable"):
        service.create_workspace(
            _actor(9),
            project_id=project_id,
            value={
                **request,
                "name": "forbidden-kind",
                "repository_name": "forbidden-kind",
                "idempotency_key": "workspace-create:forbidden-kind",
                "runtime_pool_id": forbidden_pool_id,
            },
        )

    private_open = service.open_private_editor(_actor(7), project_id=project_id)
    private_view = private_open["workspace"]
    assert private_open["created"] is True
    assert set(private_view) == {
        "id", "name", "state", "version", "last_activity_at",
    }
    assert private_view["name"] == "private-editor-7"
    private_git = next(row for row in host.gateway.declared_v3_models['WorkspaceGitBinding'].rows if row['workspace_id'] == private_view['id'])
    assert private_git['code_repository_id'] == selected_repository.repository_id
    assert service.get_private_editor(_actor(7), project_id=project_id) == {
        "workspace": private_view,
    }
