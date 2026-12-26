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

    from dataclasses import replace
    from backend.exceptions import WorkspaceConflictError
    rows = host.gateway.declared_v3_models["Workspace"].rows
    original = next(row for row in rows if row["id"] == private_view["id"])
    original.update(state="running", desired_state="running")
    first_repository = selected_repository.repository_id
    selected_repository = replace(selected_repository, repository_id=str(uuid4()), name="other")
    switch = dict(project_id=project_id, repository_id=selected_repository.repository_id,
                  workspace_id=original["id"], expected_version=original["version"])
    with pytest.raises(WorkspaceConflictError):
        service.stop_private_editor(_actor(9), **switch)
    assert service.stop_private_editor(_actor(7), **switch) == {"stopping": True}
    with pytest.raises(WorkspaceConflictError):
        service.stop_private_editor(_actor(7), **switch)
    original = next(row for row in rows if row["id"] == private_view["id"])
    assert original["state"] == "stopping"
    original.update(state="stopped", desired_state="stopped")
    other = service.open_private_editor(_actor(7), project_id=project_id, repository_id=selected_repository.repository_id)
    assert other["workspace"]["id"] != original["id"]
    next(row for row in rows if row["id"] == other["workspace"]["id"])["state"] = "stopped"
    assert service.get_private_editor(_actor(7), project_id=project_id, repository_id=first_repository)["workspace"]["id"] == original["id"]


def test_private_editor_retries_start_on_existing_volume_after_runtime_failure():
    from backend.repositories import WorkspaceAccessRepository, WorkspaceLifecycleRepository
    from backend.services.access import WorkspaceAccessService
    from backend.services.lifecycle import WorkspaceLifecycleService

    host = _host()
    project_id, workspace_id = str(uuid4()), str(uuid4())
    models = host.gateway.declared_v3_models
    row = _ws_row(project_id=project_id, index=1, now=datetime.now(timezone.utc), owner_user_id=7, name="private-editor-7", resource_class="private-editor-default")
    row.update(id=workspace_id, state="failed", desired_state="running", last_started_at=datetime.now(timezone.utc))
    models["Workspace"].rows.append(row)
    models["WorkspaceReservation"].rows.append({
        "id": str(uuid4()), "workspace_id": workspace_id, "state": "reserved",
        "disk_bytes": 4096, "disk_inodes": 4096, "version": 1,
    })
    service = WorkspaceAccessService(
        WorkspaceAccessRepository(host.context().data),
        lifecycle=WorkspaceLifecycleService(WorkspaceLifecycleRepository(host.context().data)),
        resolve_project_role=lambda actor, project: "member",
        list_runtime_pools=lambda actor: [],
        require_code_access=lambda project, user: 1,
    )
    result = service.open_private_editor(_actor(7), project_id=project_id)
    assert result["workspace"]["id"] == workspace_id
    assert result["workspace"]["state"] == "queued"
    assert [item["kind"] for item in models["WorkspaceOperation"].rows] == ["start"]


@pytest.mark.parametrize("quota_failure", [False, True])
def test_v3_access_open_private_editor_recreates_failed_session(quota_failure: bool, monkeypatch) -> None:
    """failed 私有编辑会话先走删除清理，墓碑后由幂等重放丢弃残留并重建。"""
    from test_v3_lifecycle import _complete_delete_operation
    from backend.dtos import RuntimePoolPolicy
    from backend.repositories import (
        WorkspaceAccessRepository,
        WorkspaceLifecycleRepository,
        WorkspaceStorageAccountingRepository,
    )
    from backend.services.access import WorkspaceAccessService
    from backend.services.editor_repository import EditorRepository
    from backend.api import _helpers as H
    from backend.api.workspaces import ensure_private_editor
    from test_http_api import _request
    from test_storage_accounting_contract import _quota_scope
    import json
    from backend.services.lifecycle import WorkspaceConflict, WorkspaceLifecycleService
    from backend.services.storage_accounting import WorkspaceStorageAccountingService
    from src.plugin_sdk.errors import PluginQuotaError, PluginUnavailableError

    host = _host()
    project_id, default_pool_id, template_id = (str(uuid4()) for _ in range(3))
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
    ]
    selected_repository = EditorRepository.parse(
        {
            'project_id': project_id, 'repository_id': str(uuid4()), 'user_id': 7,
            'membership_version': 1, 'name': 'classifier',
            'url': 'ssh://git@git.example.test/team/classifier.git',
            'web_url': 'https://git.example.test/team/classifier',
            'default_branch': 'main',
        },
        project_id=project_id,
        user_id=7,
    )
    reservation_id = str(uuid4())
    allocation_id = str(uuid4())
    accounting_state = {"reserve_fails": True}

    def reserve(_actor, _payload):
        if accounting_state["reserve_fails"]:
            if quota_failure:
                raise PluginQuotaError("training storage reserve exceeds quota")
            raise PluginUnavailableError("用户存储额度未配置")
        return {
            "reservation_id": reservation_id,
            "expires_at": (now + timedelta(minutes=5)).isoformat(),
            "state": "active",
            "replayed": False,
        }

    def commit(_actor, _payload):
        return {"allocation_id": allocation_id, "state": "active", "replayed": False}

    def no_op(_actor, _payload):
        return {}

    def summary(actor, payload):
        assert actor["user_id"] == payload["user_id"] == 7
        assert payload["project_id"] == project_id
        limit, remaining = 50 << 30, 10724108856
        return {"consistency": "transactional", "freshness": {}, "current_usage": None,
                "user_scope": _quota_scope("user:7", limit=limit, allocated=limit-remaining),
                "project_scope": _quota_scope(f"project:{project_id}", limit=2*limit, allocated=limit)}

    lifecycle_repo = WorkspaceLifecycleRepository(host.context().data)
    lifecycle_service = WorkspaceLifecycleService(
        lifecycle_repo,
        clock=lambda: now,
        storage_accounting=WorkspaceStorageAccountingService(
            WorkspaceStorageAccountingRepository(host.context().data),
            reserve=reserve,
            commit=commit,
            release=no_op,
            publish=no_op,
            summary=summary,
            clock=lambda: now,
        ),
    )
    service = WorkspaceAccessService(
        WorkspaceAccessRepository(host.context().data),
        lifecycle=lifecycle_service,
        resolve_project_role=lambda _actor, _project: "admin",
        resolve_editor_repository=lambda _project, _user, _repository: selected_repository,
        list_runtime_pools=lambda _actor: pools,
        runtime_pool_policy=RuntimePoolPolicy(
            allowed_target_kinds=frozenset({"fixed_node"}),
            default_pool_id=default_pool_id,
            allow_project_pool_selection=False,
        ),
        clock=lambda: now,
        require_code_access=lambda _project, _user: 1,
    )

    if quota_failure:
        monkeypatch.setattr(H, "access_service", lambda: service)
        response = ensure_private_editor(_request("POST", user_id=7), project_id)
        assert response.status_code == 409
        assert json.loads(response.content) == {"status": 0, "code": "training_workspace.storage_quota_exceeded",
            "message": "Workspace storage quota is insufficient", "details": {"requested_bytes": 20 << 30,
            "remaining_bytes": 10724108856, "scope": "user"}, "retryable": False}
    else:
        with pytest.raises(PluginUnavailableError, match="用户存储额度未配置"):
            service.open_private_editor(_actor(7), project_id=project_id)

    models = host.gateway.declared_v3_models
    failed_workspace_id = str(models["Workspace"].rows[0]["id"])
    assert models["Workspace"].rows[0]["state"] == "failed"
    assert models["WorkspaceOperation"].rows[0]["state"] == "failed"
    assert [row["kind"] for row in models["WorkspaceOperation"].rows] == ["create"]
    with pytest.raises(WorkspaceConflict, match="creation has not completed successfully"):
        lifecycle_service.request_start(
            workspace_id=failed_workspace_id, project_id=project_id, actor_user_id=7,
            expected_version=int(models["Workspace"].rows[0]["version"]),
            operation_id=str(uuid4()), idempotency_key="failed-create-direct-start",
        )
    models = host.gateway.declared_v3_models
    assert [row["kind"] for row in models["WorkspaceOperation"].rows] == ["create"]

    # failed 会话：ensure 发起删除清理（failed→deleting），不直接重建
    # 兼容此前错误排队留下的 desired_state=running：它不是 create 成功证据。
    if quota_failure:
        models["Workspace"].rows[0]["desired_state"] = "running"
    cleanup = service.open_private_editor(_actor(7), project_id=project_id)
    assert cleanup["created"] is False
    assert cleanup["workspace"]["id"] == failed_workspace_id
    assert cleanup["workspace"]["state"] == "deleting"
    assert models["Workspace"].rows[0]["state"] == "deleting"

    # cleanup POST 已把会话推到 deleting；模拟 worker 完成删除（deleting→deleted 墓碑）
    delete_op = next(
        row for row in models["WorkspaceOperation"].rows if row["kind"] == "delete"
    )
    _complete_delete_operation(
        lifecycle_repo,
        operation_id=str(delete_op["id"]),
        workspace_id=failed_workspace_id,
        expected_version=int(models["Workspace"].rows[0]["version"]),
        now=now,
    )
    # FakeHost transactions replace model snapshots at commit; inspect the current store.
    models = host.gateway.declared_v3_models
    assert models["Workspace"].rows[0]["state"] == "deleted"
    assert models["Workspace"].rows[0]["deleted_at"] is not None

    # 删除完成（墓碑）后：同一确定性幂等键丢弃残留并重建
    accounting_state["reserve_fails"] = False
    reopened = service.open_private_editor(_actor(7), project_id=project_id)
    assert reopened["created"] is True
    new_view = reopened["workspace"]
    assert new_view["id"] != failed_workspace_id
    assert new_view["state"] == "provisioning"
    assert new_view["name"] == "private-editor-7"
    assert len(models["Workspace"].rows) == 1
    # 失败 create 的 5 行残留全部丢弃；成功删除操作行保留为审计痕迹
    assert {row["state"] for row in models["WorkspaceOperation"].rows} == {"succeeded", "pending"}
    assert len(models["WorkspaceImageBinding"].rows) == 1
    assert len(models["WorkspaceGitBinding"].rows) == 1
    assert len(models["WorkspaceReservation"].rows) == 1
    rebuilt_git = next(
        row for row in models["WorkspaceGitBinding"].rows
        if row["workspace_id"] == new_view["id"]
    )
    assert rebuilt_git["code_repository_id"] == selected_repository.repository_id

    again = service.open_private_editor(_actor(7), project_id=project_id)
    assert again["created"] is False
    assert again["workspace"]["id"] == new_view["id"]
    assert len(models["Workspace"].rows) == 1


def test_v3_access_open_private_editor_recreates_after_successful_delete() -> None:
    """成功创建后显式删除（墓碑）再打开：代际幂等键改变 + 墓碑丢弃释放唯一槽位。

    R5 回归：私有编辑器为 (project, user) 单例且名称固定，(project_id, name)
    唯一约束被已删除墓碑占用；若确定性幂等键跨 delete→recreate 周期不变，create
    幂等重放会命中上一代已成功的 create 操作并返回已删除工作区（而非新建）。
    修复以 (project, user) 工作区总数（含墓碑）作为代际判别键，并在创建事务内
    丢弃同名墓碑残留。本用例走真实 create→complete→delete→reopen 链路验证。
    """
    from uuid import NAMESPACE_URL, uuid5
    from test_v3_lifecycle import _complete_delete_operation
    from backend.dtos import RuntimePoolPolicy
    from backend.repositories import (
        WorkspaceAccessRepository,
        WorkspaceLifecycleRepository,
        WorkspaceStorageAccountingRepository,
    )
    from backend.services.access import WorkspaceAccessService
    from backend.exceptions import WorkspaceConflictError
    from backend.services.editor_repository import EditorRepository
    from backend.services.lifecycle import WorkspaceLifecycleService
    from backend.services.storage_accounting import WorkspaceStorageAccountingService

    host = _host()
    project_id, default_pool_id, template_id = (str(uuid4()) for _ in range(3))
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
    ]
    selected_repository = EditorRepository.parse(
        {
            'project_id': project_id, 'repository_id': str(uuid4()), 'user_id': 7,
            'membership_version': 1, 'name': 'classifier',
            'url': 'ssh://git@git.example.test/team/classifier.git',
            'web_url': 'https://git.example.test/team/classifier',
            'default_branch': 'main',
        },
        project_id=project_id,
        user_id=7,
    )
    reservation_ids: list[str] = []
    allocation_ids: list[str] = []

    def reserve(_actor, _payload):
        reservation_id = str(uuid4())
        reservation_ids.append(reservation_id)
        return {
            "reservation_id": reservation_id,
            "expires_at": (now + timedelta(minutes=5)).isoformat(),
            "state": "active",
            "replayed": False,
        }

    def commit(_actor, _payload):
        allocation_id = str(uuid4())
        allocation_ids.append(allocation_id)
        return {"allocation_id": allocation_id, "state": "active", "replayed": False}

    def no_op(_actor, _payload):
        return {}

    lifecycle_repo = WorkspaceLifecycleRepository(host.context().data)
    lifecycle_service = WorkspaceLifecycleService(
        lifecycle_repo,
        clock=lambda: now,
        storage_accounting=WorkspaceStorageAccountingService(
            WorkspaceStorageAccountingRepository(host.context().data),
            reserve=reserve,
            commit=commit,
            release=no_op,
            publish=no_op,
            summary=no_op,
            clock=lambda: now,
        ),
    )
    service = WorkspaceAccessService(
        WorkspaceAccessRepository(host.context().data),
        lifecycle=lifecycle_service,
        resolve_project_role=lambda _actor, _project: "admin",
        resolve_editor_repository=lambda _project, _user, _repository: selected_repository,
        list_runtime_pools=lambda _actor: pools,
        runtime_pool_policy=RuntimePoolPolicy(
            allowed_target_kinds=frozenset({"fixed_node"}),
            default_pool_id=default_pool_id,
            allow_project_pool_selection=False,
        ),
        clock=lambda: now,
        require_code_access=lambda _project, _user: 1,
    )
    models = host.gateway.declared_v3_models

    # 1. 首次打开：创建成功（provisioning，create 操作 pending）
    first = service.open_private_editor(_actor(7), project_id=project_id)
    assert first["created"] is True
    ws1_id = first["workspace"]["id"]
    assert first["workspace"]["name"] == "private-editor-7"
    assert first["workspace"]["state"] == "provisioning"

    # 2. 完成创建：create 操作 succeeded，工作区 stopped
    create_op = next(row for row in models["WorkspaceOperation"].rows if row["kind"] == "create")
    completed = lifecycle_service.complete_create(
        operation_id=str(create_op["id"]),
        workspace_id=ws1_id,
        expected_version=int(models["Workspace"].rows[0]["version"]),
        result={"provisioned": True},
    )
    assert models["WorkspaceOperation"].rows[0]["state"] == "succeeded"
    assert models["Workspace"].rows[0]["state"] == "stopped"

    # 3. 显式删除（stopped→deleting）
    deleting = lifecycle_service.request_delete(
        workspace_id=ws1_id,
        project_id=project_id,
        actor_user_id=7,
        expected_version=int(completed["workspace"]["version"]),
        operation_id=str(uuid4()),
        idempotency_key="workspace-delete:r5",
    )

    # 4. worker 收尾：deleting→deleted 墓碑，存储预留释放
    _complete_delete_operation(
        lifecycle_repo,
        operation_id=str(deleting["operation"]["id"]),
        workspace_id=ws1_id,
        expected_version=int(deleting["workspace"]["version"]),
        now=now,
    )
    # FakeHost transactions replace model snapshots at commit; inspect the current store.
    models = host.gateway.declared_v3_models
    assert models["Workspace"].rows[0]["state"] == "deleted"
    assert models["Workspace"].rows[0]["deleted_at"] is not None
    assert models["WorkspaceReservation"].rows[0]["state"] == "released"

    # The local tombstone is committed before the central release outbox is
    # delivered. Never discard it or make another reservation in that window.
    assert len(reservation_ids) == 1
    with pytest.raises(WorkspaceConflictError, match="storage release is pending"):
        service.open_private_editor(_actor(7), project_id=project_id)
    models = host.gateway.declared_v3_models
    assert len(reservation_ids) == 1
    assert models["Workspace"].rows[0]["id"] == ws1_id
    outbox = WorkspaceStorageAccountingRepository(host.context().data)
    # Native destruction produces a terminal zero-usage receipt before the
    # reservation can be released. The new editor must not bypass either.
    terminal_claim = outbox.claim(now=now)
    assert terminal_claim is not None and terminal_claim.event_kind == "usage_publish"
    assert terminal_claim.payload["logical_bytes"] == 0
    assert terminal_claim.payload["deletion_receipt"]["volume_ref"] == f"workspace-volume://{ws1_id}"
    with pytest.raises(WorkspaceConflictError, match="storage release is pending"):
        service.open_private_editor(_actor(7), project_id=project_id)
    outbox.complete(terminal_claim, now=now)
    release_claim = outbox.claim(now=now)
    assert release_claim is not None and release_claim.event_kind == "reservation_release"
    with pytest.raises(WorkspaceConflictError, match="storage release is pending"):
        service.open_private_editor(_actor(7), project_id=project_id)
    models = host.gateway.declared_v3_models
    outbox.complete(release_claim, now=now)

    # 5. 再次打开：墓碑被过滤→existing=None→代际键 gen-1→丢弃墓碑→重建
    reopened = service.open_private_editor(_actor(7), project_id=project_id)
    assert reopened["created"] is True
    ws2 = reopened["workspace"]
    assert ws2["id"] != ws1_id
    assert ws2["name"] == "private-editor-7"
    assert ws2["state"] == "provisioning"
    # 墓碑及其残留（工作区 / create 操作 / image·git 绑定 / 预留）被丢弃，仅剩新一代
    assert len(models["Workspace"].rows) == 1
    assert str(models["Workspace"].rows[0]["id"]) == ws2["id"]
    assert models["Workspace"].rows[0]["deleted_at"] is None
    assert len(models["WorkspaceReservation"].rows) == 1
    # image / git 绑定随墓碑一并丢弃，仅剩新一代绑定
    assert len(models["WorkspaceImageBinding"].rows) == 1
    assert len(models["WorkspaceGitBinding"].rows) == 1
    create_ops = [row for row in models["WorkspaceOperation"].rows if row["kind"] == "create"]
    assert len(create_ops) == 1
    # 幂等键按代际递增：新一代 create 操作键含 gen-1，且与上一代 gen-0 不同
    expected_gen1 = uuid5(NAMESPACE_URL, f"training-workspace/private-editor/{project_id}/7/gen-1")
    legacy_gen0 = uuid5(NAMESPACE_URL, f"training-workspace/private-editor/{project_id}/7/gen-0")
    assert create_ops[0]["idempotency_key"] == f"private-editor:{expected_gen1}"
    assert create_ops[0]["idempotency_key"] != f"private-editor:{legacy_gen0}"

    # 6. 再次打开同一活会话：幂等返回既有工作区，不再新建
    again = service.open_private_editor(_actor(7), project_id=project_id)
    assert again["created"] is False
    assert again["workspace"]["id"] == ws2["id"]
    assert len(models["Workspace"].rows) == 1

    # 7. 第二个 delete→recreate 周期：墓碑计数稳定（恒为 1）→ 同一 gen-1
    #    幂等键将重放上一代已成功的 create 操作（R8 场景）
    ws2_id = ws2["id"]
    ws2_create_op = next(
        row for row in models["WorkspaceOperation"].rows
        if row["kind"] == "create" and row["workspace_id"] == ws2_id
    )
    completed2 = lifecycle_service.complete_create(
        operation_id=str(ws2_create_op["id"]),
        workspace_id=ws2_id,
        expected_version=int(models["Workspace"].rows[0]["version"]),
        result={"provisioned": True},
    )
    deleting2 = lifecycle_service.request_delete(
        workspace_id=ws2_id,
        project_id=project_id,
        actor_user_id=7,
        expected_version=int(completed2["workspace"]["version"]),
        operation_id=str(uuid4()),
        idempotency_key="workspace-delete:r8",
    )
    _complete_delete_operation(
        lifecycle_repo,
        operation_id=str(deleting2["operation"]["id"]),
        workspace_id=ws2_id,
        expected_version=int(deleting2["workspace"]["version"]),
        now=now,
    )
    models = host.gateway.declared_v3_models
    assert models["Workspace"].rows[0]["state"] == "deleted"
    assert models["WorkspaceReservation"].rows[0]["state"] == "released"

    # Stable gen-1 replay uses the same protection as a fresh generation.
    with pytest.raises(WorkspaceConflictError, match="storage release is pending"):
        service.open_private_editor(_actor(7), project_id=project_id)
    models = host.gateway.declared_v3_models
    assert len(reservation_ids) == 2
    terminal_claim = outbox.claim(now=now)
    assert terminal_claim is not None and terminal_claim.event_kind == "usage_publish"
    assert terminal_claim.payload["deletion_receipt"]["volume_ref"] == f"workspace-volume://{ws2_id}"
    with pytest.raises(WorkspaceConflictError, match="storage release is pending"):
        service.open_private_editor(_actor(7), project_id=project_id)
    outbox.complete(terminal_claim, now=now)
    release_claim = outbox.claim(now=now)
    assert release_claim is not None and release_claim.event_kind == "reservation_release"
    outbox.complete(release_claim, now=now)

    # 8. 再次打开：重放命中上一代 succeeded create 操作 + 墓碑，必须丢弃
    #    残留并以同一幂等键重建，而不是返回已删除会话
    reopened2 = service.open_private_editor(_actor(7), project_id=project_id)
    models = host.gateway.declared_v3_models
    assert reopened2["created"] is True
    ws3 = reopened2["workspace"]
    assert ws3["id"] not in {ws1_id, ws2_id}
    assert ws3["name"] == "private-editor-7"
    assert ws3["state"] == "provisioning"
    assert len(models["Workspace"].rows) == 1
    assert str(models["Workspace"].rows[0]["id"]) == ws3["id"]
    assert models["Workspace"].rows[0]["deleted_at"] is None
    create_ops_final = [row for row in models["WorkspaceOperation"].rows if row["kind"] == "create"]
    assert len(create_ops_final) == 1
    # 新一代复用同一 gen-1 键：上一代残留（含操作行）已被丢弃、键已释放
    assert create_ops_final[0]["idempotency_key"] == f"private-editor:{expected_gen1}"


def _ws_row(
    *,
    project_id: str,
    owner_user_id: int,
    index: int,
    deleted: bool = False,
    now: datetime,
    name: str | None = None,
    resource_class: str = "cpu-small",
) -> dict[str, object]:
    """构造一行完整 Workspace 记录，用于直接注入 FakeHost 数据面。"""
    workspace_name = name if name is not None else f"ws-{owner_user_id}-{index}"
    return {
        "id": str(uuid4()),
        "owner_user_id": owner_user_id,
        "project_id": project_id,
        "name": workspace_name,
        "state": "deleted" if deleted else "stopped",
        "desired_state": "deleted" if deleted else "stopped",
        "runtime_pool_id": str(uuid4()),
        "runtime_template_version_id": str(uuid4()),
        "resource_class": resource_class,
        "repository_name": workspace_name,
        "idle_timeout_seconds": 1800,
        "max_runtime_seconds": 43200,
        "volume_ref": f"workspace-volume://count-{owner_user_id}-{index}",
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
        "stopped_at": now,
        "deleted_at": now if deleted else None,
        "version": 1,
        "idempotency_key": f"workspace:count-{owner_user_id}-{index}",
    }


def test_v3_access_count_workspaces_includes_tombstones_and_scopes_owner() -> None:
    """count_workspaces 统计 (project, user) 全部工作区（含墓碑），且按归属隔离。"""
    from backend.repositories import WorkspaceAccessRepository

    host = _host()
    now = datetime(2026, 7, 17, 12, tzinfo=timezone.utc)
    project_a, project_b = str(uuid4()), str(uuid4())
    rows = host.gateway.declared_v3_models["Workspace"].rows
    # (A, 7) 两行：一行存活 + 一行墓碑；(A, 8) 一行；(B, 7) 一行
    rows.extend([
        _ws_row(project_id=project_a, owner_user_id=7, index=1, deleted=False, now=now),
        _ws_row(project_id=project_a, owner_user_id=7, index=2, deleted=True, now=now),
        _ws_row(project_id=project_a, owner_user_id=8, index=1, deleted=False, now=now),
        _ws_row(project_id=project_b, owner_user_id=7, index=1, deleted=False, now=now),
    ])
    repository = WorkspaceAccessRepository(host.context().data)
    # 含墓碑：(A,7) 计 2；(A,8) 计 1；(B,7) 计 1；(A,9) 无工作区计 0
    assert repository.count_workspaces(project_id=project_a, owner_user_id=7) == 2
    assert repository.count_workspaces(project_id=project_a, owner_user_id=8) == 1
    assert repository.count_workspaces(project_id=project_b, owner_user_id=7) == 1
    assert repository.count_workspaces(project_id=project_a, owner_user_id=9) == 0


def test_v3_access_count_workspaces_rejects_invalid_response(monkeypatch) -> None:
    """count_workspaces 对非 int / 负数计数响应抛 ValueError（防御数据面异常）。"""
    from src.plugin_sdk.data import RepositoryClient
    from backend.repositories import WorkspaceAccessRepository

    host = _host()
    repository = WorkspaceAccessRepository(host.context().data)

    @staticmethod
    def _bad_count(_query):
        return -1

    monkeypatch.setattr(RepositoryClient, "count", _bad_count)
    with pytest.raises(ValueError, match="count"):
        repository.count_workspaces(project_id=str(uuid4()), owner_user_id=7)

    @staticmethod
    def _non_int_count(_query):
        return "three"

    monkeypatch.setattr(RepositoryClient, "count", _non_int_count)
    with pytest.raises(ValueError, match="count"):
        repository.count_workspaces(project_id=str(uuid4()), owner_user_id=7)


def _discard_private_editor(host, *, project_id: str, owner_user_id: int, name: str) -> None:
    """在独立事务内直接调用墓碑丢弃逻辑。"""
    from backend.repositories import WorkspaceLifecycleRepository

    with host.context().data.transaction() as transaction:
        WorkspaceLifecycleRepository._discard_tombstoned_private_editor(
            transaction,
            project_id=project_id,
            owner_user_id=owner_user_id,
            name=name,
        )


def test_v3_access_discard_tombstone_ignores_live_private_editor() -> None:
    """丢弃逻辑只处理墓碑：存活的私有编辑工作区（deleted_at 为空）必须原样保留。"""
    host = _host()
    now = datetime(2026, 7, 17, 12, tzinfo=timezone.utc)
    project_id = str(uuid4())
    rows = host.gateway.declared_v3_models["Workspace"].rows
    live = _ws_row(
        project_id=project_id, owner_user_id=7, index=1, deleted=False, now=now,
        name="private-editor-7", resource_class="private-editor-default",
    )
    rows.append(live)
    _discard_private_editor(host, project_id=project_id, owner_user_id=7, name="private-editor-7")
    remaining = host.gateway.declared_v3_models["Workspace"].rows
    assert len(remaining) == 1
    assert remaining[0]["id"] == live["id"]
    assert remaining[0]["deleted_at"] is None


def test_v3_access_discard_tombstone_ignores_non_private_editor() -> None:
    """丢弃逻辑只处理 private-editor-default：其他资源类的墓碑必须原样保留。"""
    host = _host()
    now = datetime(2026, 7, 17, 12, tzinfo=timezone.utc)
    project_id = str(uuid4())
    rows = host.gateway.declared_v3_models["Workspace"].rows
    # 同名但资源类不同（cpu-small 墓碑）+ 资源类正确但名字不同（墓碑），均不得被丢弃
    other_class = _ws_row(
        project_id=project_id, owner_user_id=7, index=1, deleted=True, now=now,
        name="private-editor-7", resource_class="cpu-small",
    )
    other_name = _ws_row(
        project_id=project_id, owner_user_id=7, index=2, deleted=True, now=now,
        name="training-run", resource_class="private-editor-default",
    )
    rows.extend([other_class, other_name])
    _discard_private_editor(host, project_id=project_id, owner_user_id=7, name="private-editor-7")
    remaining = {row["id"] for row in host.gateway.declared_v3_models["Workspace"].rows}
    assert remaining == {other_class["id"], other_name["id"]}


def test_v3_access_discard_tombstone_is_noop_when_absent() -> None:
    """无匹配墓碑时丢弃为无操作：不抛错、不改动任何行。"""
    host = _host()
    now = datetime(2026, 7, 17, 12, tzinfo=timezone.utc)
    project_id = str(uuid4())
    rows = host.gateway.declared_v3_models["Workspace"].rows
    # 仅存在其他用户的工作区，不应被 (project, user) 作用域外的丢弃触及
    other_user = _ws_row(
        project_id=project_id, owner_user_id=8, index=1, deleted=True, now=now,
        name="private-editor-8", resource_class="private-editor-default",
    )
    rows.append(other_user)
    _discard_private_editor(host, project_id=project_id, owner_user_id=7, name="private-editor-7")
    remaining = host.gateway.declared_v3_models["Workspace"].rows
    assert len(remaining) == 1
    assert remaining[0]["id"] == other_user["id"]


def _code_access_policy_row(
    *,
    workspace_id: str,
    project_id: str,
    owner_user_id: int,
) -> dict[str, object]:
    """构造一行 WorkspaceCodeAccessPolicy 记录，用于注入 FakeHost 数据面。"""
    return {
        "id": str(uuid4()),
        "workspace_id": workspace_id,
        "project_id": project_id,
        "owner_user_id": owner_user_id,
        "source_version": 1,
        "role": "admin",
        "applied_version": 1,
        "version": 1,
        "idempotency_key": f"workspace-code-policy:{workspace_id}",
    }


def test_v3_access_discard_tombstone_removes_orphaned_code_access_policy() -> None:
    """丢弃墓碑时连带删除其孤儿代码访问策略（R5b 数据卫生缺口）。

    删除流程不清理策略行；delete→recreate 多周期后墓碑被重建丢弃时，
    孤儿策略会跨代累积成死数据（成员同步按工作区作用域读取，不会误用，
    但属于应随墓碑一并清理的残留）。
    """
    host = _host()
    now = datetime(2026, 7, 17, 12, tzinfo=timezone.utc)
    project_id = str(uuid4())
    tombstone = _ws_row(
        project_id=project_id, owner_user_id=7, index=1, deleted=True, now=now,
        name="private-editor-7", resource_class="private-editor-default",
    )
    host.gateway.declared_v3_models["Workspace"].rows.append(tombstone)
    policy = _code_access_policy_row(
        workspace_id=tombstone["id"], project_id=project_id, owner_user_id=7,
    )
    host.gateway.declared_v3_models["WorkspaceCodeAccessPolicy"].rows.append(policy)
    _discard_private_editor(host, project_id=project_id, owner_user_id=7, name="private-editor-7")
    assert host.gateway.declared_v3_models["Workspace"].rows == []
    assert host.gateway.declared_v3_models["WorkspaceCodeAccessPolicy"].rows == []


def test_v3_access_discard_tombstone_keeps_other_workspace_policy() -> None:
    """丢弃墓碑只删除该墓碑自己的策略行：同用户存活工作区的策略必须保留。"""
    host = _host()
    now = datetime(2026, 7, 17, 12, tzinfo=timezone.utc)
    project_id = str(uuid4())
    live = _ws_row(
        project_id=project_id, owner_user_id=7, index=1, deleted=False, now=now,
        name="training-run", resource_class="cpu-small",
    )
    tombstone = _ws_row(
        project_id=project_id, owner_user_id=7, index=2, deleted=True, now=now,
        name="private-editor-7", resource_class="private-editor-default",
    )
    rows = host.gateway.declared_v3_models["Workspace"].rows
    rows.extend([live, tombstone])
    live_policy = _code_access_policy_row(
        workspace_id=live["id"], project_id=project_id, owner_user_id=7,
    )
    tombstone_policy = _code_access_policy_row(
        workspace_id=tombstone["id"], project_id=project_id, owner_user_id=7,
    )
    policies = host.gateway.declared_v3_models["WorkspaceCodeAccessPolicy"].rows
    policies.extend([live_policy, tombstone_policy])
    _discard_private_editor(host, project_id=project_id, owner_user_id=7, name="private-editor-7")
    remaining = {row["id"] for row in host.gateway.declared_v3_models["Workspace"].rows}
    assert remaining == {live["id"]}
    remaining_policies = {
        row["id"] for row in host.gateway.declared_v3_models["WorkspaceCodeAccessPolicy"].rows
    }
    assert remaining_policies == {live_policy["id"]}


def _fields_row(fields: dict[str, object]):
    """构造仅暴露 .fields 的最小记录桩，供纯函数谓词测试使用。"""

    class _Row:
        def __init__(self, payload: dict[str, object]) -> None:
            self.fields = payload

    return _Row(fields)


def test_v3_access_private_editor_residue_predicate_is_scoped() -> None:
    """残留判定只覆盖「已完全删除的私有编辑器」，其余一律保持原重放语义。"""
    from backend.repositories import WorkspaceLifecycleRepository

    now = datetime(2026, 7, 17, 12, tzinfo=timezone.utc)
    project_id = str(uuid4())
    tombstone = _ws_row(
        project_id=project_id, owner_user_id=7, index=1, deleted=True, now=now,
        name="private-editor-7", resource_class="private-editor-default",
    )
    values = {
        "resource_class": "private-editor-default", "project_id": project_id,
        "owner_user_id": 7, "name": "private-editor-7",
    }
    released = _fields_row({"state": "released", "released_at": now})

    # 正向：墓碑 + 终态操作 + 已释放预留（含预留行缺失）
    for operation_state in ("succeeded", "failed"):
        for reservation in (released, None):
            assert WorkspaceLifecycleRepository._is_discardable_private_editor_residue(
                _fields_row(dict(tombstone)),
                operation=_fields_row({"state": operation_state}),
                reservation=reservation,
                values=values,
            ) is True

    # 反向：操作未终态 / 预留未释放 / 非私有编辑器请求 / 工作区非墓碑
    # / 名称不匹配 / owner 不匹配 —— 均不得丢弃
    live = dict(tombstone)
    live["deleted_at"] = None
    renamed = dict(tombstone)
    renamed["name"] = "training-run"
    other_owner = dict(tombstone)
    other_owner["owner_user_id"] = 8
    cases = [
        (_fields_row(dict(tombstone)), _fields_row({"state": "pending"}), released),
        (_fields_row(dict(tombstone)), _fields_row({"state": "running"}), released),
        (_fields_row(dict(tombstone)), _fields_row({"state": "succeeded"}),
         _fields_row({"state": "active", "released_at": None})),
        (_fields_row(dict(live)), _fields_row({"state": "succeeded"}), released),
        (_fields_row(dict(renamed)), _fields_row({"state": "succeeded"}), released),
        (_fields_row(dict(other_owner)), _fields_row({"state": "succeeded"}), released),
    ]
    for workspace, operation, reservation in cases:
        assert WorkspaceLifecycleRepository._is_discardable_private_editor_residue(
            workspace, operation=operation, reservation=reservation, values=values,
        ) is False
    # 非私有编辑器请求（cpu-small）即使重放对象形似私有编辑器墓碑也不得丢弃
    generic_values = dict(values)
    generic_values["resource_class"] = "cpu-small"
    assert WorkspaceLifecycleRepository._is_discardable_private_editor_residue(
        _fields_row(dict(tombstone)),
        operation=_fields_row({"state": "succeeded"}),
        reservation=released,
        values=generic_values,
    ) is False


def _git_binding_row(
    *,
    workspace_id: str,
    project_id: str,
    code_repository_id: str,
    index: int,
) -> dict[str, object]:
    """构造一行 WorkspaceGitBinding 记录，用于注入 FakeHost 数据面。"""
    return {
        "id": str(uuid4()),
        "workspace_id": workspace_id,
        "project_id": project_id,
        "code_repository_id": code_repository_id,
        "interactive_grant_id": str(uuid4()),
        "snapshot_grant_id": str(uuid4()),
        "repository_version": 1,
        "state": "provisioning",
        "idempotency_key": f"git-binding:{index}",
    }


def test_v3_access_workspace_repository_resolves_and_rejects_scope_mismatch() -> None:
    """workspace_repository 返回绑定仓库 ID；跨项目/缺失绑定时拒绝（R6 回归）。

    R6 回归：valid scope 分支的 return 曾被误缩进进 if 块导致恒返回 None，
    使携带显式 repository_id 的私有编辑请求恒触发 RepositoryMismatch。
    """
    from backend.repositories import WorkspaceAccessRepository

    host = _host()
    project_id, other_project_id = str(uuid4()), str(uuid4())
    workspace_id, other_workspace_id, repository_id = (str(uuid4()) for _ in range(3))
    host.gateway.declared_v3_models["WorkspaceGitBinding"].rows.append(
        _git_binding_row(
            workspace_id=workspace_id,
            project_id=project_id,
            code_repository_id=repository_id,
            index=1,
        )
    )
    repository = WorkspaceAccessRepository(host.context().data)
    # 正向：同 (workspace, project) 返回绑定的 code_repository_id
    assert repository.workspace_repository(workspace_id, project_id) == repository_id
    # 反向：跨项目同 workspace 视为 scope 不匹配
    with pytest.raises(ValueError, match="scope is invalid"):
        repository.workspace_repository(workspace_id, other_project_id)
    # 反向：无绑定的 workspace 视为不可用
    with pytest.raises(ValueError, match="unavailable"):
        repository.workspace_repository(other_workspace_id, project_id)


def test_recovery_restart_requires_exact_latest_successful_system_stop():
    from backend.repositories import WorkspaceAccessRepository, WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceLifecycleService
    from test_v3_lifecycle import _create_payload

    host = _host()
    now = datetime.now(timezone.utc)
    created = WorkspaceLifecycleService(WorkspaceLifecycleRepository(host.context().data), clock=lambda: now).create(_create_payload(now))
    wid, pid = created["workspace"]["id"], created["workspace"]["project_id"]
    models = host.gateway.declared_v3_models
    w = models["Workspace"].rows[0]
    w.update(state="stopped", desired_state="stopped", storage_recovery_mode=False, deleted_at=None)
    op = models["WorkspaceOperation"].rows[0]
    op.update(kind="stop", state="succeeded", actor_user_id=0, expected_workspace_version=1, request_json={"reason": "storage_recovery_ready"})
    repo = WorkspaceAccessRepository(host.context().data)
    args = dict(workspace_id=wid, project_id=pid, owner_user_id=7, expected_version=w["version"])
    assert repo.current_recovery_restart_required(**args) is True
    op["request_json"] = {"reason": "idle_timeout"}
    assert repo.current_recovery_restart_required(**args) is False
    op["request_json"] = {"reason": "storage_recovery_ready"}
    op["actor_user_id"] = 7
    assert repo.current_recovery_restart_required(**args) is False
    op["actor_user_id"] = 0
    assert repo.current_recovery_restart_required(**{**args,"owner_user_id":8}) is False
    assert repo.current_recovery_restart_required(**{**args,"expected_version":w["version"]+1}) is False
