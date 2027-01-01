"""Authorized complete job export through real PG and guarded RustFS."""
from __future__ import annotations

from dataclasses import fields, replace
import base64
from hashlib import sha256
import json
import os
from uuid import uuid4

import pytest
from django.test import Client, override_settings

import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, bootstrap_super_admin, get_with_token, grant_permissions
from src.tests.storage_stub import install_storage_stub
from src.apps.plugin.core.guarded_object_factory import guarded_storage_for_owner
from src.apps.plugin.core.guarded_object_storage import canonical_policy_digest, required_bucket_policy
from test_guarded_owned_purge_db import _client, _facts
from test_reliable_logs import Ports
from security.test_job_log_history_http import ObjectClient

pytestmark = pytest.mark.django_db(transaction=True)


def _dependency_base():
    from backend.services.log_ingest_v3 import LogIngestDependencies
    deps = Ports().deps()
    return LogIngestDependencies(**{f.name: getattr(deps, f.name) for f in fields(deps)})


def _frame(job, handle, node, seq, stream, offset, body, prefix=b""):
    from backend.services.reliable_logs import ReliableFrame
    return ReliableFrame.parse(str(job.id), handle, node, 'venv', sequence=seq,
        stream=stream, stream_offset=offset, prefix_length=len(prefix),
        prefix_digest=sha256(prefix).hexdigest(),
        tail_digest=sha256((prefix + body)[-65536:]).hexdigest(),
        raw_digest=sha256(body).hexdigest(), data_base64=base64.b64encode(body).decode())


def _store_pre_cutover_receipt(job, frame, deps, *, log_sequence=None):
    """Seed an old committed receipt + actual guarded object; never use the new write path to manufacture old data."""
    from types import SimpleNamespace

    cursor = F.get_model('TrainingReliableOutputCursor').objects.get(
        job_id=job.id, exec_handle_id=frame.exec_handle_id, node_uuid=frame.node_uuid)
    assert cursor.next_sequence == frame.sequence
    body = frame.redacted
    digest = sha256(body).hexdigest()
    deps.immutable_write(frame.object_key, body, digest)
    assert deps.immutable_read(frame.object_key, digest, len(body)) == body
    facts = frame.receipt_fields(SimpleNamespace(key=SimpleNamespace(id=cursor.pk),
                                                 fields={'project_id': job.project_id, 'job_id': job.id}))
    F.get_model('TrainingReliableOutputReceipt').objects.create(
        **facts, id=uuid4(), idempotency_key=f'legacy-receipt-{uuid4()}', state='committed',
        log_sequence=log_sequence if log_sequence is not None else -1, history_only=log_sequence is None)
    if log_sequence is not None:
        F.get_model('TrainingJobLogChunk').objects.create(
            job_id=job.id, project_id=job.project_id, seq=log_sequence, object_key=frame.object_key,
            byte_size=len(body), level=frame.stream, lines_count=body.count(b'\n'),
            idempotency_key=f'legacy-chunk-{uuid4()}')
    F.get_model('TrainingReliableOutputCursor').objects.filter(pk=cursor.pk).update(**{
        'next_sequence': frame.sequence + 1, f'{frame.stream}_offset': frame.stream_offset + len(body)})


def _seed_receipts(job, project, exp, deps):
    from backend.services.reliable_logs import ReliableLogStore, ReliableOutputScope
    from backend.repositories.log_ingest import LogIngestRepository
    data = _client()
    store = ReliableLogStore(data, LogIngestRepository(data), deps)
    old = ReliableOutputScope(str(job.id), 'execution-1', 'node-1', 'venv')
    store.open(old)
    first = _frame(job, 'execution-1', 'node-1', 0, 'stdout', 0, b'first guarded output\n')
    _store_pre_cutover_receipt(job, first, deps, log_sequence=0)
    store.seal(old, 1, False, ack_sequence=0)
    F.get_model('TrainingJobAttempt').objects.create(
        id=uuid4(), job_id=job.id, project_id=project.id, experiment_id=exp.id,
        attempt_no=1, runner_kind='venv', runner_exec_handle='execution-1',
        assigned_node_uuids_json=['node-1'], state='failed', idempotency_key=f'attempt-{uuid4()}',
    )
    job.refresh_from_db()
    job.runner_exec_handle = 'execution-2'; job.assigned_node_uuids_json = ['node-2']; job.version += 1
    job.save(update_fields=['runner_exec_handle', 'assigned_node_uuids_json', 'version'])
    late = _frame(job, 'execution-1', 'node-1', 1, 'stderr', 0, b'prior execution late error\n')
    _store_pre_cutover_receipt(job, late, deps)
    assert store.output_scope(old)['history_only']
    current = ReliableOutputScope(str(job.id), 'execution-2', 'node-2', 'venv')
    store.open(current)
    new = _frame(job, 'execution-2', 'node-2', 0, 'stdout', 0, b'current guarded output\n')
    _store_pre_cutover_receipt(job, new, deps, log_sequence=1)
    assert F.get_model('TrainingJobLogChunk').objects.filter(job_id=job.id).count() == 2
    assert F.get_model('TrainingReliableOutputReceipt').objects.filter(job_id=job.id, history_only=True).count() == 1
    return first, late, new


@pytest.fixture
def guarded():
    endpoint = os.getenv('TEST_GUARDED_LOG_S3_ENDPOINT')
    if not endpoint:
        pytest.skip('dedicated isolated RustFS fixture absent')
    assert endpoint.startswith('http://127.0.0.1:')
    bucket = 'tenon-guarded-logs-fixture'
    cfg = {
        'ENABLED': True, 'ENDPOINT': endpoint, 'BUCKET': bucket,
        'ACCESS_KEY': 'fixture-guarded', 'SECRET_KEY': 'fixture-guarded-password',
        'POLICY_SHA256': canonical_policy_digest(json.dumps(required_bucket_policy(bucket))),
        'OWNER_QUOTAS_JSON': json.dumps({'training-core': {
            'max_bytes': 32 * 1024 * 1024, 'max_keys': 8192, 'max_object_bytes': 1024 * 1024,
        }}),
    }
    generic = {'BUCKET': 'fixture-generic', 'ACCESS_KEY': 'fixture-root', 'SECRET_KEY': 'fixture-root-password'}
    with override_settings(S3=generic, GUARDED_OBJECT_STORAGE=cfg):
        port = guarded_storage_for_owner('training-core')
        port.verify_startup()
        deps = replace(_dependency_base(),
            immutable_write=lambda key, body, digest: port.write_immutable(key, body, expected_sha256=digest),
            immutable_read=lambda key, digest, size: port.read_immutable(key, expected_sha256=digest, expected_size=size))
        yield port, deps


def _legacy_row(job, project, seq, key, body, objects, stream='stdout'):
    objects[f'plugin/training-core/{key}'] = body
    return F.get_model('TrainingJobLogChunk').objects.create(
        job_id=job.id, project_id=project.id, seq=seq, object_key=key,
        byte_size=len(body), lines_count=1, level=stream, idempotency_key=f'export-legacy-{uuid4()}',
    )


def test_actual_export_http_roles_guarded_legacy_late_and_fail_closed(monkeypatch, guarded, tmp_path):
    port, deps = guarded
    F.bind_declared_worker_plugin(monkeypatch)
    project, exp, job = _facts()
    first, late, new = _seed_receipts(job, project, exp, deps)
    admin, admin_token = bootstrap_super_admin('complete-export-admin')
    member, token = bootstrap_plain_user('complete-export-member')
    outsider, outsider_token = bootstrap_plain_user('complete-export-outsider')
    denied, denied_token = bootstrap_plain_user('complete-export-no-grant')
    for user in (member, outsider):
        grant_permissions(user, ('plugin.training-core.job.read',))
    F.add_member(project.id, member.id, 'viewer')
    F.add_member(project.id, denied.id, 'viewer')
    objects = ObjectClient()
    install_storage_stub(monkeypatch, objects)
    legacy = b'legacy no digest line\n'
    key = f'jobs/{job.id}/logs/stdout/00000000000000000000.bin'
    _legacy_row(job, project, 2, key, legacy, objects.objects)
    digest_body = b'legacy digest line\n'
    digest_key = f'jobs/{job.id}/executions/old/logs/stdout/{sha256(digest_body).hexdigest()}/00000000000000000000.bin'
    _legacy_row(job, project, 3, digest_key, digest_body, objects.objects)
    path = f'/api/plugins/training-core/jobs/{job.id}/logs/export'
    global_bytes = first.redacted + new.redacted + legacy + digest_body
    expected = global_bytes + '\n[此前执行补录日志（分组 1）]\n'.encode() + late.redacted
    for authorized in (token, admin_token):
        response = get_with_token(Client(), path, token=authorized)
        assert response.status_code == 200, response.content
        assert response['Content-Type'] == 'text/plain; charset=utf-8'
        assert response['Content-Disposition'] == f'attachment; filename="job-{job.id}-logs.txt"'
        assert 'no-store' in response['Cache-Control'] and response['X-Content-Type-Options'] == 'nosniff'
        assert response.content == expected
        downloaded = tmp_path / 'job-logs.txt'; downloaded.write_bytes(response.content)
        assert downloaded.read_bytes() == expected
    assert get_with_token(Client(), path + '?stream=stdout', token=token).content == global_bytes
    stderr = get_with_token(Client(), path + '?stream=stderr', token=token)
    assert stderr.status_code == 200 and stderr.content.endswith(late.redacted)
    for invalid in (outsider_token, denied_token):
        denied_response = get_with_token(Client(), path, token=invalid)
        assert denied_response.status_code in (401, 403, 404)
        assert first.redacted not in denied_response.content
    anon = Client().get(path)
    assert anon.status_code in (401, 403) and first.redacted not in anon.content
    invalid = get_with_token(Client(), path + '?stream=all&extra=secret', token=token)
    assert invalid.status_code == 400
    # Cross-job storage path is rejected before returning any accumulated bytes.
    foreign = _legacy_row(job, project, 4, f'jobs/{uuid4()}/logs/stdout/0.bin', b'foreign-private', objects.objects)
    reject = get_with_token(Client(), path, token=token)
    assert reject.status_code == 403 and b'foreign-private' not in reject.content and first.redacted not in reject.content
    foreign.delete()
    # Legacy digest mismatch is same size; SHA verification must still fail.
    objects.objects[f'plugin/training-core/{digest_key}'] = b'X' * len(digest_body)
    broken = get_with_token(Client(), path, token=token)
    assert broken.status_code == 503 and first.redacted not in broken.content
    history = get_with_token(Client(), f'/api/plugins/training-core/jobs/{job.id}/logs?stream=all', token=token)
    assert history.status_code == 503 and first.redacted not in history.content
    objects.objects[f'plugin/training-core/{digest_key}'] = digest_body
    # Guarded exact object absent/tombstoned: never generic-fallback or partial 200.
    port.tombstone_immutable(new.object_key, expected_sha256=sha256(new.redacted).hexdigest(), expected_size=len(new.redacted))
    broken = get_with_token(Client(), path, token=token)
    assert broken.status_code == 503 and first.redacted not in broken.content
    assert 'Content-Disposition' not in broken
    receipt_history = get_with_token(Client(), f'/api/plugins/training-core/jobs/{job.id}/logs?stream=all&exec_handle_id=execution-2', token=token)
    assert receipt_history.status_code == 503 and first.redacted not in receipt_history.content


def test_export_http_count_cap_preflights_storage(monkeypatch):
    from backend.services import job_log_export
    F.bind_declared_worker_plugin(monkeypatch)
    project, _exp, job = _facts()
    _admin, token = bootstrap_super_admin('complete-export-cap')
    rows = F.get_model('TrainingJobLogChunk')
    rows.objects.bulk_create([rows(
        job_id=job.id, project_id=project.id, seq=i,
        object_key=f'jobs/{job.id}/logs/stdout/{i:020d}.bin', byte_size=1,
        lines_count=1, level='stdout', idempotency_key=f'cap-{job.id}-{i}',
    ) for i in range(job_log_export.MAX_LOG_EXPORT_CHUNKS + 1)])
    objects = ObjectClient(); install_storage_stub(monkeypatch, objects)
    response = get_with_token(Client(), f'/api/plugins/training-core/jobs/{job.id}/logs/export', token=token)
    assert response.status_code == 413 and 'Content-Disposition' not in response
    assert response.json()


@pytest.mark.parametrize("sizes", [[2 * 1024 * 1024 + 1], [2 * 1024 * 1024] * 9])
def test_export_http_byte_caps_preflight_without_storage(monkeypatch, sizes):
    F.bind_declared_worker_plugin(monkeypatch)
    project, _exp, job = _facts()
    _admin, token = bootstrap_super_admin('complete-export-byte-cap')
    rows = F.get_model('TrainingJobLogChunk')
    rows.objects.bulk_create([rows(
        job_id=job.id, project_id=project.id, seq=i,
        object_key=f'jobs/{job.id}/logs/stdout/{i:020d}.bin', byte_size=size,
        lines_count=1, level='stdout', idempotency_key=f'byte-cap-{job.id}-{i}',
    ) for i, size in enumerate(sizes)])
    # No payload exists: 413 proves bounds are checked before any read.
    objects = ObjectClient()
    install_storage_stub(monkeypatch, objects)
    response = get_with_token(Client(), f'/api/plugins/training-core/jobs/{job.id}/logs/export', token=token)
    assert response.status_code == 413 and 'Content-Disposition' not in response
    assert response.json()['code'] == 'training.log.export_too_large'


def test_export_reauthorizes_and_never_returns_partial_after_timeout(monkeypatch):
    from backend.services import job_log_export
    from backend.services.log_ingest_v3 import LogIngestV3Service
    from backend.exceptions import IDORError, TrainingCoreError, UpstreamUnavailable
    F.bind_declared_worker_plugin(monkeypatch)
    project, _exp, job = _facts()
    F.add_member(project.id, 7412, 'viewer')
    old_one, old_two = b'first legacy bytes\n', b'second legacy bytes\n'
    keys = [f'jobs/{job.id}/logs/stdout/{i:020d}.bin' for i in range(2)]
    objects = {}
    for i, body in enumerate((old_one, old_two)):
        _legacy_row(job, project, i, keys[i], body, objects)
    reads = []
    deps = _dependency_base()
    actor = F.actor(7412)
    def revoke(key, limit):
        reads.append(key)
        F.get_model('ProjectMember').objects.filter(project_id=project.id, user_id=7412).delete()
        return objects[f'plugin/training-core/{key}']
    service = LogIngestV3Service(_client(), replace(deps, storage_read=revoke))
    with pytest.raises(IDORError):
        list(service.export_stream(actor, str(job.id)))
    assert reads and len(reads) <= 2
    F.add_member(project.id, 7412, 'viewer')
    clock = [0.0]; reads.clear()
    monkeypatch.setattr(job_log_export, 'monotonic', lambda: clock[0])
    def slow(key, limit):
        reads.append(key)
        clock[0] = job_log_export.MAX_LOG_EXPORT_SECONDS + 1
        return objects[f'plugin/training-core/{key}']
    service = LogIngestV3Service(_client(), replace(deps, storage_read=slow))
    with pytest.raises(UpstreamUnavailable):
        list(service.export_stream(actor, str(job.id)))
    assert reads == [keys[0]]
    clock[0] = 0.0; reads.clear()
    with pytest.raises(TrainingCoreError) as too_large:
        list(service.export_stream(actor, str(job.id), max_bytes=len(old_one) - 1))
    assert too_large.value.http_status == 413 and reads == []


def _seed_guarded_batch_rows(job, project, port, *, count=720, omit=()):
    """Fixture-only synthetic committed objects and durable exact reservations."""
    from concurrent.futures import ThreadPoolExecutor
    from src.apps.plugin.core.guarded_object_admission import (
        GuardedStorageOwnerQuota, GuardedStorageReservation,
    )
    from backend.reliable_log_keys import reliable_log_key

    reservation_rows, log_rows, objects = [], [], []
    row_model = F.get_model("TrainingJobLogChunk")
    quota, _ = GuardedStorageOwnerQuota.objects.get_or_create(owner="training-core")
    expected = []
    for i in range(count):
        body = (f"real synthetic training line {i:06d} " + "x" * 112 + "\n").encode()
        digest = sha256(body).hexdigest()
        key = reliable_log_key(str(job.id), "batch-exec", "stdout", digest, i * 100)
        full_key = f"plugin/training-core/{key}"
        reservation_rows.append(GuardedStorageReservation(
            owner=quota, key=full_key, digest=digest, size=len(body),
            state="committed", charged=True,
        ))
        log_rows.append(row_model(job_id=job.id, project_id=project.id, seq=i,
            object_key=key, byte_size=len(body), lines_count=1, level="stdout",
            idempotency_key=f"batch-{job.id}-{i}"))
        objects.append((full_key, digest, body))
        expected.append(body)
    GuardedStorageReservation.objects.bulk_create(reservation_rows)
    quota.used_bytes += sum(len(body) for body in expected)
    quota.key_count += count
    quota.save(update_fields=("used_bytes", "key_count"))
    row_model.objects.bulk_create(log_rows)

    def put(item):
        key, digest, body = item
        port.client.put_object(Bucket=port.bucket, Key=key, Body=body,
              ContentType="application/octet-stream", IfNoneMatch="*",
              Metadata={"tenon-state":"content-v1", "tenon-sha256":digest,
                        "tenon-size":str(len(body))})
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(put, (item for i, item in enumerate(objects) if i not in omit)))
    return objects, b"".join(expected)


@pytest.mark.parametrize("frame_count", [720, 4352])
def test_guarded_chunks_export_actual_sdk_parallel_order_and_deadline(monkeypatch, guarded, frame_count):
    import threading
    from time import monotonic, sleep
    from src.apps.plugin.core.guarded_object_storage import GuardedObjectStorage
    from src.apps.plugin.core.guarded_object_admission import DurableGuardedAdmission
    from src.apps.plugin.core.sdk_adapter import PluginCapabilityGateway
    from backend.services import job_log_export

    port, _deps = guarded
    project, _exp, job = _facts()
    _objects, expected = _seed_guarded_batch_rows(job, project, port, count=frame_count)
    F.bind_declared_worker_plugin(monkeypatch)
    _admin, token = bootstrap_super_admin("export-batch-admin")
    # Prove the real loader retained the reviewed dedicated allocation,
    # rather than passing short exports on the ordinary 30-second lane.
    from src.apps.plugin.core.manager import plugin_manager
    from src.apps.plugin.core.route_execution_policy import require_current_route_execution_grant
    export_route = next(r for r in plugin_manager.registry.get_all_api_routes()["training-core"]
                        if r["path"] == "jobs/<uuid:job_id>/logs/export")
    grant = export_route.get("_execution_grant")
    assert grant is not None
    require_current_route_execution_grant("training-core", grant)
    original_read = GuardedObjectStorage._read_state
    original_audit = DurableGuardedAdmission.observed
    original_batch = GuardedObjectStorage.read_immutable_many
    original_gateway = PluginCapabilityGateway._guarded_call
    active = 0
    max_active = 0
    calls = []
    counts = {"bucket":0, "versions":0, "get":0, "admission":0, "gateway":0}
    mutex = threading.Lock()
    caller_threads = set()
    original_bucket = GuardedObjectStorage._verify_bucket
    original_versions = GuardedObjectStorage._verify_versions

    def bucket(self):
        with mutex:
            counts["bucket"] += 1
        return original_bucket(self)
    def versions(self, key):
        with mutex:
            counts["versions"] += 1
        return original_versions(self, key)
    def delayed(self, key, digest, size):
        nonlocal active, max_active
        with mutex:
            counts["get"] += 1
            active += 1
            max_active = max(max_active, active)
        try:
            sleep(0.100 if frame_count == 4352 else 0.025)  # Slow production-like exact guarded reads.
            return original_read(self, key, digest, size)
        finally:
            with mutex:
                active -= 1
    def observed(self, owner, key, digest, size, operation, status):
        assert threading.get_ident() in caller_threads
        if operation == "read":
            counts["admission"] += 1
        return original_audit(self, owner, key, digest, size, operation, status)
    def batch(self, specifications, *, timeout_seconds):
        caller_threads.add(threading.get_ident())
        calls.append((len(specifications), timeout_seconds, self.owner))
        return original_batch(self, specifications, timeout_seconds=timeout_seconds)
    def gateway(self, permission, operation):
        # The SDK gateway now receives the exact guarded permission and a
        # callable, not a method-name string. Count actual guarded read calls.
        assert permission == "plugin.storage.guarded.read"
        assert callable(operation)
        counts["gateway"] += 1
        return original_gateway(self, permission, operation)
    monkeypatch.setattr(GuardedObjectStorage, "_verify_bucket", bucket)
    monkeypatch.setattr(GuardedObjectStorage, "_verify_versions", versions)
    monkeypatch.setattr(GuardedObjectStorage, "_read_state", delayed)
    monkeypatch.setattr(GuardedObjectStorage, "read_immutable_many", batch)
    monkeypatch.setattr(DurableGuardedAdmission, "observed", observed)
    monkeypatch.setattr(PluginCapabilityGateway, "_guarded_call", gateway)
    start = monotonic()
    response = get_with_token(Client(), f"/api/plugins/training-core/jobs/{job.id}/logs/export", token=token)
    elapsed = monotonic() - start
    assert response.status_code == 200, response.content
    assert response.content == expected
    assert elapsed < job_log_export.MAX_LOG_EXPORT_SECONDS, elapsed
    # Each exact immutable operation and durable owner admission still happened.
    assert counts["bucket"] == counts["versions"] == counts["get"] == counts["admission"] == frame_count
    assert counts["gateway"] == len(calls) == (frame_count + 63) // 64
    assert 1 < max_active <= 8 and active == 0
    assert all(n <= 64 and 0 < duration <= 15 and owner == "training-core" for n, duration, owner in calls)
    assert sha256(response.content).hexdigest() == sha256(expected).hexdigest()
    print(f"batch export actual {frame_count} guarded items: {elapsed:.3f}s max_active={max_active} calls={len(calls)} bytes={len(expected)} sha256={sha256(expected).hexdigest()}")

    if frame_count == 4352:
        # A real object in the middle of a long response is not available.
        # No earlier verified bytes may escape as a successful attachment.
        key, digest, body = _objects[frame_count // 2]
        etag = port.client.head_object(Bucket=port.bucket, Key=key)["ETag"]
        port.client.put_object(Bucket=port.bucket, Key=key, Body=b"!"*len(body), IfMatch=etag,
            ContentType="application/octet-stream",
            Metadata={"tenon-state":"content-v1","tenon-sha256":digest,"tenon-size":str(len(body))})
        failure = get_with_token(Client(), f"/api/plugins/training-core/jobs/{job.id}/logs/export", token=token)
        assert failure.status_code == 503 and "Content-Disposition" not in failure
        assert expected[:100] not in failure.content


def test_batch_http_revocation_missing_and_timeout_are_not_attachments(monkeypatch, guarded):
    from time import monotonic, sleep
    from src.apps.plugin.core.guarded_object_storage import GuardedObjectStorage
    from backend.reliable_log_keys import reliable_log_key

    port, _deps = guarded
    project, _exp, job = _facts()
    F.bind_declared_worker_plugin(monkeypatch)
    _objects, expected = _seed_guarded_batch_rows(job, project, port, count=4)
    member, token = bootstrap_plain_user("export-batch-revoke")
    grant_permissions(member, ("plugin.training-core.job.read",))
    F.add_member(project.id, member.id, "viewer")
    path = f"/api/plugins/training-core/jobs/{job.id}/logs/export"
    original_batch = GuardedObjectStorage.read_immutable_many
    original_read = GuardedObjectStorage._read_state
    def revoke(self, specifications, *, timeout_seconds):
        body = original_batch(self, specifications, timeout_seconds=timeout_seconds)
        F.get_model("ProjectMember").objects.filter(project_id=project.id, user_id=member.id).delete()
        return body
    monkeypatch.setattr(GuardedObjectStorage, "read_immutable_many", revoke)
    response = get_with_token(Client(), path, token=token)
    assert response.status_code == 403 and "Content-Disposition" not in response
    assert expected not in response.content
    F.add_member(project.id, member.id, "viewer")

    def timeout(self, specifications, *, timeout_seconds):
        return original_batch(self, specifications, timeout_seconds=min(0.05, timeout_seconds))
    def slow(self, key, digest, size):
        sleep(0.15)
        return original_read(self, key, digest, size)
    monkeypatch.setattr(GuardedObjectStorage, "read_immutable_many", timeout)
    monkeypatch.setattr(GuardedObjectStorage, "_read_state", slow)
    response = get_with_token(Client(), path, token=token)
    assert response.status_code == 503 and "Content-Disposition" not in response
    assert expected not in response.content
    # Already-running requests can finish their read-only network I/O; no
    # further admission checks or bytes escape the abandoned invocation.
    sleep(0.25)
    monkeypatch.setattr(GuardedObjectStorage, "_read_state", original_read)
    monkeypatch.setattr(GuardedObjectStorage, "read_immutable_many", original_batch)

    # Actual same-size physical corruption: conditional fixture writer only.
    key, digest, body = _objects[2]
    etag = port.client.head_object(Bucket=port.bucket, Key=key)["ETag"]
    port.client.put_object(Bucket=port.bucket, Key=key, Body=b"X"*len(body),
        ContentType="application/octet-stream", IfMatch=etag,
        Metadata={"tenon-state":"content-v1", "tenon-sha256":digest, "tenon-size":str(len(body))})
    response = get_with_token(Client(), path, token=token)
    assert response.status_code == 503 and "Content-Disposition" not in response
    assert expected not in response.content
    # Missing another job's own exact reserved object is also unavailable.
    project2, _exp2, job2 = _facts()
    F.add_member(project2.id, member.id, "viewer")
    _objects2, expected2 = _seed_guarded_batch_rows(job2, project2, port, count=3, omit=(1,))
    response = get_with_token(Client(), f"/api/plugins/training-core/jobs/{job2.id}/logs/export", token=token)
    assert response.status_code == 503 and "Content-Disposition" not in response
    assert expected2 not in response.content


def test_host_batch_exact_owner_permission_and_bounds(guarded):
    from types import SimpleNamespace
    from src.apps.plugin.core.sdk_adapter import PluginCapabilityGateway
    from src.plugin_sdk.context import _ObjectStorageApi
    from src.plugin_sdk.errors import PluginConflictError, PluginUnavailableError

    port, _deps = guarded
    _project, _exp, job = _facts()
    from backend.reliable_log_keys import reliable_log_key
    body = b"verified host batch"
    digest = sha256(body).hexdigest()
    key = reliable_log_key(str(job.id), "exact", "stdout", digest, 0)
    port.write_immutable(key, body, expected_sha256=digest)
    context = SimpleNamespace(storage=object(), has_permission=lambda _p: False)
    plugin = SimpleNamespace(context=context, plugin_id="training-core")
    api = _ObjectStorageApi(PluginCapabilityGateway(plugin, {}))
    with pytest.raises(PermissionError):
        api.read_immutable_many(((key,digest,len(body)),), timeout_seconds=10)
    context.has_permission = lambda p: p == "plugin.storage.guarded.read"
    assert api.read_immutable_many(((key,digest,len(body)),), timeout_seconds=10) == (body,)
    with pytest.raises(PluginConflictError):
        api.read_immutable_many(tuple((key,digest,len(body)) for _ in range(65)), timeout_seconds=10)
    with pytest.raises(PluginConflictError):
        api.read_immutable_many((("guarded/../foreign",digest,len(body)),), timeout_seconds=10)
    with pytest.raises(PluginConflictError):
        api.read_immutable_many(((key,digest,len(body)),), timeout_seconds=16)
    plugin.plugin_id = "not-training-core"
    with pytest.raises(PluginUnavailableError):
        api.read_immutable_many(((key,digest,len(body)),), timeout_seconds=10)



def test_receipt_seek_is_bounded_during_actual_concurrent_append(monkeypatch, guarded):
    from concurrent.futures import ThreadPoolExecutor
    from django.db import close_old_connections
    from src.plugin_sdk.data import RepositoryClient
    from backend.services.log_ingest_v3 import LogIngestV3Service
    from backend.services.reliable_logs import ReliableLogStore, ReliableOutputScope
    from backend.repositories.log_ingest import LogIngestRepository
    from backend.reliable_log_keys import reliable_log_key
    F.bind_declared_worker_plugin(monkeypatch)
    _, deps = guarded
    project, _, job = _facts()
    data = _client()
    store = ReliableLogStore(data, LogIngestRepository(data), deps)
    scope = ReliableOutputScope(str(job.id), 'execution-1', 'node-1', 'venv')
    store.open(scope)
    frame = _frame(job, 'execution-1', 'node-1', 0, 'stdout', 0, b'original guarded line\n')
    _store_pre_cutover_receipt(job, frame, deps, log_sequence=0)
    cursor = F.get_model('TrainingReliableOutputCursor').objects.get(job_id=job.id)
    model = F.get_model('TrainingReliableOutputReceipt')
    empty = sha256(b'').hexdigest()
    def insert_empty(start, stop):
        # Actual committed metadata on a distinct PostgreSQL connection, no synthetic protected object data.
        close_old_connections()
        try:
            model.objects.bulk_create([model(id=uuid4(), idempotency_key=f'seek-{job.id}-{seq}',
                cursor_id=cursor.id, project_id=project.id, job_id=job.id, sequence=seq,
                stream='stdout', stream_offset=len(frame.redacted), byte_size=0, prefix_length=0,
                prefix_digest=empty, tail_digest=empty, raw_digest=empty, redacted_digest=empty,
                object_key=reliable_log_key(str(job.id),'execution-1','stdout',empty,len(frame.redacted)),
                state='committed') for seq in range(start, stop)])
        finally:
            close_old_connections()
    insert_empty(1, 501)
    original = RepositoryClient.list
    queries = []
    def read_with_append(self, query):
        page = original(self, query)
        if any(f.field == 'cursor_id' and str(f.value)==str(cursor.id) for f in query.filters):
            queries.append(query)
            if len(queries) <= 2:
                with ThreadPoolExecutor(max_workers=1) as executor:
                    executor.submit(insert_empty, 501 + (len(queries)-1)*500, 501+len(queries)*500).result(timeout=15)
            else:
                pytest.fail('seek exceeded two bounded queries despite continuous appended tail')
        return page
    monkeypatch.setattr(RepositoryClient, 'list', read_with_append)
    result = LogIngestV3Service(data,deps)._receipt_history(str(job.id),str(project.id),'execution-1','all',501,4*1024*1024)
    assert [item['seq'] for item in result['chunks']] == list(range(501))
    assert result['chunks'][0]['text'] == frame.redacted.decode()
    assert result['total_chunks'] == 501 and result['returned_chunks'] == 501 and not result['truncated']
    assert len(queries)==2 and all(query.page==1 for query in queries)
    assert any(f.field=='sequence' and f.operator=='lt' and f.value==1 for f in queries[1].filters)
    assert model.objects.filter(cursor_id=cursor.id).count()==1501
