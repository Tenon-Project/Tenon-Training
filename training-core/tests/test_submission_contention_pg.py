from statistics import median
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from time import perf_counter
from uuid import uuid4

import pytest
from django.db import connection, connections

from backend.repositories.submission import SubmissionUnitOfWork, SubmissionWrite
from test_guarded_owned_purge_db import _client
import training_core_test_factories as F


@pytest.mark.django_db(transaction=True)
@pytest.mark.postgresql
@pytest.mark.parametrize("projects", [1, 5])
def test_concurrent_cpu_submissions(projects, monkeypatch):
    if connection.vendor != "postgresql":
        pytest.skip("需要 PostgreSQL 行锁")
    F.make_user_pool(user_id=7)
    scopes = []
    for _ in range(projects):
        project = F.make_project(owner_user_id=7)
        exp = F.make_experiment(project_id=project.id)
        env = F.make_env_preset_version(project_id=project.id)
        scopes.append((str(project.id), str(exp.id), str(env.id)))
    writes = []
    for i in range(50):
        pid, exp, env = scopes[i % projects]
        writes.append(SubmissionWrite(
            project_id=pid, submitted_by_user_id=7, estimated_gpu_hours=Decimal(0),
            runner_kind="venv", node_constraint={}, idempotency_key=str(uuid4()),
            outbox_payload={"project_id": pid},
            job_values={"project_id": pid, "experiment_id": exp, "env_preset_version_id": env,
                        "submitted_by_user_id": 7, "state": "queued", "entrypoint": "train.py",
                        "gpu_request_json": {"kind": "cpu", "count": 0}, "max_runtime_seconds": 600,
                        "estimated_gpu_hours": Decimal(0), "reserved_gpu_hours": Decimal(0),
                        "repro_bundle_json": {}},
        ))
    gate = Barrier(50, timeout=60)
    from src.plugin_sdk.data import RepositoryClient

    waits = []
    locked_read = RepositoryClient.get_for_update

    def measured_read(self, **kwargs):
        start = perf_counter()
        try:
            return locked_read(self, **kwargs)
        finally:
            waits.append(perf_counter() - start)

    monkeypatch.setattr(RepositoryClient, "get_for_update", measured_read)

    def submit(write):
        uow = SubmissionUnitOfWork(_client())
        try:
            gate.wait()
            start = perf_counter()
            result = uow.submit(write)
            elapsed = perf_counter() - start
            replay = uow.submit(write)
            assert replay.replayed and replay.id == result.id
            return result.id, elapsed
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=50) as executor:
        results = list(executor.map(submit, writes))
    ids = {key for key, _ in results}
    assert len(ids) == 50
    assert F.get_model("TrainingJob").objects.filter(pk__in=ids).count() == 50
    assert F.get_model("JobOutboxEvent").objects.filter(
        aggregate_id__in=ids, event_type="training.job.submitted").count() == 50
    assert len(waits) == 50
    print("PROFILE get_for_update", len(waits), "median", median(waits), "p95", sorted(waits)[47])
    print("SubmissionUnitOfWork.submit", projects, len(ids), "p95", sorted(t for _, t in results)[47])
