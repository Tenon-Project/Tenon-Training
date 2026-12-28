"""Scheduler V3 准备结果到 Runner 回执及本地 ACK 的严格边界回归。"""

from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

import pytest
import yaml

from test_v3_scheduler_runner_envelope import _job_spec
from test_v3_scheduler_tick import (
    _authoritative_job,
    _runner,
    _waiting_dispatch_fixture,
)


pytestmark = pytest.mark.unit


class _CoercibleDeliveryTimestamp:
    """可被隐式转换为时间戳的替身对象，用于检测强制转换调用。"""

    def __init__(self) -> None:
        """初始化转换调用计数。"""
        self.calls = 0

    def replace(self):
        """记录一次转换调用并返回伪造时间。"""
        from datetime import datetime, timezone

        self.calls += 1
        return datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


def test_v3_delivery_rejects_coercible_timestamp_before_any_effect() -> None:
    """可强制转换的时间戳在任何副作用前被拒绝。"""

    from backend.scheduler.services.scheduler_delivery_v3 import deliver_prepared_single_entries

    host, repository, _candidate, _outcome, batch = _prepared_batch()
    stored_outcome = batch.items[0]
    assert stored_outcome.intent is not None
    attack = _CoercibleDeliveryTimestamp()
    object.__setattr__(stored_outcome.intent, "transitioned_at", attack)
    calls: list[str] = []
    host.gateway.calls.clear()

    def forbidden(*_args, **_kwargs):
        """任何回调被触发即视为失败。"""
        calls.append("effect")
        raise AssertionError("严格重建前不得触发 callback")

    with pytest.raises((TypeError, ValueError), match="UTC|transition|时间"):
        deliver_prepared_single_entries(
            batch,
            repository,
            build_envelope=forbidden,
            deliver_core=forbidden,
            deliver_runner=forbidden,
        )

    assert attack.calls == 0
    assert calls == []
    assert host.gateway.calls == []


def _prepared_batch():
    """构造只含一个已准备条目的批次及其宿主与仓储。"""

    from backend.scheduler.services.scheduler_preparation_v3 import (
        SchedulerPreparationBatch,
        SchedulerPreparationCounts,
    )
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch

    host, repository, candidate = _waiting_dispatch_fixture()
    outcome = prepare_single_entry_dispatch(
        repository,
        candidate=candidate,
        resolve_job=lambda job_id: _authoritative_job(job_id),
        resolve_runner=lambda job: _runner(job.job_id),
    )
    batch = SchedulerPreparationBatch(
        planned_candidates=(candidate,),
        items=(outcome,),
        counts=SchedulerPreparationCounts(1, 1, 0, 0, 0, 0, 0),
    )
    return host, repository, candidate, outcome, batch


def _build_envelope(intent):
    """按派发意图构造 Runner 信封，GPU 序号按分配顺序编号。"""

    from backend.scheduler.services.scheduler_runner_envelope_v3 import (
        RunnerGpuIndexBinding,
        build_single_entry_runner_envelope,
    )

    bindings = tuple(
        RunnerGpuIndexBinding(
            allocation.allocation_id,
            allocation.gpu_device_id,
            allocation.mig_slice_id,
            intent.node_uuid,
            index,
        )
        for index, allocation in enumerate(intent.allocations)
    )
    return build_single_entry_runner_envelope(
        intent,
        _job_spec(
            job_id=intent.job_id,
            project_id=intent.project_id,
            runner_kind=intent.runner_kind,
        ),
        bindings,
        42,
    )


def _receipt_payload(payload: dict[str, object]) -> dict[str, str]:
    """从公开载荷派生 Runner 回执字段。"""

    dispatch_id = payload["dispatch_id"]
    assert type(dispatch_id) is str
    return {
        "dispatch_id": dispatch_id,
        "job_id": payload["job_id"],
        "runner_kind": payload["runner_kind"],
        "runner_plugin_id": payload["runner_plugin_id"],
        "exec_handle_id": f"dispatch-{dispatch_id}",
        "resource_id": f"resource-{dispatch_id}",
        "node_uuid": payload["allocation"]["assignments"][0]["node_uuid"],
    }


def _core_result(
    payload: dict[str, object],
    *,
    phase: str,
    replayed: bool = False,
) -> dict[str, object]:
    """构造 training-core 指定阶段的结果载荷。"""

    return {
        "phase": phase,
        "replayed": replayed,
        "delegation_reference": "delegation-ref" if phase == "prepared" else "",
        "job": {
            "job_id": payload["job_id"],
            "project_id": payload["project_id"],
            "state": "allocating" if phase == "prepared" else "dispatching",
            "version": payload["expected_job_version"] + (
                1 if phase == "prepared" else 2
            ),
            "runner_kind": payload["runner_kind"],
            "runner_plugin_id": payload["runner_plugin_id"],
            "dispatch_id": payload["dispatch_id"],
            "exec_handle_id": payload["exec_handle_id"],
            "node_uuid": payload["node_uuid"],
            "allocation_ids": list(payload["allocation_ids"]),
            "state_changed_at": payload["transitioned_at"],
        },
    }


def _deliver_core(api_name: str, payload: dict[str, object]) -> object:
    """按 core API 名称返回 ensure 或 commit 阶段结果。"""

    if api_name == "training.job.update_state":
        # 补偿重试 sync_job 的 requeue 载荷没有 ensure/commit 的
        # project_id/expected_job_version 字段，这里仅确认调用并返回。
        return {}
    return _core_result(
        payload,
        phase="prepared" if api_name.endswith("ensure.v3") else "committed",
    )


def _committed_ensure_result(
    payload: dict[str, object],
    *,
    replayed: bool,
) -> dict[str, object]:
    """构造带委托引用的已提交结果，模拟 ensure 重放。"""

    result = _core_result(payload, phase="committed", replayed=replayed)
    result["delegation_reference"] = "delegation-ref"
    return result


def test_invalid_entrypoint_closes_queue_before_runner() -> None:
    """入口点非法时在启动 Runner 前关闭队列条目。"""

    from backend.scheduler.services.scheduler_delivery_v3 import deliver_prepared_single_entries

    _, repository, _, outcome, batch = _prepared_batch()
    calls = []

    def build(_intent):
        """构造信封时抛出入口点非法错误。"""
        raise ValueError("entrypoint 无效")

    deliver_prepared_single_entries(
        batch, repository, build_envelope=build,
        deliver_core=lambda name, payload: calls.append((name, payload)),
        deliver_runner=lambda *_: pytest.fail("invalid job must not launch"),
    )
    assert [name for name, _ in calls] == ["training.job.update_state", "training.budget.settle"]
    assert calls[0][1]["new_state"] == "failed"
    assert calls[1][1]["actual_gpu_hours"] == "0"
    assert repository.get_queue_entry_by_job(outcome.job_id).state == "done"
    assert not any(row.job_id == outcome.job_id for row in repository.list_active_gpu_allocations(limit=50))


def test_v3_delivery_coordinates_core_ensure_runner_commit_before_ack() -> None:
    """按 ensure → runner → commit 顺序编排，最后才确认回执。"""

    from backend.scheduler.services.scheduler_delivery_v3 import deliver_prepared_single_entries

    _host, repository, _candidate, outcome, batch = _prepared_batch()
    assert outcome.intent is not None
    calls: list[str] = []

    def deliver_core(api_name: str, payload: dict[str, object]) -> object:
        """校验 core 调用载荷字段集合精确并返回对应阶段结果。"""

        calls.append(api_name)
        assert set(payload) == {
            "project_id",
            "job_id",
            "node_uuid",
            "expected_job_version",
            "dispatch_id",
            "runner_kind",
            "runner_plugin_id",
            "exec_handle_id",
            "allocation_ids",
            "transitioned_at",
        }
        assert payload["project_id"] == outcome.intent.project_id
        assert payload["expected_job_version"] == outcome.intent.job_version
        assert payload["allocation_ids"] == [
            allocation.allocation_id for allocation in outcome.intent.allocations
        ]
        assert payload["transitioned_at"] == outcome.intent.transitioned_at.isoformat()
        phase = "prepared" if api_name.endswith("ensure.v3") else "committed"
        return _core_result(payload, phase=phase)

    def deliver_runner(_plugin_id, _api_name, delegation_reference, payload):
        """校验委托引用一致并返回 Runner 回执。"""

        calls.append("runner")
        assert delegation_reference == "delegation-ref"
        return _receipt_payload(payload)

    result = deliver_prepared_single_entries(
        batch,
        repository,
        build_envelope=_build_envelope,
        deliver_core=deliver_core,
        deliver_runner=deliver_runner,
    )

    assert result.items[0].status == "acknowledged"
    assert calls == [
        "training.job.dispatch.ensure.v3",
        "runner",
        "training.job.dispatch.commit.v3",
    ]


def _two_prepared_batch():
    """构造含两个已准备条目的批次，按优先级顺序派发。"""

    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.scheduler_preparation_v3 import (
        SchedulerPreparationBatch,
        SchedulerPreparationCounts,
    )
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch
    from test_v3_terminal_reconciliation import (
        _device,
        _host_with_allocation_relation,
    )

    host = _host_with_allocation_relation()
    repository = SchedulerDataRepository(host.context().data)
    repository.enqueue_queue_entry(job_id="job-first", priority=20)
    repository.enqueue_queue_entry(job_id="job-second", priority=10)
    for index in range(2):
        repository.save_gpu_device({
            **_device(),
            "accelerator_id": f"gpu-isolation-{index}",
        })
    candidates = repository.list_single_entry_dispatch_candidates(limit=2)
    outcomes = tuple(
        prepare_single_entry_dispatch(
            repository,
            candidate=candidate,
            resolve_job=lambda job_id: _authoritative_job(job_id),
            resolve_runner=lambda job: _runner(job.job_id),
        )
        for candidate in candidates
    )
    batch = SchedulerPreparationBatch(
        planned_candidates=candidates,
        items=outcomes,
        counts=SchedulerPreparationCounts(2, 2, 0, 0, 0, 0, 0),
    )
    return host, repository, candidates, outcomes, batch


def test_v3_delivery_acknowledges_only_after_exact_runner_receipt() -> None:
    """一个精确 Runner 回执应成为首次 dispatched ACK 的唯一前置事实。"""

    from backend.scheduler.services.scheduler_delivery_v3 import (
        SchedulerDeliveryCounts,
        deliver_prepared_single_entries,
    )

    host, repository, _candidate, outcome, batch = _prepared_batch()
    assert outcome.intent is not None
    calls: list[tuple[str, str, dict[str, object]]] = []

    def deliver_runner(
        plugin_id: str,
        api_name: str,
        _delegation_reference: str,
        payload: dict[str, object],
    ) -> dict[str, str]:
        """记录 Runner 调用参数并返回回执。"""

        calls.append((plugin_id, api_name, payload))
        return _receipt_payload(payload)

    result = deliver_prepared_single_entries(
        batch,
        repository,
        build_envelope=_build_envelope,
        deliver_core=_deliver_core,
        deliver_runner=deliver_runner,
    )

    assert len(result.items) == 1
    item = result.items[0]
    assert (
        item.entry_id,
        item.job_id,
        item.preparation_status,
        item.status,
    ) == (
        outcome.entry_id,
        outcome.job_id,
        "prepared",
        "acknowledged",
    )
    assert item.receipt is not None
    assert item.receipt.dispatch_id == calls[0][2]["dispatch_id"]
    assert item.acknowledgement is not None
    assert item.acknowledgement.replayed is False
    assert result.counts == SchedulerDeliveryCounts(
        total=1,
            skipped=0,
            build_failed=0,
            core_ensure_retryable=0,
            in_progress=0,
            compensated=0,
            uncertain=0,
            core_commit_retryable=0,
        ack_retryable=0,
        acknowledged=1,
        ack_replayed=0,
    )
    assert calls[0][:2] == (
        outcome.intent.runner_plugin_id,
        "training.runner.dispatch.v3",
    )
    current = repository.get_queue_entry_by_job(outcome.job_id)
    assert current is not None
    assert current.state == "dispatched"
    assert host.gateway.v3_transaction_snapshots == []


def test_v3_delivery_classifies_completed_runner_and_ack_replay() -> None:
    """同一完成回执配合幂等 ACK 重放必须产生 ack_replayed。"""

    from backend.scheduler.services.scheduler_delivery_v3 import (
        SchedulerDeliveryCounts,
        deliver_prepared_single_entries,
    )
    from backend.scheduler.services.scheduler_tick_v3 import acknowledge_single_entry_dispatch

    _host, repository, _candidate, outcome, batch = _prepared_batch()
    assert outcome.intent is not None
    first_ack = acknowledge_single_entry_dispatch(
        repository,
        intent=outcome.intent,
    )
    assert first_ack.replayed is False

    result = deliver_prepared_single_entries(
        batch,
        repository,
        build_envelope=_build_envelope,
        deliver_core=_deliver_core,
        deliver_runner=lambda _plugin_id, _api_name, _delegation_reference, payload: _receipt_payload(
            payload
        ),
    )

    item = result.items[0]
    assert item.status == "ack_replayed"
    assert item.receipt is not None
    assert item.acknowledgement is not None
    assert item.acknowledgement.replayed is True
    assert result.counts == SchedulerDeliveryCounts(1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1)


@pytest.mark.parametrize(
    ("error_type", "expected_status"),
    (
        ("in_progress", "in_progress"),
        ("compensated", "compensated"),
        ("uncertain", "uncertain"),
        ("ordinary", "uncertain"),
    ),
)
def test_v3_delivery_classifies_runner_errors_without_ack_or_secret_leakage(
    error_type: str,
    expected_status: str,
) -> None:
    """Runner 异常应固定分类、保留 reservation，且不保存异常详情。"""

    from backend.scheduler.services.scheduler_delivery_v3 import deliver_prepared_single_entries
    from src.plugin_sdk.runner_dispatch import (
        RunnerDispatchCompensatedError,
        RunnerDispatchInProgressError,
        RunnerDispatchUncertainError,
    )

    _host, repository, _candidate, outcome, batch = _prepared_batch()
    error_classes = {
        "in_progress": RunnerDispatchInProgressError,
        "compensated": RunnerDispatchCompensatedError,
        "uncertain": RunnerDispatchUncertainError,
        "ordinary": RuntimeError,
    }

    def deliver_runner(*_args):
        """按参数化类型抛出对应 Runner 派发异常。"""

        raise error_classes[error_type]("secret-runner-detail")

    result = deliver_prepared_single_entries(
        batch,
        repository,
        build_envelope=_build_envelope,
        deliver_core=_deliver_core,
        deliver_runner=deliver_runner,
    )

    item = result.items[0]
    assert item.status == expected_status
    assert item.receipt is None
    assert item.acknowledgement is None
    assert "secret-runner-detail" not in repr(result)
    current = repository.get_queue_entry_by_job(outcome.job_id)
    assert current is not None
    # compensated 表示「本次没有遗留执行资源、允许重试」，条目退回 waiting
    # 等待下一轮派发；其余分类仍留在 allocating 上继续占用派发名额。
    expected_queue_state = "waiting" if error_type == "compensated" else "allocating"
    assert current.state == expected_queue_state


def test_v3_delivery_compensated_releases_gpu_reservation() -> None:
    """compensated 失败必须释放该任务的 GPU 预留。

    ``RunnerDispatchCompensatedError`` 的语义是「已确认没有遗留执行资源，
    可以安全重试」。GPU 预留属于调度侧资源，runner 补偿不会碰它；若这里不
    释放，下一轮 allocating replay 找不到匹配预留言会直接判 stale，任务在
    ``allocating`` 上无限重试并每轮泄漏一张卡（实测 4 个任务泄漏 4 张卡，
    attempts 涨到 18 仍未失败）。
    """
    from backend.scheduler.services.scheduler_delivery_v3 import deliver_prepared_single_entries
    from src.plugin_sdk.runner_dispatch import RunnerDispatchCompensatedError

    _host, repository, _candidate, outcome, batch = _prepared_batch()
    before = repository.list_active_gpu_allocations(limit=50)
    held_before = [item for item in before if item.job_id == outcome.job_id]
    assert held_before, "前置条件：准备阶段必须已为该任务预留 GPU"

    def deliver_runner(*_args):
        """抛出补偿型异常，模拟 Runner 已确认无遗留资源。"""

        raise RunnerDispatchCompensatedError("secret-runner-detail")

    result = deliver_prepared_single_entries(
        batch,
        repository,
        build_envelope=_build_envelope,
        deliver_core=_deliver_core,
        deliver_runner=deliver_runner,
    )

    assert result.items[0].status == "compensated"
    after = repository.list_active_gpu_allocations(limit=50)
    held_after = [item for item in after if item.job_id == outcome.job_id]
    assert held_after == [], (
        f"compensated 后仍持有 {len(held_after)} 条 GPU 预留，"
        "下一轮 replay 会因找不到预留而永久 stale"
    )


@pytest.mark.parametrize(("error_type", "expected_type", "diagnosis"), [
    ("", "dispatch_retry_exhausted", "达到重试上限"),
    ("RunnerIsolationAccountUnavailableError", "isolation_account_unavailable", "隔离账户"),
    ("RunnerEntrypointMissingError", "entrypoint_missing", "FileNotFoundError：训练入口文件不存在"),
    ("RunnerLaunchArgumentError", "launch_argument_invalid", "训练启动参数无效"),
    ("RunnerDispatchValidationError", "launch_argument_invalid", "训练启动参数无效"),
    ("RunnerQuotaConflictError", "disk_quota_conflict", "保留原配额"),
    ("RunnerQuotaUnavailableError", "disk_quota_unavailable", "无法挂载磁盘配额卷"),
    ("RunnerDependencyMissingError", "dependency_missing", "依赖缺失"),
])
def test_v3_delivery_exhausted_compensation_fails_job_and_completes_queue(
    monkeypatch: pytest.MonkeyPatch, error_type: str, expected_type: str, diagnosis: str,
) -> None:
    """补偿耗尽后作业判失败、队列关闭且预算结算。"""

    from backend.scheduler.services import scheduler_delivery_v3
    from backend.scheduler.services.scheduler_host_adapter_v3 import SchedulerHostAdapterV3
    from src.plugin_sdk.runner_dispatch import RunnerDispatchCompensatedError

    if expected_type == "dispatch_retry_exhausted":
        monkeypatch.setattr(scheduler_delivery_v3, "_COMPENSATED_RETRY_LIMIT", 1)
    host, repository, _candidate, outcome, batch = _prepared_batch()
    calls: list[tuple[str, dict[str, object]]] = []

    def call_training_core(api_name: str, payload=None, **kwargs) -> object:
        """ensure 返回 prepared 结果，其余调用仅记录参数。"""

        if api_name.endswith("ensure.v3"):
            return _core_result(payload, phase="prepared")
        assert payload is None
        calls.append((api_name, kwargs))
        return {}

    adapter = SchedulerHostAdapterV3(host, repository, call_training_core=call_training_core)

    def deliver_runner(*_args):
        """按参数化类型抛出沙箱执行错误或补偿异常。"""

        if error_type:
            from src.apps.plugin.core.sandbox import PluginExecutionError
            raise PluginExecutionError(
                "training-runner-venv", "runner could not start",
                error_type=error_type,
            )
        raise RunnerDispatchCompensatedError("runner could not start")

    result = scheduler_delivery_v3.deliver_prepared_single_entries(
        batch,
        repository,
        build_envelope=_build_envelope,
        deliver_core=adapter.deliver_core,
        deliver_runner=deliver_runner,
    )

    queue_entry = repository.get_queue_entry_by_job(outcome.job_id)
    assert result.items[0].status == "compensated"
    assert queue_entry is not None
    assert queue_entry.state == "done"
    assert diagnosis in queue_entry.last_error
    assert "runner could not start" not in queue_entry.last_error
    assert [item for item in repository.list_active_gpu_allocations(limit=50)
            if item.job_id == outcome.job_id] == []
    state_call = next(payload for name, payload in calls if name == "training.job.update_state")
    settlement_call = next(payload for name, payload in calls if name == "training.budget.settle")
    assert state_call["new_state"] == "failed"
    assert state_call["failure_type"] == expected_type
    assert state_call["failure_reason"] == queue_entry.last_error
    assert settlement_call["outcome"] == "failed"
    assert settlement_call["actual_gpu_hours"] == "0"


def test_v3_delivery_compensated_retry_resets_job_in_queue_transaction() -> None:
    """补偿重试必须在条目退回 waiting 的同一事务内完整 requeue 任务。

    条目重新领取会推进派发 epoch（新 dispatch_id/执行句柄/时间戳），任务行若
    保留旧执行绑定，下一轮 ensure 的严格响应校验与 Runner prepare 的句柄
    比对必然冲突，任务永久卡在 allocating（实测三任务死锁且无任何日志）。
    语义与管理面 requeue 的 sync_job 一致：queued + 清空执行绑定。
    """
    from backend.scheduler.services.scheduler_delivery_v3 import deliver_prepared_single_entries
    from backend.scheduler.services.scheduler_host_adapter_v3 import SchedulerHostAdapterV3
    from src.plugin_sdk.data import DataTransaction
    from src.plugin_sdk.runner_dispatch import RunnerDispatchCompensatedError

    _host, repository, _candidate, outcome, batch = _prepared_batch()
    calls: list[tuple[str, dict[str, object]]] = []

    def call_training_core(api_name: str, payload=None, **kwargs) -> object:
        """ensure 返回 prepared，状态更新需携带同事务对象。"""

        if api_name.endswith("ensure.v3"):
            return _core_result(payload, phase="prepared")
        assert payload is None
        if api_name == "training.job.update_state":
            transaction = kwargs.pop("transaction")
            assert type(transaction) is DataTransaction
            # 必须与条目退回 waiting 同事务：回调执行时条目已是 waiting
            current = repository.get_queue_entry_by_job(outcome.job_id)
            calls.append((api_name, dict(kwargs, entry_state=current.state)))
            return {}
        calls.append((api_name, dict(kwargs)))
        return {}

    adapter = SchedulerHostAdapterV3(
        _host, repository, call_training_core=call_training_core,
    )

    def deliver_runner(*_args):
        """抛出补偿异常，触发重试路径。"""

        raise RunnerDispatchCompensatedError("runner could not start")

    result = deliver_prepared_single_entries(
        batch,
        repository,
        build_envelope=_build_envelope,
        deliver_core=adapter.deliver_core,
        deliver_runner=deliver_runner,
    )

    assert result.items[0].status == "compensated"
    queue_entry = repository.get_queue_entry_by_job(outcome.job_id)
    assert queue_entry.state == "waiting"
    # 与耗尽路径不同：重试保留 attempts 计数，供后续重新领取继续累加
    assert queue_entry.attempts == 1
    reset_calls = [payload for name, payload in calls if name == "training.job.update_state"]
    assert len(reset_calls) == 1
    payload = reset_calls[0]
    assert payload["new_state"] == "queued"
    assert payload["runner_exec_handle"] == ""
    assert payload["runner_kind"] == ""
    assert payload["assigned_node_uuids"] == ()
    assert payload["assigned_gpu_alloc_ids"] == ()
    assert payload["entry_state"] == "waiting"
    assert "training.budget.settle" not in [name for name, _ in calls]


def test_v3_delivery_wrapped_compensated_error_releases_gpu_reservation() -> None:
    """跨插件包装后的 compensated 语义同样要释放 GPU 预留。

    sandbox → SDK gateway 会把 runner 异常统一包成 ``PluginExecutionError``，
    原始类型名只留在 ``error_type`` 字段。只要按 error_type 还原就能命中
    compensated 分支；漏掉这一步任务会按 uncertain 永久锁死。
    """
    from backend.scheduler.services.scheduler_delivery_v3 import deliver_prepared_single_entries
    from src.apps.plugin.core.sandbox import PluginExecutionError

    _host, repository, _candidate, outcome, batch = _prepared_batch()
    before = repository.list_active_gpu_allocations(limit=50)
    assert [i for i in before if i.job_id == outcome.job_id]

    def deliver_runner(*_args):
        """抛出被沙箱包装的补偿异常，原类型只留在 error_type。"""

        raise PluginExecutionError(
            "training-runner-docker",
            "Docker dispatch 已补偿失败",
            error_type="RunnerDispatchCompensatedError",
        )

    result = deliver_prepared_single_entries(
        batch,
        repository,
        build_envelope=_build_envelope,
        deliver_core=_deliver_core,
        deliver_runner=deliver_runner,
    )

    assert result.items[0].status == "compensated"
    after = repository.list_active_gpu_allocations(limit=50)
    assert [i for i in after if i.job_id == outcome.job_id] == []


def test_v3_delivery_compensated_downgrades_to_uncertain_when_release_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预留释放失败时不能再按「可安全重试」处理。

    compensated 的意义是「资源已归还，可以重来」。若释放本身失败，预留仍挂在
    一个非终态任务上，而 reconciliation_v3 的泄漏回收只扫终态任务——继续按
    可重试处理只会把同一张卡占得越来越久，且永远没人清理。
    """
    from backend.scheduler.services import scheduler_delivery_v3
    from src.plugin_sdk.runner_dispatch import RunnerDispatchCompensatedError

    _host, repository, _candidate, _outcome, batch = _prepared_batch()

    def deliver_runner(*_args):
        """抛出补偿异常，制造预留释放前置条件。"""

        raise RunnerDispatchCompensatedError("already compensated")

    def failing_release(_repository, job_id: str) -> bool:
        """模拟预留释放失败，返回未释放。"""

        return False

    monkeypatch.setattr(
        scheduler_delivery_v3,
        '_release_compensated_reservation',
        failing_release,
    )

    result = scheduler_delivery_v3.deliver_prepared_single_entries(
        batch,
        repository,
        build_envelope=_build_envelope,
        deliver_core=_deliver_core,
        deliver_runner=deliver_runner,
    )

    assert result.items[0].status == "uncertain", (
        '预留未释放却报 compensated 会让任务无限重试并持续占用 GPU'
    )


@pytest.mark.parametrize(
    "malformation",
    (
        "dict_subclass",
        "extra_field",
        "missing_field",
        "dispatch_id",
        "job_id",
        "runner_kind",
        "runner_plugin_id",
        "node_uuid",
        "exec_handle_id",
    ),
)
def test_v3_delivery_rejects_malformed_or_unbound_runner_receipt(
    malformation: str,
) -> None:
    """Runner 回包必须是 exact dict 且每一项身份和 exec handle 均绑定信封。"""

    from backend.scheduler.services.scheduler_delivery_v3 import deliver_prepared_single_entries

    _host, repository, _candidate, outcome, batch = _prepared_batch()

    class DictSubclass(dict):
        """用于验证 exact dict 契约。"""

    def deliver_runner(_plugin_id, _api_name, _delegation_reference, payload):
        """按参数化方式伪造或篡改 Runner 回执。"""

        receipt = _receipt_payload(payload)
        if malformation == "dict_subclass":
            return DictSubclass(receipt)
        if malformation == "extra_field":
            receipt["secret"] = "must-not-survive"
        elif malformation == "missing_field":
            receipt.pop("node_uuid")
        elif malformation == "dispatch_id":
            receipt["dispatch_id"] = "f" * 64
        elif malformation == "job_id":
            receipt["job_id"] = "job-other"
        elif malformation == "runner_kind":
            receipt["runner_kind"] = "venv"
        elif malformation == "runner_plugin_id":
            receipt["runner_plugin_id"] = "training-runner-other"
        elif malformation == "node_uuid":
            receipt["node_uuid"] = "node-other"
        else:
            receipt["exec_handle_id"] = "exec-other"
        return receipt

    result = deliver_prepared_single_entries(
        batch,
        repository,
        build_envelope=_build_envelope,
        deliver_core=_deliver_core,
        deliver_runner=deliver_runner,
    )

    item = result.items[0]
    assert item.status == "uncertain"
    assert item.receipt is None
    assert item.acknowledgement is None
    assert "must-not-survive" not in repr(result)
    current = repository.get_queue_entry_by_job(outcome.job_id)
    assert current is not None
    assert current.state == "allocating"


class _DeliveryDictSubclass(dict):
    """字典子类，用于验证 core 结果的精确类型校验。"""

    pass


class _DeliveryTextSubclass(str):
    """字符串子类，用于验证 core 结果的精确类型校验。"""

    pass


class _DeliveryIntSubclass(int):
    """整数子类，用于验证 core 结果的精确类型校验。"""

    pass


def _malformed_core_result(
    payload: dict[str, object],
    *,
    operation: str,
    malformation: str,
) -> object:
    """按参数化方式构造畸形或伪造的 core 阶段结果。"""

    phase = "prepared" if operation == "ensure" else "committed"
    result = _core_result(payload, phase=phase)
    job = result["job"]
    assert type(job) is dict
    if malformation == "exception":
        raise RuntimeError("secret-core-detail")
    if malformation == "wrong_type":
        return [result]
    if malformation == "response_subclass":
        return _DeliveryDictSubclass(result)
    if malformation == "extra_response":
        result["secret"] = "must-not-survive"
    elif malformation == "missing_response":
        result.pop("phase")
    elif malformation == "job_subclass":
        result["job"] = _DeliveryDictSubclass(job)
    elif malformation == "extra_job":
        job["secret"] = "must-not-survive"
    elif malformation == "missing_job":
        job.pop("node_uuid")
    elif malformation == "phase":
        result["phase"] = "unknown"
    elif malformation == "state":
        job["state"] = "running"
    elif malformation == "replayed_bool":
        result["replayed"] = 1
    elif malformation == "job_id":
        job["job_id"] = "job-other"
    elif malformation == "project_id":
        job["project_id"] = "project-other"
    elif malformation == "version_bool":
        job["version"] = True
    elif malformation == "version_overflow":
        job["version"] = 2**63
    elif malformation == "dispatch_id":
        job["dispatch_id"] = "f" * 64
    elif malformation == "runner_kind":
        job["runner_kind"] = "venv"
    elif malformation == "runner_plugin_id":
        job["runner_plugin_id"] = "training-runner-other"
    elif malformation == "handle":
        job["exec_handle_id"] = "dispatch-other"
    elif malformation == "node":
        job["node_uuid"] = "node-other"
    elif malformation == "allocation_order":
        job["allocation_ids"] = ["allocation-other"]
    elif malformation == "allocation_alias":
        job["allocation_ids"] = payload["allocation_ids"]
    elif malformation == "time":
        job["state_changed_at"] = "2026-07-16T00:00:00+00:00"
    elif malformation == "text_subclass":
        job["runner_plugin_id"] = _DeliveryTextSubclass(
            job["runner_plugin_id"]
        )
    elif malformation == "int_subclass":
        job["version"] = _DeliveryIntSubclass(job["version"])
    elif malformation == "malformed_utf8":
        job["node_uuid"] = "bad\ud800node"
    elif malformation == "request_mutation":
        payload["project_id"] = "project-mutated"
    return result


_CORE_MALFORMATIONS = (
    "exception",
    "wrong_type",
    "response_subclass",
    "extra_response",
    "missing_response",
    "job_subclass",
    "extra_job",
    "missing_job",
    "phase",
    "state",
    "replayed_bool",
    "job_id",
    "project_id",
    "version_bool",
    "version_overflow",
    "dispatch_id",
    "runner_kind",
    "runner_plugin_id",
    "handle",
    "node",
    "allocation_order",
    "allocation_alias",
    "time",
    "text_subclass",
    "int_subclass",
    "malformed_utf8",
    "request_mutation",
)


@pytest.mark.parametrize("malformation", _CORE_MALFORMATIONS)
def test_v3_delivery_core_ensure_failure_has_zero_later_effects(
    malformation: str,
) -> None:
    """ensure 阶段结果畸形时归为可重试且无任何后续副作用。"""

    from backend.scheduler.services.scheduler_delivery_v3 import deliver_prepared_single_entries

    _host, repository, _candidate, outcome, batch = _prepared_batch()
    calls: list[str] = []

    def deliver_core(api_name, payload):
        """只放行 ensure 调用并返回畸形结果。"""

        calls.append(api_name)
        assert api_name == "training.job.dispatch.ensure.v3"
        return _malformed_core_result(
            payload,
            operation="ensure",
            malformation=malformation,
        )

    def deliver_runner(*_args):
        """ensure 失败后触发即视为失败。"""

        calls.append("runner")
        raise AssertionError("ensure 失败后不得调用 Runner")

    result = deliver_prepared_single_entries(
        batch,
        repository,
        build_envelope=_build_envelope,
        deliver_core=deliver_core,
        deliver_runner=deliver_runner,
    )

    item = result.items[0]
    assert item.status == "core_ensure_retryable"
    assert item.receipt is None and item.acknowledgement is None
    assert calls == ["training.job.dispatch.ensure.v3"]
    assert "secret-core-detail" not in repr(result)
    current = repository.get_queue_entry_by_job(outcome.job_id)
    assert current is not None and current.state == "allocating"


def test_v3_delivery_rejects_non_replayed_committed_ensure_before_runner() -> None:
    """非重放的 committed ensure 结果在启动 Runner 前被拒绝。"""

    from backend.scheduler.services.scheduler_delivery_v3 import deliver_prepared_single_entries

    _host, repository, _candidate, _outcome, batch = _prepared_batch()
    calls: list[str] = []

    def deliver_core(api_name, payload):
        """返回非重放的 committed 结果，制造阶段越界。"""

        calls.append(api_name)
        return _core_result(payload, phase="committed", replayed=False)

    result = deliver_prepared_single_entries(
        batch,
        repository,
        build_envelope=_build_envelope,
        deliver_core=deliver_core,
        deliver_runner=lambda *_args: calls.append("runner"),
    )

    assert result.items[0].status == "core_ensure_retryable"
    assert calls == ["training.job.dispatch.ensure.v3"]


@pytest.mark.parametrize("malformation", _CORE_MALFORMATIONS)
def test_v3_delivery_core_commit_failure_retains_receipt_without_ack(
    malformation: str,
) -> None:
    """commit 阶段结果畸形时保留回执但不确认。"""

    from backend.scheduler.services.scheduler_delivery_v3 import deliver_prepared_single_entries

    _host, repository, _candidate, outcome, batch = _prepared_batch()
    calls: list[str] = []

    def deliver_core(api_name, payload):
        """ensure 正常返回，commit 返回畸形结果。"""

        calls.append(api_name)
        if api_name.endswith("ensure.v3"):
            return _core_result(payload, phase="prepared")
        return _malformed_core_result(
            payload,
            operation="commit",
            malformation=malformation,
        )

    def deliver_runner(_plugin_id, _api_name, _delegation_reference, payload):
        """正常启动 Runner 并返回回执。"""

        calls.append("runner")
        return _receipt_payload(payload)

    result = deliver_prepared_single_entries(
        batch,
        repository,
        build_envelope=_build_envelope,
        deliver_core=deliver_core,
        deliver_runner=deliver_runner,
    )

    item = result.items[0]
    assert item.status == "core_commit_retryable"
    assert item.receipt is not None and item.acknowledgement is None
    assert calls == [
        "training.job.dispatch.ensure.v3",
        "runner",
        "training.job.dispatch.commit.v3",
    ]
    assert "secret-core-detail" not in repr(result)
    current = repository.get_queue_entry_by_job(outcome.job_id)
    assert current is not None and current.state == "allocating"


@pytest.mark.parametrize("wrapped", [False, True])
def test_v3_delivery_core_prepared_and_runner_started_restart_reuses_dispatch(wrapped: bool) -> None:
    """core 已 prepared 且 Runner 已启动时，重启复用同一派发身份。"""

    from backend.scheduler.services.scheduler_delivery_v3 import deliver_prepared_single_entries
    from src.apps.plugin.core.sandbox import PluginExecutionError
    from src.plugin_sdk.runner_dispatch import RunnerDispatchInProgressError

    _host, repository, _candidate, _outcome, batch = _prepared_batch()
    prepared_exists = False
    core_committed = False
    runner_dispatch_ids: list[str] = []
    calls: list[str] = []

    def deliver_core(api_name, payload):
        """按已提交标记返回 prepared、重放或 committed 结果。"""

        nonlocal prepared_exists, core_committed
        calls.append(api_name)
        if api_name.endswith("ensure.v3"):
            if core_committed:
                return _committed_ensure_result(payload, replayed=True)
            replayed = prepared_exists
            prepared_exists = True
            return _core_result(payload, phase="prepared", replayed=replayed)
        core_committed = True
        return _core_result(payload, phase="committed")

    def deliver_runner(_plugin_id, _api_name, _delegation_reference, payload):
        """首次调用抛进行中异常，重启后返回回执。"""

        dispatch_id = payload["dispatch_id"]
        assert type(dispatch_id) is str
        runner_dispatch_ids.append(dispatch_id)
        calls.append("runner")
        if len(runner_dispatch_ids) == 1:
            if wrapped:
                raise PluginExecutionError(
                    "training-runner-venv", "dispatch 正在处理中",
                    error_type="RunnerDispatchInProgressError",
                )
            raise RunnerDispatchInProgressError("started")
        return _receipt_payload(payload)

    first = deliver_prepared_single_entries(
        batch,
        repository,
        build_envelope=_build_envelope,
        deliver_core=deliver_core,
        deliver_runner=deliver_runner,
    )
    second = deliver_prepared_single_entries(
        batch,
        repository,
        build_envelope=_build_envelope,
        deliver_core=deliver_core,
        deliver_runner=deliver_runner,
    )

    assert first.items[0].status == "in_progress"
    assert second.items[0].status == "acknowledged"
    assert runner_dispatch_ids[0] == runner_dispatch_ids[1]
    assert calls == [
        "training.job.dispatch.ensure.v3",
        "runner",
        "training.job.dispatch.ensure.v3",
        "runner",
        "training.job.dispatch.commit.v3",
    ]


def test_v3_delivery_core_committed_ack_retry_and_replay_keep_exact_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """commit 后 ACK 失败再重试与重放，调用顺序保持精确。"""

    from backend.scheduler.services import scheduler_delivery_v3

    _host, repository, _candidate, _outcome, batch = _prepared_batch()
    original_ack = scheduler_delivery_v3.acknowledge_single_entry_dispatch
    core_committed = False
    calls: list[str] = []
    dispatch_ids: list[str] = []

    def deliver_core(api_name, payload):
        """按提交标记返回 prepared、重放或 committed 结果。"""

        nonlocal core_committed
        calls.append(api_name)
        if api_name.endswith("ensure.v3"):
            if core_committed:
                return _committed_ensure_result(payload, replayed=True)
            return _core_result(payload, phase="prepared")
        replayed = core_committed
        core_committed = True
        return _core_result(payload, phase="committed", replayed=replayed)

    def deliver_runner(_plugin_id, _api_name, _delegation_reference, payload):
        """记录派发身份并返回回执。"""

        calls.append("runner")
        dispatch_id = payload["dispatch_id"]
        assert type(dispatch_id) is str
        dispatch_ids.append(dispatch_id)
        return _receipt_payload(payload)

    def failing_ack(*_args, **_kwargs):
        """模拟 ACK 不可用并抛异常。"""

        calls.append("ack-failed")
        raise RuntimeError("ack unavailable")

    monkeypatch.setattr(
        scheduler_delivery_v3,
        "acknowledge_single_entry_dispatch",
        failing_ack,
    )
    first = scheduler_delivery_v3.deliver_prepared_single_entries(
        batch,
        repository,
        build_envelope=_build_envelope,
        deliver_core=deliver_core,
        deliver_runner=deliver_runner,
    )
    monkeypatch.setattr(
        scheduler_delivery_v3,
        "acknowledge_single_entry_dispatch",
        original_ack,
    )
    second = scheduler_delivery_v3.deliver_prepared_single_entries(
        batch,
        repository,
        build_envelope=_build_envelope,
        deliver_core=deliver_core,
        deliver_runner=deliver_runner,
    )
    third = scheduler_delivery_v3.deliver_prepared_single_entries(
        batch,
        repository,
        build_envelope=_build_envelope,
        deliver_core=deliver_core,
        deliver_runner=deliver_runner,
    )

    assert tuple(result.items[0].status for result in (first, second, third)) == (
        "ack_retryable",
        "acknowledged",
        "ack_replayed",
    )
    assert len(set(dispatch_ids)) == 1
    assert calls == [
        "training.job.dispatch.ensure.v3",
        "runner",
        "training.job.dispatch.commit.v3",
        "ack-failed",
        "training.job.dispatch.ensure.v3",
        "runner",
        "training.job.dispatch.commit.v3",
        "training.job.dispatch.ensure.v3",
        "runner",
        "training.job.dispatch.commit.v3",
    ]


@pytest.mark.parametrize(
    "malformation",
    ("exception", "wrong_type", "wrong_intent"),
)
def test_v3_delivery_classifies_envelope_build_failures_before_runner(
    malformation: str,
) -> None:
    """信封构建或绑定失败属于 build_failed，且不得触发 Runner 或 ACK。"""

    from dataclasses import replace

    from backend.scheduler.services.scheduler_delivery_v3 import deliver_prepared_single_entries

    _host, repository, _candidate, outcome, batch = _prepared_batch()
    calls: list[str] = []

    def build_envelope(intent):
        """按参数化方式抛异常、返回原始字典或伪造绑定意图。"""

        calls.append("build")
        if malformation == "exception":
            raise RuntimeError("secret-builder-detail")
        if malformation == "wrong_type":
            return {"secret": "raw-envelope"}
        forged = replace(
            intent,
            allocations=(
                replace(
                    intent.allocations[0],
                    allocation_id="allocation-other",
                ),
            ),
        )
        return _build_envelope(forged)

    def deliver_runner(*_args):
        """构建失败后触发即视为失败。"""

        calls.append("runner")
        raise AssertionError("Runner 不得被调用")

    result = deliver_prepared_single_entries(
        batch,
        repository,
        build_envelope=build_envelope,
        deliver_core=_deliver_core,
        deliver_runner=deliver_runner,
    )

    item = result.items[0]
    assert item.status == "build_failed"
    assert item.receipt is None
    assert item.acknowledgement is None
    assert calls == ["build"]
    assert "secret-builder-detail" not in repr(result)
    assert "raw-envelope" not in repr(result)
    current = repository.get_queue_entry_by_job(outcome.job_id)
    assert current is not None
    assert current.state == "allocating"


@pytest.mark.parametrize(
    "malformation",
    ("exception", "wrong_type", "wrong_entry", "wrong_version", "wrong_replayed_type"),
)
def test_v3_delivery_classifies_ack_exception_or_malformed_ack_as_retryable(
    malformation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """精确回执后的 ACK 异常或伪造值必须保留回执并分类 ack_retryable。"""

    from backend.scheduler.services import scheduler_delivery_v3
    from backend.scheduler.services.scheduler_tick_v3 import DispatchAcknowledgement

    _host, repository, _candidate, outcome, batch = _prepared_batch()
    assert outcome.intent is not None

    def fake_ack(_repository, *, intent):
        """按参数化方式抛异常或返回被篡改的确认结果。"""

        if malformation == "exception":
            raise RuntimeError("secret-ack-detail")
        if malformation == "wrong_type":
            return {"state": "dispatched", "secret": "raw-ack"}
        acknowledgement = DispatchAcknowledgement(
            entry_id=intent.entry_id,
            job_id=intent.job_id,
            state="dispatched",
            version=intent.entry_version + 1,
            replayed=False,
        )
        if malformation == "wrong_entry":
            object.__setattr__(acknowledgement, "entry_id", "entry-other")
        elif malformation == "wrong_version":
            object.__setattr__(
                acknowledgement,
                "version",
                intent.entry_version + 2,
            )
        else:
            object.__setattr__(acknowledgement, "replayed", 1)
        return acknowledgement

    monkeypatch.setattr(
        scheduler_delivery_v3,
        "acknowledge_single_entry_dispatch",
        fake_ack,
    )
    result = scheduler_delivery_v3.deliver_prepared_single_entries(
        batch,
        repository,
        build_envelope=_build_envelope,
        deliver_core=_deliver_core,
        deliver_runner=lambda _plugin_id, _api_name, _delegation_reference, payload: _receipt_payload(
            payload
        ),
    )

    item = result.items[0]
    assert item.status == "ack_retryable"
    assert item.receipt is not None
    assert item.acknowledgement is None
    assert "secret-ack-detail" not in repr(result)
    assert "raw-ack" not in repr(result)
    current = repository.get_queue_entry_by_job(outcome.job_id)
    assert current is not None
    assert current.state == "allocating"


def test_v3_delivery_preserves_skipped_preparation_items_without_callbacks() -> None:
    """非派发 outcome 与 preparation failure 必须按原顺序跳过全部副作用。"""

    from datetime import datetime, timezone

    from backend.scheduler.repositories import QueueEntryRecord, SingleEntryDispatchCandidate
    from backend.scheduler.services.scheduler_delivery_v3 import (
        SchedulerDeliveryCounts,
        deliver_prepared_single_entries,
    )
    from backend.scheduler.services.scheduler_preparation_v3 import (
        SchedulerPreparationBatch,
        SchedulerPreparationCounts,
        SchedulerPreparationFailure,
    )
    from backend.scheduler.services.scheduler_tick_v3 import (
        BlockedNoRunnerIntent,
        SingleEntryDispatchOutcome,
    )

    _host, repository, *_rest = _prepared_batch()
    submitted_at = datetime(2026, 7, 16, tzinfo=timezone.utc)
    statuses = ("no_capacity", "blocked_no_runner", "retryable")
    candidates = tuple(
        SingleEntryDispatchCandidate(
            id=f"entry-{index}",
            job_id=f"job-{index}",
            priority=10,
            submitted_at=submitted_at,
            state="waiting",
            attempts=0,
            last_error="",
            state_changed_at=None,
            version=1,
        )
        for index in range(4)
    )
    outcomes = (
        SingleEntryDispatchOutcome(
            candidates[0].id,
            candidates[0].job_id,
            "no_capacity",
            None,
            False,
        ),
        SingleEntryDispatchOutcome(
            candidates[1].id,
            candidates[1].job_id,
            "blocked_no_runner",
            None,
            False,
            BlockedNoRunnerIntent(
                candidates[1].id,
                candidates[1].job_id,
                2,
                "docker",
            ),
        ),
        SingleEntryDispatchOutcome(
            candidates[2].id,
            candidates[2].job_id,
            "retryable",
            None,
            False,
        ),
    )
    failure = SchedulerPreparationFailure(
        candidate=candidates[3],
        error_code="dispatch_prepare_failed",
        entry=QueueEntryRecord(
            id=candidates[3].id,
            job_id=candidates[3].job_id,
            priority=candidates[3].priority,
            submitted_at=submitted_at,
            state_changed_at=None,
            state="waiting",
            attempts=1,
            last_error="dispatch_prepare_failed",
            gang_id=None,
            version=2,
            created=False,
        ),
        released_allocations=0,
    )
    batch = SchedulerPreparationBatch(
        planned_candidates=candidates,
        items=(*outcomes, failure),
        counts=SchedulerPreparationCounts(4, 0, 0, 1, 1, 1, 1),
    )
    calls: list[str] = []

    def forbidden(*_args, **_kwargs):
        """被跳过的条目触发任何回调即视为失败。"""

        calls.append("forbidden")
        raise AssertionError("skipped item 不得触发 callback")

    result = deliver_prepared_single_entries(
        batch,
        repository,
        build_envelope=forbidden,
        deliver_core=_deliver_core,
        deliver_runner=forbidden,
    )

    assert tuple(item.entry_id for item in result.items) == tuple(
        candidate.id for candidate in candidates
    )
    assert tuple(item.preparation_status for item in result.items) == (
        *statuses,
        "failed",
    )
    assert tuple(item.status for item in result.items) == ("skipped",) * 4
    assert all(item.receipt is None for item in result.items)
    assert all(item.acknowledgement is None for item in result.items)
    assert result.counts == SchedulerDeliveryCounts(4, 4, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    assert calls == []


def test_v3_delivery_uses_fresh_intent_payload_and_rejects_runner_mutation() -> None:
    """builder/Runner 在事务外收到新载荷，且 callback 篡改必须失败关闭。"""

    from backend.scheduler.services.scheduler_delivery_v3 import deliver_prepared_single_entries
    from backend.scheduler.services.scheduler_tick_v3 import SingleEntryDispatchIntent

    host, repository, _candidate, outcome, batch = _prepared_batch()
    assert outcome.intent is not None
    envelope = _build_envelope(outcome.intent)
    earlier_payload = envelope.to_event_payload()
    earlier_payload["queue_entry_id"] = "entry-tampered"
    callback_order: list[str] = []

    def build_envelope(intent):
        """校验意图在事务外被完整重建后复用同一信封。"""

        assert host.gateway.v3_transaction_snapshots == []
        assert type(intent) is SingleEntryDispatchIntent
        assert intent == outcome.intent
        assert intent is not outcome.intent
        assert (intent.project_id, intent.job_version) == (
            outcome.intent.project_id,
            outcome.intent.job_version,
        )
        callback_order.append("build")
        return envelope

    def deliver_runner(plugin_id, api_name, _delegation_reference, payload):
        """校验载荷为新副本，并篡改载荷验证失败关闭。"""

        assert host.gateway.v3_transaction_snapshots == []
        assert plugin_id == outcome.intent.runner_plugin_id
        assert api_name == "training.runner.dispatch.v3"
        assert payload is not earlier_payload
        assert payload["queue_entry_id"] == outcome.intent.entry_id
        assert payload["job_spec"]["project_id"] == outcome.intent.project_id
        callback_order.append("runner")
        receipt = _receipt_payload(payload)
        payload["callback_secret"] = "must-not-survive"
        return receipt

    result = deliver_prepared_single_entries(
        batch,
        repository,
        build_envelope=build_envelope,
        deliver_core=_deliver_core,
        deliver_runner=deliver_runner,
    )

    assert callback_order == ["build", "runner"]
    assert result.items[0].status == "uncertain"
    current = repository.get_queue_entry_by_job(outcome.job_id)
    assert current is not None and current.state == "allocating"
    assert "callback_secret" not in repr(result)
    transaction_begins = [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name == "data:_transaction:begin"
    ]
    assert transaction_begins


@pytest.mark.parametrize(
    ("failure_stage", "first_status"),
    (
        ("build", "build_failed"),
        ("core_ensure", "core_ensure_retryable"),
        ("runner", "uncertain"),
        ("receipt", "uncertain"),
        ("core_commit", "core_commit_retryable"),
        ("ack", "ack_retryable"),
    ),
)
def test_v3_delivery_isolates_each_item_failure_and_continues(
    failure_stage: str,
    first_status: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首项任一普通失败不得阻止后续准备项完成派发与 ACK。"""

    from backend.scheduler.services import scheduler_delivery_v3

    _host, repository, _candidates, outcomes, batch = _two_prepared_batch()
    first_job = outcomes[0].job_id
    original_ack = scheduler_delivery_v3.acknowledge_single_entry_dispatch

    def build_envelope(intent):
        """仅首项在 build 阶段抛错，其余正常构建。"""

        if failure_stage == "build" and intent.job_id == first_job:
            raise RuntimeError("first build failure")
        return _build_envelope(intent)

    def deliver_runner(_plugin_id, _api_name, _delegation_reference, payload):
        """按失败阶段让首项抛错或返回畸形回执。"""

        if payload["job_id"] == first_job:
            if failure_stage == "runner":
                raise RuntimeError("first runner failure")
            if failure_stage == "receipt":
                return {"malformed": "receipt"}
        return _receipt_payload(payload)

    def deliver_core(api_name, payload):
        """按失败阶段让首项的 ensure 或 commit 抛错。"""

        if payload["job_id"] == first_job:
            if failure_stage == "core_ensure" and api_name.endswith("ensure.v3"):
                raise RuntimeError("first core ensure failure")
            if failure_stage == "core_commit" and api_name.endswith("commit.v3"):
                raise RuntimeError("first core commit failure")
        return _deliver_core(api_name, payload)

    def acknowledge(repository_arg, *, intent):
        """按失败阶段让首项 ACK 抛错，其余走原始实现。"""

        if failure_stage == "ack" and intent.job_id == first_job:
            raise RuntimeError("first ack failure")
        return original_ack(repository_arg, intent=intent)

    monkeypatch.setattr(
        scheduler_delivery_v3,
        "acknowledge_single_entry_dispatch",
        acknowledge,
    )
    result = scheduler_delivery_v3.deliver_prepared_single_entries(
        batch,
        repository,
        build_envelope=build_envelope,
        deliver_core=deliver_core,
        deliver_runner=deliver_runner,
    )

    assert tuple(item.status for item in result.items) == (
        first_status,
        "acknowledged",
    )
    first = repository.get_queue_entry_by_job(outcomes[0].job_id)
    second = repository.get_queue_entry_by_job(outcomes[1].job_id)
    assert first is not None and first.state == "allocating"
    assert second is not None and second.state == "dispatched"


@pytest.mark.parametrize(
    "malformation",
    (
        "subclass",
        "short_shape",
        "trailing_shape",
        "mutable_items",
        "bool_count",
        "count_mismatch",
        "duplicate_identity",
        "nested_intent",
    ),
)
def test_v3_delivery_rebuilds_complete_batch_before_any_effect(
    malformation: str,
) -> None:
    """Batch exact shape、计数、身份和嵌套 DTO 篡改必须 fail closed。"""

    from backend.scheduler.services.scheduler_delivery_v3 import (
        deliver_prepared_single_entries,
    )
    from backend.scheduler.services.scheduler_preparation_v3 import (
        SchedulerPreparationBatch,
        SchedulerPreparationCounts,
    )

    host, repository, _candidate, _outcome, batch = _prepared_batch()
    malformed: object
    if malformation == "subclass":
        class BatchSubclass(SchedulerPreparationBatch):
            """用于验证 exact batch 契约。"""

        malformed = tuple.__new__(BatchSubclass, tuple(batch))
    elif malformation == "short_shape":
        malformed = tuple.__new__(SchedulerPreparationBatch, (batch.items,))
    elif malformation == "trailing_shape":
        malformed = tuple.__new__(
            SchedulerPreparationBatch,
            (*tuple(batch), "trailing"),
        )
    elif malformation == "mutable_items":
        malformed = tuple.__new__(
            SchedulerPreparationBatch,
            (
                batch.planned_candidates,
                list(batch.items),
                batch.counts,
            ),
        )
    elif malformation == "bool_count":
        counts = tuple.__new__(
            SchedulerPreparationCounts,
            (True, 1, 0, 0, 0, 0, 0),
        )
        malformed = tuple.__new__(
            SchedulerPreparationBatch,
            (
                batch.planned_candidates,
                batch.items,
                counts,
            ),
        )
    elif malformation == "count_mismatch":
        malformed = tuple.__new__(
            SchedulerPreparationBatch,
            (
                batch.planned_candidates,
                batch.items,
                SchedulerPreparationCounts(1, 0, 0, 1, 0, 0, 0),
            ),
        )
    elif malformation == "duplicate_identity":
        malformed = tuple.__new__(
            SchedulerPreparationBatch,
            (
                (
                    batch.planned_candidates[0],
                    batch.planned_candidates[0],
                ),
                (batch.items[0], batch.items[0]),
                SchedulerPreparationCounts(2, 2, 0, 0, 0, 0, 0),
            ),
        )
    else:
        stored_outcome = batch.items[0]
        assert stored_outcome.intent is not None
        object.__setattr__(stored_outcome.intent, "entry_version", True)
        malformed = batch
    calls: list[str] = []
    host.gateway.calls.clear()

    def callback(*_args):
        """批次校验通过前触发任何回调即视为失败。"""

        calls.append("callback")
        raise AssertionError("batch validation 后才可调用 callback")

    with pytest.raises((AttributeError, IndexError, TypeError, ValueError)):
        deliver_prepared_single_entries(
            malformed,
            repository,
            build_envelope=callback,
            deliver_core=_deliver_core,
            deliver_runner=callback,
        )

    assert calls == []
    assert host.gateway.calls == []


@pytest.mark.parametrize(
    ("tampering", "shape"),
    (
        ("reordered", "legacy_two_field"),
        ("replaced", "legacy_two_field"),
        ("reordered", "exact_three_field"),
        ("replaced", "exact_three_field"),
    ),
)
def test_v3_delivery_rejects_hostile_items_only_changes_before_any_effect(
    tampering: str,
    shape: str,
) -> None:
    """候选证明不变时，items-only 重排或同计数替换必须在所有副作用前拒绝。"""

    from backend.scheduler.services.scheduler_delivery_v3 import (
        deliver_prepared_single_entries,
    )
    from backend.scheduler.services.scheduler_preparation_v3 import SchedulerPreparationBatch
    from backend.scheduler.services.scheduler_tick_v3 import (
        SingleEntryDispatchIntent,
        SingleEntryDispatchOutcome,
    )

    host, repository, candidates, _outcomes, batch = _two_prepared_batch()
    if tampering == "reordered":
        hostile_items = tuple(reversed(batch.items))
    else:
        source = batch.items[1]
        assert source.intent is not None
        replacement_intent = SingleEntryDispatchIntent(
            entry_id="entry-hostile-replacement",
            job_id="job-hostile-replacement",
            project_id=source.intent.project_id,
            job_version=source.intent.job_version,
            entry_version=source.intent.entry_version,
            transitioned_at=source.intent.transitioned_at,
            runner_kind=source.intent.runner_kind,
            runner_plugin_id=source.intent.runner_plugin_id,
            node_uuid=source.intent.node_uuid,
            allocations=source.intent.allocations,
        )
        replacement = SingleEntryDispatchOutcome(
            entry_id=replacement_intent.entry_id,
            job_id=replacement_intent.job_id,
            status=source.status,
            intent=replacement_intent,
            reservation_retained=source.reservation_retained,
        )
        hostile_items = (batch.items[0], replacement)
    raw_shape = (
        (hostile_items, batch.counts)
        if shape == "legacy_two_field"
        else (candidates, hostile_items, batch.counts)
    )
    hostile = tuple.__new__(SchedulerPreparationBatch, raw_shape)
    calls: list[str] = []
    host.gateway.calls.clear()

    def callback(*_args):
        """敌意批次触发任何回调即视为失败。"""

        calls.append("callback")
        raise AssertionError("hostile batch 必须在 callback 前被拒绝")

    with pytest.raises((AttributeError, IndexError, TypeError, ValueError)):
        deliver_prepared_single_entries(
            hostile,
            repository,
            build_envelope=callback,
            deliver_core=_deliver_core,
            deliver_runner=callback,
        )

    assert calls == []
    assert host.gateway.calls == []


def test_v3_delivery_rejects_repository_impostor_before_callbacks() -> None:
    """服务只接受 exact SchedulerDataRepository。"""

    from backend.scheduler.services.scheduler_delivery_v3 import deliver_prepared_single_entries

    _host, _repository, _candidate, _outcome, batch = _prepared_batch()
    calls: list[str] = []

    def callback(*_args):
        """仓储校验通过前触发任何回调即视为失败。"""

        calls.append("callback")
        raise AssertionError("repository 验证后才可调用 callback")

    with pytest.raises(TypeError, match="repository|精确"):
        deliver_prepared_single_entries(
            batch,
            object(),
            build_envelope=callback,
            deliver_core=_deliver_core,
            deliver_runner=callback,
        )

    assert calls == []


def test_v3_delivery_result_shapes_are_exact_frozen_deeply_rebuilt_and_bounded() -> None:
    """公开 result DTO 必须深重建、冻结并严格绑定 shape/status/count。"""

    from backend.scheduler.services.scheduler_delivery_v3 import (
        SchedulerDeliveryBatch,
        SchedulerDeliveryCounts,
        SchedulerDeliveryItem,
    )
    from backend.scheduler.services.scheduler_tick_v3 import DispatchAcknowledgement
    from src.plugin_sdk.workload import RunnerDispatchReceipt

    dispatch_id = "a" * 64
    receipt = RunnerDispatchReceipt(
        dispatch_id=dispatch_id,
        job_id="job-a",
        runner_kind="docker",
        runner_plugin_id="training-runner-docker",
        exec_handle_id=f"dispatch-{dispatch_id}",
        node_uuid="node-a",
        resource_id="container-a",
    )
    acknowledgement = DispatchAcknowledgement(
        entry_id="entry-a",
        job_id="job-a",
        state="dispatched",
        version=3,
        replayed=False,
    )
    item = SchedulerDeliveryItem(
        "entry-a",
        "job-a",
        "prepared",
        "acknowledged",
        receipt,
        acknowledgement,
    )
    counts = SchedulerDeliveryCounts(1, 0, 0, 0, 0, 0, 0, 0, 0, 1, 0)
    result = SchedulerDeliveryBatch((item,), counts)

    assert type(result) is SchedulerDeliveryBatch
    assert type(result.items) is tuple
    assert type(result.items[0]) is SchedulerDeliveryItem
    assert type(result.counts) is SchedulerDeliveryCounts
    assert result.items[0] is not item
    assert item.receipt is not receipt
    assert item.acknowledgement is not acknowledgement
    assert result.items[0].receipt is not item.receipt
    assert result.items[0].acknowledgement is not item.acknowledgement
    with pytest.raises(AttributeError):
        result.items = ()  # type: ignore[misc]
    with pytest.raises(AttributeError):
        result.items[0].status = "uncertain"  # type: ignore[misc]

    class ItemSubclass(SchedulerDeliveryItem):
        """用于验证 exact item 契约。"""

    class CountsSubclass(SchedulerDeliveryCounts):
        """用于验证 exact counts 契约。"""

    class BatchSubclass(SchedulerDeliveryBatch):
        """用于验证 exact batch 契约。"""

    with pytest.raises(TypeError, match="不允许子类"):
        ItemSubclass(*tuple(item))
    with pytest.raises(TypeError, match="不允许子类"):
        CountsSubclass(*tuple(counts))
    with pytest.raises(TypeError, match="不允许子类"):
        BatchSubclass((item,), counts)
    with pytest.raises(ValueError, match="精确整数"):
        SchedulerDeliveryCounts(True, 0, 0, 0, 0, 0, 0, 0, 0, 1, 0)
    with pytest.raises(ValueError, match="150"):
        SchedulerDeliveryCounts(151, 151, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    with pytest.raises(ValueError, match="receipt"):
        SchedulerDeliveryItem(
            "entry-a",
            "job-a",
            "prepared",
            "uncertain",
            receipt,
            None,
        )
    wrong_handle_receipt = RunnerDispatchReceipt(
        dispatch_id=dispatch_id,
        job_id="job-a",
        runner_kind="docker",
        runner_plugin_id="training-runner-docker",
        exec_handle_id="exec-other",
        node_uuid="node-a",
        resource_id="container-a",
    )
    with pytest.raises(ValueError, match="handle|receipt"):
        SchedulerDeliveryItem(
            "entry-a",
            "job-a",
            "prepared",
            "ack_retryable",
            wrong_handle_receipt,
            None,
        )
    with pytest.raises(ValueError, match="skipped"):
        SchedulerDeliveryItem(
            "entry-a",
            "job-a",
            "prepared",
            "skipped",
            None,
            None,
        )
    for raw_counts in (tuple(counts)[:-1], (*tuple(counts), 999)):
        forged_counts = tuple.__new__(SchedulerDeliveryCounts, raw_counts)
        with pytest.raises((IndexError, TypeError, ValueError), match="shape|tuple"):
            SchedulerDeliveryBatch((item,), forged_counts)


@pytest.mark.parametrize(
    "changed",
    (
        "entry_id",
        "entry_version",
        "job_id",
        "project_id",
        "job_version",
        "runner",
        "runner_plugin_id",
        "node_uuid",
        "allocation",
        "mutated_callback_intent",
        "mutated_callback_project",
    ),
)
def test_v3_delivery_binds_every_envelope_identity_before_runner(
    changed: str,
) -> None:
    """信封必须绑定 queue/job/runner/plugin/node/allocation 全部 intent 事实。"""

    from dataclasses import replace

    from backend.scheduler.services.scheduler_delivery_v3 import deliver_prepared_single_entries

    _host, repository, _candidate, _outcome, batch = _prepared_batch()
    calls: list[str] = []

    def build_envelope(intent):
        """按参数化方式伪造或原地篡改意图后构建信封。"""

        if changed == "mutated_callback_intent":
            object.__setattr__(intent, "entry_id", "entry-other")
            forged = intent
        elif changed == "mutated_callback_project":
            object.__setattr__(intent, "project_id", "project-other")
            forged = intent
        elif changed == "entry_id":
            forged = replace(intent, entry_id="entry-other")
        elif changed == "entry_version":
            forged = replace(intent, entry_version=intent.entry_version + 1)
        elif changed == "job_id":
            forged = replace(intent, job_id="job-other")
        elif changed == "project_id":
            forged = replace(intent, project_id="project-other")
        elif changed == "job_version":
            forged = replace(intent, job_version=intent.job_version + 1)
        elif changed == "runner":
            forged = replace(
                intent,
                runner_kind="venv",
                runner_plugin_id="training-runner-venv",
            )
        elif changed == "runner_plugin_id":
            forged = replace(
                intent,
                runner_plugin_id="training-runner-other",
            )
        elif changed == "node_uuid":
            forged = replace(intent, node_uuid="node-other")
        else:
            forged = replace(
                intent,
                allocations=(
                    replace(
                        intent.allocations[0],
                        gpu_device_id="gpu-other",
                    ),
                ),
            )
        return _build_envelope(forged)

    def deliver_runner(*_args):
        """身份不绑定的信封触发即视为失败。"""

        calls.append("runner")
        raise AssertionError("不绑定的信封不得交付")

    result = deliver_prepared_single_entries(
        batch,
        repository,
        build_envelope=build_envelope,
        deliver_core=_deliver_core,
        deliver_runner=deliver_runner,
    )

    assert result.items[0].status == "build_failed"
    assert calls == []


@pytest.mark.parametrize(
    ("field", "value"),
    (("project_id", "project-other"), ("job_version", 41)),
)
def test_v3_delivery_rejects_raw_envelope_authoritative_fact_tampering(
    field: str,
    value: object,
) -> None:
    """绕过信封构造器替换权威事实时按 build_failed 拒绝。"""

    from dataclasses import replace

    from backend.scheduler.services.scheduler_delivery_v3 import deliver_prepared_single_entries
    from backend.scheduler.services.scheduler_runner_envelope_v3 import RunnerDispatchEnvelope

    _host, repository, _candidate, _outcome, batch = _prepared_batch()
    calls: list[str] = []

    def build_envelope(intent):
        """在既有摘要下替换信封内的原始意图。"""

        envelope = _build_envelope(intent)
        raw = tuple(envelope)
        forged_intent = replace(raw[8], **{field: value})
        return tuple.__new__(
            RunnerDispatchEnvelope,
            (*raw[:8], forged_intent, raw[9]),
        )

    def deliver_runner(*_args):
        """篡改信封触发即视为失败。"""

        calls.append("runner")
        raise AssertionError("篡改信封不得交付 Runner")

    result = deliver_prepared_single_entries(
        batch,
        repository,
        build_envelope=build_envelope,
        deliver_core=_deliver_core,
        deliver_runner=deliver_runner,
    )

    assert result.items[0].status == "build_failed"
    assert calls == []
    current = repository.get_queue_entry_by_job("job-a")
    assert current is not None and current.state == "allocating"


def test_v3_delivery_source_and_live_v2_boundary() -> None:
    """Delivery V3 不得接入 live V1，也不得引入事务/网络/Worker 等旁路。"""

    import ast
    from pathlib import Path

    plugin_root = plugin_paths_for(__file__).root
    service_path = (
        plugin_root / "backend" / "scheduler" / "services" / "scheduler_delivery_v3.py"
    )
    tree = ast.parse(service_path.read_text(encoding="utf-8"))
    imports = {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    }
    assert imports <= {
        "__future__",
        "collections.abc",
        "datetime",
            "unicodedata",
            "src.plugin_sdk",
            "src.plugin_sdk.data",
        "src.plugin_sdk.optional_member",
            "src.plugin_sdk.runner_dispatch",
        "src.plugin_sdk.workload",
        "repositories",
        "scheduler_preparation_v3",
        "scheduler_runner_envelope_v3",
        "scheduler_tick_v3",
    }
    # 该公开纯工具函数只读取 SDK 声明的可选错误字段。
    # 它不构成派发、事务、网络或插件旁路。
    assert {
        (alias.name, alias.asname)
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and node.module == "src.plugin_sdk.optional_member"
        for alias in node.names
    } == {("read_optional_member", None)}
    forbidden_import_roots = {
        "django",
        "requests",
        "httpx",
        "apps",
        "util",
    }
    assert not {
        module.split(".", maxsplit=1)[0]
        for module in imports
    } & forbidden_import_roots
    live_source = (plugin_root / "backend" / "__init__.py").read_text(encoding="utf-8")
    # 合并后 live tick 经调度器子包的 shim 注册（scheduler/__init__.py 内部再
    # 引用 scheduler_live_v3），包入口不得退回直接导入 services.scheduler_tick。
    assert "from .scheduler import" in live_source
    assert "_tick_shim" in live_source
    assert "services.scheduler_tick import" not in live_source
    manifest_lines = (
        plugin_root / "plugin.yaml"
    ).read_text(encoding="utf-8").splitlines()
    assert "api_version: 2" in manifest_lines
    # 引号只是 YAML 的书写选择，断言实际解析出的 SDK 版本约束。
    manifest = yaml.safe_load("\n".join(manifest_lines))
    assert manifest["sdk_version"] == "^4.0"
