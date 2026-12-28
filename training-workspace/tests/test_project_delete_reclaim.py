from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.plugin_sdk.data import CreateRecord, DataClient, RecordKey, UpdateRecord
from test_v3_lifecycle import _create_payload
from test_v3_lifecycle_real_host import _Gateway


pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


class Core:
    def __init__(self, data):
        self.ctx = SimpleNamespace(data=data)
        self.approved = None
        self.role = "admin"

    def call_plugin_api(self, plugin, api, *args):
        assert plugin == "training-core"
        if api == "training.project.access":
            return {"project_id": args[1], "role": self.role}
        assert api == "training.project_delete.verify_workspace_scope"
        request = args[0]
        if request != self.approved:
            return {"approved": False}
        return {key: request[key] for key in ("project_id", "approval_id", "actor_user_id")} | {"approved": True}


def _fixture(monkeypatch, project_id=None):
    from backend.services import project_delete as service
    from backend.services.lifecycle import WorkspaceLifecycleService
    from backend.repositories import WorkspaceLifecycleRepository
    data = DataClient(_Gateway())
    lifecycle = WorkspaceLifecycleService(WorkspaceLifecycleRepository(data))
    plugin = Core(data)
    from backend.api import _helpers
    monkeypatch.setattr(_helpers, "plugin_service", lambda: plugin)
    project_id = project_id or str(uuid4())
    monkeypatch.setattr(service, "get_caller_plugin_id", lambda: "training-core")
    monkeypatch.setattr(service, "get_actor_user_id", lambda default=None: 8)
    monkeypatch.setattr(service, "get_invocation_project_ids", lambda: (project_id,))
    return service, data, lifecycle, plugin, project_id


def _create(lifecycle, project_id):
    payload = _create_payload(datetime.now(timezone.utc))
    payload.update(project_id=project_id, name=f"workspace-{uuid4()}", idempotency_key=f"create:{uuid4()}")
    created = lifecycle.create(payload)
    return lifecycle.complete_create(operation_id=created["operation"]["id"], workspace_id=created["workspace"]["id"],
                                    expected_version=created["workspace"]["version"], result={"provisioned": True})["workspace"]


def _absent(workspace_id):
    return {"workspace_id": workspace_id, "absent": True}


def _approved(service, plugin, project_id):
    inspection = service.inspect_project({"project_id": project_id}, plugin=plugin, resolve_absence=_absent)
    request = inspection | {"approval_id": str(uuid4()), "actor_user_id": 8}
    plugin.approved = request
    return request


def test_project_delete_claim_and_real_lifecycle_are_idempotent_and_wait_for_accounting(monkeypatch, workspace_database):
    service, data, lifecycle, plugin, project = _fixture(monkeypatch)
    first = _create(lifecycle, project)
    second = _create(lifecycle, project)
    other = _create(lifecycle, str(uuid4()))
    reservation_id = str(uuid4())
    # Persist a realistic committed allocation, which the standard lifecycle must release through its outbox.
    workspace_database["WorkspaceReservation"].objects.filter(workspace_id=first["id"]).update(
        storage_reservation_id=reservation_id, storage_allocation_id=str(uuid4())
    )
    request = _approved(service, plugin, project)
    tasks = []
    initial_progress = service.reclaim_project(request, plugin=plugin, resolve_absence=_absent, dispatch=tasks.append)
    assert initial_progress["state"] == "pending"
    assert initial_progress["completed_workspace_ids"] == []
    assert {item["phase"] for item in initial_progress["workspace_progress"]} == {"queued"}
    assert len(tasks) == 2
    assert len({item["operation_id"] for item in tasks}) == 2
    assert workspace_database["Workspace"].objects.get(pk=other["id"]).state == "stopped"
    assert service.reclaim_project(request, plugin=plugin, resolve_absence=_absent, dispatch=lambda _task: None)["state"] == "pending"

    # Exercise the standard durable operation and its actual database receipt. Host native receipt is simulated.
    for task in tasks:
        workspace, operation = data.repository("Workspace").get(key=RecordKey(task["workspace_id"])), data.repository("WorkspaceOperation").get(key=RecordKey(task["operation_id"]))
        assert operation.fields["actor_user_id"] == 8
        assert workspace.fields["owner_user_id"] == 7
        service.verify_delete_operation(dict(workspace.fields) | {"id": task["workspace_id"]},
                                        dict(operation.fields) | {"id": task["operation_id"]})
        lifecycle.begin_operation(operation_id=task["operation_id"], workspace_id=task["workspace_id"], expected_version=task["workspace_version"])
        lifecycle.complete_delete(operation_id=task["operation_id"], workspace_id=task["workspace_id"],
                                  expected_version=task["workspace_version"], result={"volume_deleted": True})

    assert workspace_database["Workspace"].objects.filter(project_id=project, state="deleted").count() == 2
    release = workspace_database["WorkspaceStorageAccountingOutbox"].objects.get(workspace_id=first["id"], event_kind="reservation_release")
    assert release.state == "pending"
    partial_progress = service.reclaim_project(request, plugin=plugin, resolve_absence=_absent, dispatch=lambda _: pytest.fail("redispatched"))
    assert partial_progress["state"] == "pending"
    assert partial_progress["completed_workspace_ids"] == [second["id"]]
    assert {item["id"]:item["phase"] for item in partial_progress["workspace_progress"]} == {first["id"]:"ledger",second["id"]:"completed"}
    # Deliver the exact existing outbox via the normal service/repository, with a simulated Core receipt.
    from backend.services.storage_accounting import WorkspaceStorageAccountingService, WorkspaceStorageAccountingOutboxService
    from backend.repositories.storage_accounting import WorkspaceStorageAccountingRepository
    repo = WorkspaceStorageAccountingRepository(data)
    ordered = []
    from backend.services import terminal_storage
    monkeypatch.setattr(terminal_storage, "get_caller_plugin_id", lambda: "training-core")
    def publish(actor, payload):
        ordered.append("terminal-zero")
        proof = {key: payload[key] for key in ("workspace_id", "project_id", "user_id", "allocation_id", "generation", "measured_at")} | payload["deletion_receipt"]
        assert terminal_storage.verify_receipt(proof, plugin=plugin)["confirmed"] is True
        from backend.exceptions import WorkspaceForbidden
        # Prove the real persisted receipt cannot be borrowed or fabricated.
        for key in ("workspace_id", "project_id", "operation_id", "reservation_id", "allocation_id"):
            with pytest.raises(WorkspaceForbidden):
                terminal_storage.verify_receipt(proof | {key: str(uuid4())}, plugin=plugin)
        for key, invalid in (("user_id", proof["user_id"] + 1),
                             ("generation", proof["generation"] + 1),
                             ("volume_ref", f"workspace-volume://{uuid4()}"),
                             ("measured_at", "2001-01-01T00:00:00+00:00")):
            with pytest.raises(WorkspaceForbidden):
                terminal_storage.verify_receipt(proof | {key: invalid}, plugin=plugin)
        with monkeypatch.context() as untrusted:
            untrusted.setattr(terminal_storage, "get_caller_plugin_id", lambda: "other-plugin")
            with pytest.raises(WorkspaceForbidden):
                terminal_storage.verify_receipt(proof, plugin=plugin)
        return {"accepted": True, "stale": False, "generation": payload["generation"], "quota_state": "within_limit", "replayed": False}
    def release_allocation(actor, payload):
        ordered.append("release")
        return {"reservation_id": payload["reservation_id"], "allocation_id": str(uuid4()),
            "released_at": datetime.now(timezone.utc).isoformat(), "state": "released", "replayed": False}
    accounting = WorkspaceStorageAccountingService(repo, reserve=lambda *args: {}, commit=lambda *args: {},
        release=release_allocation, publish=publish, summary=lambda *args: {})
    result = WorkspaceStorageAccountingOutboxService(repo, accounting).run(maximum=10)
    assert result["delivered"] == 2
    assert ordered == ["terminal-zero", "release"]
    final_progress = service.reclaim_project(request, plugin=plugin, resolve_absence=_absent, dispatch=lambda _: pytest.fail("redispatched"))
    assert final_progress["state"] == "complete"
    assert set(final_progress["completed_workspace_ids"]) == {first["id"], second["id"]}
    assert workspace_database["Workspace"].objects.get(pk=other["id"]).state == "stopped"


def test_scope_change_rolls_back_batch_before_dispatch(monkeypatch, workspace_database):
    service, data, lifecycle, plugin, project = _fixture(monkeypatch)
    first = _create(lifecycle, project)
    second = _create(lifecycle, project)
    request = _approved(service, plugin, project)
    changed = request["workspaces"][-1]
    row = data.repository("Workspace").get(key=RecordKey(changed["id"]))
    data.repository("Workspace").update(row.key, UpdateRecord({"name": "changed after approval"}), expected_version=row.version)
    result = service.reclaim_project(request, plugin=plugin, resolve_absence=_absent, dispatch=lambda _: pytest.fail("partial dispatch"))
    assert result["state"] == "blocked"
    assert workspace_database["Workspace"].objects.filter(project_id=project, state="stopped").count() == 2
    assert workspace_database["WorkspaceOperation"].objects.filter(kind="delete").count() == 0


def test_unapproved_and_cross_project_are_denied_before_mutation(monkeypatch, workspace_database):
    from backend.exceptions import WorkspaceForbidden
    service, data, lifecycle, plugin, project = _fixture(monkeypatch)
    _create(lifecycle, project)
    request = _approved(service, plugin, project)
    plugin.approved = None
    with pytest.raises(WorkspaceForbidden):
        service.reclaim_project(request, plugin=plugin, resolve_absence=_absent, dispatch=lambda _: pytest.fail("unapproved"))
    plugin.approved = request
    monkeypatch.setattr(service, "get_caller_plugin_id", lambda: "other-plugin")
    with pytest.raises(WorkspaceForbidden):
        service.reclaim_project(request, plugin=plugin, resolve_absence=_absent, dispatch=lambda _: pytest.fail("untrusted"))
    monkeypatch.setattr(service, "get_caller_plugin_id", lambda: "training-core")
    with monkeypatch.context() as wrong_actor:
        wrong_actor.setattr(service, "get_actor_user_id", lambda default=None: 999)
        with pytest.raises(WorkspaceForbidden):
            service.reclaim_project(request, plugin=plugin, resolve_absence=_absent,
                                    dispatch=lambda _: pytest.fail("wrong approved requester"))
    monkeypatch.setattr(service, "get_invocation_project_ids", lambda: (str(uuid4()),))
    with pytest.raises(WorkspaceForbidden):
        service.reclaim_project(request, plugin=plugin, resolve_absence=_absent, dispatch=lambda _: pytest.fail("cross-project"))
    assert workspace_database["WorkspaceOperation"].objects.filter(kind="delete").count() == 0


def test_real_runtime_absence_not_confirmed_prevents_any_mutation(monkeypatch, workspace_database):
    from backend.exceptions import WorkspaceConflictError, WorkspaceForbidden
    service, data, lifecycle, plugin, project = _fixture(monkeypatch)
    workspace = _create(lifecycle, project)
    request = _approved(service, plugin, project)
    def active(wid):
        return {"workspace_id": wid, "absent": False}
    blocked = service.inspect_project({"project_id": project}, plugin=plugin, resolve_absence=active)
    assert blocked["workspaces"] == [] and "未确认释放" in blocked["reason"]
    assert service.reclaim_project(request, plugin=plugin, resolve_absence=active, dispatch=lambda _: pytest.fail("unsafe"))["state"] == "blocked"
    plugin.role = "member"
    with pytest.raises(WorkspaceForbidden):
        service.inspect_project({"project_id": project}, plugin=plugin, resolve_absence=_absent)
    assert workspace_database["Workspace"].objects.get(pk=workspace["id"]).state == "stopped"


def _recovery(workspace_database, workspace, *, ref=None, state="applied"):
    key = f"workspace-image-migration:{workspace['id']}:{uuid4()}"
    expected = f"workspace-recovery://{workspace['id']}/{sha256(key.encode()).hexdigest()[:32]}"
    return workspace_database["WorkspaceRecoveryPoint"].objects.create(
        id=uuid4(), workspace_id=workspace["id"], source_template_id=uuid4(), target_template_id=uuid4(),
        source_image_digest="sha256:" + "a"*64, source_extension_digest="sha256:" + "b"*64,
        source_config_schema_version=1, source_volume_schema_version=1, volume_ref=workspace["volume_ref"],
        recovery_ref=ref or (None if state == "failed" else expected), state=state,
        idempotency_key=key,
        applied_at=datetime.now(timezone.utc),
    )


def test_exact_recovery_point_receipt_preserves_other_project_and_audit(monkeypatch, workspace_database):
    from backend.exceptions import WorkspaceProtocolError
    service, data, lifecycle, plugin, project = _fixture(monkeypatch)
    workspace = _create(lifecycle, project)
    other = _create(lifecycle, str(uuid4()))
    recovery = _recovery(workspace_database, workspace)
    foreign = _recovery(workspace_database, other)
    request = _approved(service, plugin, project)
    tasks = []
    assert service.reclaim_project(request, plugin=plugin, resolve_absence=_absent, dispatch=tasks.append)["state"] == "pending"
    operation = data.repository("WorkspaceOperation").get(key=RecordKey(tasks[0]["operation_id"]))
    operation = dict(operation.fields) | {"id": tasks[0]["operation_id"]}
    calls = []
    def wrong(req):
        calls.append(req)
        return {"workspace_id": other["id"], "volume_ref": req["volume_ref"], "recovery_ref": req["recovery_ref"], "deleted": True}
    with pytest.raises(WorkspaceProtocolError):
        service.reclaim_recovery_points(workspace, operation, plugin=plugin, delete_recovery=wrong)
    recovery.refresh_from_db()
    assert recovery.state == "deleting" and recovery.deleted_at is None
    def exact(req):
        calls.append(req)
        return {key: req[key] for key in ("workspace_id", "volume_ref", "recovery_ref")} | {"deleted": True}
    service.reclaim_recovery_points(workspace, operation, plugin=plugin, delete_recovery=exact)
    service.reclaim_recovery_points(workspace, operation, plugin=plugin, delete_recovery=lambda _: pytest.fail("replayed"))
    recovery.refresh_from_db()
    foreign.refresh_from_db()
    assert recovery.state == "deleted" and recovery.deleted_at is not None
    assert foreign.state == "applied" and foreign.deleted_at is None
    progress = service.reclaim_project(request, plugin=plugin, resolve_absence=_absent, dispatch=lambda _: None)
    assert progress["state"] == "pending" and progress["completed_workspace_ids"] == []
    assert progress["workspace_progress"][0]["completed_recovery_ids"] == [str(recovery.id)]
    assert len(calls) == 2 and {item["workspace_id"] for item in calls} == {workspace["id"]}


def test_worker_revalidates_before_volume_or_key_cleanup(monkeypatch, workspace_database):
    from backend.exceptions import WorkspaceForbidden
    from test_v3_runtime_operations import _delete_fixture
    from backend.services import project_delete as service
    worker, events, workspace, operation, _ = _delete_fixture()
    operation["request_json"] = {"approved_project_delete": {}}
    monkeypatch.setattr(service, "verify_delete_operation",
                        lambda *_: (_ for _ in ()).throw(WorkspaceForbidden("approval revoked")))
    with pytest.raises(WorkspaceForbidden):
        worker._delete({"operation_id": operation["id"], "workspace_id": workspace["id"],
                        "kind": "delete", "workspace_version": workspace["version"]})
    assert "volume" not in events


def test_new_or_changed_recovery_not_in_approval_blocks_entire_batch(monkeypatch, workspace_database):
    service, data, lifecycle, plugin, project = _fixture(monkeypatch)
    workspace = _create(lifecycle, project)
    request = _approved(service, plugin, project)
    _recovery(workspace_database, workspace)
    result = service.reclaim_project(request, plugin=plugin, resolve_absence=_absent, dispatch=lambda _: pytest.fail("unapproved recovery"))
    assert result["state"] == "blocked"
    assert workspace_database["WorkspaceOperation"].objects.filter(kind="delete").count() == 0


def test_failed_workspace_delete_requires_fresh_approval_and_can_be_retried(monkeypatch, workspace_database):
    service, data, lifecycle, plugin, project = _fixture(monkeypatch)
    workspace = _create(lifecycle, project)
    first = _approved(service, plugin, project)
    tasks = []
    assert service.reclaim_project(first, plugin=plugin, resolve_absence=_absent, dispatch=tasks.append)["state"] == "pending"
    task = tasks[0]
    lifecycle.begin_operation(operation_id=task["operation_id"], workspace_id=task["workspace_id"], expected_version=task["workspace_version"])
    lifecycle.fail_operation(operation_id=task["operation_id"], workspace_id=workspace["id"], error_code="temporary", error_message="simulated host failure")
    assert service.reclaim_project(first, plugin=plugin, resolve_absence=_absent, dispatch=lambda _: pytest.fail("old approval reused"))["state"] == "blocked"
    second = _approved(service, plugin, project)
    assert second["approval_id"] != first["approval_id"] and second["workspaces"][0]["state"] == "failed"
    tasks.clear()
    assert service.reclaim_project(second, plugin=plugin, resolve_absence=_absent, dispatch=tasks.append)["state"] == "pending"
    assert tasks[0]["operation_id"] != task["operation_id"]


def test_private_recovery_cleanup_requires_exact_receipt_and_preserves_other_workspace(monkeypatch, workspace_database):
    service, data, lifecycle, plugin, project = _fixture(monkeypatch)
    workspace = _create(lifecycle, project)
    target = _recovery(workspace_database, workspace, state="failed")
    other = _recovery(workspace_database, _create(lifecycle, str(uuid4())), state="failed")
    deleting = dict(workspace, state="deleting", desired_state="deleted")
    with pytest.raises(service.WorkspaceProtocolError):
        service.reclaim_private_recovery_points(deleting, data=data, delete_recovery=lambda _: {})
    calls = []

    def receipt(request):
        calls.append(request["workspace_id"])
        return {key: request[key] for key in ("workspace_id", "volume_ref", "recovery_ref")} | {"deleted": True}

    for _ in range(2):
        service.reclaim_private_recovery_points(deleting, data=data, delete_recovery=receipt)
    target.refresh_from_db()
    other.refresh_from_db()
    assert target.state == "deleted" and other.state == "failed"
    assert calls == [workspace["id"]]


def test_failed_recovery_without_stored_ref_uses_exact_agent_reference(monkeypatch, workspace_database):
    service, data, lifecycle, plugin, project = _fixture(monkeypatch)
    workspace = _create(lifecycle, project)
    row = _recovery(workspace_database, workspace, state="failed")
    assert row.recovery_ref is None
    request = _approved(service, plugin, project)
    tasks = []
    assert service.reclaim_project(request, plugin=plugin, resolve_absence=_absent, dispatch=tasks.append)["state"] == "pending"
    operation = data.repository("WorkspaceOperation").get(key=RecordKey(tasks[0]["operation_id"]))
    expected = f"workspace-recovery://{workspace['id']}/{sha256(row.idempotency_key.encode()).hexdigest()[:32]}"
    def receipt(req):
        assert req["recovery_ref"] == expected
        return {key: req[key] for key in ("workspace_id", "volume_ref", "recovery_ref")} | {"deleted": True}
    service.reclaim_recovery_points(workspace, dict(operation.fields), plugin=plugin, delete_recovery=receipt)
    row.refresh_from_db()
    assert row.state == "deleted" and row.recovery_ref == expected


def test_preflight_display_keeps_approved_scope_and_uses_measured_project_volume(monkeypatch, workspace_database):
    service, data, lifecycle, plugin, project = _fixture(monkeypatch)
    first = _create(lifecycle, project)
    hidden_other = _create(lifecycle, str(uuid4()))
    workspace_database["Workspace"].objects.filter(pk=first["id"]).update(
        storage_physical_bytes=1024, storage_usage_generation=1, storage_measured_at=datetime.now(timezone.utc))
    workspace_database["Workspace"].objects.filter(pk=hidden_other["id"]).update(
        storage_physical_bytes=9999, storage_usage_generation=1, storage_measured_at=datetime.now(timezone.utc))
    scope = service.inspect_project({"project_id": project}, plugin=plugin, resolve_absence=_absent)
    display = service.inspect_project({"project_id": project, "include_details": True},
                                      plugin=plugin, resolve_absence=_absent)
    assert set(scope) == {"project_id", "workspaces"}
    assert display["workspaces"] == scope["workspaces"]
    assert display["display"] == [{"id": first["id"], "name": first["name"],
                                   "observed_physical_bytes": "1024"}]
    assert hidden_other["id"] not in str(display)
    assert workspace_database["WorkspaceOperation"].objects.filter(kind="delete").count() == 0


def test_legacy_released_measured_workspace_replays_native_before_zero(monkeypatch, workspace_database):
    service, data, lifecycle, plugin, project = _fixture(monkeypatch)
    from backend.services import terminal_storage
    import backend.runtime_host as runtime_host
    wid = _create(lifecycle, project)['id']
    reservation_id, allocation_id = str(uuid4()), str(uuid4())
    workspace_database['WorkspaceReservation'].objects.filter(workspace_id=wid).update(
        storage_reservation_id=reservation_id, storage_allocation_id=allocation_id)
    row = data.repository('Workspace').get(key=RecordKey(wid))
    data.repository('Workspace').update(row.key, UpdateRecord({'storage_usage_generation': 5,
        'storage_logical_bytes': 123, 'storage_physical_bytes': 456, 'storage_inodes': 7}), expected_version=row.version)
    request = _approved(service, plugin, project)
    tasks = []
    assert service.reclaim_project(request, plugin=plugin, resolve_absence=_absent, dispatch=tasks.append)['state'] == 'pending'
    task = tasks[0]
    real_enqueue = terminal_storage.enqueue_terminal_zero
    monkeypatch.setattr(terminal_storage, 'enqueue_terminal_zero', lambda *args, **kwargs: {})
    lifecycle.begin_operation(operation_id=task['operation_id'], workspace_id=wid, expected_version=task['workspace_version'])
    lifecycle.complete_delete(operation_id=task['operation_id'], workspace_id=wid, expected_version=task['workspace_version'], result={'volume_deleted':True})
    monkeypatch.setattr(terminal_storage, 'enqueue_terminal_zero', real_enqueue)
    release = workspace_database['WorkspaceStorageAccountingOutbox'].objects.get(workspace_id=wid, event_kind='reservation_release')
    workspace_database['WorkspaceStorageAccountingOutbox'].objects.filter(pk=release.pk).update(state='delivered',delivered_at=datetime.now(timezone.utc))
    native_calls = []
    current = data.repository('Workspace').get(key=RecordKey(wid))
    host = SimpleNamespace(resolve_runtime_absence=_absent,
        resolve_runtime_placement=lambda _: {'workspace_id':wid, 'pool_id':current.fields['runtime_pool_id']},
        delete_volume=lambda payload: native_calls.append(payload) or {'workspace_id':wid,'volume_ref':f'workspace-volume://{wid}','deleted':True})
    monkeypatch.setattr(runtime_host, 'workspace_runtime_host', lambda _: host)
    result = service.reclaim_project(request, plugin=plugin, resolve_absence=_absent, dispatch=lambda _:pytest.fail('redispatched'))
    assert result['state'] == 'pending'
    assert native_calls == [{'schema_version':1,'workspace_id':wid,'volume_ref':f'workspace-volume://{wid}',
                            'idempotency_key':f"workspace-runtime-delete:{task['operation_id']}"}]
    zero = workspace_database['WorkspaceStorageAccountingOutbox'].objects.get(workspace_id=wid,event_kind='usage_publish')
    assert zero.payload_json['generation'] == 6 and zero.payload_json['logical_bytes'] == 0
    assert zero.payload_json['allocation_id'] == allocation_id
    assert service.reclaim_project(request, plugin=plugin, resolve_absence=_absent, dispatch=lambda _:pytest.fail('redispatched'))['state'] == 'pending'
    assert len(native_calls) == 1
