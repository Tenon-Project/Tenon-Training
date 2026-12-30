"""Real Core/PG regression: dashboard/orphan and gang discovery cannot materialize datasets."""
from datetime import datetime, timezone
from uuid import uuid4
import hashlib

import pytest

import training_core_test_factories as F

pytestmark = pytest.mark.django_db(transaction=True)


def test_real_core_single_candidate_orphan_and_gang_discovery_no_dataset_tar(monkeypatch):

    plugin = F.bind_declared_worker_plugin(monkeypatch)
    from backend.inprocess_api import call_core_api
    from backend.services import dataset
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.gang_live_v3 import dispatch_waiting_gangs_v3
    from backend.scheduler.services.workers_live_v3 import scan_queue_orphans_handler_v3
    project = F.make_project(owner_user_id=81)
    version = F.make_dataset_version(project_id=project.id, created_by_id=81)
    digest = hashlib.sha256(b"file fixture").hexdigest()
    File = F.get_model("DatasetFile")
    File.objects.bulk_create([
        File(id=uuid4(), version_id=version.id, path=f"images/{n:05}.txt",
             size_bytes=12, mime_type="text/plain", blob_hash=digest, is_symlink=False)
        for n in range(12005)
    ], batch_size=500)
    exp = F.make_experiment(project_id=project.id, created_by_id=81)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=81)
    job = F.get_model("TrainingJob").objects.create(id=uuid4(), project_id=project.id,
        experiment_id=exp.id, submitted_by_user_id=81, state="queued", runner_kind="venv",
        env_preset_version_id=env.id, dataset_version_ids_json=[str(version.id)],
        gpu_request_json={"count": 1, "kind": "gpu"}, max_runtime_seconds=3600,
        node_constraint_json={"compute": {"cpu_cores": 4, "memory_gib": 8}},
        entrypoint="train.py", idempotency_key="lightweight-test-" + uuid4().hex)
    repo = SchedulerDataRepository(plugin.ctx.data)
    repo.enqueue_queue_entry(job_id=str(job.id), priority=10)
    calls = []
    def prohibited(*args, **kwargs):
        calls.append("materialization")
        raise RuntimeError("test sentinel: full runner materialization")
    monkeypatch.setattr(dataset, "build_runner_dataset_refs", prohibited)
    with F.sdk_call_context(caller_plugin_id="training-core", capability="plugin.worker",
                            callable_name="training_core.execute_cycle"):
        stats = dispatch_waiting_gangs_v3(plugin, repo, call_training_core=call_core_api,
            now=datetime(2030, 1, 1, tzinfo=timezone.utc))
        assert stats["scanned"] >= 1 and stats["gangs"] == stats["dispatched"] == 0
        report = scan_queue_orphans_handler_v3(plugin, {"dry_run": True})
        assert report["scanned"] >= 1 and report["orphaned"] == report["cleaned"] == report["errors"] == 0
        assert calls == []
        assert repo.get_queue_entry_by_job(str(job.id)).state == "waiting"
        assert not F.get_model("GpuAllocation").objects.filter(job_id=job.id).exists()
        # Red control: true dispatch needs full runner data, and still enters
        # original authorized materialization path when explicitly requested.
        with pytest.raises(RuntimeError, match="test sentinel"):
            call_core_api("training.job.get", job_id=str(job.id), include_dataset_refs=True)
        assert calls == ["materialization"]
