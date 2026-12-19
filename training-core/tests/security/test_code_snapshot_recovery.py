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


def failed_default_snapshot(plugin, project, *, user_id=131, ref="main"):
    from backend.repositories.code_delivery import CodeDeliveryRepository

    repo = CodeDeliveryRepository(plugin.ctx.data)
    remote = F.get_model("CodeRepository").objects.create(
        project_id=project.id, created_by_id=131, external_id=str(uuid4()),
        url=f"ssh://git@git.example.test/team/demo-{uuid4()}.git", default_branch="main",
    )
    row, created = repo.create_git_snapshot(
        repo.repository_by_internal(str(remote.id)), ref=ref, created_by_id=user_id, deduplicate=True,
    )
    assert created
    repo.mark_snapshot_enqueue_failed(row.id, error="empty repository")
    F.get_model("CodeSnapshot").objects.filter(pk=row.id).update(updated_at=timezone.now() - timedelta(minutes=20))
    return remote, row


def test_failed_default_snapshot_rebuilds_without_replaying_repository_event(recovery):
    from backend.services.code_snapshot_worker_v3 import (
        CodeSnapshotWorkerDependencies, CodeSnapshotWorkerV3Service, CredentialBinding, SourceArchive,
    )

    service, plugin, calls = recovery
    remote, failed = failed_default_snapshot(plugin, F.make_project(owner_user_id=131))
    assert service.reconcile_code_snapshots({}) == {"claimed": 1, "enqueued": 1, "failed": 0}
    assert len(calls) == 1
    payload = calls[0][2]
    assert payload["snapshot_id"] != failed.id
    assert service.reconcile_code_snapshots({})["claimed"] == 0
    worker = CodeSnapshotWorkerV3Service(plugin.ctx.data, CodeSnapshotWorkerDependencies(
        create_git_archive=lambda **kwargs: SourceArchive("code/archive.tar.gz", "d" * 64, 123, "a" * 40),
        storage_head_size=lambda key: None, storage_sha256=lambda key: "",
        storage_delete=lambda key: None, resolve_credential=lambda *args: None,
        revoke_credential=lambda binding: None,
        resolve_managed_credential=lambda claim: CredentialBinding("project", "key", "token"),
        finish_managed_source=lambda claim: None,
    ))
    assert worker.materialize(payload, now=timezone.now())["status"] == "ready"
    rows = F.get_model("CodeSnapshot").objects.filter(repository_id=remote.pk)
    assert rows.get(pk=failed.id).status == "failed"
    assert rows.get(pk=payload["snapshot_id"]).commit_sha == "a" * 40
    assert service.reconcile_code_snapshots({})["claimed"] == 0
    assert rows.count() == 2


def test_bootstrap_recovery_backoff_and_new_default_branch_commit(recovery, monkeypatch):
    from backend.services import code_commits, code_delivery

    service, plugin, calls = recovery
    monkeypatch.setattr(code_delivery, "_get_plugin", lambda: plugin)
    project = F.make_project(owner_user_id=131)
    remote, _ = failed_default_snapshot(plugin, project)
    rows = F.get_model("CodeSnapshot").objects.filter(repository_id=remote.pk)
    for age in (20, 61, 361):
        rows.update(updated_at=timezone.now() - timedelta(minutes=age))
        assert service.reconcile_code_snapshots({})["claimed"] == 1
        rows.filter(pk=calls[-1][2]["snapshot_id"]).update(status="failed", updated_at=timezone.now())
        assert service.reconcile_code_snapshots({})["claimed"] == 0
    rows.update(updated_at=timezone.now() - timedelta(days=1))
    assert service.reconcile_code_snapshots({})["claimed"] == 0
    code_commits._upsert_branch(
        project_id=str(project.pk), repository_id=str(remote.external_id), name="main", is_default=True,
        head_sha="c" * 40,
    )
    assert service.reconcile_code_snapshots({})["claimed"] == 1
    assert len(calls) == 4
    rows.filter(pk=calls[-1][2]["snapshot_id"]).update(status="failed", updated_at=timezone.now())
    code_commits._upsert_branch(
        project_id=str(project.pk), repository_id=str(remote.external_id), name="main", is_default=True,
        head_sha="c" * 40,
    )
    assert service.reconcile_code_snapshots({})["claimed"] == 0


def test_bootstrap_recovery_rejects_unrelated_failed_snapshots(recovery):
    service, plugin, calls = recovery
    project = F.make_project(owner_user_id=131)
    failed_default_snapshot(plugin, project, user_id=9876)
    F.add_member(project.pk, 9877, role="viewer")
    failed_default_snapshot(plugin, project, user_id=9877)
    failed_default_snapshot(plugin, F.make_project(owner_user_id=131, archived=True))
    failed_default_snapshot(plugin, project, ref="a" * 40)
    inactive, _ = failed_default_snapshot(plugin, project)
    inactive.status = "archived"
    inactive.save()
    _, wrong = failed_default_snapshot(plugin, project)
    F.get_model("CodeSnapshot").objects.filter(pk=wrong.id).update(project_id=F.make_project(owner_user_id=132).id)
    assert service.reconcile_code_snapshots({})["claimed"] == 0
    assert not calls


def test_failed_bootstrap_replay_and_enqueue_loss_do_not_duplicate_snapshots(recovery, monkeypatch):
    from backend.repositories.code_delivery import CodeDeliveryRepository

    service, plugin, calls = recovery
    remote, _ = failed_default_snapshot(plugin, F.make_project(owner_user_id=131))
    repo = CodeDeliveryRepository(plugin.ctx.data)
    candidate, = repo.failed_bootstrap_candidates(now=timezone.now(), limit=10)
    with monkeypatch.context() as patch:
        def unavailable(*args, **kwargs):
            assert not connection.in_atomic_block
            raise RuntimeError("queue unavailable")

        patch.setattr(plugin, "host_enqueue_task", unavailable)
        assert service.reconcile_code_snapshots({}) == {"claimed": 1, "enqueued": 0, "failed": 1}
    assert repo.retry_first_snapshot(candidate, now=timezone.now()) is None
    rows = F.get_model("CodeSnapshot").objects.filter(repository_id=remote.pk)
    pending = rows.get(status="pending")
    rows.filter(pk=pending.id).update(updated_at=timezone.now() - timedelta(minutes=20))
    assert service.reconcile_code_snapshots({"limit": 1}) == {"claimed": 1, "enqueued": 1, "failed": 0}
    assert calls[0][2] == {"snapshot_id": str(pending.id)}
    assert rows.count() == 2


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
