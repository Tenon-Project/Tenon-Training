"""Archive materialization cannot occupy the coalesced scheduling execution lane."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest


@pytest.mark.django_db(transaction=True)
def test_materialization_claim_does_not_block_coalesced_execute_cycle(monkeypatch):
    from src.apps.plugin.models import Plugin
    from src.apps.workers import task_queue as tq
    from src.apps.workers.models import WorkerExecution
    from src.apps.workers.runner import WorkerRunner
    from django.db import close_old_connections, connection
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL")
    monkeypatch.setenv("TENON_WORKER_QUEUE_NAMESPACE", "archive-isolation-" + uuid4().hex)
    owner = "training-core"
    Plugin.objects.update_or_create(name=owner, defaults={
        "directory_name": owner, "version": "1", "status": "enabled"})
    suffix = uuid4().hex
    archive, cycle = f"training_core.archive_{suffix}", f"training_core.cycle_{suffix}"
    started, release = Event(), Event()
    calls = []
    def build(_):
        started.set()
        assert release.wait(10)
        return {"status": "ready"}
    def dispatch(_):
        calls.append("cycle")
        return {"dispatched": 0, "reason": "archive_pending"}
    tq.register_handler(archive, build, owner=owner, lane="plugin-materialization")
    tq.register_handler(cycle, dispatch, owner=owner, lane="plugin-execution")
    def consume(queue):
        try:
            delivery = tq.TaskQueue.claim(queue, timeout=1)
            assert delivery
            WorkerRunner(queue, {})._process_delivery(delivery)
            return delivery.task["task_id"]
        finally:
            close_old_connections()
    try:
        archive_id = tq.TaskQueue.enqueue("plugin-materialization", archive, {"test": True}, producer_plugin_id=owner)
        with ThreadPoolExecutor(2) as pool:
            a = pool.submit(consume, "plugin-materialization")
            try:
                assert started.wait(3)
                ids = [tq.TaskQueue.enqueue("plugin-execution", cycle, {},
                        coalesce_key="scheduler-cycle", producer_plugin_id=owner) for _ in range(8)]
                assert len(set(ids)) == 1
                assert pool.submit(consume, "plugin-execution").result(3) == ids[0]
                assert calls == ["cycle"] and not a.done()
                next_id = tq.TaskQueue.enqueue("plugin-execution", cycle, {},
                        coalesce_key="scheduler-cycle", producer_plugin_id=owner)
                assert next_id != ids[0]  # ACK released coalesce, scheduler keeps advancing
                assert pool.submit(consume, "plugin-execution").result(3) == next_id
            finally:
                release.set()
            assert a.result(3) == archive_id
        assert WorkerExecution.objects.filter(task_id__in=[archive_id, ids[0], next_id],
               completed_at__isnull=False).count() == 3
    finally:
        tq.unregister_handler(archive)
        tq.unregister_handler(cycle)
