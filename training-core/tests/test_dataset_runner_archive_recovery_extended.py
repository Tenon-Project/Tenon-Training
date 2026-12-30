"""Failure and lifecycle proof for the rebased async archive candidate."""
from types import SimpleNamespace
import time
import pytest
from src.apps.workers.task_queue import TaskQueue
from src.plugin_sdk.data import UpdateRecord
import training_core_test_factories as F
from test_dataset_runner_archive import context, make_fixture, request, claim, all_rows, warm, ds
from backend.exceptions import IDORError

pytestmark = pytest.mark.django_db(transaction=True)


def test_lost_enqueue_durable_request_recovered_after_lease(context, monkeypatch):
    storage, _ = context
    project, version = make_fixture(storage)
    plugin = ds._storage_plugin()
    send = plugin.host_enqueue_task
    monkeypatch.setattr(plugin, "host_enqueue_task", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("lost enqueue")))
    with pytest.raises(warm.DatasetArchivePending):
        request(project, version)
    before = all_rows(project)[0]
    assert before.fields["state"] == "queued" and before.fields["attempts"] == 0
    assert TaskQueue.claim(warm.QUEUE, timeout=0) is None
    monkeypatch.setattr(plugin, "host_enqueue_task", send)
    warm._repo().update(before.key, UpdateRecord({"claim_until": 0}), expected_version=before.version)
    with pytest.raises(warm.DatasetArchivePending):
        request(project, version)
    delivery = claim()
    assert warm.worker(delivery.task["payload"])["status"] == "ready"
    TaskQueue.acknowledge(delivery)
    assert request(project, version)[0]["archive_format"] == "tar"


def test_corrupt_ready_index_regenerates_without_destroying_existing_urls(context):
    storage, _ = context
    project, version = make_fixture(storage)
    with pytest.raises(warm.DatasetArchivePending):
        request(project, version)
    delivery = claim()
    assert warm.worker(delivery.task["payload"])["status"] == "ready"
    TaskQueue.acknowledge(delivery)
    before = all_rows(project)[0]
    old_key = before.fields["index_key"]
    old_volume = old_key.rsplit("/index.json", 1)[0] + "/volume-00000.tar"
    original = storage.objects[old_volume]
    raw = storage.objects[old_key]
    storage.objects[old_key] = raw[:-1] + b"x"
    with pytest.raises(warm.DatasetArchivePending):
        request(project, version)
    second = claim()
    assert warm.worker(second.task["payload"])["status"] == "ready"
    TaskQueue.acknowledge(second)
    after = all_rows(project)[0]
    assert after.fields["index_key"] != old_key
    assert storage.objects[old_volume] == original
    assert request(project, version)[0]["archive_format"] == "tar"


def test_retired_source_gc_preserves_other_generation_prefix(context):
    storage, _ = context
    project, version = make_fixture(storage)
    with pytest.raises(warm.DatasetArchivePending):
        request(project, version)
    delivery = claim()
    assert warm.worker(delivery.task["payload"])["status"] == "ready"
    TaskQueue.acknowledge(delivery)
    row = all_rows(project)[0]
    root = warm._private_root(row)
    neighboring = root.rstrip("/") + "-neighbor/keep"
    storage.objects[neighboring] = b"keep"
    # Test-only direct deletion simulates approved physical source removal.
    F.get_model("DatasetVersion").objects.filter(id=version.id).delete()
    warm.sweep_gc({}, now=int(row.fields["gc_due_at"]) + 1)
    retired = all_rows(project)[0]
    assert retired.fields["state"] == "retired"
    assert any(k.startswith(root) for k in storage.objects)
    warm.sweep_gc({}, now=int(retired.fields["gc_due_at"]) + 1)
    assert not any(k.startswith(root) for k in storage.objects)
    assert storage.objects[neighboring] == b"keep"


def test_queued_archives_survive_multiple_lease_refreshes_without_duplicate_delivery(context):
    storage, _ = context
    fixtures = [make_fixture(storage) for _ in range(3)]
    for project, version in fixtures:
        with pytest.raises(warm.DatasetArchivePending):
            request(project, version)
    # Model a single archive lane with the first two long-running tasks
    # blocking a third for > 3 enqueue leases, without sleeping 6 minutes.
    first_rows = [all_rows(project)[0] for project, _ in fixtures]
    next_time = max(int(row.fields["claim_until"]) for row in first_rows)
    for _ in range(3):
        next_time += warm._QUEUE_LEASE + 1
        for project, _ in fixtures:
            current = all_rows(project)[0]
            warm._enqueue_due(current, now=next_time)
    for project, _ in fixtures:
        current = all_rows(project)[0]
        assert current.fields["attempts"] == 0
        assert current.version > next(row.version for row in first_rows if row.key.id == current.key.id)
    claims = []
    for _ in fixtures:
        delivery = claim()
        claims.append(delivery)
        payload = delivery.task["payload"]
        assert payload["expected_attempt"] == 0
        assert warm.worker(payload)["status"] == "ready"
        TaskQueue.acknowledge(delivery)
    assert len({item.task["payload"]["archive_id"] for item in claims}) == 3
    assert TaskQueue.claim(warm.QUEUE, timeout=1) is None
    for project, version in fixtures:
        row = all_rows(project)[0]
        assert row.fields["state"] == "ready" and row.fields["attempts"] == 1
        assert len(row.fields["published_tokens_json"]) == 1
        assert request(project, version)[0]["archive_format"] == "tar"
    assert warm.worker(claims[0].task["payload"]) == {"status": "superseded"}


def test_real_rustfs_lost_ready_ack_new_generation_and_retire_keep_old_signed_url(context, monkeypatch):
    import os
    import hashlib
    import urllib.parse
    import urllib.request
    from django.conf import settings
    if os.getenv("TENON_ARCHIVE_RUSTFS_TEST") != "1":
        pytest.skip("requires isolated RustFS")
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
        original_repo = warm._repo
        captured = {}
        class LostResponse:
            def __init__(self, repo):
                self.repo = repo
            def __getattr__(self, k):
                return getattr(self.repo, k)
            def update(self, key, update, **kwargs):
                committed = self.repo.update(key, update, **kwargs)
                if update.changes.get("state") != "ready" or captured:
                    return committed
                # Database commit succeeded, but old worker has not received
                # its reply. A separate logical reader signs real S3 refs.
                monkeypatch.setattr(warm, "_repo", original_repo)
                refs = warm.build_ready_refs(F.actor(81), [str(version.id)],
                        project_id=str(project.id), expires_seconds=warm._MAX_REF_TTL)
                captured.update(row=committed, volume=refs[0]["volumes"][0])
                old_index = committed.fields["index_key"]
                old = storage.read(old_index, max_bytes=ds._RUNNER_DATASET_MANIFEST_BYTES)
                storage.write(old_index, old[:-1] + b"x", content_type="application/json")
                with pytest.raises(warm.DatasetArchivePending):
                    request(project, version)
                reset = all_rows(project)[0]
                assert reset.fields["state"] == "queued"
                assert reset.fields["claim_token"] in reset.fields["published_tokens_json"]
                second = claim()
                assert warm.worker(second.task["payload"])["status"] == "ready"
                TaskQueue.acknowledge(second)
                raise RuntimeError("lost committed ready response")
        monkeypatch.setattr(warm, "_repo", lambda: LostResponse(original_repo()))
        assert warm.worker(first.task["payload"])["status"] in {"queued", "superseded"}
        TaskQueue.acknowledge(first)
        old, volume = captured["row"], captured["volume"]
        current = all_rows(project)[0]
        assert current.fields["state"] == "ready"
        assert current.fields["index_key"] != old.fields["index_key"]
        assert current.fields["attempts"] == 2
        assert set(current.fields["published_tokens_json"]) == {old.fields["claim_token"], current.fields["claim_token"]}
        assert old.fields["claim_token"] not in current.fields["orphan_tokens_json"]
        url = volume["presigned_url"]
        parsed = urllib.parse.urlsplit(url)
        assert parsed.hostname in {"127.0.0.1", "localhost"} and parsed.port == 58251
        assert urllib.parse.parse_qs(parsed.query)["X-Amz-Expires"] == [str(warm._MAX_REF_TTL)]
        def verify_old_url():
            with urllib.request.urlopen(url, timeout=10) as response:
                payload = response.read(volume["size_bytes"] + 1)
            assert len(payload) == volume["size_bytes"]
            assert hashlib.sha256(payload).hexdigest() == volume["sha256"]
        verify_old_url()
        # Even a wrongly recorded orphan token must never trump durable
        # published history. Real GC retains the old generation.
        current = warm._repo().update(current.key, UpdateRecord({
            "orphan_tokens_json": [old.fields["claim_token"]],
            "gc_due_at": 1,
        }), expected_version=current.version)
        warm.sweep_gc({}, now=int(time.time()))
        verify_old_url()
        current = all_rows(project)[0]
        F.get_model("DatasetVersion").objects.filter(id=version.id).delete()
        current = warm._repo().update(current.key, UpdateRecord({"gc_due_at": 1}),
                                     expected_version=current.version)
        retiring = int(time.time())
        warm.sweep_gc({}, now=retiring)
        retired = all_rows(project)[0]
        assert retired.fields["state"] == "retired"
        assert int(retired.fields["gc_due_at"]) > retiring + warm._MAX_REF_TTL
        warm.sweep_gc({}, now=retiring + warm._MAX_REF_TTL)
        verify_old_url()
        old_prefix = old.fields["index_key"].rsplit("/index.json", 1)[0] + "/"
        # Synthetic clock crosses maximum URL life+margin; object GC may now
        # remove retired data, but never any unrelated archive/version.
        warm.sweep_gc({}, now=int(retired.fields["gc_due_at"]) + 1)
        assert not storage.list(old_prefix)


def test_repeated_corrupt_index_does_not_reset_attempt_or_unbound_generation_count(context):
    storage, _ = context
    project, version = make_fixture(storage)
    selected = []
    for n in range(1, warm._MAX_ATTEMPTS + 1):
        with pytest.raises(warm.DatasetArchivePending):
            request(project, version)
        delivery = claim()
        assert warm.worker(delivery.task["payload"])["status"] == "ready"
        TaskQueue.acknowledge(delivery)
        row = all_rows(project)[0]
        assert row.fields["attempts"] == n and len(row.fields["published_tokens_json"]) == n
        selected.append(row.fields["index_key"])
        storage.objects[row.fields["index_key"]] = b"corrupt"
    with pytest.raises(warm.DatasetArchivePending):
        request(project, version)
    with pytest.raises(ds.RunnerDatasetIntegrityError):
        request(project, version)
    exhausted = all_rows(project)[0]
    assert exhausted.fields["state"] == "failed"
    assert exhausted.fields["attempts"] == warm._MAX_ATTEMPTS
    assert len(exhausted.fields["published_tokens_json"]) == warm._MAX_ATTEMPTS
    assert len(set(selected)) == warm._MAX_ATTEMPTS
    assert TaskQueue.claim(warm.QUEUE, timeout=1) is None
    for index in selected:
        assert index.rsplit("/index.json", 1)[0] + "/volume-00000.tar" in storage.objects


def test_guard_exact_required_approval_diff_and_real_pg_migration(context, monkeypatch):
    from copy import deepcopy
    from django.db import connection
    from src.apps.plugin.models import Plugin
    from src.apps.plugin.core.manager import plugin_manager, PermissionNotApprovedError
    from src.apps.plugin.permissions import get_manifest_approval_ids, get_permissions_requiring_approval
    candidate = Plugin.objects.get(name="training-core").manifest
    assert candidate["api_version"] == 2
    before = deepcopy(candidate)
    before["database_models"] = [item for item in before["database_models"]
                                 if item["name"] != warm.MODEL]
    expected = {f"data:{warm.MODEL}:{op}" for op in ("get", "list", "create", "update")}
    candidate_ids = set(get_manifest_approval_ids(candidate))
    before_ids = set(get_manifest_approval_ids(before))
    assert candidate_ids - before_ids == expected
    risks = {row["permission"]: row["risk"] for row in get_permissions_requiring_approval(candidate)
             if row["permission"] in expected}
    assert risks == {f"data:{warm.MODEL}:get": "low", f"data:{warm.MODEL}:list": "low",
                     f"data:{warm.MODEL}:create": "medium", f"data:{warm.MODEL}:update": "medium"}
    monkeypatch.setattr(plugin_manager, "_get_approved_permissions", lambda _: list(before_ids))
    # Existing plugin manifest remains authorized; new one fails closed.
    plugin_manager._assert_effective_manifest_approvals("training-core", before)
    with pytest.raises(PermissionNotApprovedError) as denied:
        plugin_manager._assert_effective_manifest_approvals("training-core", candidate)
    assert set(denied.value.unapproved) == expected
    monkeypatch.setattr(plugin_manager, "_get_approved_permissions", lambda _: list(candidate_ids))
    plugin_manager._assert_effective_manifest_approvals("training-core", candidate)
    # The actual candidate fixture reaches a fresh database through real
    # plugin loader/migrations, not ad hoc table creation in this test.
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL migration introspection")
    table = F.get_model(warm.MODEL)._meta.db_table
    with connection.cursor() as cursor:
        columns = {col.name for col in connection.introspection.get_table_description(cursor, table)}
    assert {"published_tokens_json", "orphan_tokens_json", "attempts", "claim_token"} <= columns
