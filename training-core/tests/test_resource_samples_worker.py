"""心跳资源样本入队与 Worker 落库测试。"""
from __future__ import annotations

import math
from datetime import datetime, timezone
import uuid
from types import SimpleNamespace

import pytest

from backend.services.resource_samples_worker import (
    RESOURCE_SAMPLE_TASK_TYPE,
    ResourceSamplePayloadError,
    write_resource_samples,
)
from backend.services.scheduler_hooks import (
    _RECONCILED_RUNNING_HANDLES, _enqueue_resource_sample, on_runner_heartbeat,
)


JOB_ID = "33333333-3333-3333-3333-333333333333"
PROJECT_ID = "44444444-4444-4444-4444-444444444444"
HANDLE = "handle-abcd"
TS_MS = 1_700_000_030_000


class _EnqueuePlugin:
    """记录 worker 入队调用的替身。"""

    def __init__(self, *, fail: bool = False, writes: list | None = None):
        self.enqueues: list[dict] = []
        self.writes = writes if writes is not None else []
        self.fail = fail
        self.ctx = SimpleNamespace(data=object(), telemetry=SimpleNamespace(write_history_metrics=self.write_history_metrics))

    def host_enqueue_task(self, queue, task_type, payload, *, idempotency_key=None, coalesce_key=None):
        if self.fail:
            raise RuntimeError("queue unavailable")
        self.enqueues.append({
            "queue": queue,
            "task_type": task_type,
            "payload": payload,
            "idempotency_key": idempotency_key,
            "coalesce_key": coalesce_key,
        })
        return str(uuid.uuid4())

    def write_history_metrics(self, stream, samples, *, project_id):
        self.writes.append((project_id, stream, samples))
        return len(samples)


def _heartbeat(**overrides):
    payload = {
        "handle_id": HANDLE,
        "job_id": JOB_ID,
        "ts": TS_MS,
        "resource": {
            "cpu_usage_pct": 33.5,
            "memory_used_bytes": 1_048_576.0,
            "memory_limit_bytes": 4_194_304.0,
            "source": "docker",
        },
    }
    payload.update(overrides)
    return payload


@pytest.fixture(autouse=True)
def _clear_reconciled_running_cache():
    # Clear the cache from the same module generation as the collected handler.
    _RECONCILED_RUNNING_HANDLES.clear()
    yield
    _RECONCILED_RUNNING_HANDLES.clear()


def test_heartbeat_without_resource_does_not_enqueue(monkeypatch) -> None:
    """无资源样本的心跳保持原有语义，不产生任何入队。"""
    import backend
    plugin = _EnqueuePlugin()
    monkeypatch.setattr(backend, "_get_plugin", lambda: plugin)

    result = on_runner_heartbeat(_heartbeat(resource=None))

    assert result == {"observed": True, "resource_enqueued": False}
    assert plugin.enqueues == []


def test_heartbeat_enqueues_resource_task(monkeypatch) -> None:
    import backend
    plugin = _EnqueuePlugin()
    monkeypatch.setattr(backend, "_get_plugin", lambda: plugin)

    result = on_runner_heartbeat(_heartbeat())

    assert result["resource_enqueued"] is True
    assert len(plugin.enqueues) == 1
    entry = plugin.enqueues[0]
    assert entry["task_type"] == RESOURCE_SAMPLE_TASK_TYPE
    assert entry["queue"] == "telemetry"
    assert entry["payload"]["job_id"] == JOB_ID
    assert entry["payload"]["exec_handle_id"] == HANDLE
    assert entry["payload"]["source"] == "docker"
    assert entry["payload"]["ts_ms"] == TS_MS
    assert entry["payload"]["samples"] == {
        "cpu_usage_pct": 33.5,
        "memory_used_bytes": 1_048_576.0,
        "memory_limit_bytes": 4_194_304.0,
    }


def test_heartbeat_idempotency_key_buckets_by_1s(monkeypatch) -> None:
    """同一 handle 在 1s 窗口内重复投递必须得到相同幂等键。"""
    import backend
    plugin = _EnqueuePlugin()
    monkeypatch.setattr(backend, "_get_plugin", lambda: plugin)

    _enqueue_resource_sample(_heartbeat(ts=TS_MS))
    _enqueue_resource_sample(_heartbeat(ts=TS_MS + 400))
    _enqueue_resource_sample(_heartbeat(ts=TS_MS + 1_000))

    keys = [entry["idempotency_key"] for entry in plugin.enqueues]
    assert keys[0] == keys[1]
    assert keys[0] != keys[2]
    assert keys[0] == f"job-resource:{JOB_ID}:{HANDLE}:{TS_MS // 1_000}"
    coalesces = [entry["coalesce_key"] for entry in plugin.enqueues]
    assert len(set(coalesces)) == 1
    assert len(coalesces[0]) == len("job-resource:") + 64
    _enqueue_resource_sample(_heartbeat(handle_id="different-handle"))
    assert plugin.enqueues[-1]["coalesce_key"] != coalesces[0]
    _enqueue_resource_sample(_heartbeat(job_id="different-job"))
    assert plugin.enqueues[-1]["coalesce_key"] != coalesces[0]
    resource = dict(_heartbeat()["resource"], source="venv")
    _enqueue_resource_sample(_heartbeat(resource=resource))
    assert plugin.enqueues[-1]["coalesce_key"] != coalesces[0]


@pytest.mark.parametrize(
    "bad_resource",
    [
        {"cpu_usage_pct": 10, "source": "unknown-runner"},
        {"cpu_usage_pct": 10},
        {"cpu_usage_pct": 10, "source": "docker", "unexpected": 1},
        {"cpu_usage_pct": float("nan"), "source": "docker"},
        {"cpu_usage_pct": -5, "source": "docker"},
        {"source": "docker"},
    ],
)
def test_invalid_resource_payload_is_not_enqueued(monkeypatch, bad_resource) -> None:
    import backend
    plugin = _EnqueuePlugin()
    monkeypatch.setattr(backend, "_get_plugin", lambda: plugin)

    assert _enqueue_resource_sample(_heartbeat(resource=bad_resource)) is False
    assert plugin.enqueues == []


@pytest.mark.parametrize("bad_ts", [None, 0, -1, "abc", True])
def test_invalid_timestamp_is_not_enqueued(monkeypatch, bad_ts) -> None:
    import backend
    plugin = _EnqueuePlugin()
    monkeypatch.setattr(backend, "_get_plugin", lambda: plugin)

    assert _enqueue_resource_sample(_heartbeat(ts=bad_ts)) is False
    assert plugin.enqueues == []


def test_missing_job_or_handle_is_not_enqueued(monkeypatch) -> None:
    import backend
    plugin = _EnqueuePlugin()
    monkeypatch.setattr(backend, "_get_plugin", lambda: plugin)

    assert _enqueue_resource_sample(_heartbeat(job_id="")) is False
    assert _enqueue_resource_sample(_heartbeat(handle_id="")) is False
    assert plugin.enqueues == []


def test_enqueue_failure_is_swallowed(monkeypatch) -> None:
    """入队失败只记 warning，不能让心跳事件投递失败。"""
    import backend
    plugin = _EnqueuePlugin(fail=True)
    monkeypatch.setattr(backend, "_get_plugin", lambda: plugin)

    result = on_runner_heartbeat(_heartbeat())

    assert result["resource_enqueued"] is False


def test_enqueue_without_plugin_returns_false(monkeypatch) -> None:
    import backend
    monkeypatch.setattr(backend, "_get_plugin", lambda: None)

    assert _enqueue_resource_sample(_heartbeat()) is False


def _install_worker(monkeypatch, plugin, *, job=None, runner_kind="docker"):
    """把 worker 的插件查找与任务仓库替换为可控替身。"""
    import backend
    from backend.repositories import job_queries

    monkeypatch.setattr(backend, "_get_plugin", lambda: plugin)
    resolved = job if job is not None else SimpleNamespace(
        id=JOB_ID, project_id=PROJECT_ID, state="running",
        started_at=datetime.fromtimestamp((TS_MS-1000)/1000, tz=timezone.utc), finished_at=None,
        runner_kind=runner_kind, runner_exec_handle=HANDLE, node_constraint_json={},
    )
    monkeypatch.setattr(
        job_queries.JobQueryRepository,
        "get",
        lambda self, job_id, **kwargs: resolved,
    )


def _payload(**overrides):
    payload = {
        "job_id": JOB_ID,
        "exec_handle_id": HANDLE,
        "source": "docker",
        "ts_ms": TS_MS,
        "samples": {
            "cpu_usage_pct": 12.5,
            "memory_used_bytes": 2048.0,
            "memory_limit_bytes": 4096.0,
        },
    }
    payload.update(overrides)
    return payload


def test_worker_writes_three_metrics(monkeypatch) -> None:
    plugin = _EnqueuePlugin()
    _install_worker(monkeypatch, plugin)

    result = write_resource_samples(_payload())

    assert result["written"] == 3
    project_id, stream, samples = plugin.writes[0]
    assert project_id == PROJECT_ID
    assert stream == "resource"
    assert {sample.metric_name for sample in samples} == {
        "cpu_usage_pct", "memory_used_bytes", "memory_total_bytes",
    }
    for sample in samples:
        assert sample.entity_id == JOB_ID
        assert sample.source == "docker"
        assert sample.partition == 0
        # 时间戳落在同一心跳的偏移窗口内
        assert sample.timestamp_ms in {TS_MS, TS_MS + 1, TS_MS + 2}
        assert sample.sequence == sample.timestamp_ms


def test_worker_uses_distinct_timestamps_per_metric(monkeypatch) -> None:
    """同一心跳的三个指标必须写入不同时间戳。

    TDengine 以时间戳为主键；若三点共用同一时间戳，后写会覆盖前写，
    最终只剩最后一条指标。
    """
    plugin = _EnqueuePlugin()
    _install_worker(monkeypatch, plugin)

    write_resource_samples(_payload())

    samples = plugin.writes[0][2]
    timestamps = [sample.timestamp_ms for sample in samples]
    sequences = [sample.sequence for sample in samples]
    assert len(set(timestamps)) == len(timestamps) == 3, timestamps
    assert len(set(sequences)) == len(sequences) == 3, sequences
    assert min(timestamps) == TS_MS
    assert max(timestamps) == TS_MS + 2


def test_worker_maps_memory_limit_to_memory_total(monkeypatch) -> None:
    plugin = _EnqueuePlugin()
    _install_worker(monkeypatch, plugin)

    write_resource_samples(_payload())

    samples = plugin.writes[0][2]
    total = next(s for s in samples if s.metric_name == "memory_total_bytes")
    assert total.numeric_value == 4096.0


def test_worker_skips_nonexistent_job(monkeypatch) -> None:
    """心跳伪造不存在的 job_id 时必须丢弃，不写旁路数据。"""
    plugin = _EnqueuePlugin()
    _install_worker(monkeypatch, plugin)
    from backend.repositories import job_queries
    monkeypatch.setattr(job_queries.JobQueryRepository, "get", lambda self, job_id, **kw: None)

    result = write_resource_samples(_payload())

    assert result == {"written": 0, "skipped_reason": "job_not_found"}
    assert plugin.writes == []


def test_worker_skips_when_all_values_invalid(monkeypatch) -> None:
    plugin = _EnqueuePlugin()
    _install_worker(monkeypatch, plugin)

    result = write_resource_samples(_payload(samples={
        "cpu_usage_pct": float("nan"),
        "memory_used_bytes": -1,
    }))

    assert result == {"written": 0, "skipped_reason": "no_valid_samples"}
    assert plugin.writes == []


def test_worker_accepts_partial_samples(monkeypatch) -> None:
    """只有部分指标时仍写入可用部分。"""
    plugin = _EnqueuePlugin()
    _install_worker(monkeypatch, plugin)

    result = write_resource_samples(_payload(samples={"cpu_usage_pct": 5.0}))

    assert result["written"] == 1
    assert plugin.writes[0][2][0].metric_name == "cpu_usage_pct"


def test_worker_accepts_venv_source(monkeypatch) -> None:
    plugin = _EnqueuePlugin()
    _install_worker(monkeypatch, plugin, runner_kind="venv")

    write_resource_samples(_payload(source="venv"))

    assert plugin.writes[0][2][0].source == "venv"


@pytest.mark.parametrize(
    "bad_payload",
    [
        "not-a-dict",
        {"job_id": JOB_ID},
        {**_payload(), "unexpected": 1},
        _payload(source="runner-x"),
        _payload(ts_ms=0),
        _payload(ts_ms="abc"),
        _payload(job_id=""),
        _payload(samples="not-a-dict"),
        _payload(samples={"cpu_usage_pct": 1.0, "extra": 2.0}),
    ],
)
def test_worker_rejects_invalid_payload(monkeypatch, bad_payload) -> None:
    plugin = _EnqueuePlugin()
    _install_worker(monkeypatch, plugin)

    with pytest.raises(ResourceSamplePayloadError):
        write_resource_samples(bad_payload)
    assert plugin.writes == []


def test_worker_requires_plugin(monkeypatch) -> None:
    import backend
    monkeypatch.setattr(backend, "_get_plugin", lambda: None)

    with pytest.raises(RuntimeError):
        write_resource_samples(_payload())


def test_trusted_heartbeat_promotes_stuck_dispatching_job_to_running(monkeypatch) -> None:
    """可信 Runner 活跃心跳应把滞留在 dispatching 的任务水平收敛到 running。"""
    import backend
    from src.plugin_sdk.events import PluginEvent
    from backend.repositories import cancellation_fence, job_queries
    from backend.services import job_query

    fake_data = SimpleNamespace(repository=lambda name: None)
    plugin = _EnqueuePlugin()
    plugin.ctx = SimpleNamespace(data=fake_data)
    monkeypatch.setattr(backend, "_get_plugin", lambda: plugin)

    fake_job = SimpleNamespace(
        id=JOB_ID,
        state="dispatching",
        runner_exec_handle=HANDLE,
        runner_kind="docker",
    )
    monkeypatch.setattr(
        job_queries.JobQueryRepository,
        "get",
        lambda self, job_id: fake_job if job_id == JOB_ID else None,
    )
    monkeypatch.setattr(cancellation_fence, "pending_fence", lambda data, job_id: None)
    calls: list[dict] = []
    monkeypatch.setattr(
        job_query,
        "update_state",
        lambda **kwargs: calls.append(kwargs) or fake_job,
    )

    event = PluginEvent(
        name="runner.exec.heartbeat",
        source_plugin="training-runner-docker",
        data={
            **_heartbeat(resource=None),
            "runner_kind": "docker",
            "started_at": 1_700_000_000,
        },
    )
    result = on_runner_heartbeat(event)

    assert result == {"observed": True, "resource_enqueued": False}
    assert calls == [
        {
            "caller_plugin_id": "training-runner-docker",
            "job_id": JOB_ID,
            "new_state": "running",
            "runner_exec_handle": HANDLE,
            "runner_kind": "docker",
            "started_at_ts": 1_700_000_000,
        }
    ]


def test_untrusted_or_mismatched_heartbeat_does_not_promote_job(monkeypatch) -> None:
    """非可信来源或句柄不匹配的心跳不得修改任务状态。"""
    import backend
    from src.plugin_sdk.events import PluginEvent
    from backend.repositories import cancellation_fence, job_queries
    from backend.services import job_query

    fake_data = SimpleNamespace(repository=lambda name: None)
    plugin = _EnqueuePlugin()
    plugin.ctx = SimpleNamespace(data=fake_data)
    monkeypatch.setattr(backend, "_get_plugin", lambda: plugin)

    fake_job = SimpleNamespace(
        id=JOB_ID,
        state="dispatching",
        runner_exec_handle=HANDLE,
        runner_kind="docker",
    )
    monkeypatch.setattr(job_queries.JobQueryRepository, "get", lambda self, job_id: fake_job)
    monkeypatch.setattr(cancellation_fence, "pending_fence", lambda data, job_id: None)
    calls: list[dict] = []
    monkeypatch.setattr(job_query, "update_state", lambda **kwargs: calls.append(kwargs))

    untrusted = PluginEvent(
        name="runner.exec.heartbeat",
        source_plugin="evil-plugin",
        data={**_heartbeat(resource=None), "runner_kind": "docker"},
    )
    mismatched_handle = PluginEvent(
        name="runner.exec.heartbeat",
        source_plugin="training-runner-docker",
        data={**_heartbeat(resource=None, handle_id="other-handle"), "runner_kind": "docker"},
    )
    mismatched_kind = PluginEvent(
        name="runner.exec.heartbeat",
        source_plugin="training-runner-venv",
        data={**_heartbeat(resource=None), "runner_kind": "docker"},
    )
    wrong_event_name = PluginEvent(
        name="runner.exec.other",
        source_plugin="training-runner-docker",
        data={**_heartbeat(resource=None), "runner_kind": "docker"},
    )
    unknown_field = PluginEvent(
        name="runner.exec.heartbeat",
        source_plugin="training-runner-docker",
        data={**_heartbeat(resource=None), "runner_kind": "docker", "extra": 1},
    )

    on_runner_heartbeat(untrusted)
    on_runner_heartbeat(mismatched_handle)
    on_runner_heartbeat(mismatched_kind)
    on_runner_heartbeat(wrong_event_name)
    on_runner_heartbeat(unknown_field)

    assert calls == []


def test_heartbeat_out_of_range_started_at_falls_back_to_attempt(monkeypatch) -> None:
    """心跳携带越界 started_at（如 1234）时不得阻断收敛，应回退到 Attempt 真实启动时间。"""
    import backend
    from datetime import datetime, timezone
    from src.plugin_sdk.events import PluginEvent
    from backend.repositories import cancellation_fence, job_queries
    from backend.services import job_query

    attempt_started = datetime(2026, 1, 1, 0, 10, 0, tzinfo=timezone.utc)
    attempt_record = SimpleNamespace(
        fields={
            "job_id": JOB_ID,
            "runner_exec_handle": HANDLE,
            "started_at": attempt_started,
        },
    )
    fake_repo = SimpleNamespace(list=lambda _q: SimpleNamespace(records=[attempt_record]))
    fake_data = SimpleNamespace(repository=lambda _name: fake_repo)
    plugin = _EnqueuePlugin()
    plugin.ctx = SimpleNamespace(data=fake_data)
    monkeypatch.setattr(backend, "_get_plugin", lambda: plugin)

    fake_job = SimpleNamespace(
        id=JOB_ID,
        state="dispatching",
        runner_exec_handle=HANDLE,
        runner_kind="venv",
    )
    monkeypatch.setattr(job_queries.JobQueryRepository, "get", lambda self, job_id: fake_job)
    monkeypatch.setattr(cancellation_fence, "pending_fence", lambda data, job_id: None)
    calls: list[dict] = []
    monkeypatch.setattr(job_query, "update_state", lambda **kwargs: calls.append(kwargs) or fake_job)

    event = PluginEvent(
        name="runner.exec.heartbeat",
        source_plugin="training-runner-venv",
        data={**_heartbeat(resource=None), "runner_kind": "venv", "started_at": 1234},
    )
    on_runner_heartbeat(event)

    assert len(calls) == 1
    assert calls[0]["started_at_ts"] == int(attempt_started.timestamp())


def test_worker_writes_cgroup_metrics_and_never_invents_missing_network(monkeypatch):
    plugin = _EnqueuePlugin()
    _install_worker(monkeypatch, plugin, runner_kind="venv")
    sample = _payload(source="venv_cgroup", samples={"cpu_usage_pct": 240, "memory_used_bytes": 4096,
                        "disk_read_bytes": 0, "disk_write_bytes": 8192, "network_rx_bytes": None, "network_tx_bytes": 900})
    assert write_resource_samples(sample)["written"] == 5
    metrics = {m.metric_name: m for m in plugin.writes[0][2]}
    assert metrics["disk_read_bytes"].numeric_value == 0
    assert metrics["disk_write_bytes"].numeric_value == 8192
    assert metrics["network_tx_bytes"].numeric_value == 900
    assert "network_rx_bytes" not in metrics
    assert write_resource_samples({**sample, "exec_handle_id": "other-attempt"})["skipped_reason"] == "stale_handle"
    assert len(plugin.writes) == 1


def test_cgroup_resource_rejects_different_plugin_provenance(monkeypatch):
    from src.plugin_sdk.events import PluginEvent
    import backend
    plugin = _EnqueuePlugin()
    monkeypatch.setattr(backend, "_get_plugin", lambda: plugin)
    event = PluginEvent(name="runner.exec.heartbeat", source_plugin="training-runner-docker",
                        data=_heartbeat(resource={"source": "venv_cgroup", "disk_write_bytes": 1000}))
    assert on_runner_heartbeat(event)["resource_enqueued"] is False
    assert plugin.enqueues == []



@pytest.mark.parametrize("written", [0, 2])
def test_resource_sse_requires_actual_written_history(monkeypatch, written):
    plugin = _EnqueuePlugin()
    job = SimpleNamespace(
        id=JOB_ID, project_id=PROJECT_ID, state="running", submitted_by_user_id=1,
        started_at=datetime.fromtimestamp((TS_MS-1000)/1000, tz=timezone.utc), finished_at=None,
        runner_kind="docker", runner_exec_handle=HANDLE, node_constraint_json={},
    )
    _install_worker(monkeypatch, plugin, job=job)
    from backend.services import job_telemetry_stream
    updates = []
    monkeypatch.setattr(plugin.ctx.telemetry, "write_history_metrics", lambda *args, **kwargs: written)
    monkeypatch.setattr(job_telemetry_stream, "publish_job_telemetry_update",
                        lambda *args, **kwargs: updates.append(kwargs))
    result = write_resource_samples(_payload())
    assert result["written"] == written
    assert result["total"] == 3
    assert len(updates) == int(written > 0)



def test_resource_history_redis_coalesces_1000_pending_samples(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from src.apps.workers.keys import worker_queue_key, worker_claimed_queue_key, worker_delayed_queue_key
    from src.apps.workers.task_queue import TaskQueue, _coalesce_reservation
    from src.util.redis_client import get_redis_client
    from django.core.exceptions import ImproperlyConfigured
    import backend

    try:
        redis = get_redis_client(write=True)
    except ImproperlyConfigured:
        pytest.skip("requires isolated Redis")
    namespace = "resource-history-" + uuid.uuid4().hex
    monkeypatch.setenv("TENON_WORKER_QUEUE_NAMESPACE", namespace)
    ids = []
    reservations = set()
    class Host:
        def host_enqueue_task(self, queue, task_type, payload, *, idempotency_key, coalesce_key):
            key = "training-core:" + coalesce_key
            reservations.add(_coalesce_reservation(queue, task_type, key))
            task_id = TaskQueue.enqueue(queue, task_type, payload,
                idempotency_key=idempotency_key, coalesce_key=key,
                producer_plugin_id="training-core")
            ids.append(task_id)
            return task_id
    monkeypatch.setattr(backend, "_get_plugin", lambda: Host())

    try:
        with ThreadPoolExecutor(max_workers=50) as pool:
            assert all(pool.map(lambda i: _enqueue_resource_sample(_heartbeat(ts=TS_MS+i*1000)), range(1000)))
        assert len(ids)==1000 and len(set(ids))==1
        assert redis.llen(worker_queue_key("telemetry"))==1
        delivery=TaskQueue.claim("telemetry", timeout=1)
        assert delivery.task["task_id"]==ids[0]
        assert redis.llen(worker_queue_key("telemetry"))==0
        # In-flight history also reserves the key; after ACK the next heartbeat is new.
        assert _enqueue_resource_sample(_heartbeat(ts=TS_MS+1001000))
        assert ids[-1]==ids[0] and redis.llen(worker_queue_key("telemetry"))==0
        TaskQueue.acknowledge(delivery)
        assert _enqueue_resource_sample(_heartbeat(ts=TS_MS+1002000))
        assert ids[-1]!=ids[0] and redis.llen(worker_queue_key("telemetry"))==1
        next_delivery=TaskQueue.claim("telemetry", timeout=1)
        TaskQueue.acknowledge(next_delivery)
        assert redis.llen(worker_queue_key("telemetry"))==0
    finally:
        # Only the unique per-test namespace is cleared.
        keys = (worker_queue_key("telemetry"), worker_claimed_queue_key("telemetry"), worker_delayed_queue_key("telemetry"))
        redis.delete(*keys, *reservations)
