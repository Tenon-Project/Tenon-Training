"""Actual concurrent submission regression through the real Host transaction."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal
from threading import Barrier, local

import pytest

pytestmark = pytest.mark.postgresql
from django.db import close_old_connections, connection, connections

import training_core_test_factories as F


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("project_total,user_total,expected", [("2", "2", 2), ("0.5", "2", 1), ("2", "0.5", 1)])
def test_two_parallel_submissions_reserve_and_enqueue_once_each(monkeypatch, project_total, user_total, expected):
    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL row locks and read-committed concurrency")
    F.bind_declared_worker_plugin(monkeypatch)
    F.make_user_pool(user_id=71, total=user_total, reserved="0", used="0")
    project = F.make_project(owner_user_id=71, pool_total=project_total)
    exp = F.make_experiment(project_id=project.id, created_by_id=71)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=71)
    spec = F.make_job_spec(
        project_id=project.id, experiment_id=exp.id, env_version_id=env.id,
        gpu_count=1, runtime_seconds=1800, idempotency_key="parallel-one",
    )

    from backend.services.submission import SubmissionService
    from src.apps.plugin.core.data_repository import PluginDataRepository

    barrier = Barrier(2, timeout=10)
    thread_state = local()
    original_update = PluginDataRepository._update

    def synchronize_project_reservation(repo, grant, request):
        # Both requests have read the same budget version by this point.
        # The real PostgreSQL transaction and Host CAS decide the winner.
        if (
            grant.name == "Project"
            and "pool_reserved_gpu_hours" in request.payload.changes
            and not getattr(thread_state, "arrived", False)
        ):
            thread_state.arrived = True
            barrier.wait()
        return original_update(repo, grant, request)

    monkeypatch.setattr(PluginDataRepository, "_update", synchronize_project_reservation)

    def submit(one_spec):
        close_old_connections()
        try:
            return SubmissionService.submit(F.actor(71), one_spec)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(submit, spec)
        second = workers.submit(submit, replace(spec, idempotency_key="parallel-two"))
        results, errors = [], []
        from backend.exceptions import InsufficientProjectQuota, InsufficientUserQuota
        for future in (first, second):
            try:
                results.append(future.result(timeout=30))
            except (InsufficientProjectQuota, InsufficientUserQuota) as exc:
                errors.append(exc)

    assert len({result.job_id for result in results}) == expected
    assert len(errors) == 2 - expected
    if errors:
        assert isinstance(errors[0], InsufficientProjectQuota if project_total == '0.5' else InsufficientUserQuota)
    assert all(result.state == "queued" and not result.idempotency_replay for result in results)
    project.refresh_from_db()
    pool = F.get_model("UserResourcePool").objects.get(user_id=71)
    assert project.pool_reserved_gpu_hours == pool.reserved_this_cycle == Decimal("0.500000") * expected
    assert F.get_model("TrainingJob").objects.filter(project_id=project.id).count() == expected
    assert F.get_model("JobOutboxEvent").objects.filter(
        project_id=project.id, event_type="training.job.submitted",
    ).count() == expected


@pytest.mark.django_db(transaction=True)
def test_parallel_git_snapshot_preparation_reuses_single_pending_snapshot(monkeypatch):
    """Reproduce the fresh-Git-commit submission race at the actual Host CAS."""
    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL row locks and read-committed concurrency")
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    project = F.make_project(owner_user_id=72, pool_total="2")
    repository = F.get_model("CodeRepository").objects.create(
        project_id=project.id, created_by_id=72,
        url="https://github.com/example/fresh-snapshot.git", default_branch="main",
    )
    from backend.repositories.code_delivery import CodeDeliveryRepository
    from src.apps.plugin.core.data_repository import PluginDataRepository

    barrier = Barrier(2, timeout=10)
    thread_state = local()
    original_update = PluginDataRepository._update

    def synchronize_scope_touch(repo, grant, request):
        if (
            grant.name == "Project"
            and "membership_version" in request.payload.changes
            and not getattr(thread_state, "arrived", False)
        ):
            thread_state.arrived = True
            barrier.wait()
        return original_update(repo, grant, request)

    monkeypatch.setattr(PluginDataRepository, "_update", synchronize_scope_touch)

    def prepare():
        close_old_connections()
        try:
            repo = CodeDeliveryRepository(plugin.ctx.data)
            record = repo.repository(str(repository.id))
            return repo.create_git_snapshot(
                record, ref="a" * 40, commit_sha="a" * 40,
                created_by_id=72, deduplicate=True,
            )
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(prepare) for _ in range(2)]
        results = [future.result(timeout=30) for future in futures]

    assert len({snapshot.id for snapshot, _ in results}) == 1
    assert sum(created for _, created in results) == 1
    assert all(snapshot.status == "pending" for snapshot, _ in results)
    assert F.get_model("CodeSnapshot").objects.filter(
        project_id=project.id, repository_id=repository.id, commit_sha="a" * 40,
    ).count() == 1
