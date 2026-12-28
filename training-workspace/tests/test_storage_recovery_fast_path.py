from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from test_v3_access import _recovery_restart_fixture
from test_v3_lifecycle import _host
from test_v3_runtime_events import _seed, _event, _service
from test_storage_governance import _service as governance_service

pytestmark = pytest.mark.unit


def test_targeted_probe_uses_committed_generation_and_active_lease_then_single_stop():
    from backend.repositories import WorkspaceStorageGovernanceRepository
    host = _host()
    wid, pid, lease_id = _seed(host)
    rows = host.gateway.declared_v3_models
    now = datetime(2026, 7, 17, 1, tzinfo=timezone.utc)
    w = rows["Workspace"].rows[0]
    binding = rows["WorkspaceRuntimeBinding"].rows[0]
    reservation = rows["WorkspaceReservation"].rows[0]
    op = binding["runtime_operation_id"]
    reservation["operation_id"] = op
    w.update(storage_recovery_mode=True, desired_disk_bytes=4000, last_started_at=now)
    rows["WorkspaceOperation"].rows.append({"id": op, "workspace_id": wid, "version": 1,
        "kind": "start", "state": "succeeded", "actor_user_id": 7, "expected_workspace_version": 1,
        "request_json": {"storage_recovery": True}, "result_json": {}, "started_at": now-timedelta(seconds=10),
        "completed_at": now, "created_at": now-timedelta(seconds=10)})
    events, _ = _service(host, wid, lease_id, [])
    event = _event(wid, lease_id, now, event_type="volume_usage", payload={"logical_bytes_used": 100,
        "physical_bytes_used": 100, "inodes_used": 2, "generation": 1, "measured_at": int(now.timestamp())})
    assert events.handle(event)["accepted"] is True
    # FakeHost does not populate this read-only auto_now_add column; production DB does.
    rows["WorkspaceStorageUsage"].rows[0]["created_at"] = now
    repo = WorkspaceStorageGovernanceRepository(host.context().data)
    probe = repo.recovery_probe_identity(workspace_id=wid)
    assert probe == {"workspace_id": wid, "lease_id": lease_id, "start_operation_id": op,
                     "placement_version": 3, "generation": 1}
    calls=[]
    import backend
    plugin = SimpleNamespace(ctx=host.context(), host_enqueue_task=lambda *a, **kw: calls.append((a, kw)))
    backend._enqueue_recovery_probe(plugin, wid, operation_id=op)
    backend._enqueue_recovery_probe(plugin, wid, event={**event,"payload":{**event["payload"],"generation":2}})
    assert len(calls)==1 and calls[0][0][2]==probe
    dispatches=[]
    service=governance_service(host, now=now, notifications=[], audits=[], dispatches=dispatches)
    lease = {"workspace_id": wid, "lease_id": lease_id, "placement_version": 3, "fencing_epoch": 2,
             "active": True, "expires_at": (now+timedelta(minutes=2)).isoformat()}
    assert service.run_recovery_probe(probe={**probe, "generation": 2}, resolve_runtime_lease=lambda _: lease) == {"stopping": 0}
    assert service.run_recovery_probe(probe=probe, resolve_runtime_lease=lambda _: {**lease,"lease_id":str(uuid4())}) == {"stopping": 0}
    assert service.run_recovery_probe(probe=probe, resolve_runtime_lease=lambda _: lease) == {"stopping": 1}
    assert service.run_recovery_probe(probe=probe, resolve_runtime_lease=lambda _: lease) == {"stopping": 0}
    assert len(dispatches)==1 and dispatches[0]["kind"]=="stop"


def _outbox_fixture():
    host, _, _, args, w, start, stop, binding, usage, outbox = _recovery_restart_fixture()
    now = datetime.now(timezone.utc)
    outbox.update(attempts=0, available_at=now-timedelta(seconds=1), lease_expires_at=None, last_error="")
    return host, args, w, outbox, now


def test_exact_claim_cannot_steal_live_lease_or_complete_newer_claim():
    from backend.repositories import WorkspaceStorageAccountingRepository
    host,args,w,row,now = _outbox_fixture()
    repo=WorkspaceStorageAccountingRepository(host.context().data)
    fields={"workspace_id":args["workspace_id"],"generation":row["generation"],"outbox_id":row["id"],"workspace_version":w["version"]}
    assert repo.claim_generation(**fields, expected_version=99, now=now) is None
    claim=repo.claim_generation(**fields, expected_version=1, now=now)
    assert claim is not None and claim.version==2
    assert repo.claim_generation(**fields, expected_version=2, now=now+timedelta(seconds=1)) is None
    fresh=repo.claim(now=now+timedelta(seconds=61))
    assert fresh is not None and fresh.id==claim.id and fresh.version==3
    assert not repo.complete(claim, now=now+timedelta(seconds=62))
    assert not repo.fail(claim, now=now+timedelta(seconds=62), error_message="old claim")
    assert repo.complete(fresh, now=now+timedelta(seconds=63))
    assert host.gateway.declared_v3_models["WorkspaceStorageAccountingOutbox"].rows[0]["state"]=="delivered"


def test_usage_worker_dispatch_is_exact_and_stale_workspace_noops(monkeypatch):
    import backend
    host,args,w,row,now=_outbox_fixture()
    calls=[]
    plugin=SimpleNamespace(ctx=host.context(), host_enqueue_task=lambda *a, **kw: calls.append((a,kw)))
    backend._enqueue_recovery_usage(plugin,args["workspace_id"])
    assert len(calls)==1
    (queue,kind,payload), kwargs=calls[0]
    assert queue=="default" and kind=="training_workspace.storage_recovery_usage"
    assert len(kwargs["idempotency_key"])<=128 and kwargs["coalesce_key"]==kwargs["idempotency_key"]
    monkeypatch.setattr(backend,"get_plugin",lambda _:plugin)
    w.update(state="starting", desired_state="running", version=w["version"]+1)
    assert backend.storage_recovery_usage_worker_handler(payload)=={"delivered":0,"failed":0}
    assert backend._current_recovery_usage(plugin,args["workspace_id"]) is None
