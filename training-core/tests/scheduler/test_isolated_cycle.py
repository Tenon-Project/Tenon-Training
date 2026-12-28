from uuid import uuid4

import pytest


@pytest.mark.django_db(transaction=True)
def test_scheduler_tick_only_enqueues_one_cycle_until_ack(monkeypatch):
    from src.apps.workers.task_queue import TaskQueue, get_handler

    monkeypatch.setenv("TENON_WORKER_QUEUE_NAMESPACE", "cycle-" + uuid4().hex)
    tick = get_handler("training_core.scheduler_tick")
    assert tick is not None and get_handler("training_core.execute_cycle") is not None
    first = tick({})["task_id"]
    assert TaskQueue.queue_length("plugin-execution") == 1
    delivery = TaskQueue.claim("plugin-execution", timeout=0)
    assert delivery.task["task_id"] == first
    assert delivery.task["task_type"] == "training_core.execute_cycle"
    assert delivery.task["producer_plugin_id"] == "training-core"
    assert delivery.task["payload"] == {}
    for _ in range(3):
        assert tick({})["task_id"] == first
    assert TaskQueue.queue_length("plugin-execution") == 0
    assert TaskQueue.renew(delivery)
    TaskQueue.acknowledge(delivery)
    assert tick({})["task_id"] != first
    TaskQueue.acknowledge(TaskQueue.claim("plugin-execution", timeout=0))


def test_invalid_tick_does_not_enqueue(monkeypatch):
    from backend import scheduler

    monkeypatch.setattr(scheduler, "_require_plugin", lambda: pytest.fail("unexpected enqueue"))
    with pytest.raises(ValueError, match="未知字段"):
        scheduler._tick_shim({"actor": "system"})
