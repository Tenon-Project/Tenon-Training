from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from test_v3_lifecycle import _create_payload, _host


pytestmark = pytest.mark.unit


def _service(host, reserve):
    from backend.repositories import WorkspaceStorageAccountingRepository
    from backend.services.storage_accounting import WorkspaceStorageAccountingService

    now = datetime(2026, 7, 20, 2, tzinfo=timezone.utc)
    return WorkspaceStorageAccountingService(
        WorkspaceStorageAccountingRepository(host.context().data),
        reserve=reserve,
        commit=lambda _actor, _payload: {},
        release=lambda _actor, _payload: {},
        publish=lambda _actor, _payload: {},
        summary=lambda _actor, _payload: {},
        clock=lambda: now,
    )


def test_storage_bridge_calls_registered_training_core_api_with_one_payload(
    monkeypatch,
) -> None:
    from backend.api import _helpers

    calls: list[tuple[object, ...]] = []

    class PluginService:
        def call_plugin_api(self, *args):
            calls.append(args)
            return {"ok": True}

    monkeypatch.setattr(_helpers, "plugin_service", lambda: PluginService())
    payload = {"workspace_id": str(uuid4()), "logical_bytes": 4096}

    result = _helpers._storage_api("training.storage.reserve")(
        {"user_id": 7},
        payload,
    )

    assert result == {"ok": True}
    assert calls == [
        ("training-core", "training.storage.reserve", payload),
    ]


def test_worker_storage_bridge_uses_project_bound_final_user_delegation(
    monkeypatch,
) -> None:
    import backend
    from backend import _storage_accounting_service

    host = _host()
    issues: list[dict[str, object]] = []
    calls: list[tuple[object, ...]] = []
    plain_calls: list[tuple[object, ...]] = []
    reservation_id = str(uuid4())
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(backend.time, "time", lambda: 1000)

    class PluginService:
        ctx = SimpleNamespace(data=host.context().data)

        def host_issue_invocation_delegation(self, **kwargs):
            issues.append(kwargs)
            return SimpleNamespace(reference=f"delegation-reference-{len(issues)}")

        def call_plugin_api_delegated(self, *args):
            calls.append(args)
            return {
                "reservation_id": reservation_id,
                "expires_at": (now + timedelta(minutes=5)).isoformat(),
                "state": "active",
                "replayed": len(calls) > 1,
            }

        def call_plugin_api(self, *args):
            plain_calls.append(args)
            return {"accepted": True}

    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceLifecycleService

    created = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        clock=lambda: now,
    ).create(_create_payload(now))
    project_id = created["workspace"]["project_id"]
    workspace_id = created["workspace"]["id"]
    accounting = _storage_accounting_service(PluginService())
    accounting.reserve(
        actor={"user_id": 7, "username": "user-7", "is_superuser": False},
        project_id=project_id,
        user_id=7,
        workspace_id=workspace_id,
        logical_bytes=4096,
        inodes=32,
        idempotency_key="worker-storage-contract",
    )

    assert issues == [{
        "caller_plugin_id": "training-workspace",
        "target_plugin_id": "training-core",
        "api_name": "training.storage.reserve",
        "final_user_id": 7,
        "project_ids": (project_id,),
        "purpose": f"workspace-storage:training.storage.reserve:{workspace_id}",
        "expires_at": 1300,
    }]
    assert len(calls) == 1
    assert calls[0][:4] == (
        "training-core",
        "training.storage.reserve",
        "delegation-reference-1",
        f"workspace-storage:training.storage.reserve:{workspace_id}",
    )
    assert len(calls[0]) == 5
    assert calls[0][4]["owner_plugin_id"] == "training-workspace"

    accounting.reserve(
        actor={"user_id": 7, "username": "user-7", "is_superuser": False},
        project_id=project_id,
        user_id=7,
        workspace_id=workspace_id,
        logical_bytes=4096,
        inodes=32,
        idempotency_key="worker-storage-contract",
    )
    assert len(issues) == 2
    assert calls[0][2] != calls[1][2]
    assert calls[0][4]["idempotency_key"] == calls[1][4]["idempotency_key"]

    accounting.reserve(
        actor={"user_id": 9, "username": "admin-9", "is_superuser": False},
        project_id=project_id,
        user_id=7,
        workspace_id=workspace_id,
        logical_bytes=4096,
        inodes=32,
        idempotency_key="worker-storage-admin-contract",
    )
    assert issues[2]["final_user_id"] == 9
    assert issues[2]["project_ids"] == (project_id,)
    assert calls[2][4]["delegated_by_user_id"] == 9

    assert accounting._publish(
        {"user_id": 7},
        {"workspace_id": workspace_id, "allocation_id": reservation_id},
    ) == {"accepted": True}
    assert plain_calls == [(
        "training-core",
        "training.storage.publish",
        {"workspace_id": workspace_id, "allocation_id": reservation_id},
    )]

    for invalid in (
        {"project_id": str(uuid4())},
        {"workspace_id": str(uuid4())},
        {"user_id": 8},
    ):
        with pytest.raises(PermissionError, match="facts do not match"):
            _storage_accounting_service(PluginService()).reserve(
                actor={"user_id": 7, "username": "user-7", "is_superuser": False},
                project_id=invalid.get("project_id", project_id),
                user_id=invalid.get("user_id", 7),
                workspace_id=invalid.get("workspace_id", workspace_id),
                logical_bytes=4096,
                inodes=32,
                idempotency_key="worker-storage-invalid-facts",
            )
    assert len(issues) == 3


def test_reservation_state_matches_training_core_active_contract() -> None:
    host = _host()
    project_id, workspace_id, reservation_id = (str(uuid4()) for _ in range(3))
    now = datetime(2026, 7, 20, 2, tzinfo=timezone.utc)
    seen: list[dict[str, object]] = []

    def reserve(_actor, payload):
        seen.append(dict(payload))
        return {
            "reservation_id": reservation_id,
            "expires_at": (now + timedelta(minutes=5)).isoformat(),
            "state": "active",
            "replayed": False,
        }

    service = _service(host, reserve)
    result = service.reserve(
        actor={"user_id": 7, "username": "user-7", "is_superuser": False},
        project_id=project_id,
        user_id=7,
        workspace_id=workspace_id,
        logical_bytes=4096,
        inodes=32,
        idempotency_key="storage-contract-active",
    )

    assert result.reservation_id == reservation_id
    assert seen[0]["owner_plugin_id"] == "training-workspace"
    assert seen[0]["resource_kind"] == "workspace_volume"


def test_storage_ledger_keys_are_bounded_and_stable_for_maximum_source_key() -> None:
    host = _host()
    now = datetime(2026, 7, 20, 2, tzinfo=timezone.utc)
    project_id, workspace_id, reservation_id, allocation_id = (
        str(uuid4()) for _ in range(4)
    )
    reserve_payloads: list[dict[str, object]] = []
    commit_payloads: list[dict[str, object]] = []

    def reserve(_actor, payload):
        reserve_payloads.append(dict(payload))
        return {
            "reservation_id": reservation_id,
            "expires_at": (now + timedelta(minutes=5)).isoformat(),
            "state": "active",
            "replayed": len(reserve_payloads) > 1,
        }

    def commit(_actor, payload):
        commit_payloads.append(dict(payload))
        return {
            "allocation_id": allocation_id,
            "state": "active",
            "replayed": len(commit_payloads) > 1,
        }

    from backend.repositories import WorkspaceStorageAccountingRepository
    from backend.services.storage_accounting import WorkspaceStorageAccountingService

    service = WorkspaceStorageAccountingService(
        WorkspaceStorageAccountingRepository(host.context().data),
        reserve=reserve,
        commit=commit,
        release=lambda _actor, _payload: {},
        publish=lambda _actor, _payload: {},
        summary=lambda _actor, _payload: {},
        clock=lambda: now,
    )
    actor = {"user_id": 7, "username": "user-7", "is_superuser": False}
    source_key = "x" * 128

    service.reserve(
        actor=actor,
        project_id=project_id,
        user_id=7,
        workspace_id=workspace_id,
        logical_bytes=4096,
        inodes=32,
        idempotency_key=source_key,
    )
    service.commit(
        actor=actor,
        project_id=project_id,
        user_id=7,
        workspace_id=workspace_id,
        reservation_id=reservation_id,
        logical_bytes=4096,
        inodes=32,
        idempotency_key=source_key,
    )
    service.reserve(
        actor=actor,
        project_id=project_id,
        user_id=7,
        workspace_id=workspace_id,
        logical_bytes=4096,
        inodes=32,
        idempotency_key=source_key,
    )

    assert len(reserve_payloads[0]["idempotency_key"]) <= 96
    assert len(commit_payloads[0]["idempotency_key"]) <= 96
    assert reserve_payloads[0]["idempotency_key"] == reserve_payloads[1]["idempotency_key"]
    assert reserve_payloads[0]["idempotency_key"] != commit_payloads[0]["idempotency_key"]


def test_legacy_reserved_state_is_rejected_instead_of_normalized() -> None:
    host = _host()
    now = datetime(2026, 7, 20, 2, tzinfo=timezone.utc)

    def reserve(_actor, _payload):
        return {
            "reservation_id": str(uuid4()),
            "expires_at": (now + timedelta(minutes=5)).isoformat(),
            "state": "reserved",
            "replayed": False,
        }

    service = _service(host, reserve)
    from backend.exceptions import WorkspaceProtocolError

    with pytest.raises(WorkspaceProtocolError, match="reservation response"):
        service.reserve(
            actor={"user_id": 7, "username": "user-7", "is_superuser": False},
            project_id=str(uuid4()),
            user_id=7,
            workspace_id=str(uuid4()),
            logical_bytes=4096,
            inodes=32,
            idempotency_key="storage-contract-old",
        )


def test_runtime_start_may_recheck_stale_within_limit_usage_but_not_over_limit():
    from dataclasses import replace

    from backend.exceptions import WorkspaceConflictError
    from backend.repositories import WorkspaceStorageAccountingRepository
    from backend.repositories.storage_accounting import (
        WorkspaceStorageAccountingRepository,
        WorkspaceStorageVolumeFacts,
    )
    from backend.services.storage_accounting import WorkspaceStorageAccountingService

    host = _host()
    now = datetime(2026, 7, 20, 2, tzinfo=timezone.utc)
    measured_at = now - timedelta(minutes=10)
    workspace_id, project_id, allocation_id = (str(uuid4()) for _ in range(3))
    facts = WorkspaceStorageVolumeFacts(
        workspace_id=workspace_id,
        project_id=project_id,
        owner_user_id=7,
        logical_bytes=4096,
        physical_bytes=8192,
        inodes=8,
        generation=3,
        measured_at=measured_at,
        status="within_limit",
        disk_bytes=1024**3,
        disk_inodes=4096,
        reservation_id=str(uuid4()),
        allocation_id=allocation_id,
    )
    scope = {
        "scope_key": "scope",
        "logical_bytes_limit": 2 * 1024**3,
        "reserved_logical_bytes": 0,
        "allocated_logical_bytes": 1024**3,
        "unallocated_logical_bytes": 1024**3,
        "used_logical_bytes": 4096,
        "remaining_logical_bytes": 2 * 1024**3 - 4096,
        "billable_logical_bytes": 4096,
        "reserved_inodes": 0,
        "allocated_inodes": 4096,
        "unallocated_inodes": 4096,
        "used_inodes": 8,
        "physical_bytes": 8192,
        "quota_state": "within_limit",
        "accounting_complete": True,
        "version": 1,
    }
    summary = {
        "consistency": "transactional",
        "freshness": {
            "state": "stale",
            "measured_at": measured_at.isoformat(),
            "age_seconds": 600,
            "max_age_seconds": 300,
        },
        "current_usage": {
            "workspace_id": workspace_id,
            "resource_kind": "workspace_volume",
            "allocation_id": allocation_id,
            "generation": 3,
            "logical_bytes": 4096,
            "physical_scope": "project",
            "physical_bytes": 8192,
            "inodes": 8,
            "accounting_complete": True,
            "measured_at": measured_at.isoformat(),
        },
        "user_scope": dict(scope),
        "project_scope": {**scope, "scope_key": project_id},
    }
    service = WorkspaceStorageAccountingService(
        WorkspaceStorageAccountingRepository(host.context().data),
        reserve=lambda *_args: {},
        commit=lambda *_args: {},
        release=lambda *_args: {},
        publish=lambda *_args: {},
        summary=lambda *_args: summary,
        clock=lambda: now,
    )
    actor = {"user_id": 7, "username": "user-7", "is_superuser": False}

    with pytest.raises(WorkspaceConflictError, match="stale"):
        service.assert_writable(facts, actor=actor)

    service.assert_writable(
        facts,
        actor=actor,
        allow_stale_volume_recheck=True,
    )

    summary["current_usage"]["physical_scope"] = "user"
    with pytest.raises(WorkspaceConflictError, match="differs"):
        service.assert_writable(
            facts,
            actor=actor,
            allow_stale_volume_recheck=True,
        )
    summary["current_usage"]["physical_scope"] = "project"

    with pytest.raises(WorkspaceConflictError, match="stale or over limit"):
        service.assert_writable(
            replace(facts, status="over_limit"),
            actor=actor,
            allow_stale_volume_recheck=True,
        )


def test_snapshot_writable_check_reloads_facts_after_cross_store_generation_race():
    from dataclasses import replace

    from backend.repositories.storage_accounting import (
        WorkspaceStorageAccountingRepository,
        WorkspaceStorageVolumeFacts,
    )
    from backend.services.storage_accounting import WorkspaceStorageAccountingService

    now = datetime(2026, 7, 20, 2, tzinfo=timezone.utc)
    workspace_id, project_id, allocation_id = (str(uuid4()) for _ in range(3))
    first = WorkspaceStorageVolumeFacts(
        workspace_id=workspace_id,
        project_id=project_id,
        owner_user_id=7,
        logical_bytes=4096,
        physical_bytes=8192,
        inodes=8,
        generation=3,
        measured_at=now,
        status="within_limit",
        disk_bytes=1024**3,
        disk_inodes=4096,
        reservation_id=str(uuid4()),
        allocation_id=allocation_id,
    )
    second = replace(first, generation=4, measured_at=now + timedelta(seconds=1))
    scope = {
        "scope_key": "scope",
        "logical_bytes_limit": 2 * 1024**3,
        "reserved_logical_bytes": 0,
        "allocated_logical_bytes": 1024**3,
        "unallocated_logical_bytes": 1024**3,
        "used_logical_bytes": 4096,
        "remaining_logical_bytes": 2 * 1024**3 - 4096,
        "billable_logical_bytes": 4096,
        "reserved_inodes": 0,
        "allocated_inodes": 4096,
        "unallocated_inodes": 4096,
        "used_inodes": 8,
        "physical_bytes": 8192,
        "quota_state": "within_limit",
        "accounting_complete": True,
        "version": 1,
    }
    summary = {
        "consistency": "transactional",
        "freshness": {
            "state": "fresh",
            "measured_at": second.measured_at.isoformat(),
            "age_seconds": 0,
            "max_age_seconds": 300,
        },
        "current_usage": {
            "workspace_id": workspace_id,
            "resource_kind": "workspace_volume",
            "allocation_id": allocation_id,
            "generation": 4,
            "logical_bytes": 4096,
            "physical_scope": "project",
            "physical_bytes": 8192,
            "inodes": 8,
            "accounting_complete": True,
            "measured_at": second.measured_at.isoformat(),
        },
        "user_scope": dict(scope),
        "project_scope": {**scope, "scope_key": project_id},
    }
    host = _host()
    service = WorkspaceStorageAccountingService(
        WorkspaceStorageAccountingRepository(host.context().data),
        reserve=lambda *_args: {},
        commit=lambda *_args: {},
        release=lambda *_args: {},
        publish=lambda *_args: {},
        summary=lambda *_args: summary,
        clock=lambda: now,
    )
    loaded = iter((second,))
    service.assert_writable(
        first,
        actor={"user_id": 7, "username": "user-7", "is_superuser": False},
        facts_loader=lambda: next(loaded),
    )


def test_project_admin_actor_is_explicitly_delegated_to_owner_quota() -> None:
    host = _host()
    now = datetime(2026, 7, 20, 2, tzinfo=timezone.utc)
    seen: list[dict[str, object]] = []

    def reserve(_actor, payload):
        seen.append(dict(payload))
        return {
            "reservation_id": str(uuid4()),
            "expires_at": (now + timedelta(minutes=5)).isoformat(),
            "state": "active",
            "replayed": False,
        }

    _service(host, reserve).reserve(
        actor={"user_id": 9, "username": "admin", "is_superuser": False},
        project_id=str(uuid4()),
        user_id=7,
        workspace_id=str(uuid4()),
        logical_bytes=8192,
        inodes=64,
        idempotency_key="storage-admin-resize",
    )

    assert seen[0]["user_id"] == 7
    assert seen[0]["delegated_by_user_id"] == 9
