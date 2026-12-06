from datetime import timedelta
from uuid import uuid4

import pytest
from django.db import connection
from django.utils import timezone

import training_core_test_factories as F

pytestmark = [pytest.mark.security, pytest.mark.django_db(transaction=True)]


def test_recovery_scheduler_registration_uses_a_bounded_single_instance_worker():
    from training_core_manifest_utils import effective_manifest
    jobs = {row['id']: row for row in effective_manifest()['scheduler_jobs']}
    job = jobs['code-snapshot-recovery']
    assert job['single_instance'] is True
    assert job['task_type'] == 'training_core.recover_code_snapshots'
    assert job['schedule'] == {'interval_seconds': 60}
    assert job['payload'] == {'limit': 100}


def snapshot(project_id, status='pending', *, age=20):
    object_key = 'code-uploads/' + str(uuid4()) + '/source.zip'
    upload = F.get_model('CodeUploadPackage').objects.create(project_id=project_id,
        upload_id=str(uuid4()), object_key=object_key, source_filename='source.zip',
        created_by_id=131, status='verifying', size_bytes=12)
    row = F.get_model('CodeSnapshot').objects.create(project_id=project_id,
        source_kind='upload', upload_package_id=upload.pk, created_by_id=131, status=status,
        object_key=object_key, size_bytes=12)
    F.get_model('CodeSnapshot').objects.filter(pk=row.pk).update(updated_at=timezone.now() - timedelta(minutes=age))
    row.refresh_from_db()
    return row


@pytest.fixture
def recovery(monkeypatch):
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    from backend.services import code_snapshot_recovery
    calls = []

    def enqueue(queue, task_type, payload, *, idempotency_key):
        assert not connection.in_atomic_block
        calls.append((queue, task_type, payload, idempotency_key))
        return str(uuid4())

    monkeypatch.setattr(plugin, 'host_enqueue_task', enqueue)
    return code_snapshot_recovery, plugin, calls


def test_only_stale_unfinished_snapshots_are_requeued_and_replay_is_throttled(recovery):
    service, _, calls = recovery
    project = F.make_project(owner_user_id=131)
    pending = snapshot(project.id)
    running = snapshot(project.id, 'running')
    ignored = [snapshot(project.id, status, age=age) for status, age in
        [('ready', 20), ('failed', 20), ('pending', 1), ('running', 1)]]
    result = service.reconcile_code_snapshots({})
    assert result == {'claimed': 2, 'enqueued': 2, 'failed': 0}
    assert {call[2]['snapshot_id'] for call in calls} == {str(pending.id), str(running.id)}
    assert all(call[0] == 'default' and call[1] == 'training_core.code_snapshot.materialize' for call in calls)
    assert len({call[3] for call in calls}) == 2
    assert service.reconcile_code_snapshots({}) == {'claimed': 0, 'enqueued': 0, 'failed': 0}
    assert len(calls) == 2
    for row in (pending, running):
        previous = row.version
        key = row.object_key
        row.refresh_from_db()
        assert row.version == previous + 1 and row.status == 'pending' and row.object_key == key
    for row in ignored:
        previous = row.version
        row.refresh_from_db()
        assert row.version == previous


def test_enqueue_failure_remains_recoverable_and_does_not_block_siblings(recovery, monkeypatch):
    service, plugin, calls = recovery
    project = F.make_project(owner_user_id=131)
    rows = [snapshot(project.id), snapshot(project.id)]
    enqueue = plugin.host_enqueue_task
    attempts = []

    def flaky(*args, **kwargs):
        attempts.append(kwargs['idempotency_key'])
        if len(attempts) == 1:
            raise RuntimeError('token-must-not-appear-in-logs')
        return enqueue(*args, **kwargs)

    messages = []
    monkeypatch.setattr(plugin, 'host_enqueue_task', flaky)
    monkeypatch.setattr(service.Log, 'warning', messages.append)
    assert service.reconcile_code_snapshots({}) == {'claimed': 2, 'enqueued': 1, 'failed': 1}
    assert len(calls) == 1 and 'token-must-not-appear-in-logs' not in str(messages)
    for row in rows:
        row.refresh_from_db()
        assert row.status == 'pending'
    F.get_model('CodeSnapshot').objects.filter(id__in=[row.id for row in rows]).update(
        updated_at=timezone.now() - timedelta(minutes=20))
    assert service.reconcile_code_snapshots({}) == {'claimed': 2, 'enqueued': 2, 'failed': 0}
    assert len(set(attempts)) == 4


def test_completed_snapshot_wins_a_race_with_recovery(recovery, monkeypatch):
    service, _, calls = recovery
    from backend.repositories.code_delivery import CodeDeliveryRepository
    row = snapshot(F.make_project(owner_user_id=131).id)
    original = CodeDeliveryRepository.claim_snapshot_recovery

    def completed(repository, candidate, **kwargs):
        F.get_model('CodeSnapshot').objects.filter(pk=row.pk).update(status='ready')
        return original(repository, candidate, **kwargs)

    monkeypatch.setattr(CodeDeliveryRepository, 'claim_snapshot_recovery', completed)
    assert service.reconcile_code_snapshots({}) == {'claimed': 0, 'enqueued': 0, 'failed': 0}
    assert calls == []
    row.refresh_from_db()
    assert row.status == 'ready'


def test_recovery_claim_rejects_a_stale_cas_candidate(recovery):
    _, plugin, calls = recovery
    from backend.repositories.code_delivery import CodeDeliveryRepository
    repository = CodeDeliveryRepository(plugin.ctx.data)
    row = snapshot(F.make_project(owner_user_id=131).id)
    cutoff = timezone.now() - timedelta(minutes=10)
    candidate, = repository.stale_snapshot_candidates(cutoff=cutoff, limit=1)
    assert repository.claim_snapshot_recovery(candidate, cutoff=cutoff) is not None
    assert repository.claim_snapshot_recovery(candidate, cutoff=cutoff) is None
    row.refresh_from_db()
    assert row.version == candidate.version + 1 and calls == []


def test_recovery_batch_is_bounded_and_oldest_first(recovery):
    service, _, calls = recovery
    project = F.make_project(owner_user_id=131)
    old = snapshot(project.id, age=30)
    snapshot(project.id, age=20)
    assert service.reconcile_code_snapshots({'limit': 1}) == {'claimed': 1, 'enqueued': 1, 'failed': 0}
    assert calls[0][2] == {'snapshot_id': str(old.id)}


def test_expired_running_claim_can_be_materialized_immediately_after_recovery(recovery):
    service, plugin, calls = recovery
    from backend.services.code_snapshot_worker_v3 import CodeSnapshotWorkerDependencies, CodeSnapshotWorkerV3Service
    row = snapshot(F.make_project(owner_user_id=131).id, 'running')
    assert service.reconcile_code_snapshots({}) == {'claimed': 1, 'enqueued': 1, 'failed': 0}
    worker = CodeSnapshotWorkerV3Service(plugin.ctx.data, CodeSnapshotWorkerDependencies(
        create_git_archive=lambda **kwargs: None, storage_head_size=lambda key: 12,
        storage_sha256=lambda key: 'a' * 64, storage_delete=lambda key: None,
        resolve_credential=lambda project, secret: None, revoke_credential=lambda binding: None))
    result = worker.materialize(calls[0][2], now=timezone.now())
    assert result['status'] == 'ready'
    row.refresh_from_db()
    assert row.status == 'ready' and row.content_hash == 'a' * 64
    assert F.get_model('CodeUploadPackage').objects.get(pk=row.upload_package_id).status == 'ready'


@pytest.mark.parametrize('payload', [[], False, {'actor_user_id': 1}, {'project_id': str(uuid4())},
    {'limit': 0}, {'limit': 101}, {'limit': True}, {'limit': '1'}])
def test_recovery_rejects_unknown_fields_and_invalid_limits(recovery, payload):
    service, _, calls = recovery
    from backend.exceptions import ValidationError
    with pytest.raises(ValidationError):
        service.reconcile_code_snapshots(payload)
    assert calls == []
