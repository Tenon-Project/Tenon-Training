from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from test_v3_lifecycle import _host


pytestmark = pytest.mark.unit


def _seed(host):
    workspace_id, project_id, pool_id, lease_id, repository_id = (str(uuid4()) for _ in range(5))
    host.gateway.declared_v3_models["Workspace"].rows.append({
        "id": workspace_id, "project_id": project_id, "owner_user_id": 7,
        "name": "workspace", "state": "idle", "desired_state": "running",
        "runtime_pool_id": pool_id, "runtime_template_version_id": str(uuid4()),
        "resource_class": "cpu-small", "idle_timeout_seconds": 1800,
        "max_runtime_seconds": 43200, "volume_ref": f"workspace-volume://{workspace_id}",
        "storage_logical_bytes": 100, "storage_physical_bytes": 100,
        "storage_inodes": 1, "storage_usage_generation": 0,
        "storage_measured_at": None, "storage_status": "unknown",
        "storage_over_limit_since": None,
        "last_activity_at": None, "last_started_at": None,
        "idle_deadline": None, "max_run_deadline": datetime(2026, 7, 18, tzinfo=timezone.utc),
        "stopped_at": None, "dirty_state": "unknown", "unsaved_file_count": 0,
        "git_change_count": 0, "active_terminal_count": 0, "active_task_count": 0,
        "debug_active": False, "runtime_status_at": None, "deleted_at": None,
        "version": 1, "idempotency_key": "workspace:events",
    })
    host.gateway.declared_v3_models["WorkspaceRuntimeBinding"].rows.append({
        "id": str(uuid4()), "workspace_id": workspace_id, "pool_id": pool_id,
        "placement_id": str(uuid4()), "lease_id": lease_id, "runtime_operation_id": str(uuid4()),
        "pool_name": "pool", "pool_target_kind": "panel_local", "pool_storage_mode": "shared",
        "placement_version": 3, "runtime_state": "active", "sync_version": 1,
        "synced_at": datetime(2026, 7, 17, tzinfo=timezone.utc),
    })
    host.gateway.declared_v3_models["WorkspaceReservation"].rows.append({
        "id": str(uuid4()), "workspace_id": workspace_id, "pool_id": pool_id,
        "operation_id": str(uuid4()), "state": "reserved", "cpu_millicores": 1000,
        "memory_bytes": 1024, "disk_bytes": 4096, "disk_inodes": 100,
        "expires_at": datetime(2026, 7, 18, tzinfo=timezone.utc), "released_at": None,
        "storage_reservation_id": None, "storage_allocation_id": None,
        "version": 1, "idempotency_key": "reservation:events",
    })
    host.gateway.declared_v3_models["WorkspaceGitBinding"].rows.append({
        "id": str(uuid4()), "workspace_id": workspace_id, "project_id": project_id,
        "code_repository_id": repository_id, "provider_kind": "git",
        "https_clone_url": "https://git.example.test/team/repo.git", "ssh_clone_url": "",
        "default_branch": "main", "checkout_ref": "main", "initial_commit": "a" * 40,
        "last_push_commit": "a" * 40, "repository_version": 1, "state": "active",
        "idempotency_key": "git:events",
    })
    return workspace_id, project_id, lease_id


def _service(host, workspace_id, lease_id, dispatched, training_read=None):
    from backend.repositories import WorkspaceRuntimeEventRepository
    from backend.services.runtime_events import WorkspaceRuntimeEventService

    now = datetime(2026, 7, 17, 1, tzinfo=timezone.utc)

    def resolve_usage(_workspace, candidate_lease):
        return {
            "workspace_id": workspace_id,
            "lease_id": candidate_lease,
            "fencing_epoch": 2,
            "placement_version": 3,
            "state": "active",
            "issued_at": (now - timedelta(minutes=10)).isoformat(),
            "expires_at": (now + timedelta(hours=1)).isoformat(),
            "terminal_at": (now + timedelta(hours=1)).isoformat(),
        }

    return WorkspaceRuntimeEventService(
        WorkspaceRuntimeEventRepository(host.context().data),
        resolve_runtime_lease=lambda _workspace: {
            "workspace_id": workspace_id, "lease_id": lease_id, "fencing_epoch": 2,
            "placement_version": 3, "active": True,
            "expires_at": (now + timedelta(hours=1)).isoformat(),
        },
        resolve_runtime_usage_lease=resolve_usage,
        dispatch_training_submission=dispatched.append,
        training_read=training_read,
        clock=lambda: now,
    ), now


def _event(workspace_id, lease_id, now, *, event_type, payload):
    return {
        "workspace_id": workspace_id, "lease_id": lease_id, "fencing_epoch": 2,
        "placement_version": 3, "event_type": event_type, "nonce": str(uuid4()),
        "deadline": int((now + timedelta(minutes=1)).timestamp() * 1000), "payload": payload,
    }


def test_ide_training_reads_bind_owner_project_and_current_lease():
    from backend.exceptions import WorkspaceConflictError, WorkspaceValidationError

    host = _host()
    workspace_id, project_id, lease_id = _seed(host)
    calls = []

    def read(actor, value):
        calls.append((actor, value))
        return {"items": [], "more": False}

    service, now = _service(host, workspace_id, lease_id, [], training_read=read)
    query = {"kind": "jobs", "page": 1}
    event = _event(workspace_id, lease_id, now, event_type="action",
                   payload={"name": "training_read", "input": query})
    assert service.handle(event) == {"items": [], "more": False}
    assert calls[0][0]["user_id"] == 7
    assert not calls[0][0]["is_superuser"]
    assert calls[0][1] == {"workspace_id": workspace_id, "project_id": project_id, "query": query}
    with pytest.raises(WorkspaceConflictError):
        service.handle(dict(event, lease_id=str(uuid4())))
    with pytest.raises(WorkspaceValidationError):
        service.handle(dict(event, payload={"name": "training_read", "input": dict(query, project_id=str(uuid4()))}))
    assert len(calls) == 1
    stream_query = {"kind": "project_stream", "page": 1}
    stream_event = _event(workspace_id, lease_id, now, event_type="action",
                          payload={"name": "training_read", "input": stream_query})
    assert service.handle(stream_event) == {"items": [], "more": False}
    assert calls[-1][1]["runtime_binding"] == {
        key: stream_event[key] for key in ("workspace_id", "lease_id", "fencing_epoch", "placement_version")
    }
    with pytest.raises(WorkspaceValidationError):
        service.handle(dict(stream_event, payload={"name": "training_read", "input": dict(stream_query, runtime_binding={})}))


def test_v3_runtime_activity_and_volume_usage_are_lease_bound_cas_updates() -> None:
    host = _host()
    workspace_id, _project_id, lease_id = _seed(host)
    service, now = _service(host, workspace_id, lease_id, [])
    activity = service.handle(_event(
        workspace_id, lease_id, now, event_type="activity",
        payload={
            "kind": "editor", "occurred_at": now.isoformat().replace("+00:00", "Z"),
            "status": {
                "dirty_state": "dirty", "unsaved_file_count": 1, "git_change_count": 0,
                "active_terminal_count": 0, "active_task_count": 0, "debug_active": False,
            },
        },
    ))
    volume = service.handle(_event(
        workspace_id, lease_id, now, event_type="volume_usage",
        payload={
            "logical_bytes_used": 5000,
            "physical_bytes_used": 6144,
            "inodes_used": 10,
            "generation": 1,
            "measured_at": int(now.timestamp()),
        },
    ))

    row = host.gateway.declared_v3_models["Workspace"].rows[0]
    assert activity == {"accepted": True, "state": "running"}
    assert row["dirty_state"] == "dirty"
    assert row["version"] == 3
    assert volume == {
        "accepted": True,
        "logical_bytes_used": 5000,
        "physical_bytes_used": 6144,
        "inodes_used": 10,
        "generation": 1,
        "limit_bytes": 4096,
        "limit_inodes": 100,
        "storage_status": "over_limit",
        "over_limit": True,
        "replayed": False,
    }
    assert row["storage_physical_bytes"] == 6144
    assert row["storage_usage_generation"] == 1
    assert len(host.gateway.declared_v3_models["WorkspaceStorageUsage"].rows) == 1
    assert len(
        host.gateway.declared_v3_models["WorkspaceStorageGovernanceTask"].rows
    ) == 1


def test_v3_runtime_activity_accepts_host_serialized_deadline() -> None:
    host = _host()
    workspace_id, _project_id, lease_id = _seed(host)
    host.gateway.declared_v3_models["Workspace"].rows[0]["max_run_deadline"] = (
        "2026-07-18T00:00:00+00:00"
    )
    service, now = _service(host, workspace_id, lease_id, [])

    result = service.handle(_event(
        workspace_id, lease_id, now, event_type="activity",
        payload={
            "kind": "editor", "occurred_at": now.isoformat().replace("+00:00", "Z"),
            "status": {
                "dirty_state": "clean", "unsaved_file_count": 0,
                "git_change_count": 0, "active_terminal_count": 0,
                "active_task_count": 0, "debug_active": False,
            },
        },
    ))

    assert result == {"accepted": True, "state": "running"}


def test_v3_snapshot_context_accepts_host_serialized_storage_measurement() -> None:
    host = _host()
    workspace_id, _project_id, lease_id = _seed(host)
    host.gateway.declared_v3_models["Workspace"].rows[0].update({
        "storage_usage_generation": 1,
        "storage_measured_at": "2026-07-17T00:59:00+00:00",
        "storage_status": "within_limit",
    })
    service, now = _service(host, workspace_id, lease_id, [])

    context = service._repository.runtime_context(
        event=_event(workspace_id, lease_id, now, event_type="action", payload={})
    )

    assert context["storage_measured_at"] == datetime(
        2026, 7, 17, 0, 59, tzinfo=timezone.utc
    )


def test_v3_runtime_submission_uses_host_operation_id_and_does_not_redispatch_replay() -> None:
    host = _host()
    workspace_id, _project_id, lease_id = _seed(host)
    dispatched: list[dict[str, object]] = []
    service, now = _service(host, workspace_id, lease_id, dispatched)
    submission_id = str(uuid4())
    action = _event(
        workspace_id, lease_id, now, event_type="action",
        payload={
            "name": "submit_training",
            "input": {
                "options": {
                    "submission_id": submission_id, "experiment_id": str(uuid4()),
                    "name": "job", "priority": 1, "config": {},
                },
                "dirty": {
                    "dirty_documents": [], "dirty_documents_truncated": False,
                    "repositories": [{
                        "root": "/workspace", "branch": "main", "commit": "a" * 40,
                        "has_upstream": True, "ahead": 0, "behind": 0,
                        "working_tree_changes": 0, "index_changes": 0,
                        "merge_changes": 0, "untracked_changes": 0,
                    }],
                    "repositories_truncated": False, "active_terminals": 0,
                    "active_tasks": 0, "debug_active": False,
                },
                "snapshot_id": "",
            },
        },
    )

    first = service.handle(action)
    replay = service.handle(action)

    assert first == replay
    assert first["operation_id"] != submission_id
    assert len(dispatched) == 1
    assert dispatched[0]["operation_id"] == first["operation_id"]
    status = dict(action, nonce=str(uuid4()), payload={
        "name": "training_status", "input": {"operation_id": first["operation_id"]},
    })
    assert service.handle(status) == {"state": "pending", "job_id": ""}
    from backend.exceptions import WorkspaceConflictError
    with pytest.raises(WorkspaceConflictError):
        service.handle(dict(status, nonce=str(uuid4()), payload={
            "name": "training_status", "input": {"operation_id": str(uuid4())},
        }))
    assert len(host.gateway.declared_v3_models["WorkspaceOperation"].rows) == 1


def test_v3_runtime_event_rejects_invalid_type_and_stale_lease_without_mutation() -> None:
    from backend.exceptions import WorkspaceConflictError, WorkspaceValidationError
    from backend.repositories import WorkspaceRuntimeEventRepository
    from backend.services.runtime_events import WorkspaceRuntimeEventService

    host = _host()
    workspace_id, _project_id, lease_id = _seed(host)
    now = datetime(2026, 7, 17, 1, tzinfo=timezone.utc)
    lease_calls: list[str] = []

    def resolve(candidate):
        lease_calls.append(candidate)
        return {
            "workspace_id": workspace_id, "lease_id": lease_id, "fencing_epoch": 2,
            "placement_version": 3, "active": True,
            "expires_at": (now + timedelta(hours=1)).isoformat(),
        }

    service = WorkspaceRuntimeEventService(
        WorkspaceRuntimeEventRepository(host.context().data),
        resolve_runtime_lease=resolve,
        resolve_runtime_usage_lease=lambda _workspace, candidate_lease: {
            "workspace_id": workspace_id,
            "lease_id": candidate_lease,
            "fencing_epoch": 2,
            "placement_version": 3,
            "state": "active",
            "issued_at": (now - timedelta(minutes=10)).isoformat(),
            "expires_at": (now + timedelta(hours=1)).isoformat(),
            "terminal_at": (now + timedelta(hours=1)).isoformat(),
        },
        clock=lambda: now,
    )
    invalid = _event(workspace_id, lease_id, now, event_type="activity", payload={})
    invalid["event_type"] = []
    with pytest.raises(WorkspaceValidationError, match="event type"):
        service.handle(invalid)
    assert lease_calls == []

    stale = _event(
        workspace_id, str(uuid4()), now, event_type="volume_usage",
        payload={
            "logical_bytes_used": 500,
            "physical_bytes_used": 512,
            "inodes_used": 1,
            "generation": 1,
            "measured_at": int(now.timestamp()),
        },
    )
    with pytest.raises(WorkspaceConflictError, match="lease"):
        service.handle(stale)


def test_v3_runtime_extension_receipt_is_authenticated_action() -> None:
    from backend.repositories import WorkspaceRuntimeEventRepository
    from backend.services.runtime_events import WorkspaceRuntimeEventService

    host = _host()
    workspace_id, _project_id, lease_id = _seed(host)
    now = datetime(2026, 7, 17, 1, tzinfo=timezone.utc)
    delivered: list[tuple[dict[str, object], dict[str, object]]] = []

    service = WorkspaceRuntimeEventService(
        WorkspaceRuntimeEventRepository(host.context().data),
        resolve_runtime_lease=lambda _workspace: {
            "workspace_id": workspace_id, "lease_id": lease_id,
            "fencing_epoch": 2, "placement_version": 3, "active": True,
            "expires_at": (now + timedelta(hours=1)).isoformat(),
        },
        resolve_runtime_usage_lease=lambda _workspace, _lease: {
            "workspace_id": workspace_id, "lease_id": lease_id,
            "fencing_epoch": 2, "placement_version": 3, "state": "active",
            "issued_at": (now - timedelta(minutes=10)).isoformat(),
            "expires_at": (now + timedelta(hours=1)).isoformat(),
            "terminal_at": (now + timedelta(hours=1)).isoformat(),
        },
        extension_receipt=lambda event, value: (
            delivered.append((dict(event), dict(value)))
            or {"state": "applied", "manifest_revision": 4, "installations": 1}
        ),
        clock=lambda: now,
    )
    receipt = {
        "schema_version": 1, "state": "applied", "manifest_revision": 4,
        "applied_at": now.isoformat(), "extensions": [],
    }

    result = service.handle(_event(
        workspace_id, lease_id, now, event_type="action",
        payload={"name": "extension_receipt", "input": {"receipt": receipt}},
    ))

    assert result == {"state": "applied", "manifest_revision": 4, "installations": 1}
    assert len(delivered) == 1
    event, value = delivered[0]
    assert event["workspace_id"] == workspace_id
    assert event["lease_id"] == lease_id
    assert event["event_type"] == "action"
    assert value == {"receipt": receipt}

    row = host.gateway.declared_v3_models["Workspace"].rows[0]
    assert row["storage_logical_bytes"] == 100
    assert row["version"] == 1


def test_v3_runtime_event_routes_broker_admission_only_to_injected_handler() -> None:
    from backend.repositories import WorkspaceRuntimeEventRepository
    from backend.services.runtime_events import WorkspaceRuntimeEventService

    host = _host()
    workspace_id, _project_id, lease_id = _seed(host)
    now = datetime(2026, 7, 17, 1, tzinfo=timezone.utc)
    received = []

    def broker_action(event, payload):
        received.append((dict(event), dict(payload)))
        return {"run_id": "run-1", "credential": "transient-only"}

    service = WorkspaceRuntimeEventService(
        WorkspaceRuntimeEventRepository(host.context().data),
        resolve_runtime_lease=lambda _workspace: {
            "workspace_id": workspace_id, "lease_id": lease_id,
            "fencing_epoch": 2, "placement_version": 3, "active": True,
            "expires_at": (now + timedelta(hours=1)).isoformat(),
        },
        resolve_runtime_usage_lease=lambda *_args: pytest.fail("not a usage event"),
        inference_broker_action=broker_action,
        clock=lambda: now,
    )
    payload = {
        "capability": "a" * 43,
        "protocol": "openai_chat",
        "model_id": "gpt-test",
        "request_sha256": "a" * 64,
        "stream": False,
    }

    assert service.handle(_event(
        workspace_id, lease_id, now, event_type="action",
        payload={"name": "inference_broker_admit", "input": payload},
    )) == {"run_id": "run-1", "credential": "transient-only"}
    assert received[0][0]["workspace_id"] == workspace_id
    assert received[0][1] == payload


def test_v3_runtime_submission_rejects_dirty_or_unpushed_repository_without_dispatch() -> None:
    from backend.exceptions import WorkspaceConflictError

    host = _host()
    workspace_id, _project_id, lease_id = _seed(host)
    dispatched: list[dict[str, object]] = []
    service, now = _service(host, workspace_id, lease_id, dispatched)
    action = _event(
        workspace_id, lease_id, now, event_type="action",
        payload={
            "name": "submit_training",
            "input": {
                "options": {
                    "submission_id": str(uuid4()), "experiment_id": str(uuid4()),
                    "name": "job", "priority": 1, "config": {},
                },
                "dirty": {
                    "dirty_documents": [], "dirty_documents_truncated": False,
                    "repositories": [{
                        "root": "/workspace", "branch": "main", "commit": "a" * 40,
                        "has_upstream": True, "ahead": 0, "behind": 0,
                        "working_tree_changes": 1, "index_changes": 0,
                        "merge_changes": 0, "untracked_changes": 0,
                    }],
                    "repositories_truncated": False, "active_terminals": 0,
                    "active_tasks": 0, "debug_active": False,
                },
                "snapshot_id": "",
            },
        },
    )

    with pytest.raises(WorkspaceConflictError, match="snapshot"):
        service.handle(action)

    assert dispatched == []


def test_v3_volume_usage_generation_is_append_only_idempotent_and_recovers() -> None:
    from backend.exceptions import WorkspaceConflictError

    host = _host()
    workspace_id, _project_id, lease_id = _seed(host)
    service, now = _service(host, workspace_id, lease_id, [])

    def usage(*, generation, logical, physical, inodes):
        return _event(
            workspace_id,
            lease_id,
            now,
            event_type="volume_usage",
            payload={
                "logical_bytes_used": logical,
                "physical_bytes_used": physical,
                "inodes_used": inodes,
                "generation": generation,
                "measured_at": int(now.timestamp()),
            },
        )

    first = service.handle(
        usage(generation=1, logical=5000, physical=8192, inodes=10)
    )
    replay = service.handle(
        usage(generation=1, logical=5000, physical=8192, inodes=10)
    )
    assert first["replayed"] is False
    assert replay["replayed"] is True
    assert len(host.gateway.declared_v3_models["WorkspaceStorageUsage"].rows) == 1
    assert len(
        host.gateway.declared_v3_models["WorkspaceStorageGovernanceTask"].rows
    ) == 1

    with pytest.raises(WorkspaceConflictError, match="generation conflicts"):
        service.handle(
            usage(generation=1, logical=5000, physical=12_288, inodes=10)
        )

    recovered = service.handle(
        usage(generation=2, logical=1000, physical=4096, inodes=5)
    )
    assert recovered["storage_status"] == "within_limit"
    task = host.gateway.declared_v3_models["WorkspaceStorageGovernanceTask"].rows[0]
    assert task["state"] == "resolved"
    assert task["resolved_at"] == now

    with pytest.raises(WorkspaceConflictError, match="generation is stale"):
        service.handle(
            usage(generation=1, logical=1000, physical=4096, inodes=5)
        )
    assert host.gateway.declared_v3_models["WorkspaceOperation"].rows == []


@pytest.mark.parametrize(
    ("logical_bytes", "inodes", "dimension"),
    (
        (4096, 10, "logical_bytes"),
        (1000, 100, "inodes"),
    ),
)
def test_v3_volume_usage_at_exact_limit_enters_governance(
    logical_bytes: int,
    inodes: int,
    dimension: str,
) -> None:
    host = _host()
    workspace_id, _project_id, lease_id = _seed(host)
    service, now = _service(host, workspace_id, lease_id, [])

    result = service.handle(_event(
        workspace_id,
        lease_id,
        now,
        event_type="volume_usage",
        payload={
            "logical_bytes_used": logical_bytes,
            "physical_bytes_used": max(logical_bytes, 4096),
            "inodes_used": inodes,
            "generation": 1,
            "measured_at": int(now.timestamp()),
        },
    ))

    assert result["storage_status"] == "over_limit"
    assert result["over_limit"] is True
    task = host.gateway.declared_v3_models[
        "WorkspaceStorageGovernanceTask"
    ].rows[0]
    assert task["reason_dimensions_json"] == [dimension]


def test_v3_released_volume_usage_tail_is_accepted_and_bound_to_exact_lease() -> None:
    from backend.exceptions import WorkspaceConflictError
    from backend.repositories import WorkspaceRuntimeEventRepository
    from backend.services.runtime_events import WorkspaceRuntimeEventService

    host = _host()
    workspace_id, _project_id, lease_id = _seed(host)
    now = datetime(2026, 7, 17, 1, tzinfo=timezone.utc)
    binding = host.gateway.declared_v3_models["WorkspaceRuntimeBinding"].rows[0]
    binding["runtime_state"] = "released"
    binding["lease_id"] = None
    measured_at = now - timedelta(minutes=10)

    def resolve_usage(_workspace, candidate_lease):
        return {
            "workspace_id": workspace_id,
            "lease_id": candidate_lease,
            "fencing_epoch": 2,
            "placement_version": 3,
            "state": "released",
            "issued_at": (now - timedelta(hours=2)).isoformat(),
            "expires_at": (now - timedelta(minutes=20)).isoformat(),
            "terminal_at": (now - timedelta(minutes=5)).isoformat(),
        }

    service = WorkspaceRuntimeEventService(
        WorkspaceRuntimeEventRepository(host.context().data),
        resolve_runtime_lease=lambda _workspace: pytest.fail(
            "volume usage must not use the active lease resolver"
        ),
        resolve_runtime_usage_lease=resolve_usage,
        clock=lambda: now,
    )
    event = _event(
        workspace_id,
        lease_id,
        now,
        event_type="volume_usage",
        payload={
            "logical_bytes_used": 1000,
            "physical_bytes_used": 4096,
            "inodes_used": 5,
            "generation": 1,
            "measured_at": int(measured_at.timestamp()),
        },
    )

    result = service.handle(event)
    assert result["accepted"] is True
    assert result["generation"] == 1

    stale_service = WorkspaceRuntimeEventService(
        WorkspaceRuntimeEventRepository(host.context().data),
        resolve_runtime_lease=lambda _workspace: {},
        resolve_runtime_usage_lease=lambda _workspace, _lease: {
            **resolve_usage(workspace_id, lease_id),
            "issued_at": (now - timedelta(hours=26)).isoformat(),
            "expires_at": (now - timedelta(hours=25, minutes=30)).isoformat(),
            "terminal_at": (now - timedelta(hours=25)).isoformat(),
        },
        clock=lambda: now,
    )
    with pytest.raises(WorkspaceConflictError, match="stale"):
        stale_service.handle({**event, "nonce": str(uuid4()), "payload": {
            **event["payload"],
            "generation": 2,
            "measured_at": int((now - timedelta(hours=25)).timestamp()),
        }})
