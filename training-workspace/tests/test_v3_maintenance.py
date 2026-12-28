from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from test_v3_lifecycle import _host


pytestmark = pytest.mark.unit


def _service(host, **callbacks):
    from backend.repositories import (
        WorkspaceLifecycleRepository,
        WorkspaceMaintenanceRepository,
    )
    from backend.services.lifecycle import WorkspaceLifecycleService
    from backend.services.maintenance import WorkspaceMaintenanceService

    return WorkspaceMaintenanceService(
        WorkspaceMaintenanceRepository(host.context().data),
        lifecycle=WorkspaceLifecycleService(
            WorkspaceLifecycleRepository(host.context().data)
        ),
        **callbacks,
    )


def test_v3_maintenance_rejects_unbounded_or_invalid_policy() -> None:
    service = _service(_host())
    with pytest.raises(ValueError, match="timezone-aware"):
        service.run(now=datetime.now())
    with pytest.raises(ValueError, match="limit"):
        service.run(now=datetime.now(timezone.utc), limit=0)
    with pytest.raises(ValueError, match="dormant"):
        service.run(
            now=datetime.now(timezone.utc),
            dormant_after_seconds=30 * 86400,
            expire_after_seconds=7 * 86400,
        )
    with pytest.raises(ValueError, match="grace"):
        service.run(now=datetime.now(timezone.utc), idle_grace_seconds=0)


def test_v3_maintenance_normalizes_legacy_failed_workspace_intents() -> None:
    host = _host()
    now = datetime(2026, 7, 17, 16, tzinfo=timezone.utc)
    rows = host.gateway.declared_v3_models
    workspace_ids = {
        kind: str(uuid4()) for kind in ("create", "start", "stop", "resize")
    }
    for kind, workspace_id in workspace_ids.items():
        rows["Workspace"].rows.append({
            "id": workspace_id,
            "project_id": str(uuid4()),
            "owner_user_id": 7,
            "name": f"failed-{kind}",
            "state": "failed",
            "desired_state": "stopped",
            "runtime_pool_id": str(uuid4()),
            "runtime_template_version_id": str(uuid4()),
            "deleted_at": None,
            "idle_deadline": None,
            "max_run_deadline": None,
            "stopped_at": None,
            "version": 1,
        })
        rows["WorkspaceOperation"].rows.append({
            "id": str(uuid4()),
            "workspace_id": workspace_id,
            "actor_user_id": 7,
            "kind": kind,
            "state": "failed",
            "attempts": 1,
            "version": 1,
            "updated_at": now,
        })

    result = _service(host).run(now=now)

    workspaces = {row["name"]: row for row in rows["Workspace"].rows}
    assert result["failed_workspace_intents_normalized"] == 2
    assert workspaces["failed-create"]["desired_state"] == "deleted"
    assert workspaces["failed-start"]["desired_state"] == "running"
    assert workspaces["failed-stop"]["desired_state"] == "stopped"
    assert workspaces["failed-resize"]["desired_state"] == "stopped"


def test_v3_maintenance_defers_pending_stop_until_worker_has_risk_proof() -> None:
    host = _host()
    now = datetime(2026, 7, 17, 16, tzinfo=timezone.utc)
    workspace_id = str(uuid4())
    operation_id = str(uuid4())
    lease_id = str(uuid4())
    project_id = str(uuid4())
    pool_id = str(uuid4())
    rows = host.gateway.declared_v3_models
    rows["Workspace"].rows.append({
        "id": workspace_id,
        "project_id": project_id,
        "owner_user_id": 7,
        "name": "workspace",
        "state": "stopping",
        "desired_state": "stopped",
        "runtime_pool_id": pool_id,
        "version": 1,
        "deleted_at": None,
        "idle_deadline": None,
        "max_run_deadline": None,
        "stopped_at": None,
    })
    rows["WorkspaceOperation"].rows.append({
        "id": operation_id,
        "workspace_id": workspace_id,
        "actor_user_id": 7,
        "kind": "stop",
        "state": "running",
        "expected_workspace_version": 1,
        "result_json": {},
        "attempts": 1,
        "version": 1,
        "started_at": now - timedelta(minutes=1),
        "updated_at": now,
    })
    rows["WorkspaceReservation"].rows.append({
        "id": str(uuid4()),
        "workspace_id": workspace_id,
        "pool_id": pool_id,
        "operation_id": operation_id,
        "state": "reserved",
        "released_at": None,
        "version": 1,
    })
    rows["WorkspaceRuntimeBinding"].rows.append({
        "id": str(uuid4()),
        "workspace_id": workspace_id,
        "pool_id": pool_id,
        "lease_id": lease_id,
        "runtime_operation_id": operation_id,
        "runtime_state": "stopping",
        "sync_version": 1,
        "synced_at": now - timedelta(minutes=1),
    })
    for model, version in (
        ("WorkspaceCredentialGrant", 1),
        ("WorkspaceCapabilityGrant", 0),
    ):
        rows[model].rows.append({
            "id": str(uuid4()),
            "workspace_id": workspace_id,
            "project_id": project_id,
            "user_id": 7,
            "lease_id": lease_id,
            "revoked_at": None,
            "revoke_reason": "",
            "version": version,
        })

    result = _service(
        host,
        resolve_runtime_absence=lambda candidate_workspace_id: {
            "workspace_id": candidate_workspace_id,
            "absent": True,
        },
    ).run(now=now)

    assert result["runtime_bindings_reconciled"] == 0
    assert rows["Workspace"].rows[0]["state"] == "stopping"
    assert rows["WorkspaceOperation"].rows[0]["state"] == "running"
    assert rows["WorkspaceReservation"].rows[0]["state"] == "reserved"
    assert rows["WorkspaceRuntimeBinding"].rows[0]["runtime_state"] == "stopping"
    assert rows["WorkspaceRuntimeBinding"].rows[0]["lease_id"] == lease_id
    assert all(
        rows[model].rows[0]["revoked_at"] is None
        for model in ("WorkspaceCredentialGrant", "WorkspaceCapabilityGrant")
    )


def test_v3_recovery_cleanup_failure_is_retried_and_then_committed() -> None:
    host = _host()
    now = datetime(2026, 7, 17, 16, tzinfo=timezone.utc)
    workspace_id = str(uuid4())
    rows = host.gateway.declared_v3_models["WorkspaceRecoveryPoint"].rows
    for offset in (40, 39):
        rows.append({
            "id": str(uuid4()),
            "version": 1,
            "workspace_id": workspace_id,
            "source_template_id": str(uuid4()),
            "target_template_id": str(uuid4()),
            "volume_ref": f"volume-{offset}",
            "recovery_ref": f"recovery-{offset}",
            "state": "applied",
            "idempotency_key": f"recovery:{offset}",
            "cleanup_attempts": 0,
            "error_code": "",
            "error_message": "",
            "applied_at": now - timedelta(days=offset),
            "deleted_at": None,
            "created_at": now - timedelta(days=offset),
            "updated_at": now - timedelta(days=offset),
        })

    attempts = 0

    def delete_recovery_point(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("runtime unavailable")
        return {
            "workspace_id": request["workspace_id"],
            "volume_ref": request["volume_ref"],
            "recovery_ref": request["recovery_ref"],
            "deleted": True,
        }

    service = _service(host, delete_recovery_point=delete_recovery_point)
    first = service.run(
        now=now,
        recovery_retention_seconds=30 * 86400,
        recovery_keep_versions=1,
    )
    second = service.run(
        now=now + timedelta(minutes=1),
        recovery_retention_seconds=30 * 86400,
        recovery_keep_versions=1,
    )

    oldest = min(rows, key=lambda item: item["applied_at"])
    newest = max(rows, key=lambda item: item["applied_at"])
    assert first["recovery_cleanup_failed"] == 1
    assert first["recovery_points_deleted"] == 0
    assert second["recovery_cleanup_failed"] == 0
    assert second["recovery_points_deleted"] == 1
    assert oldest["state"] == "deleted"
    assert oldest["cleanup_attempts"] == 2
    assert oldest["deleted_at"] == now + timedelta(minutes=1)
    assert newest["state"] == "applied"
    assert newest["cleanup_attempts"] == 0


def test_expired_delete_recovers_lost_dispatch_and_skips_future_deadline():
    from backend.repositories import WorkspaceLifecycleRepository, WorkspaceMaintenanceRepository
    from backend.services.lifecycle import WorkspaceLifecycleService
    from backend.services.maintenance import WorkspaceMaintenanceService

    host = _host()
    now = datetime.now(timezone.utc)
    data = host.context().data
    rows = host.gateway.declared_v3_models["Workspace"].rows
    due, future = str(uuid4()), str(uuid4())
    for key, deadline in ((due, now - timedelta(days=1)), (future, now + timedelta(days=1))):
        rows.append({
            "id": key, "project_id": str(uuid4()), "owner_user_id": 7, "name": key,
            "state": "expired", "desired_state": "stopped", "version": 1,
            "stopped_at": now - timedelta(days=40), "expires_at": deadline,
            "runtime_pool_id": str(uuid4()), "runtime_template_version_id": str(uuid4()),
            "deleted_at": None,
        })
    tasks = []

    def unavailable(task):
        tasks.append(task)
        raise RuntimeError("dispatch unavailable")

    service = WorkspaceMaintenanceService(
        WorkspaceMaintenanceRepository(data),
        lifecycle=WorkspaceLifecycleService(WorkspaceLifecycleRepository(data), unavailable, clock=lambda: now),
        dispatch_operation=tasks.append,
    )
    with pytest.raises(RuntimeError, match="dispatch unavailable"):
        service.run(now=now)
    service.run(now=now + timedelta(minutes=2))
    assert len(tasks) == 2 and tasks[0] == tasks[1]
    assert tasks[0]["workspace_id"] == due and tasks[0]["kind"] == "delete"
    assert next(row for row in rows if row["id"] == future)["state"] == "expired"


def test_v3_maintenance_requests_overdue_stop_and_progresses_retention_states() -> None:
    from backend.repositories import WorkspaceLifecycleRepository, WorkspaceMaintenanceRepository
    from backend.services.lifecycle import WorkspaceLifecycleService
    from backend.services.maintenance import WorkspaceMaintenanceService

    host = _host()
    now = datetime(2026, 7, 17, 16, tzinfo=timezone.utc)
    project_id = str(uuid4())
    running_id, stopped_id = str(uuid4()), str(uuid4())
    rows = host.gateway.declared_v3_models["Workspace"].rows
    common = {
        "project_id": project_id, "owner_user_id": 7, "desired_state": "stopped",
        "runtime_pool_id": str(uuid4()), "runtime_template_version_id": str(uuid4()),
        "deleted_at": None, "idle_deadline": None, "version": 1,
    }
    rows.extend([
        {
            **common, "id": running_id, "name": "running", "state": "running",
            "desired_state": "running", "max_run_deadline": now - timedelta(seconds=1),
            "stopped_at": None,
        },
        {
            **common, "id": stopped_id, "name": "stopped", "state": "stopped",
            "max_run_deadline": None,
            "stopped_at": now - timedelta(days=40),
        },
    ])
    dispatched: list[dict[str, object]] = []
    lifecycle = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        dispatched.append,
        clock=lambda: now + timedelta(minutes=1),
    )
    service = WorkspaceMaintenanceService(
        WorkspaceMaintenanceRepository(host.context().data),
        lifecycle=lifecycle,
    )

    first = service.run(now=now)
    second = service.run(now=now + timedelta(minutes=1))

    assert first["stop_requested"] == 1
    assert first["dormant_marked"] == 1
    assert second["expired_marked"] == 1
    assert next(row for row in rows if row["id"] == running_id)["state"] == "stopping"
    assert next(row for row in rows if row["id"] == stopped_id)["state"] == "deleting"
    assert dispatched[1]["kind"] == "delete"
    assert dispatched[1]["workspace_id"] == stopped_id
    service.run(now=now + timedelta(minutes=2))
    assert len([task for task in dispatched if task["kind"] == "delete"]) == 1
    assert dispatched[0]["kind"] == "stop"
    operation = host.gateway.declared_v3_models["WorkspaceOperation"].rows[0]
    assert operation["actor_user_id"] == 0
    assert operation["request_json"] == {"workspace_version": 1, "reason": "max_runtime"}


def test_v3_maintenance_parses_serialized_datetime_fields() -> None:
    from backend.repositories.maintenance import _datetime

    now = datetime(2026, 7, 17, 16, tzinfo=timezone.utc)

    assert _datetime(now.isoformat(), "max_run_deadline") == now
    assert _datetime(now.isoformat(), "stopped_at") == now
    assert _datetime(now.isoformat(), "applied_at") == now


def test_v3_maintenance_marks_idle_before_future_max_runtime() -> None:
    host = _host()
    now = datetime(2026, 7, 17, 16, tzinfo=timezone.utc)
    workspace_id = str(uuid4())
    host.gateway.declared_v3_models["Workspace"].rows.append({
        "id": workspace_id,
        "project_id": str(uuid4()),
        "owner_user_id": 7,
        "name": "idle-candidate",
        "state": "running",
        "desired_state": "running",
        "runtime_pool_id": str(uuid4()),
        "runtime_template_version_id": str(uuid4()),
        "deleted_at": None,
        "idle_deadline": now - timedelta(seconds=1),
        "max_run_deadline": now + timedelta(hours=1),
        "stopped_at": None,
        "version": 1,
    })

    result = _service(host).run(now=now)

    assert result["idle_marked"] == 1
    row = host.gateway.declared_v3_models["Workspace"].rows[0]
    assert row["state"] == "idle"


def test_v3_maintenance_dispatches_imminent_stop_notice_once() -> None:
    """120 秒窗口内派发一次预警并持久化去重时间戳。"""
    host = _host()
    now = datetime(2026, 7, 17, 16, tzinfo=timezone.utc)
    project_id = str(uuid4())
    due_id = str(uuid4())
    outside_id = str(uuid4())
    duplicate_id = str(uuid4())
    rows = host.gateway.declared_v3_models["Workspace"].rows
    common = {
        "project_id": project_id,
        "owner_user_id": 7,
        "state": "running",
        "desired_state": "running",
        "runtime_pool_id": str(uuid4()),
        "runtime_template_version_id": str(uuid4()),
        "deleted_at": None,
        "idle_deadline": None,
        "stopped_at": None,
        "version": 1,
    }
    rows.extend([
        {
            **common,
            "id": due_id,
            "name": "due",
            "max_run_deadline": now + timedelta(seconds=100),
            "stop_notice_sent_at": None,
        },
        {
            **common,
            "id": outside_id,
            "name": "outside",
            "max_run_deadline": now + timedelta(seconds=500),
            "stop_notice_sent_at": None,
        },
        {
            **common,
            "id": duplicate_id,
            "name": "duplicate",
            "max_run_deadline": now + timedelta(seconds=90),
            "stop_notice_sent_at": now - timedelta(seconds=10),
        },
    ])
    dispatched: list[dict[str, object]] = []
    service = _service(host, dispatch_stop_notice=dispatched.append)

    first = service.run(now=now)
    second = service.run(now=now + timedelta(seconds=1))

    assert first["stop_notices_sent"] == 1
    assert second["stop_notices_sent"] == 0
    assert len(dispatched) == 1
    assert dispatched[0] == {
        "workspace_id": due_id,
        "project_id": project_id,
        "expected_version": 1,
        "reason": "max_runtime",
        "countdown_seconds": 120,
        "idempotency_key": f"workspace-stop-notice:{due_id}:1",
        "request_id": dispatched[0]["request_id"],
    }
    due = next(row for row in rows if row["id"] == due_id)
    outside = next(row for row in rows if row["id"] == outside_id)
    assert due["stop_notice_sent_at"] == now
    assert outside["stop_notice_sent_at"] is None


def test_v3_maintenance_retries_stop_notice_after_enqueue_failure() -> None:
    """入队失败不写去重戳，下一轮 maintenance 仍可重试。"""
    host = _host()
    now = datetime(2026, 7, 17, 16, tzinfo=timezone.utc)
    workspace_id = str(uuid4())
    row = {
        "id": workspace_id,
        "project_id": str(uuid4()),
        "owner_user_id": 7,
        "name": "retry-notice",
        "state": "idle",
        "desired_state": "running",
        "runtime_pool_id": str(uuid4()),
        "runtime_template_version_id": str(uuid4()),
        "deleted_at": None,
        "idle_deadline": now + timedelta(seconds=120),
        "max_run_deadline": None,
        "stop_notice_sent_at": None,
        "stopped_at": None,
        "version": 1,
    }
    host.gateway.declared_v3_models["Workspace"].rows.append(row)
    attempts = 0

    def dispatch(payload: dict[str, object]) -> None:
        """首次模拟队列不可用，第二次接受任务。"""
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("worker queue unavailable")

    service = _service(host, dispatch_stop_notice=dispatch)

    first = service.run(now=now)
    assert first["stop_notices_sent"] == 0
    assert row["stop_notice_sent_at"] is None

    second = service.run(now=now + timedelta(seconds=1))
    assert second["stop_notices_sent"] == 1
    assert attempts == 2
    assert row["stop_notice_sent_at"] == now + timedelta(seconds=1)


@pytest.mark.parametrize("scenario", ["normal", "changed", "unavailable"])
def test_v3_maintenance_retries_bounded_operations_and_only_stopped_image_migration(
    monkeypatch, scenario,
) -> None:
    host = _host()
    now = datetime(2026, 7, 17, 16, tzinfo=timezone.utc)
    project_id = str(uuid4())
    runtime_workspace_id, training_workspace_id = str(uuid4()), str(uuid4())
    rows = host.gateway.declared_v3_models
    base = {
        "project_id": project_id, "owner_user_id": 7, "desired_state": "stopped",
        "runtime_pool_id": str(uuid4()), "runtime_template_version_id": str(uuid4()),
        "deleted_at": None, "idle_deadline": None, "max_run_deadline": None,
        "stopped_at": now, "version": 2,
    }
    rows["Workspace"].rows.extend([
        {**base, "id": runtime_workspace_id, "name": "runtime", "state": "stopping"},
        {**base, "id": training_workspace_id, "name": "training", "state": "stopped"},
    ])
    runtime_operation_id, training_operation_id = str(uuid4()), str(uuid4())
    rows["WorkspaceOperation"].rows.extend([
        {
            "id": runtime_operation_id, "workspace_id": runtime_workspace_id,
            "actor_user_id": 7, "kind": "stop", "state": "pending",
            "expected_workspace_version": 1, "attempts": 0, "version": 1,
            "updated_at": now - timedelta(minutes=1),
        },
        {
            "id": training_operation_id, "workspace_id": training_workspace_id,
            "actor_user_id": 7, "kind": "submit_training", "state": "running",
            "expected_workspace_version": 2, "attempts": 2, "version": 1,
            "updated_at": now - timedelta(minutes=1),
            "request_json": {
                "project_id": project_id,
                "repository_id": str(uuid4()),
                "commit_sha": "a" * 40,
                "snapshot_id": "",
                "options": {
                    "experiment_id": "",
                    "name": "training",
                    "priority": 0,
                    "config": {
                        "env_preset_version_id": (
                            "5c8e7f4a-2d2b-4b6f-9a1c-1a2b3c4d5e6f"
                        )
                    },
                },
            },
        },
    ])
    rows["WorkspaceImageBinding"].rows.append({
        "id": str(uuid4()), "workspace_id": training_workspace_id,
        "current_template_id": str(uuid4()), "target_template_id": str(uuid4()),
        "state": "migration_required", "version": 4, "updated_at": now,
    })
    runtime_tasks: list[dict[str, object]] = []
    training_tasks: list[dict[str, object]] = []
    image_tasks: list[dict[str, object]] = []

    if scenario == "changed":
        from backend.repositories import maintenance

        original = maintenance._bounded_list

        def concurrent_update(*args, **kwargs):
            page = original(*args, **kwargs)
            for item in page:
                for row in rows["WorkspaceOperation"].rows:
                    if str(item.key.id) == row["id"]:
                        row["version"] += 1
                        row["updated_at"] = now
            return page

        monkeypatch.setattr(maintenance, "_bounded_list", concurrent_update)

    def enqueue(task):
        if scenario == "unavailable":
            raise RuntimeError("queue unavailable")
        runtime_tasks.append(task)

    service = _service(
        host,
        dispatch_operation=enqueue,
        dispatch_training_submission=training_tasks.append,
        dispatch_image_migration=image_tasks.append,
    )
    if scenario == "unavailable":
        with pytest.raises(RuntimeError, match="queue unavailable"):
            service.run(now=now)
        assert len(training_tasks) == len(image_tasks) == 1
        return
    result = service.run(now=now)
    if scenario == "changed":
        assert not runtime_tasks and not training_tasks
        assert rows["WorkspaceOperation"].rows[0]["attempts"] == 0
        return

    assert result["runtime_operations_retried"] == 1
    assert result["image_migrations_enqueued"] == 1
    assert runtime_tasks == [{
        "operation_id": runtime_operation_id, "workspace_id": runtime_workspace_id,
        "kind": "stop", "workspace_version": 2,
    }]
    assert training_tasks == [{
        "operation_id": training_operation_id,
        "workspace_id": training_workspace_id,
        "attempt": 2,
    }]
    assert image_tasks == [{"workspace_id": training_workspace_id, "binding_version": 4}]
    assert rows["WorkspaceOperation"].rows[0]["attempts"] == 1


def test_v3_maintenance_fails_invalid_training_config_without_redispatch() -> None:
    host = _host()
    now = datetime(2026, 7, 17, 16, tzinfo=timezone.utc)
    project_id = str(uuid4())
    workspace_id, operation_id = str(uuid4()), str(uuid4())
    rows = host.gateway.declared_v3_models
    rows["Workspace"].rows.append({
        "id": workspace_id, "project_id": project_id, "owner_user_id": 7,
        "name": "training", "state": "stopped", "desired_state": "stopped",
        "runtime_pool_id": str(uuid4()), "runtime_template_version_id": str(uuid4()),
        "deleted_at": None, "idle_deadline": None, "max_run_deadline": None,
        "stopped_at": now, "version": 2,
    })
    rows["WorkspaceOperation"].rows.append({
        "id": operation_id, "workspace_id": workspace_id,
        "actor_user_id": 7, "kind": "submit_training", "state": "pending",
        "expected_workspace_version": 1, "attempts": 0, "version": 1,
        "updated_at": now - timedelta(minutes=1),
        "request_json": {
            "project_id": project_id, "repository_id": str(uuid4()),
            "commit_sha": "a" * 40, "snapshot_id": "",
            "options": {"experiment_id": "", "name": "training", "priority": 0, "config": {}},
        },
    })
    training_tasks: list[dict[str, object]] = []

    result = _service(
        host,
        dispatch_training_submission=training_tasks.append,
    ).run(now=now)

    assert training_tasks == []
    operation = rows["WorkspaceOperation"].rows[0]
    assert operation["state"] == "failed"
    assert operation["error_code"] == "training_config_invalid"
    assert operation["completed_at"] == now


def test_v3_maintenance_inactive_start_lease_keeps_workspace_failed() -> None:
    host = _host()
    now = datetime(2026, 7, 17, 16, tzinfo=timezone.utc)
    workspace_id, operation_id, lease_id = str(uuid4()), str(uuid4()), str(uuid4())
    rows = host.gateway.declared_v3_models
    rows["Workspace"].rows.append({
        "id": workspace_id, "project_id": str(uuid4()), "owner_user_id": 7,
        "name": "failed-start", "state": "starting", "desired_state": "running",
        "runtime_pool_id": str(uuid4()), "runtime_template_version_id": str(uuid4()),
        "deleted_at": None, "idle_deadline": None, "max_run_deadline": None,
        "stopped_at": None, "version": 4,
    })
    rows["WorkspaceOperation"].rows.append({
        "id": operation_id, "workspace_id": workspace_id, "actor_user_id": 7,
        "kind": "start", "state": "running", "attempts": 1, "version": 1,
        "started_at": now - timedelta(minutes=1), "updated_at": now,
    })
    rows["WorkspaceRuntimeBinding"].rows.append({
        "id": str(uuid4()), "workspace_id": workspace_id, "pool_id": str(uuid4()),
        "lease_id": lease_id, "runtime_operation_id": operation_id,
        "runtime_state": "active", "sync_version": 1, "synced_at": now,
    })

    result = _service(
        host,
        resolve_runtime_absence=lambda candidate: {
            "workspace_id": candidate, "absent": True,
        },
    ).run(now=now)

    assert result["runtime_bindings_reconciled"] == 1
    assert rows["Workspace"].rows[0]["state"] == "failed"
    assert rows["Workspace"].rows[0]["desired_state"] == "stopped"
    assert rows["WorkspaceOperation"].rows[0]["state"] == "failed"
    assert rows["WorkspaceOperation"].rows[0]["error_code"] == "runtime_lease_expired"


def test_v3_maintenance_converges_failed_workspace_to_stopped_when_runtime_absent() -> None:
    """stop 请求失败（操作终态 failed）且运行时确认缺席时，维护轮次收敛到 stopped。"""
    host = _host()
    now = datetime(2026, 7, 17, 16, tzinfo=timezone.utc)
    workspace_id, lease_id = str(uuid4()), str(uuid4())
    operation_id = str(uuid4())
    rows = host.gateway.declared_v3_models
    rows["Workspace"].rows.append({
        "id": workspace_id, "project_id": str(uuid4()), "owner_user_id": 7,
        "name": "failed-stop", "state": "failed", "desired_state": "stopped",
        "runtime_pool_id": str(uuid4()), "runtime_template_version_id": str(uuid4()),
        "deleted_at": None, "idle_deadline": None, "max_run_deadline": None,
        "stopped_at": None, "version": 4,
    })
    rows["WorkspaceOperation"].rows.append({
        "id": operation_id, "workspace_id": workspace_id, "actor_user_id": 7,
        "kind": "stop", "state": "failed", "attempts": 2, "version": 1,
        "error_code": "workspace_worker_retry_exhausted",
        "started_at": now - timedelta(minutes=2), "updated_at": now - timedelta(minutes=1),
    })
    rows["WorkspaceRuntimeBinding"].rows.append({
        "id": str(uuid4()), "workspace_id": workspace_id, "pool_id": str(uuid4()),
        "lease_id": lease_id, "runtime_operation_id": operation_id,
        "runtime_state": "active", "sync_version": 1, "synced_at": now,
    })
    rows["WorkspaceCredentialGrant"].rows.append({
        "id": str(uuid4()), "workspace_id": workspace_id,
        "project_id": str(uuid4()), "user_id": 7, "lease_id": lease_id,
        "revoked_at": None, "revoke_reason": "", "version": 1,
    })

    result = _service(
        host,
        resolve_runtime_absence=lambda candidate: {
            "workspace_id": candidate, "absent": True,
        },
    ).run(now=now)

    workspace = rows["Workspace"].rows[0]
    assert result["runtime_bindings_reconciled"] == 1
    assert workspace["state"] == "stopped"
    assert workspace["desired_state"] == "stopped"
    assert workspace["stopped_at"] == now
    assert workspace["idle_deadline"] is None
    assert workspace["max_run_deadline"] is None
    binding = rows["WorkspaceRuntimeBinding"].rows[0]
    assert binding["runtime_state"] == "released"
    assert binding["lease_id"] is None
    grant = rows["WorkspaceCredentialGrant"].rows[0]
    assert grant["revoked_at"] == now
    assert grant["revoke_reason"] == "runtime_lease_expired"


def test_v3_maintenance_failed_workspace_with_running_intent_stays_failed() -> None:
    """start 失败后意图仍为 running：运行时缺席只释放绑定，保持 failed 等待显式重试。"""
    host = _host()
    now = datetime(2026, 7, 17, 16, tzinfo=timezone.utc)
    workspace_id, lease_id = str(uuid4()), str(uuid4())
    operation_id = str(uuid4())
    rows = host.gateway.declared_v3_models
    rows["Workspace"].rows.append({
        "id": workspace_id, "project_id": str(uuid4()), "owner_user_id": 7,
        "name": "failed-start", "state": "failed", "desired_state": "running",
        "runtime_pool_id": str(uuid4()), "runtime_template_version_id": str(uuid4()),
        "deleted_at": None, "idle_deadline": None, "max_run_deadline": None,
        "stopped_at": None, "version": 4,
    })
    rows["WorkspaceOperation"].rows.append({
        "id": operation_id, "workspace_id": workspace_id, "actor_user_id": 7,
        "kind": "start", "state": "failed", "attempts": 1, "version": 1,
        "error_code": "workspace_worker_retry_exhausted",
        "updated_at": now - timedelta(minutes=1),
    })
    rows["WorkspaceRuntimeBinding"].rows.append({
        "id": str(uuid4()), "workspace_id": workspace_id, "pool_id": str(uuid4()),
        "lease_id": lease_id, "runtime_operation_id": operation_id,
        "runtime_state": "acquiring", "sync_version": 1, "synced_at": now,
    })

    result = _service(
        host,
        resolve_runtime_absence=lambda candidate: {
            "workspace_id": candidate, "absent": True,
        },
    ).run(now=now)

    assert result["runtime_bindings_reconciled"] == 1
    assert rows["Workspace"].rows[0]["state"] == "failed"
    assert rows["Workspace"].rows[0]["stopped_at"] is None
    assert rows["WorkspaceRuntimeBinding"].rows[0]["runtime_state"] == "released"
    assert rows["WorkspaceRuntimeBinding"].rows[0]["lease_id"] is None


def test_v3_maintenance_dispatches_completed_workspace_deploy_key_migration() -> None:
    host = _host()
    now = datetime(2026, 7, 17, 16, tzinfo=timezone.utc)
    workspace_id, operation_id = str(uuid4()), str(uuid4())
    rows = host.gateway.declared_v3_models
    rows["Workspace"].rows.append({
        "id": workspace_id,
        "project_id": str(uuid4()),
        "owner_user_id": 7,
        "name": "legacy-workspace",
        "state": "stopped",
        "desired_state": "stopped",
        "deleted_at": None,
        "version": 9,
    })
    rows["WorkspaceOperation"].rows.append({
        "id": operation_id,
        "workspace_id": workspace_id,
        "kind": "create",
        "state": "succeeded",
        "version": 1,
    })
    rows["WorkspaceGitBinding"].rows.append({
        "id": str(uuid4()),
        "workspace_id": workspace_id,
        "deploy_key_state": "pending",
        "ssh_clone_url": "",
        "repository_version": 3,
    })
    dispatched: list[dict[str, object]] = []

    result = _service(
        host,
        dispatch_deploy_key_migration=dispatched.append,
    ).run(now=now)

    assert result["deploy_key_migrations_enqueued"] == 1
    assert dispatched == [{
        "operation_id": operation_id,
        "workspace_id": workspace_id,
        "kind": "create",
        "workspace_version": 9,
        "binding_version": 3,
    }]

    from backend.repositories import WorkspaceMaintenanceRepository

    repository = WorkspaceMaintenanceRepository(host.context().data)
    assert repository.bump_deploy_key_migration_version(
        workspace_id=workspace_id,
        expected_version=3,
    )
    assert rows["WorkspaceGitBinding"].rows[0]["repository_version"] == 4
