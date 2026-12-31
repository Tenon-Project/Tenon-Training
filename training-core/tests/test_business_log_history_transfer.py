from decimal import Decimal
from uuid import uuid4

import pytest

import training_core_test_factories as F
from hashlib import sha256
from backend.reliable_log_keys import reliable_log_key

from src.apps.core.business_logs.adapters.django_db import DjangoDBLogAdapter
from src.apps.core.business_logs.contracts import LogScope
from src.apps.core.business_logs.migration_service import LogMigrationService, MigrationSpec
from src.apps.core.business_logs.routing import ensure_default_routing


@pytest.mark.django_db(transaction=True)
def test_history_migration_links_old_chunk_and_receipt_only_once(monkeypatch):
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    project = F.make_project(owner_user_id=7)
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    job = F.get_model("TrainingJob").objects.create(
        id=uuid4(), project_id=project.id, experiment_id=exp.id, submitted_by_user_id=7, state="running",
        runner_kind="venv", runner_exec_handle="execution-1", assigned_node_uuids_json=["node-1"],
        env_preset_version_id=env.id, gpu_request_json={"count": 0, "kind": "cpu"},
        estimated_gpu_hours=Decimal(0), reserved_gpu_hours=Decimal(0),
        max_runtime_seconds=3600, entrypoint="train.py", idempotency_key=f"job-{uuid4()}",
    )
    cursor = F.get_model("TrainingReliableOutputCursor").objects.create(
        id=uuid4(), idempotency_key=str(uuid4()), project_id=project.id, job_id=job.id, node_uuid="node-1",
        runner_kind="venv", exec_handle_id="execution-1", next_sequence=2, stdout_offset=5, stderr_offset=6)
    for seq, stream, body in [(0, "stdout", b"first"), (1, "stderr", b"second")]:
        digest = sha256(body).hexdigest()
        key = reliable_log_key(str(job.id), "execution-1", stream, digest, 0)
        F.get_model("TrainingReliableOutputReceipt").objects.create(
            id=uuid4(), idempotency_key=str(uuid4()), cursor_id=cursor.pk, project_id=project.id, job_id=job.id,
            sequence=seq, log_sequence=seq, stream=stream, stream_offset=0, byte_size=len(body),
            prefix_length=0, prefix_digest=sha256(b"").hexdigest(), raw_digest=digest, redacted_digest=digest,
            tail_digest=digest, object_key=key, state="committed", content_text=body.decode())
        F.get_model("TrainingJobLogChunk").objects.create(project_id=project.id, job_id=job.id, seq=seq,
            object_key=key, byte_size=len(body), level=stream, content_text=body.decode())
    service = LogMigrationService()
    routing = ensure_default_routing()
    for replay in range(2):
        spec = MigrationSpec(source_ref="legacy-output", source_kind="legacy_output", expected_epoch=routing.epoch)
        migration, _ = service.create_migration(spec, requested_by="test-operator", idempotency_key=f"replay-{replay}")
        for _ in range(12):
            migration = service.run_step(migration.id, batch_size=1)
            if migration.state not in {"queued", "running"}:
                break
        assert migration.state == "completed", service.serialize_job(migration)
        migrated = DjangoDBLogAdapter().scan_execution(LogScope("training-core",str(project.id)), "execution-1", rules=())
        assert [(item.seq, item.body) for item in migrated.events] == [(0,b"first"), (1,b"second")]
    assert F.get_model("TrainingJobLogChunk").objects.filter(job_id=job.id).count() == 2
    assert F.get_model("TrainingReliableOutputReceipt").objects.filter(job_id=job.id).count() == 2


    from types import SimpleNamespace
    from django.test import RequestFactory
    from src.apps.plugin.core.invocation import InvocationContextManager, create_invocation_context
    from src.apps.core.business_logs.execution_view import read_execution_view
    from backend.api.jobs import get_job_log_history, get_job_log_context
    import json
    import backend

    errors = []
    def call_view(**kw):
        try:
            return read_execution_view("training-core", **kw)
        except Exception as exc:
            errors.append(exc)
            raise
    client = SimpleNamespace(execution_view=call_view)
    monkeypatch.setattr(backend, "_get_plugin", lambda: SimpleNamespace(ctx=SimpleNamespace(business_logs=client)))
    monkeypatch.setattr("src.apps.auth.service.is_super_admin_user", lambda uid: False)
    def http(route, query, uid=7):
        handler, name = ((get_job_log_history, "_r_job_log_history") if route == "search" else
                         (get_job_log_context, "_r_job_log_context"))
        req = RequestFactory().get("/", query)
        req.context = SimpleNamespace(principal=SimpleNamespace(user_id=uid, username="user", is_superuser=False, is_anonymous=False))
        with InvocationContextManager(create_invocation_context(
            caller_plugin_id="system", target_plugin_id="training-core", capability="plugin.route", callable_name=name, actor_user_id=uid
        )):
            resp = handler(req, job.id)
        if resp.status_code >= 500 and errors:
            raise errors[-1]
        return resp.status_code, json.loads(resp.content)

    search = {"direction": "newer", "stream": "stderr", "keyword": "eco", "exec_handle_id": "execution-1"}
    status, data = http("search", search)
    assert status == 200, data
    hit, = data["data"]["items"]
    assert (hit["execution_id"], hit["seq_start"], hit["line_start"], hit["match_start"], hit["match_end"]) == (
        "execution-1","1","0","1","4")
    assert data["data"]["history_status"] == "full" and data["data"]["coverage"] == "complete"
    status, ctx = http("context", {"exec_handle_id": "execution-1", "stream": "stderr", "byte_start": 1})
    assert status == 200, ctx
    assert [i["text"] for i in ctx["data"]["items"]] == ["second"]
    anchor = {"exec_handle_id":"execution-1", "stream":"stderr", "byte_start":1}
    assert http("context", {**anchor,"refresh_index":"0"})[1]["data"]["items"][0]["text"] == "second"
    assert http("context", {**anchor,"refresh_index":"1"})[1]["data"]["items"] == []
    assert http("context", {**anchor,"refresh_index":"-1"})[0] == 400
    assert http("search", search, uid=8)[0] == 403
    assert http("context", {"exec_handle_id": "nonexistent", "stream": "stderr", "byte_start": 0})[0] == 403
    assert http("search", {**search, "limit": 1001})[0] == 400
    with InvocationContextManager(create_invocation_context(caller_plugin_id="system", target_plugin_id="training-core",
        capability="plugin.route", callable_name="_r_job_log_history", actor_user_id=7)):
        meta = read_execution_view("training-core", job_id=str(job.id), action="metadata")
        assert meta["log_viewer_contract"] == 1 and meta["log_viewer_executions"] == [{"id": "execution-1"}]

        from dataclasses import replace
        from django.utils import timezone
        tail = replace(migrated.events[1], event_id=str(uuid4()), seq=2, source_offset=6, stored_offset=6,
                       occurred_at=timezone.now(), accepted_at=timezone.now(), body=b" speculative", digest="")
        assert DjangoDBLogAdapter().write_batch([tail], epoch=routing.epoch).all_durable_or_staged
        query = {**search, "keyword": "speculative"}
        assert http("search", query)[1]["data"]["items"] == []
        assert http("context", {"exec_handle_id":"execution-1", "stream":"stderr", "byte_start":9})[1]["data"]["items"] == []
        F.get_model("TrainingReliableOutputCursor").objects.filter(job_id=job.id).update(next_sequence=3, capture_incomplete=True)
        assert len(http("search", query)[1]["data"]["items"]) == 1
        gap = read_execution_view("training-core",job_id=str(job.id),action="capture_status")
        assert gap == {"log_viewer_gap":True, "coverage":"partial", "history_status":"incomplete"}



@pytest.mark.django_db(transaction=True)
def test_legacy_simple_object_is_read_at_full_size_and_parts_stay_adjacent(monkeypatch):
    from datetime import timedelta
    from types import SimpleNamespace
    from django.utils import timezone
    from src.apps.core.business_logs.contracts import MAX_EVENT_BODY_BYTES
    from src.apps.core.business_logs import legacy_execution
    F.bind_declared_worker_plugin(monkeypatch)
    project = F.make_project(owner_user_id=7)
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    job = F.get_model("TrainingJob").objects.create(id=uuid4(), project_id=project.id, experiment_id=exp.id,
        submitted_by_user_id=7, state="running", runner_kind="venv", env_preset_version_id=env.id,
        gpu_request_json={"count":0, "kind":"cpu"}, estimated_gpu_hours=Decimal(0), reserved_gpu_hours=Decimal(0),
        max_runtime_seconds=3600, entrypoint="train.py", idempotency_key=str(uuid4()))
    raw = b"a"*MAX_EVENT_BODY_BYTES+b"b"*91
    key = f"jobs/{job.id}/logs/stdout/0.bin"
    row = F.get_model("TrainingJobLogChunk").objects.create(project_id=project.id, job_id=job.id, seq=0,
        object_key=key, byte_size=len(raw), level="stdout", content_text="!"*len(raw))
    # A display copy of unknown provenance is never authoritative for this old format.
    calls = []
    def read(key_arg, mode, *, max_bytes):
        assert (key_arg, mode, max_bytes) == (key,"rb",len(raw))
        calls.append(key_arg)
        return raw
    monkeypatch.setattr(legacy_execution, "_storage", lambda: SimpleNamespace(read=read))
    migration = SimpleNamespace(created_at=timezone.now()+timedelta(seconds=1),filter_snapshot={})
    events, cursor = legacy_execution.read_page(migration,None,1)
    assert len(events)==2 and [e.stored_offset for e in events]==[0,MAX_EVENT_BODY_BYTES]
    assert b"".join(e.body for e in events)==raw
    assert events[0].event_id < events[1].event_id and calls==[key]
    assert [e.event_id for e in legacy_execution.read_page(migration,None,1)[0]] == [e.event_id for e in events]
    assert legacy_execution.read_page(migration,cursor,1) == ([],None)
    row.refresh_from_db()
    assert row.content_text=="!"*len(raw) and row.object_key==key
