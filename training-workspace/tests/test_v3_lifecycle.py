from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from src.plugin_sdk.errors import PluginPermissionError, PluginUnavailableError
from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit


_LIFECYCLE_MODELS = (
    "Workspace",
    "WorkspaceOperation",
    "WorkspaceImageBinding",
    "WorkspaceGitBinding",
    "WorkspaceReservation",
    "WorkspaceStorageUsage",
    "WorkspaceStorageAccountingOutbox",
    "WorkspaceStorageGovernanceTask",
    "WorkspaceQuotaLock",
    "WorkspaceRuntimeBinding",
    "WorkspaceCredentialGrant",
    "WorkspaceCapabilityGrant",
    "WorkspaceRuntimeTemplateVersion",
    "WorkspaceInferenceProvider",
    "WorkspaceTrafficUsage",
    "WorkspaceRecoveryPoint",
)


def _default(value: object) -> object:
    if isinstance(value, str) and value in {"[]", "{}"}:
        return json.loads(value)
    return value


def _host(*, git_writable: bool = True) -> FakeHost:
    from backend.model_definitions import DATABASE_MODELS_BY_NAME

    host = FakeHost(plugin_id="training-workspace")
    for name in _LIFECYCLE_MODELS:
        definition = DATABASE_MODELS_BY_NAME[name]
        access = definition["access"]
        concurrency = access.get("concurrency", {})
        writable = tuple(access["writable_fields"])
        if name == "WorkspaceGitBinding" and not git_writable:
            writable = tuple(field for field in writable if field != "workspace_id")
        host.declare_model(
            name,
            fields={key: value["type"] for key, value in definition["fields"].items()},
            operations=tuple(access["operations"]),
            readable_fields=tuple(access["readable_fields"]),
            writable_fields=writable,
            filters={key: tuple(value) for key, value in access.get("filters", {}).items()},
            ordering=tuple(access.get("ordering", ())),
            version_field=concurrency.get("version_field", ""),
            idempotency_field=concurrency.get("idempotency_field", ""),
            defaults={
                key: _default(value["default"])
                for key, value in definition["fields"].items()
                if "default" in value
            },
            auto_now_add_fields=tuple(
                key for key, value in definition["fields"].items() if value.get("auto_now_add")
            ),
            auto_now_fields=tuple(
                key for key, value in definition["fields"].items() if value.get("auto_now")
            ),
        )
    return host


def _create_payload(now: datetime) -> dict[str, object]:
    return {
        "volume_id": str(uuid4()),
        "project_id": str(uuid4()),
        "owner_user_id": 7,
        "name": "workspace",
        "runtime_pool_id": str(uuid4()),
        "runtime_template_version_id": str(uuid4()),
        "runtime_config_schema_version": 1,
        "runtime_volume_schema_version": 1,
        "resource_class": "cpu-small",
        "code_repository_id": str(uuid4()),
        "repository_name": "workspace",
        "operation_id": str(uuid4()),
        "idempotency_key": "workspace-create:test",
        "reservation_expires_at": now + timedelta(minutes=5),
        "cpu_millicores": 1000,
        "memory_bytes": 1024,
        "disk_bytes": 4096,
        "disk_inodes": 4096,
    }


def test_v3_lifecycle_preserves_dependency_unavailable_for_the_api_boundary() -> None:
    from backend.services.lifecycle import WorkspaceLifecycleService

    failure = PluginUnavailableError("workspace persistence is unavailable")

    with pytest.raises(PluginUnavailableError) as exc_info:
        WorkspaceLifecycleService._translate(lambda: (_ for _ in ()).throw(failure))

    assert exc_info.value is failure


def test_v3_lifecycle_create_uses_host_ids_replays_and_dispatches_after_commit() -> None:
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceLifecycleService

    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    dispatched: list[dict[str, object]] = []
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        dispatched.append,
        clock=lambda: now,
    )
    payload = _create_payload(now)

    created = service.create(payload)
    replay = service.create(payload)

    workspace_id = created["workspace"]["id"]
    operation_id = created["operation"]["id"]
    assert workspace_id != payload["volume_id"]
    assert created["workspace"]["volume_ref"] == f"workspace-volume://{workspace_id}"
    assert operation_id != payload["operation_id"]
    assert replay == created
    assert len(host.gateway.declared_v3_models["Workspace"].rows) == 1
    assert len(host.gateway.declared_v3_models["WorkspaceOperation"].rows) == 1
    assert host.gateway.declared_v3_models["WorkspaceReservation"].rows[0]["workspace_id"] == workspace_id
    assert dispatched == [
        {
            "operation_id": operation_id,
            "workspace_id": workspace_id,
            "kind": "create",
            "workspace_version": 2,
        },
    ]


def test_v3_lifecycle_create_storage_commit_failure_is_terminal_and_enqueues_release() -> None:
    from backend.exceptions import WorkspaceProtocolError
    from backend.repositories import (
        WorkspaceLifecycleRepository,
        WorkspaceStorageAccountingRepository,
    )
    from backend.services.lifecycle import WorkspaceLifecycleService
    from backend.services.storage_accounting import WorkspaceStorageAccountingService

    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    reservation_id = str(uuid4())
    accounting = WorkspaceStorageAccountingService(
        WorkspaceStorageAccountingRepository(host.context().data),
        reserve=lambda _actor, _payload: {
            "reservation_id": reservation_id,
            "expires_at": (now + timedelta(minutes=5)).isoformat(),
            "state": "active",
            "replayed": False,
        },
        commit=lambda _actor, _payload: (_ for _ in ()).throw(
            WorkspaceProtocolError("storage commit rejected")
        ),
        release=lambda _actor, _payload: {},
        publish=lambda _actor, _payload: {},
        summary=lambda _actor, _payload: {},
        clock=lambda: now,
    )
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        clock=lambda: now,
        storage_accounting=accounting,
    )

    with pytest.raises(WorkspaceProtocolError, match="storage commit rejected"):
        service.create(_create_payload(now))

    workspace = host.gateway.declared_v3_models["Workspace"].rows[0]
    operation = host.gateway.declared_v3_models["WorkspaceOperation"].rows[0]
    reservation = host.gateway.declared_v3_models["WorkspaceReservation"].rows[0]
    outbox = host.gateway.declared_v3_models["WorkspaceStorageAccountingOutbox"].rows[0]
    assert workspace["state"] == "failed"
    assert workspace["desired_state"] == "deleted"
    assert operation["state"] == "failed"
    assert operation["error_code"] == "storage_accounting_failed"
    assert reservation["storage_reservation_id"] == reservation_id
    assert outbox["event_kind"] == "reservation_release"
    assert outbox["payload_json"]["reservation_id"] == reservation_id


def test_v3_lifecycle_terminal_failure_uses_version_after_start_begins() -> None:
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceLifecycleService

    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        clock=lambda: now,
    )
    created = service.create(_create_payload(now))
    workspace_id = created["workspace"]["id"]
    provisioned = service.complete_create(
        operation_id=created["operation"]["id"],
        workspace_id=workspace_id,
        expected_version=created["workspace"]["version"],
        result={"provisioned": True},
    )
    queued = service.request_start(
        workspace_id=workspace_id,
        project_id=created["workspace"]["project_id"],
        actor_user_id=7,
        expected_version=provisioned["workspace"]["version"],
        operation_id=str(uuid4()),
        idempotency_key="workspace-start:terminal-failure",
    )
    operation_id = queued["operation"]["id"]
    begun = service.begin_operation(
        operation_id=operation_id,
        workspace_id=workspace_id,
        expected_version=queued["workspace"]["version"],
    )

    failed = service.fail_operation(
        operation_id=operation_id,
        workspace_id=workspace_id,
        error_code="workspace_worker_retry_exhausted",
        error_message="Workspace operation exhausted Worker retries",
    )

    assert begun["workspace"]["version"] < failed["workspace"]["version"]
    assert begun["workspace"]["state"] == "starting"
    assert failed["workspace"]["state"] == "failed"
    assert failed["workspace"]["desired_state"] == "running"
    assert failed["operation"]["state"] == "failed"


def test_v3_lifecycle_terminal_failure_before_start_begins_is_persisted() -> None:
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceLifecycleService

    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        clock=lambda: now,
    )
    created = service.create(_create_payload(now))
    workspace_id = created["workspace"]["id"]
    provisioned = service.complete_create(
        operation_id=created["operation"]["id"],
        workspace_id=workspace_id,
        expected_version=created["workspace"]["version"],
        result={"provisioned": True},
    )
    queued = service.request_start(
        workspace_id=workspace_id,
        project_id=created["workspace"]["project_id"],
        actor_user_id=7,
        expected_version=provisioned["workspace"]["version"],
        operation_id=str(uuid4()),
        idempotency_key="workspace-start:pre-begin-failure",
    )

    failed = service.fail_operation(
        operation_id=queued["operation"]["id"],
        workspace_id=workspace_id,
        error_code="workspace_worker_retry_exhausted",
        error_message="Workspace operation exhausted Worker retries",
    )

    assert failed["workspace"]["state"] == "failed"
    assert failed["workspace"]["desired_state"] == "running"
    assert failed["operation"]["state"] == "failed"


def test_v3_lifecycle_failed_stop_remains_retryable_without_releasing_runtime() -> None:
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceLifecycleService

    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        clock=lambda: now,
    )
    created = service.create(_create_payload(now))
    workspace_id = created["workspace"]["id"]
    stopped = service.complete_create(
        operation_id=created["operation"]["id"],
        workspace_id=workspace_id,
        expected_version=created["workspace"]["version"],
        result={"provisioned": True},
    )
    queued = service.request_start(
        workspace_id=workspace_id,
        project_id=created["workspace"]["project_id"],
        actor_user_id=7,
        expected_version=stopped["workspace"]["version"],
        operation_id=str(uuid4()),
        idempotency_key="workspace-start:before-stop-failure",
    )
    starting = service.begin_operation(
        operation_id=queued["operation"]["id"],
        workspace_id=workspace_id,
        expected_version=queued["workspace"]["version"],
    )
    running = service.complete_start(
        operation_id=queued["operation"]["id"],
        workspace_id=workspace_id,
        expected_version=starting["workspace"]["version"],
        result={"runtime_ready": True},
    )
    runtime_binding = host.gateway.declared_v3_models["WorkspaceRuntimeBinding"].rows
    runtime_binding.append({
        "id": str(uuid4()),
        "workspace_id": workspace_id,
        "pool_id": running["workspace"]["runtime_pool_id"],
        "lease_id": str(uuid4()),
        "runtime_state": "active",
        "sync_version": 1,
    })
    stopping = service.request_stop(
        workspace_id=workspace_id,
        project_id=created["workspace"]["project_id"],
        actor_user_id=7,
        expected_version=running["workspace"]["version"],
        operation_id=str(uuid4()),
        idempotency_key="workspace-stop:terminal-failure",
    )

    failed = service.fail_operation(
        operation_id=stopping["operation"]["id"],
        workspace_id=workspace_id,
        error_code="workspace_worker_retry_exhausted",
        error_message="Workspace operation exhausted Worker retries",
    )

    assert failed["workspace"]["state"] == "failed"
    assert failed["workspace"]["desired_state"] == "stopped"
    assert runtime_binding[0]["runtime_state"] == "active"
    assert runtime_binding[0]["lease_id"] is not None

    retried = service.request_stop(
        workspace_id=workspace_id,
        project_id=created["workspace"]["project_id"],
        actor_user_id=7,
        expected_version=failed["workspace"]["version"],
        operation_id=str(uuid4()),
        idempotency_key="workspace-stop:terminal-failure:retry",
    )
    assert retried["workspace"]["state"] == "stopping"


def test_v3_lifecycle_create_rolls_back_all_facts_and_does_not_dispatch() -> None:
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceConflict, WorkspaceLifecycleService

    host = _host(git_writable=False)
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    dispatched: list[dict[str, object]] = []
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        dispatched.append,
        clock=lambda: now,
    )

    with pytest.raises(WorkspaceConflict) as exc_info:
        service.create(_create_payload(now))

    assert isinstance(exc_info.value.__cause__, PluginPermissionError)
    assert dispatched == []
    assert all(
        not host.gateway.declared_v3_models[name].rows
        for name in (
            "Workspace", "WorkspaceOperation", "WorkspaceImageBinding",
            "WorkspaceGitBinding", "WorkspaceReservation", "WorkspaceQuotaLock",
        )
    )


def test_v3_lifecycle_start_flow_is_versioned_and_pending_replay_redispatches() -> None:
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceLifecycleService

    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    dispatched: list[dict[str, object]] = []
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        dispatched.append,
        clock=lambda: now,
    )
    created = service.create(_create_payload(now))
    workspace_id = created["workspace"]["id"]
    create_operation_id = created["operation"]["id"]
    stopped = service.complete_create(
        operation_id=create_operation_id,
        workspace_id=workspace_id,
        expected_version=created["workspace"]["version"],
        result={"provisioned": True},
    )
    project_id = stopped["workspace"]["project_id"]
    request = {
        "workspace_id": workspace_id,
        "project_id": project_id,
        "actor_user_id": 7,
        "expected_version": stopped["workspace"]["version"],
        "operation_id": str(uuid4()),
        "idempotency_key": "workspace-start:test",
    }

    queued = service.request_start(**request)
    replay = service.request_start(**request)
    start_operation_id = queued["operation"]["id"]
    starting = service.begin_operation(
        operation_id=start_operation_id,
        workspace_id=workspace_id,
        expected_version=queued["workspace"]["version"],
    )
    running = service.complete_start(
        operation_id=start_operation_id,
        workspace_id=workspace_id,
        expected_version=starting["workspace"]["version"],
        result={"runtime_ready": True},
    )

    assert queued == replay
    assert start_operation_id == request["operation_id"]
    assert queued["workspace"]["state"] == "queued"
    assert starting["workspace"]["state"] == "starting"
    assert running["workspace"]["state"] == "running"
    assert running["workspace"]["version"] == starting["workspace"]["version"] + 1
    assert [item["kind"] for item in dispatched] == ["create", "start", "start"]


def test_v3_lifecycle_rejects_cross_project_stale_version_and_storage_overage() -> None:
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceConflict, WorkspaceLifecycleService

    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    dispatched: list[dict[str, object]] = []
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        dispatched.append,
        clock=lambda: now,
    )
    created = service.create(_create_payload(now))
    workspace_id = created["workspace"]["id"]
    operation_id = created["operation"]["id"]
    stopped = service.complete_create(
        operation_id=operation_id,
        workspace_id=workspace_id,
        expected_version=created["workspace"]["version"],
        result={"provisioned": True},
    )
    request = {
        "workspace_id": workspace_id,
        "project_id": stopped["workspace"]["project_id"],
        "actor_user_id": 7,
        "expected_version": stopped["workspace"]["version"],
        "operation_id": str(uuid4()),
        "idempotency_key": "workspace-start:guard",
    }

    with pytest.raises(WorkspaceConflict, match="project"):
        service.request_start(**{**request, "project_id": str(uuid4())})
    with pytest.raises(WorkspaceConflict, match="version"):
        service.request_start(**{
            **request,
            "expected_version": stopped["workspace"]["version"] - 1,
        })

    host.gateway.declared_v3_models["Workspace"].rows[0]["storage_logical_bytes"] = 8192
    with pytest.raises(WorkspaceConflict, match="storage limit"):
        service.request_start(**request)

    assert len(host.gateway.declared_v3_models["WorkspaceOperation"].rows) == 1
    assert host.gateway.declared_v3_models["Workspace"].rows[0]["state"] == "stopped"
    assert [item["kind"] for item in dispatched] == ["create"]


def test_v3_lifecycle_enforces_retained_and_running_workspace_admission() -> None:
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceConflict, WorkspaceLifecycleService

    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        max_workspaces_per_user=1,
        max_running_workspaces_per_user=1,
        clock=lambda: now,
    )
    first_payload = _create_payload(now)
    first = service.create(first_payload)

    retained_payload = _create_payload(now)
    with pytest.raises(WorkspaceConflict, match="workspace limit"):
        service.create({
            **retained_payload,
            "owner_user_id": first_payload["owner_user_id"],
            "name": "second-workspace",
            "idempotency_key": "workspace-create:retained-limit",
        })

    first_stopped = service.complete_create(
        operation_id=first["operation"]["id"],
        workspace_id=first["workspace"]["id"],
        expected_version=first["workspace"]["version"],
        result={"provisioned": True},
    )
    service.request_start(
        workspace_id=first["workspace"]["id"],
        project_id=first_stopped["workspace"]["project_id"],
        actor_user_id=7,
        expected_version=first_stopped["workspace"]["version"],
        operation_id=str(uuid4()),
        idempotency_key="workspace-start:first",
    )

    second_payload = {
        **_create_payload(now),
        "owner_user_id": 8,
        "name": "other-owner-workspace",
        "idempotency_key": "workspace-create:other-owner",
    }
    second = service.create(second_payload)
    second_stopped = service.complete_create(
        operation_id=second["operation"]["id"],
        workspace_id=second["workspace"]["id"],
        expected_version=second["workspace"]["version"],
        result={"provisioned": True},
    )
    host.gateway.declared_v3_models["Workspace"].rows[-1]["owner_user_id"] = 7
    with pytest.raises(WorkspaceConflict, match="running workspace limit"):
        service.request_start(
            workspace_id=second["workspace"]["id"],
            project_id=second_stopped["workspace"]["project_id"],
            actor_user_id=7,
            expected_version=second_stopped["workspace"]["version"],
            operation_id=str(uuid4()),
            idempotency_key="workspace-start:second",
        )


def test_v3_lifecycle_stop_and_delete_release_runtime_facts_and_grants() -> None:
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceLifecycleService

    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        clock=lambda: now,
    )
    created = service.create(_create_payload(now))
    workspace_id = created["workspace"]["id"]
    project_id = created["workspace"]["project_id"]
    stopped_after_create = service.complete_create(
        operation_id=created["operation"]["id"], workspace_id=workspace_id,
        expected_version=created["workspace"]["version"], result={"provisioned": True},
    )
    started = service.request_start(
        workspace_id=workspace_id, project_id=project_id, actor_user_id=7,
        expected_version=stopped_after_create["workspace"]["version"], operation_id=str(uuid4()),
        idempotency_key="workspace-start:release",
    )
    start_operation_id = started["operation"]["id"]
    starting = service.begin_operation(
        operation_id=start_operation_id, workspace_id=workspace_id,
        expected_version=started["workspace"]["version"],
    )
    running = service.complete_start(
        operation_id=start_operation_id, workspace_id=workspace_id,
        expected_version=starting["workspace"]["version"], result={"runtime_ready": True},
    )

    lease_id = str(uuid4())
    models = host.gateway.declared_v3_models
    models["WorkspaceRuntimeBinding"].rows.append({
        "id": str(uuid4()), "workspace_id": workspace_id,
        "pool_id": created["workspace"]["runtime_pool_id"],
        "lease_id": lease_id, "runtime_state": "active", "sync_version": 1,
    })
    for name, version in (("WorkspaceCredentialGrant", 1), ("WorkspaceCapabilityGrant", 0)):
        models[name].rows.append({
            "id": str(uuid4()), "workspace_id": workspace_id,
            "project_id": project_id, "user_id": 7, "lease_id": lease_id,
            "revoked_at": None, "revoke_reason": "", "version": version,
        })

    stopping = service.request_stop(
        workspace_id=workspace_id, project_id=project_id, actor_user_id=7,
        expected_version=running["workspace"]["version"], operation_id=str(uuid4()),
        idempotency_key="workspace-stop:release",
    )
    stopped = service.complete_stop(
        operation_id=stopping["operation"]["id"], workspace_id=workspace_id,
        expected_version=stopping["workspace"]["version"],
        result={"runtime_absent": True, "forced_with_unsaved_risk": False},
    )
    deleting = service.request_delete(
        workspace_id=workspace_id, project_id=project_id, actor_user_id=7,
        expected_version=stopped["workspace"]["version"], operation_id=str(uuid4()),
        idempotency_key="workspace-delete:release",
    )
    deleted = service.complete_delete(
        operation_id=deleting["operation"]["id"], workspace_id=workspace_id,
        expected_version=deleting["workspace"]["version"], result={"volume_deleted": True},
    )

    assert stopped["workspace"]["state"] == "stopped"
    assert deleted["workspace"]["state"] == "deleted"
    assert deleted["workspace"]["deleted_at"] is not None
    assert models["WorkspaceReservation"].rows[0]["state"] == "released"
    assert models["WorkspaceRuntimeBinding"].rows[0]["runtime_state"] == "released"
    assert models["WorkspaceRuntimeBinding"].rows[0]["lease_id"] is None
    assert all(
        models[name].rows[0]["revoked_at"] is not None
        for name in ("WorkspaceCredentialGrant", "WorkspaceCapabilityGrant")
    )
