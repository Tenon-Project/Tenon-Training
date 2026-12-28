from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from uuid import uuid4

import pytest
from django.db import close_old_connections
from src.plugin_sdk.data import DataClient
from test_v3_lifecycle import _create_payload
from test_v3_lifecycle_real_host import _Gateway

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


def test_claim_expiry_during_delivery_does_not_overwrite_new_worker(workspace_database):
    from backend.repositories import WorkspaceLifecycleRepository, WorkspaceStorageAccountingRepository
    from backend.services.lifecycle import WorkspaceLifecycleService
    now = datetime.now(timezone.utc)
    lifecycle = WorkspaceLifecycleService(WorkspaceLifecycleRepository(DataClient(_Gateway())), clock=lambda: now)
    created = lifecycle.create(_create_payload(now))
    wid = created["workspace"]["id"]
    workspace = workspace_database["Workspace"]
    outbox = workspace_database["WorkspaceStorageAccountingOutbox"]
    workspace.objects.filter(pk=wid).update(state="stopped", desired_state="stopped", storage_usage_generation=5)
    version = workspace.objects.get(pk=wid).version
    oid = str(uuid4())
    outbox.objects.create(id=oid, workspace_id=wid, event_kind="usage_publish", generation=5,
        state="pending", available_at=now, attempts=0, payload_json={"generation":5}, idempotency_key=f"usage:{wid}:5")
    started, replaced = Event(), Event()
    def slow_delivery():
        close_old_connections()
        try:
            repo = WorkspaceStorageAccountingRepository(DataClient(_Gateway()))
            claim = repo.claim_generation(workspace_id=wid, generation=5, outbox_id=oid,
                expected_version=1, workspace_version=version, now=now)
            assert claim is not None
            started.set()
            assert replaced.wait(10)
            return (repo.complete(claim, now=now+timedelta(seconds=62)),
                    repo.fail(claim, now=now+timedelta(seconds=62), error_message="stale"))
        finally:
            close_old_connections()
    def competing_periodic():
        close_old_connections()
        try:
            assert started.wait(10)
            repo = WorkspaceStorageAccountingRepository(DataClient(_Gateway()))
            assert repo.claim(now=now+timedelta(seconds=59)) is None
            claim=repo.claim(now=now+timedelta(seconds=61))
            assert claim is not None and claim.version==3
            replaced.set()
            return claim
        finally:
            close_old_connections()
    with ThreadPoolExecutor(max_workers=2) as pool:
        stale = pool.submit(slow_delivery)
        fresh = pool.submit(competing_periodic)
        claim = fresh.result(timeout=15)
        assert stale.result(timeout=15)==(False, False)
    row=outbox.objects.get(pk=oid)
    assert row.version==claim.version and row.state=="processing" and row.attempts==2
    repo=WorkspaceStorageAccountingRepository(DataClient(_Gateway()))
    assert repo.complete(claim, now=now+timedelta(seconds=63))
    assert outbox.objects.get(pk=oid).state=="delivered"
