from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from test_v3_lifecycle import _host
from test_v3_runtime_events import _seed


pytestmark = pytest.mark.unit


def _service(host, *, now, notifications, audits, dispatches, send=None):
    from backend.repositories import (
        WorkspaceLifecycleRepository,
        WorkspaceStorageGovernanceRepository,
    )
    from backend.services.lifecycle import WorkspaceLifecycleService
    from backend.services.storage_governance import WorkspaceStorageGovernanceService

    return WorkspaceStorageGovernanceService(
        WorkspaceStorageGovernanceRepository(host.context().data),
        lifecycle=WorkspaceLifecycleService(
            WorkspaceLifecycleRepository(host.context().data),
            dispatches.append,
            clock=lambda: now,
        ),
        send_notification=(
            send
            if send is not None
            else lambda *args, **kwargs: notifications.append((args, kwargs))
        ),
        write_audit=lambda user_id, content: audits.append((user_id, content)),
        now=lambda: now,
    )


def _seed_over_limit(host, *, now):
    workspace_id, project_id, _lease_id = _seed(host)
    workspace = host.gateway.declared_v3_models["Workspace"].rows[0]
    workspace.update({
        "state": "idle",
        "desired_state": "running",
        "storage_status": "over_limit",
        "storage_over_limit_since": now - timedelta(minutes=10),
        "storage_usage_generation": 4,
        "storage_measured_at": now - timedelta(minutes=1),
        "storage_logical_bytes": 5000,
        "storage_physical_bytes": 8192,
        "storage_inodes": 10,
    })
    task_id = str(uuid4())
    host.gateway.declared_v3_models["WorkspaceStorageGovernanceTask"].rows.append({
        "id": task_id,
        "workspace_id": workspace_id,
        "owner_user_id": 7,
        "observed_generation": 4,
        "state": "pending",
        "reason_dimensions_json": ["logical_bytes"],
        "attempts": 0,
        "available_at": now - timedelta(seconds=1),
        "notification_sent_at": None,
        "stop_requested_at": None,
        "resolved_at": None,
        "last_error": "",
        "version": 1,
        "idempotency_key": f"workspace-storage-governance:{workspace_id}:4",
        "created_at": now - timedelta(minutes=1),
        "updated_at": now - timedelta(minutes=1),
    })
    return workspace_id, project_id, task_id


def test_storage_governance_notifies_and_requests_stop_exactly_once() -> None:
    host = _host()
    now = datetime(2026, 7, 20, 1, tzinfo=timezone.utc)
    workspace_id, _project_id, task_id = _seed_over_limit(host, now=now)
    notifications = []
    audits = []
    dispatches = []
    service = _service(
        host,
        now=now,
        notifications=notifications,
        audits=audits,
        dispatches=dispatches,
    )

    first = service.run()
    replay = service.run()

    assert first == {"notified": 1, "stopping": 1, "resolved": 0, "failed": 0}
    assert replay == {"notified": 0, "stopping": 0, "resolved": 0, "failed": 0}
    assert len(notifications) == 1
    assert notifications[0][1]["idempotency_key"] == (
        f"workspace-storage-limit:{task_id}"
    )
    assert len(audits) == 1
    assert len(dispatches) == 1
    assert dispatches[0]["kind"] == "stop"
    operation = host.gateway.declared_v3_models["WorkspaceOperation"].rows[0]
    assert operation["request_json"]["reason"] == "storage_over_limit"
    task = host.gateway.declared_v3_models["WorkspaceStorageGovernanceTask"].rows[0]
    assert task["state"] == "stopping"
    assert task["stop_requested_at"] == now
    assert host.gateway.declared_v3_models["Workspace"].rows[0]["id"] == workspace_id


def test_storage_governance_retries_notification_failure_with_same_identity() -> None:
    host = _host()
    now = datetime(2026, 7, 20, 1, tzinfo=timezone.utc)
    _workspace_id, _project_id, task_id = _seed_over_limit(host, now=now)
    attempts = []
    notifications = []
    audits = []
    dispatches = []

    def fail_once(*args, **kwargs):
        attempts.append(kwargs["idempotency_key"])
        if len(attempts) == 1:
            raise ValueError("notification unavailable")
        notifications.append((args, kwargs))

    service = _service(
        host,
        now=now,
        notifications=notifications,
        audits=audits,
        dispatches=dispatches,
        send=fail_once,
    )
    assert service.run()["failed"] == 1
    task = host.gateway.declared_v3_models["WorkspaceStorageGovernanceTask"].rows[0]
    assert task["state"] == "failed"
    task["available_at"] = now

    result = service.run()

    assert result["notified"] == 1
    assert attempts == [
        f"workspace-storage-limit:{task_id}",
        f"workspace-storage-limit:{task_id}",
    ]
    assert len(notifications) == 1
    assert len(dispatches) == 1


def test_storage_governance_resolves_task_after_usage_recovers() -> None:
    host = _host()
    now = datetime(2026, 7, 20, 1, tzinfo=timezone.utc)
    _workspace_id, _project_id, _task_id = _seed_over_limit(host, now=now)
    host.gateway.declared_v3_models["Workspace"].rows[0]["storage_status"] = (
        "within_limit"
    )
    service = _service(
        host,
        now=now,
        notifications=[],
        audits=[],
        dispatches=[],
    )

    assert service.run() == {
        "notified": 0,
        "stopping": 0,
        "resolved": 1,
        "failed": 0,
    }
    task = host.gateway.declared_v3_models["WorkspaceStorageGovernanceTask"].rows[0]
    assert task["state"] == "resolved"
    assert task["resolved_at"] == now
