"""Actual WorkerRunner receipt and PostgreSQL CAS interleaving regression."""
import inspect

import pytest
import training_core_test_factories as F
from src.apps.workers.models import WorkerExecution
from src.apps.workers.runner import WorkerRunner
from src.apps.workers.task_queue import TaskQueue, get_handler
from src.plugin_sdk.errors import PluginConflictError
from test_dataset_runner_archive import context, make_fixture, request, claim, all_rows, warm, ds

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("conflict_count", [1, 8])
def test_worker_real_claim_renewal_race_does_not_ack_unclaimed_attempt(context, monkeypatch, conflict_count):
    # Loader registrations hold a distinct plugin module instance; patch
    # exactly the genuine WorkerPort-wrapped handler's implementation.
    registered = get_handler(warm.TASK_TYPE)
    implementation = inspect.unwrap(registered)
    namespace = implementation.__globals__
    assert namespace["TASK_TYPE"] == warm.TASK_TYPE
    storage, _ = context
    monkeypatch.setattr(namespace["ds"], "_sdk_storage", lambda _: storage)
    project, version = make_fixture(storage)
    # Enqueue initially using the same genuine Host SDK path as the
    # interleaving scheduler refresh, including its plugin coalesce scope.
    with F.sdk_call_context(caller_plugin_id="training-core", capability="plugin.worker",
                            callable_name="training_core.execute_cycle"):
        with pytest.raises(namespace["DatasetArchivePending"]):
            namespace["build_ready_refs"](namespace["ds"].ActorContext(user_id=81),
                [str(version.id)], project_id=str(project.id))
    delivery = claim()
    assert delivery.task["coalesce_key"].startswith("training-core:archive:")
    initial = all_rows(project)[0]
    real_repo = namespace["_repo"]
    races = []
    class Interleaved:
        def __init__(self, repo):
            self.repo = repo
        def __getattr__(self, key):
            return getattr(self.repo, key)
        def update(self, key, change, **kw):
            if change.changes.get("state") == "building" and len(races) < conflict_count:
                before = self.repo.get(key=key)
                assert before.fields["state"] == "queued" and before.fields["attempts"] == 0
                # Exact scheduler enqueue renewal interleaves between the real
                # PostgreSQL read and the worker's optimistic update.
                namespace["_enqueue_due"](before, now=int(before.fields["claim_until"]) + 1)
                raced = self.repo.get(key=key)
                assert raced.version > before.version and raced.fields["attempts"] == 0
                assert not WorkerExecution.objects.filter(task_id=delivery.task["task_id"],
                                                         completed_at__isnull=False).exists()
                races.append((before.version, raced.version))
                # This is the genuine DB CAS failure, not a fabricated result.
                with pytest.raises(PluginConflictError):
                    self.repo.update(key, change, **kw)
                raise PluginConflictError("test enqueue renewal conflicted")
            return self.repo.update(key, change, **kw)
    monkeypatch.setitem(namespace, "_repo", lambda: Interleaved(real_repo()))
    runner = WorkerRunner(warm.QUEUE, {})
    runner._process_delivery(delivery)
    assert len(races) == conflict_count
    current = all_rows(project)[0]
    if current.fields["state"] == "queued":
        # An exhausted local CAS retry must defer, not complete the receipt.
        assert current.fields["attempts"] == 0
        assert not WorkerExecution.objects.filter(task_id=delivery.task["task_id"],
                                                  completed_at__isnull=False).exists()
        deferred = TaskQueue.claim(warm.QUEUE, timeout=3)
        assert deferred is not None
        assert deferred.task["task_id"] == delivery.task["task_id"]
        runner._process_delivery(deferred)
        current = all_rows(project)[0]
    assert current.fields["state"] == "ready" and current.fields["attempts"] == 1
    assert len(current.fields["published_tokens_json"]) == 1
    assert WorkerExecution.objects.filter(task_id=delivery.task["task_id"],
                                          completed_at__isnull=False).count() == 1
    assert not TaskQueue.claim(warm.QUEUE, timeout=1)
    assert current.version > initial.version
    assert request(project, version)[0]["archive_format"] == "tar"
