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


def test_recovery_ready_only_after_fresh_under_target_usage() -> None:
    """恢复会话在新目标和原配额均满足后释放 writer，旧计量不能触发。"""
    host = _host()
    now = datetime(2026, 7, 20, 1, tzinfo=timezone.utc)
    workspace_id, _project_id, _task_id = _seed_over_limit(host, now=now)
    rows = host.gateway.declared_v3_models
    workspace = rows["Workspace"].rows[0]
    workspace.update(storage_recovery_mode=True, desired_disk_bytes=4000, storage_logical_bytes=3000,
                     storage_status="within_limit", storage_measured_at=now - timedelta(hours=1))
    rows["WorkspaceReservation"].rows[0].update(disk_bytes=5000, disk_inodes=100)
    dispatches = []
    service = _service(host, now=now, notifications=[], audits=[], dispatches=dispatches)
    assert service.run()["stopping"] == 0
    rows["Workspace"].rows[0]["storage_measured_at"] = now
    assert service.run()["stopping"] == 1
    assert service.run()["stopping"] == 0
    assert len(dispatches) == 1 and dispatches[0]["kind"] == "stop"
    assert rows["WorkspaceOperation"].rows[-1]["request_json"]["reason"] == "storage_recovery_ready"
    task = host.gateway.declared_v3_models["WorkspaceStorageGovernanceTask"].rows[0]
    assert task["state"] == "resolved"
    assert task["resolved_at"] == now


def test_zfs_recovery_requires_both_logical_and_referenced_usage_below_target() -> None:
    from backend.repositories import WorkspaceStorageGovernanceRepository

    host = _host()
    now = datetime(2026, 7, 20, 1, tzinfo=timezone.utc)
    workspace_id, _project_id, _task_id = _seed_over_limit(host, now=now)
    rows = host.gateway.declared_v3_models
    workspace = rows["Workspace"].rows[0]
    workspace.update(storage_recovery_mode=True, desired_disk_bytes=4000, storage_logical_bytes=3000,
                     storage_physical_bytes=4100, storage_status="within_limit", storage_measured_at=now)
    op_id = str(uuid4())
    rows["WorkspaceReservation"].rows[0].update(disk_bytes=5000, disk_inodes=100, operation_id=op_id)
    rows["WorkspaceOperation"].rows.append({"id": op_id, "workspace_id": workspace_id, "version": 1,
        "request_json": {"storage_recovery": True, "storage_quota_metric": "referenced_bytes",
                         "storage_backend_verified_at": int(now.timestamp())}})
    repository = WorkspaceStorageGovernanceRepository(host.context().data)
    assert repository.ready_recovery(now=now, limit=10) == ()
    workspace["storage_physical_bytes"] = 4000
    assert repository.ready_recovery(now=now, limit=10) == ()
    workspace["storage_physical_bytes"] = 3999
    assert repository.ready_recovery(now=now, limit=10) == ()  # sample predates backend proof
    rows["WorkspaceOperation"].rows[0]["request_json"]["storage_backend_verified_at"] -= 1
    assert len(repository.ready_recovery(now=now, limit=10)) == 1
    workspace["storage_logical_bytes"] = 4001
    assert repository.ready_recovery(now=now, limit=10) == ()


def test_recovery_restart_uses_owner_and_same_idempotency_key(monkeypatch) -> None:
    """仅系统恢复就绪停止会自动恢复；保留属主身份和幂等。"""
    import backend
    from backend.services import access, code_access
    from types import SimpleNamespace
    host = _host()
    wid, project_id, operation_id = (str(uuid4()) for _ in range(3))
    plugin = SimpleNamespace(ctx=host.context(), get_setting=lambda _name, default: default)
    seen = []

    class RestartAccess:
        def __init__(self, repository, **kwargs):
            self.role = kwargs["resolve_project_role"]
        def request_start(self, actor, **kwargs):
            assert self.role(actor, project_id) == "member"
            seen.append((actor, kwargs))

    monkeypatch.setattr(access, "WorkspaceAccessService", RestartAccess)
    monkeypatch.setattr(code_access, "require_code_access", lambda _plugin, project, owner: 3 if (project, owner) == (project_id, 7) else 0)
    monkeypatch.setattr(backend, "workspace_runtime_host", lambda _plugin: SimpleNamespace(resolve_runtime_placement=lambda _id: None))
    monkeypatch.setattr(backend, "_storage_accounting_service", lambda _plugin: None)
    workspace = {"id": wid, "project_id": project_id, "owner_user_id": 7, "state": "stopped", "version": 8}
    operation = {"id": operation_id, "state": "succeeded", "request_json": {"reason": "idle_timeout"}}
    backend._restart_storage_recovery(plugin, {"workspace": workspace, "operation": operation})
    assert not seen
    operation["request_json"]["reason"] = "storage_recovery_ready"
    backend._restart_storage_recovery(plugin, {"workspace": workspace, "operation": operation})
    backend._restart_storage_recovery(plugin, {"workspace": workspace, "operation": operation})
    assert len(seen) == 2
    assert seen[0] == seen[1]
    actor, request = seen[0]
    assert actor.user_id == 7 and not actor.is_superuser
    assert request["workspace_id"] == wid and request["project_id"] == project_id
    assert request["expected_version"] == 8 and request["idempotency_key"] == f"storage-recovery-restart:{operation_id}"
    assert request["require_recovery_restart"] is True
