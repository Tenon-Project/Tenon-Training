"""Real PG Core schedule transitions, isolated RustFS bytes, controlled Runner transport."""
from types import SimpleNamespace
from uuid import uuid4
from datetime import datetime, timezone
import importlib
import hashlib
import os
import time

import pytest
from django.conf import settings
from django.db import connection
from src.apps.workers.task_queue import TaskQueue
import training_core_test_factories as F
from test_dataset_runner_archive import context, make_fixture, claim, warm, ds

pytestmark = pytest.mark.django_db(transaction=True)


def test_real_pg_scheduler_pending_then_dispatch_verified_rustfs(context, monkeypatch):
    if os.getenv("TENON_ARCHIVE_RUSTFS_TEST") != "1":
        pytest.skip("requires isolated RustFS")
    assert connection.vendor == "postgresql"
    assert settings.S3["ENDPOINT"] == "127.0.0.1:58251"
    assert settings.S3["BUCKET"] == "archive-rebase-20261229-0318"
    from backend.inprocess_api import call_core_api
    from backend.services import job_query
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.scheduler_live_v3 import run_scheduler_tick_v3
    actual = importlib.import_module(".dataset_runner_archive", job_query.__package__)
    memory, _ = context
    project, version = make_fixture(memory)
    F.make_user_pool(user_id=81, total="100")
    exp = F.make_experiment(project_id=project.id, created_by_id=81)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=81,
        kind="docker", spec={"docker_image": "python:3.13"})
    job = F.get_model("TrainingJob").objects.create(
        id=uuid4(), project_id=project.id, experiment_id=exp.id, submitted_by_user_id=81,
        state="queued", runner_kind="docker", env_preset_version_id=env.id,
        dataset_version_ids_json=[str(version.id)], entrypoint="train.py",
        gpu_request_json={"count": 1, "kind": "gpu", "vendor": "nvidia", "model": "Tesla P4", "min_memory_gb": 0},
        node_constraint_json={"compute": {"cpu_cores": 4, "memory_gib": 8}},
        max_runtime_seconds=3600, idempotency_key="archive-scheduler-" + uuid4().hex,
        estimated_gpu_hours="1", reserved_gpu_hours="1",
    )
    plugin = actual.ds._storage_plugin()
    repo = SchedulerDataRepository(plugin.ctx.data)
    repo.enqueue_queue_entry(job_id=str(job.id), priority=10)
    node = str(uuid4())
    repo.save_gpu_device({
        "node_uuid": node, "accelerator_id": "gpu-0", "vendor": "nvidia", "model": "Tesla P4",
        "accelerator_backend": "cuda", "architecture": "pascal", "generation": "p4",
        "sdk_family": "cuda", "sdk_version": "", "compute_capability": "6.1",
        "total_memory_bytes": 8 * 1024**3, "mig_enabled": False, "mig_parent_id": None,
        "mig_profile": None, "state": "online",
    })
    monkeypatch.setattr(plugin, "get_inventory_nodes", lambda: (
        SimpleNamespace(node_id=node, status="online", cpu_model="Isolated test CPU", cpu_count=32,
                        memory_bytes=64*1024**3, architecture="x86_64", os_family="linux"),
    ), raising=False)
    monkeypatch.setattr(plugin, "host_resolve_runner", lambda kind: "training-runner-docker" if kind == "docker" else None)
    # Transport stub only: validate actual scheduler identity/state and
    # complete verified delivery descriptor. No claim of a real GPU process.
    delegated = []
    def issue(**kwargs):
        assert kwargs["target_plugin_id"] == "training-runner-docker"
        assert kwargs["final_user_id"] == 81
        assert kwargs["project_ids"] == (str(project.id),)
        return SimpleNamespace(reference="test-delegation")
    monkeypatch.setattr(plugin, "host_issue_invocation_delegation", issue, raising=False)
    def runner(plugin_id, api_name, reference, purpose, payload):
        assert plugin_id == "training-runner-docker" and api_name == "training.runner.dispatch.v3"
        assert reference == "test-delegation" and purpose.startswith("training-dispatch:")
        delegated.append(payload)
        ref = payload["job_spec"]["dataset_version_refs"][0]
        assert ref["archive_format"] == "tar" and ref["volumes"]
        dispatch_id = payload["dispatch_id"]
        F.get_model("TrainingJobAttempt").objects.create(
            id=uuid4(), job_id=job.id, project_id=project.id, experiment_id=exp.id,
            attempt_no=1, runner_kind="docker", runner_exec_handle="dispatch-" + dispatch_id,
            state="running",
        )
        return {"dispatch_id": dispatch_id, "job_id": str(job.id), "runner_kind": "docker",
                "runner_plugin_id": plugin_id, "exec_handle_id": "dispatch-"+dispatch_id,
                "resource_id": "test-container-" + dispatch_id, "node_uuid": node}
    monkeypatch.setattr(plugin, "call_plugin_api_delegated", runner, raising=False)
    from minio import Minio
    client = Minio(settings.S3["ENDPOINT"], access_key=settings.S3["ACCESS_KEY"],
                  secret_key=settings.S3["SECRET_KEY"], secure=False)
    if not client.bucket_exists(settings.S3["BUCKET"]):
        client.make_bucket(settings.S3["BUCKET"])
    with F.sdk_call_context(caller_plugin_id="training-core", capability="plugin.worker",
                            callable_name="training_core.execute_cycle") as sdk:
        storage = sdk.object_storage
        monkeypatch.setattr(actual.ds, "_sdk_storage", lambda _: storage)
        for key, data in memory.objects.items():
            storage.write(key, data, content_type="application/octet-stream")
        first = run_scheduler_tick_v3(plugin, {}, now=datetime.now(timezone.utc), call_training_core=call_core_api)
        assert first["prepared"] == first["dispatched"] == 0
        assert repo.get_queue_entry_by_job(str(job.id)).state == "waiting"
        assert repo.get_queue_entry_by_job(str(job.id)).attempts == 0
        assert not delegated
        assert not F.get_model("GpuAllocation").objects.filter(job_id=job.id).exists()
        delivery = claim()
        assert actual.worker(delivery.task["payload"])["status"] == "ready"
        TaskQueue.acknowledge(delivery)
        wake = TaskQueue.claim("plugin-execution", timeout=1)
        assert wake is not None and wake.task["task_type"] == "training_core.execute_cycle"
        assert wake.task["payload"] == {}
        second = run_scheduler_tick_v3(plugin, {}, now=datetime.now(timezone.utc), call_training_core=call_core_api)
        print("real_pg_scheduler_stats", second)
        assert second["prepared"] == 1 and second["dispatched"] == 1
        TaskQueue.acknowledge(wake)
        assert len(delegated) == 1
        ref = delegated[0]["job_spec"]["dataset_version_refs"][0]
        volumes = ref["volumes"]
        assert len(volumes) == 1
        assert volumes[0]["size_bytes"] > 0 and len(volumes[0]["sha256"]) == 64
        job.refresh_from_db()
        assert job.state == "running"
        assert repo.get_queue_entry_by_job(str(job.id)).state == "dispatched"
        assert F.get_model("GpuAllocation").objects.filter(job_id=job.id, state__in=["reserved","active"]).count() == 1
