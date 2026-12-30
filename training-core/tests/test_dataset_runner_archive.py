"""Real declared data/Redis queue and bounded dataset runner archive proof."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
from pathlib import Path
import tarfile
import time
from types import SimpleNamespace
from uuid import uuid4

from django.db import close_old_connections
import pytest

import training_core_test_factories as F
from backend.services import dataset as ds
from backend.services import dataset_runner_archive as warm
from backend.exceptions import IDORError
from src.apps.workers.task_queue import TaskQueue
from src.plugin_sdk.data import DataFilter, DataQuery, UpdateRecord
from test_dataset_tar_delivery import _MemoryStorage

pytestmark = pytest.mark.django_db(transaction=True)
_REAL_NOTIFY = warm._notify


class CountingStorage(_MemoryStorage):
    def __init__(self):
        super().__init__()
        self.cas_reads = 0
        self.cas_heads = 0
        self.writes = 0

    def read_range(self, key, *, offset, length):
        if key.startswith("cas/"):
            self.cas_reads += 1
        return super().read_range(key, offset=offset, length=length)

    def head(self, key):
        if key.startswith("cas/"):
            self.cas_heads += 1
        return super().head(key)

    def write(self, key, data, **kwargs):
        self.writes += 1
        return super().write(key, data, **kwargs)

    def list(self, prefix):
        return [SimpleNamespace(key=k) for k in list(self.objects) if k.startswith(prefix)]


@pytest.fixture
def context(monkeypatch):
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    storage = CountingStorage()
    monkeypatch.setattr(ds, "_sdk_storage", lambda _: storage)
    monkeypatch.setenv("TENON_WORKER_QUEUE_NAMESPACE", "archive-test-" + uuid4().hex)
    notifications = []
    monkeypatch.setattr(warm, "_notify", notifications.append)
    # Use the real Redis queue, retaining its actual coalescing and delivery.
    monkeypatch.setattr(plugin, "host_enqueue_task", lambda queue, task_type, payload, **kwargs:
                        TaskQueue.enqueue(queue, task_type, payload, **kwargs))
    return storage, notifications


def make_fixture(storage, count=513):
    project = F.make_project(owner_user_id=81)
    version = F.make_dataset_version(project_id=project.id, created_by_id=81)
    payload = b"small fixture"
    digest = hashlib.sha256(payload).hexdigest()
    storage.objects[ds._cas_object_key(digest)] = payload
    File = F.get_model("DatasetFile")
    File.objects.bulk_create([
        File(id=uuid4(), version_id=version.id, path=f"images/{i:05}.txt",
             size_bytes=len(payload), mime_type="text/plain", blob_hash=digest,
             is_symlink=False) for i in range(count)
    ], batch_size=500)
    return project, version


def request(project, version):
    return warm.build_ready_refs(F.actor(81), [str(version.id)], project_id=str(project.id))


def all_rows(project):
    from src.plugin_sdk.data import DataFilter
    return warm._repo().list(DataQuery(filters=(DataFilter("project_id", "eq", str(project.id)),), page_size=10)).records


def claim():
    delivery = TaskQueue.claim(warm.QUEUE, timeout=1)
    assert delivery and delivery.task["task_type"] == warm.TASK_TYPE
    return delivery


def test_12005_files_no_blob_io_until_background_ready(context):
    storage, notifications = context

    project, version = make_fixture(storage, 12005)
    t = time.monotonic()
    with pytest.raises(warm.DatasetArchivePending):
        request(project, version)
    print("12005 pending request elapsed", time.monotonic() - t)
    assert not storage.cas_reads and not storage.cas_heads
    assert len(all_rows(project)) == 1
    first = claim()
    # Repeated scheduling demand does not create new archive rows or duplicate tasks.
    with pytest.raises(warm.DatasetArchivePending):
        request(project, version)
    assert TaskQueue.claim(warm.QUEUE, timeout=1) is None
    result = warm.worker(first.task["payload"])
    TaskQueue.acknowledge(first)
    assert result == {"status": "ready", "file_count": 12005}
    row = all_rows(project)[0]
    assert row.fields["state"] == "ready" and row.fields["attempts"] == 1
    assert "/warmup/" in row.fields["index_key"]
    reads, heads, writes = storage.cas_reads, storage.cas_heads, storage.writes
    assert reads == heads == 1
    t = time.monotonic()
    refs = request(project, version)
    print("12005 ready request elapsed", time.monotonic() - t)
    assert (storage.cas_reads, storage.cas_heads, storage.writes) == (reads, heads, writes)
    assert refs[0]["archive_format"] == "tar"
    count = 0
    for vol in refs[0]["volumes"]:
        stored = next(k for k in storage.objects if k.endswith(vol["object_key_hint"]))
        with tarfile.open(fileobj=io.BytesIO(storage.objects[stored])) as archive:
            for member in archive:
                assert archive.extractfile(member).read() == b"small fixture"
                count += 1
    assert count == 12005 and str(project.id) in notifications


def test_concurrent_authorized_demand_and_cross_project_rejection(context):
    storage, _ = context
    project, version = make_fixture(storage)
    other = F.make_project(owner_user_id=82)
    with pytest.raises(IDORError):
        warm.build_ready_refs(F.actor(82), [str(version.id)], project_id=str(other.id))
    assert not all_rows(project)
    def ask():
        try:
            with pytest.raises(warm.DatasetArchivePending):
                request(project, version)
        finally:
            close_old_connections()
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _: ask(), range(2)))
    assert len(all_rows(project)) == 1
    assert claim()
    assert TaskQueue.claim(warm.QUEUE, timeout=1) is None


def test_transient_archive_contention_defers_without_dispatch(context, monkeypatch):
    storage, _ = context
    project, version = make_fixture(storage)


    def locked(_):
        raise warm.PluginConflictError("conflict")

    with monkeypatch.context() as patch:
        patch.setattr(warm, "_archive_row", locked)
        with pytest.raises(warm.DatasetArchivePending):
            request(project, version)
        assert not all_rows(project)
        assert not storage.cas_reads and not storage.cas_heads
    with pytest.raises(warm.DatasetArchivePending):
        request(project, version)
    assert [row.fields["state"] for row in all_rows(project)] == ["queued"]
    assert claim()


def test_expired_claim_recovery_and_stale_worker_fenced(context, monkeypatch):
    storage, _ = context
    project, version = make_fixture(storage)
    with pytest.raises(warm.DatasetArchivePending):
        request(project, version)
    first = claim()
    payload = first.task["payload"]
    old = warm._claim(payload["archive_id"], payload["expected_version"], payload["expected_attempt"], int(time.time()))
    assert old.fields["state"] == "building"
    # Simulate process lost with an unconfirmed old Redis delivery.
    warm._repo().update(old.key, UpdateRecord({"claim_until": 0}), expected_version=old.version)
    with pytest.raises(warm.DatasetArchivePending):
        request(project, version)
    second = claim()
    assert second.task["task_id"] != first.task["task_id"]
    assert warm.worker(first.task["payload"]) == {"status": "superseded"}
    assert warm.worker(second.task["payload"])["status"] == "ready"
    TaskQueue.acknowledge(second)
    ready = all_rows(project)[0]
    assert ready.fields["attempts"] == 2
    assert ready.fields["claim_token"] != old.fields["claim_token"]
    assert ready.fields["state"] == "ready"


def test_corrupt_original_never_ready(context):
    storage, _ = context
    project, version = make_fixture(storage)
    with pytest.raises(warm.DatasetArchivePending):
        request(project, version)
    for key in list(storage.objects):
        if key.startswith("cas/"):
            storage.objects[key] = b"x" * len(storage.objects[key])
    delivery = claim()
    assert warm.worker(delivery.task["payload"])["status"] == "failed"
    TaskQueue.acknowledge(delivery)
    assert all_rows(project)[0].fields["state"] == "failed"
    assert not any(key.endswith("index.json") for key in storage.objects)
    with pytest.raises(ds.RunnerDatasetIntegrityError):
        request(project, version)


def test_same_size_corrupt_legacy_archive_not_adopted(context):
    storage, _ = context
    project, version = make_fixture(storage)
    # Build a genuine pre-upgrade archive via the existing API, then corrupt
    # one byte without changing the volume length.
    legacy = ds.build_runner_dataset_refs(F.actor(81), [str(version.id)], project_id=str(project.id))[0]
    assert legacy["archive_format"] == "tar"
    canonical = next(k for k in storage.objects if k.endswith("volume-00000.tar"))
    before = storage.objects[canonical]
    storage.objects[canonical] = bytes([before[0] ^ 1]) + before[1:]
    with pytest.raises(warm.DatasetArchivePending):
        request(project, version)
    delivery = claim()
    assert warm.worker(delivery.task["payload"])["status"] == "ready"
    TaskQueue.acknowledge(delivery)
    row = all_rows(project)[0]
    assert "/warmup/" in row.fields["index_key"]
    # Existing canonical object is never overwritten or deleted.
    assert storage.objects[canonical] != before
    selected = row.fields["index_key"].rsplit("/index.json", 1)[0] + "/volume-00000.tar"
    assert storage.objects[selected] == before


def test_stale_running_worker_cannot_overwrite_new_ready_generation(context, monkeypatch):
    storage, _ = context
    project, version = make_fixture(storage)
    with pytest.raises(warm.DatasetArchivePending):
        request(project, version)
    first = claim()
    original = ds._build_tar_volumes
    replacement = None
    def steal_after_materialize(*args, **kwargs):
        nonlocal replacement
        # The original worker has already written a private verified archive.
        volumes = original(*args, **kwargs)
        monkeypatch.setattr(ds, "_build_tar_volumes", original)
        row = all_rows(project)[0]
        warm._repo().update(row.key, UpdateRecord({"claim_until": 0}), expected_version=row.version)
        with pytest.raises(warm.DatasetArchivePending):
            request(project, version)
        second = claim()
        assert warm.worker(second.task["payload"])["status"] == "ready"
        TaskQueue.acknowledge(second)
        replacement = all_rows(project)[0].fields["index_key"]
        return volumes
    monkeypatch.setattr(ds, "_build_tar_volumes", steal_after_materialize)
    assert warm.worker(first.task["payload"]) == {"status": "superseded"}
    assert replacement and replacement in storage.objects
    assert all_rows(project)[0].fields["index_key"] == replacement
    current = all_rows(project)[0]
    assert len(current.fields["orphan_tokens_json"]) == 1
    assert current.fields["claim_token"] in current.fields["published_tokens_json"]
    warm.sweep_gc({}, now=int(current.fields["gc_due_at"]) + 1)
    assert [k for k in storage.objects if k.endswith("/index.json")] == [replacement]
    assert request(project, version)[0]["archive_format"] == "tar"


def test_real_rustfs_12005_files_candidate_only(context, monkeypatch):
    import os
    if os.environ.get("TENON_ARCHIVE_RUSTFS_TEST") != "1":
        pytest.skip("requires isolated RustFS test process")
    from django.conf import settings
    from minio import Minio
    cfg = settings.S3
    assert cfg["ENDPOINT"] == "127.0.0.1:58251"
    assert cfg["BUCKET"] == "archive-rebase-20261229-0318"
    client = Minio(cfg["ENDPOINT"], access_key=cfg["ACCESS_KEY"],
                   secret_key=cfg["SECRET_KEY"], secure=False)
    if not client.bucket_exists(cfg["BUCKET"]):
        client.make_bucket(cfg["BUCKET"])
    memory, notifications = context
    project, version = make_fixture(memory, 12005)
    class Meter:
        def __init__(self, target):
            self.target = target
            self.reads = self.heads = 0
        def __getattr__(self, key):
            return getattr(self.target, key)
        def read_range(self, key, **kw):
            if key.startswith("cas/"):
                self.reads += 1
            return self.target.read_range(key, **kw)
        def head(self, key):
            if key.startswith("cas/"):
                self.heads += 1
            return self.target.head(key)
    with F.sdk_call_context(caller_plugin_id="training-core",
                            capability="plugin.worker", callable_name=warm.TASK_TYPE) as sdk:
        storage = Meter(sdk.object_storage)
        monkeypatch.setattr(ds, "_sdk_storage", lambda _: storage)
        for key, payload in memory.objects.items():
            storage.write(key, payload, content_type="application/octet-stream")
        t = time.monotonic()
        with pytest.raises(warm.DatasetArchivePending):
            request(project, version)
        pending_time = time.monotonic() - t
        assert storage.heads == storage.reads == 0
        delivery = claim()
        t = time.monotonic()
        assert warm.worker(delivery.task["payload"])["status"] == "ready"
        worker_time = time.monotonic() - t
        TaskQueue.acknowledge(delivery)
        assert storage.heads == storage.reads == 1
        t = time.monotonic()
        refs = request(project, version)
        ready_time = time.monotonic() - t
        assert storage.heads == storage.reads == 1
        row = all_rows(project)[0]
        index = row.fields["index_key"]
        assert storage.sha256(index) == row.fields["index_sha256"]
        count = 0
        for volume in refs[0]["volumes"]:
            assert volume["presigned_url"]
            key = index.rsplit("/index.json", 1)[0] + "/" + volume["object_key_hint"]
            raw = storage.read(key, max_bytes=volume["size_bytes"])
            assert hashlib.sha256(raw).hexdigest() == volume["sha256"]
            with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
                for member in archive:
                    assert archive.extractfile(member).read() == b"small fixture"
                    count += 1
        assert count == 12005 and str(project.id) in notifications
        print("REAL RUSTFS 12005 pending", pending_time, "worker", worker_time,
              "ready", ready_time, "cas HEAD/GET", storage.heads, storage.reads)


def test_real_rustfs_crashed_generation_gc_retains_ready_and_sibling(context, monkeypatch):
    import os
    if os.environ.get("TENON_ARCHIVE_RUSTFS_TEST") != "1":
        pytest.skip("requires isolated RustFS test process")
    from django.conf import settings
    assert settings.S3["ENDPOINT"] == "127.0.0.1:58251"
    assert settings.S3["BUCKET"] == "archive-rebase-20261229-0318"
    memory, _ = context
    project, version = make_fixture(memory)
    with F.sdk_call_context(caller_plugin_id="training-core",
                            capability="plugin.worker", callable_name=warm.TASK_TYPE) as sdk:
        storage = sdk.object_storage
        monkeypatch.setattr(ds, "_sdk_storage", lambda _: storage)
        for key, data in memory.objects.items():
            storage.write(key, data, content_type="application/octet-stream")
        with pytest.raises(warm.DatasetArchivePending):
            request(project, version)
        first = claim()
        old = warm._claim(first.task["payload"]["archive_id"], first.task["payload"]["expected_version"], first.task["payload"]["expected_attempt"], int(time.time()))
        old_key = warm._index_key(ds._repository().get("DatasetVersion", str(version.id)), old)
        old_prefix = old_key.rsplit("/index.json", 1)[0] + "/"
        storage.write(old_prefix + "_build-crashed-segment", b"orphan", content_type="application/octet-stream")
        storage.write(old_key, b"incomplete", content_type="application/octet-stream")
        sibling = warm._private_root(old).rstrip("/") + "-neighbor/keep"
        storage.write(sibling, b"neighbor", content_type="application/octet-stream")
        # Process is gone, leaving both objects and an unacknowledged task.
        warm._repo().update(old.key, UpdateRecord({"claim_until": 0}), expected_version=old.version)
        with pytest.raises(warm.DatasetArchivePending):
            request(project, version)
        second = claim()
        assert warm.worker(second.task["payload"])["status"] == "ready"
        TaskQueue.acknowledge(second)
        selected = all_rows(project)[0]
        assert old.fields["claim_token"] in selected.fields["orphan_tokens_json"]
        assert storage.list(old_prefix)
        assert selected.fields["index_key"] != old_key
        result = warm.sweep_gc({}, now=int(selected.fields["gc_due_at"]) + 1)
        assert result["orphans"] >= 1
        assert not storage.list(old_prefix)
        assert storage.head(selected.fields["index_key"]) is not None
        assert storage.read(sibling, max_bytes=20) == b"neighbor"
        assert request(project, version)[0]["archive_format"] == "tar"
        assert warm.worker(first.task["payload"]) == {"status": "superseded"}


def test_ready_sse_uses_real_current_members_and_only_opaque_events(context, monkeypatch):
    from backend.services.queue_realtime_stream import ADMIN_STREAM, EVENT_TYPE
    storage, _ = context
    project, version = make_fixture(storage)
    F.add_member(project.id, 82)
    other = F.make_project(owner_user_id=83)
    pushed = []
    monkeypatch.setattr(warm, "_notify", _REAL_NOTIFY)
    monkeypatch.setattr(ds._storage_plugin(), "host_push_realtime_event",
                        lambda stream, kind, body: pushed.append((stream, kind, body)), raising=False)
    with pytest.raises(warm.DatasetArchivePending):
        request(project, version)
    assert {stream for stream, _, _ in pushed} == {
        ADMIN_STREAM, "users/81/queue-telemetry", "users/82/queue-telemetry"}
    pushed.clear()
    F.get_model("ProjectMember").objects.filter(project_id=project.id, user_id=82).delete()
    F.add_member(project.id, 84)
    delivery = claim()
    assert warm.worker(delivery.task["payload"])["status"] == "ready"
    TaskQueue.acknowledge(delivery)
    assert set(stream for stream, _, _ in pushed) == {
        ADMIN_STREAM, "users/81/queue-telemetry", "users/84/queue-telemetry"}
    assert all(kind == EVENT_TYPE and body == {"kind": "queue"} for _, kind, body in pushed)


def test_archive_handlers_registered_in_actual_shared_lanes(context):
    from src.apps.plugin.core.dedicated_queue import require_reserved_worker_queue_access
    from src.apps.workers.task_queue import get_handler_owner, handler_lane
    assert get_handler_owner(warm.TASK_TYPE) == "training-core"
    assert handler_lane(warm.TASK_TYPE) == warm.QUEUE
    assert get_handler_owner(warm.GC_TASK_TYPE) == "training-core"
    assert handler_lane(warm.GC_TASK_TYPE) == warm.GC_QUEUE
    require_reserved_worker_queue_access("training-core", warm.QUEUE, warm.TASK_TYPE)
    require_reserved_worker_queue_access("training-core", warm.GC_QUEUE, warm.GC_TASK_TYPE)
    with pytest.raises(PermissionError):
        require_reserved_worker_queue_access("unrelated-plugin", warm.QUEUE, warm.TASK_TYPE)
    with pytest.raises(PermissionError):
        require_reserved_worker_queue_access("training-core", "plugin-scheduler", warm.TASK_TYPE)


def test_actual_inprocess_scheduler_api_pending_then_ready(context, monkeypatch):
    from backend.inprocess_api import call_core_api
    from backend.services import job_query
    import importlib
    storage, _ = context
    actual = importlib.import_module(".dataset_runner_archive", job_query.__package__)
    # Test plugin registration reloads the package; use the exact loaded
    # module that the authoritative API imports, not the collection-time alias.
    monkeypatch.setattr(actual.ds, "_sdk_storage", lambda _: storage)
    project, version = make_fixture(storage)
    experiment = F.make_experiment(project_id=project.id, created_by_id=81)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=81)
    job = F.get_model("TrainingJob").objects.create(
        id=uuid4(), project_id=project.id, experiment_id=experiment.id,
        submitted_by_user_id=81, state="queued", runner_kind="venv",
        env_preset_version_id=env.id, dataset_version_ids_json=[str(version.id)],
        gpu_request_json={"count": 1, "kind": "gpu"}, max_runtime_seconds=3600,
        entrypoint="train.py", idempotency_key="archive-test-" + uuid4().hex,
    )
    with F.sdk_call_context(caller_plugin_id="training-core", capability="plugin.worker",
                            callable_name="training_core.execute_cycle"):
        light = call_core_api("training.job.get", job_id=str(job.id), include_dataset_refs=False)
        assert "dataset_version_refs" not in light and not all_rows(project)
        pending = call_core_api("training.job.get", job_id=str(job.id), require_ready_archives=True)
        assert pending["dataset_archive_pending"] is True and pending["dataset_version_refs"] == []
        assert not storage.cas_heads
        assert not F.get_model("GpuAllocation").objects.filter(job_id=str(job.id)).exists()
        delivery = claim()
        assert actual.worker(delivery.task["payload"])["status"] == "ready"
        TaskQueue.acknowledge(delivery)
        ready = call_core_api("training.job.get", job_id=str(job.id), require_ready_archives=True)
        assert ready.get("dataset_archive_pending") is not True
        assert ready["dataset_version_refs"][0]["archive_format"] == "tar"
        job.refresh_from_db()
        assert job.state == "queued"
