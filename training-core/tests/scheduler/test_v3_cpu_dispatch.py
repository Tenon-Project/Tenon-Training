"""CPU 任务调度分支回归测试。

CPU 任务（``gpu_request.kind='cpu'``）不占 GPU 设备：
- 派发产生零 ``GpuAllocation``，节点归属由确定性候选选择得出；
- ``SingleNodeGpuAllocationRequest`` / ``AuthoritativeSingleNodeJob`` 拒绝 GPU
  语义字段混入 CPU 请求；
- dispatch ack、信封 assignments、终态节点归属在零分配形态下自洽。
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from test_v3_completion_cancellation import _host
from test_v3_scheduler_tick import _runner, _waiting_dispatch_fixture

pytestmark = pytest.mark.unit


def _cpu_job(job_id: str = "job-a", **changes: object):
    """按默认 CPU 语义构造权威单节点作业，changes 覆盖指定字段。"""
    from backend.scheduler.services.scheduler_tick_v3 import AuthoritativeSingleNodeJob

    values: dict[str, object] = {
        "job_id": job_id,
        "project_id": "project-a",
        "job_version": 7,
        "state": "queued",
        "runner_kind": "venv",
        "gpu_count": 1,
        "gpu_vendor": "cpu",
        "min_gpu_memory_bytes": 0,
        "online_node_uuids": ("node-a",),
        "node_uuids": (),
        "mig_profile": "",
        "gpu_request_kind": "cpu",
    }
    values.update(changes)
    return AuthoritativeSingleNodeJob(**values)


def test_v3_cpu_authoritative_job_expected_allocation_count_is_zero() -> None:
    """CPU 作业的期望分配数为 0，分配请求保留 CPU 语义字段。"""
    job = _cpu_job()
    assert job.expected_allocation_count == 0
    request = job.allocation_request()
    assert request.kind == "cpu"
    assert request.count == 1
    assert request.vendor == "cpu"
    assert request.min_memory_bytes == 0
    assert request.mig_profile == ""


@pytest.mark.parametrize(
    "changes",
    (
        {"gpu_count": 2},
        {"gpu_vendor": "nvidia"},
        {"min_gpu_memory_bytes": 1024},
        {"mig_profile": "1g.10gb"},
        {"gpu_request_kind": "arm"},
    ),
)
def test_v3_cpu_authoritative_job_rejects_gpu_semantics(changes: dict[str, object]) -> None:
    """GPU 语义字段混入 CPU 作业时构造即失败。"""
    with pytest.raises(ValueError):
        _cpu_job(**changes)


def test_v3_gpu_job_allocation_count_unchanged() -> None:
    """GPU 任务的派发分配数量语义保持原样（回归保护）。"""
    job = _cpu_job(
        gpu_request_kind="gpu",
        gpu_vendor="nvidia",
        min_gpu_memory_bytes=80 * 1024**3,
    )
    assert job.expected_allocation_count == job.gpu_count == 1


def test_v3_cpu_allocation_request_rejects_gpu_semantics() -> None:
    """单节点分配请求在 kind=cpu 下拒绝 GPU 专属字段与未知 kind。"""
    from backend.scheduler.services.allocation_v3 import SingleNodeGpuAllocationRequest

    base: dict[str, object] = {
        "job_id": "job-a",
        "count": 1,
        "vendor": "cpu",
        "min_memory_bytes": 0,
        "online_node_uuids": ("node-a",),
    }
    for changes in (
        {"count": 2},
        {"vendor": "nvidia"},
        {"min_memory_bytes": 1024},
        {"mig_profile": "1g.10gb"},
    ):
        with pytest.raises(ValueError):
            SingleNodeGpuAllocationRequest(**{**base, "kind": "cpu", **changes})
    with pytest.raises(ValueError):
        SingleNodeGpuAllocationRequest(**{**base, "kind": "arm"})


def test_v3_cpu_node_selection_is_deterministic_and_respects_constraints() -> None:
    """CPU 节点选择结果确定，受节点约束限制，无法满足时报容量不可用。"""
    from backend.scheduler.services.allocation_v3 import (
        GpuCapacityUnavailable,
        SingleNodeGpuAllocationRequest,
        _select_single_node_cpu_node,
    )

    request = SingleNodeGpuAllocationRequest(
        job_id="job-a",
        count=1,
        vendor="cpu",
        min_memory_bytes=0,
        online_node_uuids=("node-b", "node-a"),
    )
    assert _select_single_node_cpu_node(request) == "node-a"
    from dataclasses import replace
    from backend.scheduler.services.pool_scope import PoolScope
    scope = PoolScope(frozenset({"nodea"}), frozenset(), frozenset({"nodeb"}))
    assert _select_single_node_cpu_node(replace(request, scope=scope)) == "node-b"

    constrained = SingleNodeGpuAllocationRequest(
        job_id="job-a",
        count=1,
        vendor="cpu",
        min_memory_bytes=0,
        online_node_uuids=("node-a", "node-b"),
        node_uuids=("node-b",),
    )
    assert _select_single_node_cpu_node(constrained) == "node-b"

    impossible = SingleNodeGpuAllocationRequest(
        job_id="job-a",
        count=1,
        vendor="cpu",
        min_memory_bytes=0,
        online_node_uuids=("node-a",),
        node_uuids=("node-z",),
    )
    with pytest.raises(GpuCapacityUnavailable):
        _select_single_node_cpu_node(impossible)


def test_v3_waiting_cpu_entry_prepares_zero_allocation_intent() -> None:
    """等待中的 CPU 条目产出零分配意图，不读取 GPU 分配表。"""
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch

    # device_count=0：CPU 任务不依赖任何 GPU 设备库存。
    host, repository, candidate = _waiting_dispatch_fixture(device_count=0)
    host.gateway.calls.clear()

    outcome = prepare_single_entry_dispatch(
        repository,
        candidate=candidate,
        resolve_job=lambda job_id: _cpu_job(job_id),
        resolve_runner=lambda job: _runner(job.job_id, runner_kind="venv"),
        verify_gpu_selection=lambda *_: pytest.fail("CPU job must not verify GPU selection"),
    )

    assert outcome.status == "prepared"
    assert outcome.reservation_retained is True
    assert outcome.intent is not None
    assert outcome.intent.node_uuid == "node-a"
    assert outcome.intent.allocations == ()
    assert not any(name == "data:GpuAllocation:list" for name, _, _ in host.gateway.calls)
    current = repository.get_queue_entry_by_job("job-a")
    assert current is not None and (current.state, current.attempts) == ("allocating", 1)
    assert repository.list_job_gpu_allocations("job-a") == ()


def test_v3_cpu_allocating_replay_returns_same_logical_intent() -> None:
    """allocating 态重放返回同一逻辑意图，不重复计数尝试次数。"""
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch

    _host_obj, repository, candidate = _waiting_dispatch_fixture(device_count=0)
    first = prepare_single_entry_dispatch(
        repository,
        candidate=candidate,
        resolve_job=lambda job_id: _cpu_job(job_id),
        resolve_runner=lambda job: _runner(job.job_id, runner_kind="venv"),
    )
    replay_candidate = repository.list_single_entry_dispatch_candidates(limit=1)[0]

    replay = prepare_single_entry_dispatch(
        repository,
        candidate=replay_candidate,
        resolve_job=lambda job_id: _cpu_job(job_id),
        resolve_runner=lambda job: _runner(job.job_id, runner_kind="venv"),
    )

    assert first.status == "prepared"
    assert replay.status == "replayed"
    assert replay.intent is not None and first.intent is not None
    assert replay.intent.node_uuid == first.intent.node_uuid == "node-a"
    assert replay.intent.allocations == first.intent.allocations == ()
    assert repository.get_queue_entry_by_job("job-a").attempts == 1
    assert repository.list_job_gpu_allocations("job-a") == ()


def test_v3_cpu_allocating_replay_rejects_stray_gpu_allocation() -> None:
    """CPU 任务若出现任何活跃 GPU 分配即视为状态腐化，重放必须拒绝。"""
    from backend.scheduler.repositories import (
        GpuAllocationRequest,
        StaleSingleEntryDispatchCandidate,
    )
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch

    _host_obj, repository, candidate = _waiting_dispatch_fixture(device_count=1)
    first = prepare_single_entry_dispatch(
        repository,
        candidate=candidate,
        resolve_job=lambda job_id: _cpu_job(job_id),
        resolve_runner=lambda job: _runner(job.job_id, runner_kind="venv"),
    )
    assert first.status == "prepared"

    device = next(iter(repository.list_online_gpu_devices()))
    # 直接写入一条活跃分配，模拟 CPU 任务被错误分配 GPU 的腐化状态。
    repository.reserve_gpu_allocations(
        job_id="job-a",
        requests=(GpuAllocationRequest(gpu_device_id=device.id, mig_slice_id=""),),
    )
    replay_candidate = repository.list_single_entry_dispatch_candidates(limit=1)[0]

    with pytest.raises(StaleSingleEntryDispatchCandidate):
        prepare_single_entry_dispatch(
            repository,
            candidate=replay_candidate,
            resolve_job=lambda job_id: _cpu_job(job_id),
            resolve_runner=lambda job: _runner(job.job_id, runner_kind="venv"),
        )


def test_v3_cpu_dispatch_ack_accepts_empty_allocations() -> None:
    """零分配意图的派发 ACK 正常把条目推进到 dispatched。"""
    from backend.scheduler.services.scheduler_tick_v3 import (
        acknowledge_single_entry_dispatch,
        prepare_single_entry_dispatch,
    )

    _host_obj, repository, candidate = _waiting_dispatch_fixture(device_count=0)
    outcome = prepare_single_entry_dispatch(
        repository,
        candidate=candidate,
        resolve_job=lambda job_id: _cpu_job(job_id),
        resolve_runner=lambda job: _runner(job.job_id, runner_kind="venv"),
    )
    assert outcome.intent is not None

    acknowledgement = acknowledge_single_entry_dispatch(
        repository,
        intent=outcome.intent,
    )

    assert acknowledgement.entry_id == outcome.intent.entry_id
    assert acknowledgement.state == "dispatched"
    current = repository.get_queue_entry_by_job("job-a")
    assert current is not None and current.state == "dispatched"


@pytest.mark.parametrize("cancel_requested", [True, False])
def test_cpu_signal_exit_respects_dispatched_cancel_intent(cancel_requested: bool) -> None:
    """信号退出按已登记的取消意图判定终态，并正确结算预算。"""
    from backend.scheduler.services.scheduler_tick_v3 import acknowledge_single_entry_dispatch, prepare_single_entry_dispatch
    from backend.scheduler.services.terminal_events_v3 import handle_runner_exec_state_changed_v3
    from test_v3_terminal_live_events import _core_seam, _plugin

    host, repository, candidate = _waiting_dispatch_fixture(device_count=0)
    prepared = prepare_single_entry_dispatch(
        repository, candidate=candidate, resolve_job=_cpu_job,
        resolve_runner=lambda job: _runner(job.job_id, runner_kind="venv"),
    )
    acknowledge_single_entry_dispatch(repository, intent=prepared.intent)
    if cancel_requested:
        repository.cancel_queue_entry(job_id="job-a")
    calls, events = [], []
    with _core_seam(calls):
        result = handle_runner_exec_state_changed_v3(_plugin(host, calls, events), {
            "handle_id": "handle-cpu", "job_id": "job-a", "runner_kind": "venv",
            "state": "failed", "node_uuid": "node-a", "started_at": 100,
            "finished_at": 200, "exit_code": -15,
        })
    target = "cancelled" if cancel_requested else "failed"
    assert result["state"] == target
    updates = [data for _, api, data in calls if api == "training.job.update_state"]
    assert [data["new_state"] for data in updates] == ["running", target]
    if cancel_requested:
        assert updates[-1]["failure_type"] == "user_cancelled"
        assert updates[-1]["failure_reason"] == "用户已取消训练任务"
    assert updates[-1]["exit_code"] == -15
    assert [data["outcome"] for _, api, data in calls if api == "training.budget.settle"] == [target]
    entry = repository.get_queue_entry_by_job("job-a")
    assert entry.state == "done" and entry.last_error == ""
    assert events[-1][1]["state"] == target


def test_v3_cpu_terminal_event_falls_back_to_runner_node_uuid() -> None:
    """CPU 任务零分配：终态节点归属取 Runner 事件上报的 node_uuid。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.terminal_events_v3 import handle_runner_exec_state_changed_v3
    from test_v3_terminal_live_events import _core_seam, _plugin

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    repository.enqueue_queue_entry(job_id="job-cpu", priority=1)
    calls: list[tuple[str, str, dict[str, object]]] = []
    events: list[tuple[str, dict[str, object]]] = []

    with _core_seam(calls):
        result = handle_runner_exec_state_changed_v3(
            _plugin(host, calls, events),
            {
                "handle_id": "handle-cpu",
                "job_id": "job-cpu",
                "runner_kind": "venv",
                "state": "completed",
                "node_uuid": "node-a",
                "started_at": 100,
                "finished_at": 3_700,
                "exit_code": 0,
                "ts": 3_700_000,
            },
        )

    assert result["terminal"] is True
    update = [kwargs for _pid, api, kwargs in calls if api == "training.job.update_state" and kwargs.get("new_state") == "completed"]
    assert update, "终态 update_state 必须被调用"
    assert update[0]["assigned_node_uuids"] == ("node-a",)
    assert update[0]["assigned_gpu_alloc_ids"] == ()
    settle = [kwargs for _pid, api, kwargs in calls if api == "training.budget.settle"]
    assert settle and settle[0]["actual_gpu_hours"] == "0"


def test_v3_cpu_terminal_event_without_node_uuid_keeps_empty_nodes() -> None:
    """终态事件缺少 node_uuid 时节点归属保持为空，不臆造归属。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.terminal_events_v3 import handle_runner_exec_state_changed_v3
    from test_v3_terminal_live_events import _core_seam, _plugin

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    repository.enqueue_queue_entry(job_id="job-cpu", priority=1)
    calls: list[tuple[str, str, dict[str, object]]] = []

    with _core_seam(calls):
        result = handle_runner_exec_state_changed_v3(
            _plugin(host, calls, []),
            {
                "handle_id": "handle-cpu",
                "job_id": "job-cpu",
                "runner_kind": "venv",
                "state": "completed",
                "started_at": 100,
                "finished_at": 3_700,
                "exit_code": 0,
                "ts": 3_700_000,
            },
        )

    assert result["terminal"] is True
    update = [kwargs for _pid, api, kwargs in calls if api == "training.job.update_state" and kwargs.get("new_state") == "completed"]
    assert update[0]["assigned_node_uuids"] == ()
