"""调度器终态对账的候选筛选、限流排序与逐任务错误隔离校验。

覆盖仅扫描持有活跃 GPU 分配的任务、稳定去重后应用 limit、终态身份 DTO 的严格
冻结契约，以及解析与恢复结果异常时按任务计数错误并继续处理后续任务。
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.plugin_sdk.data import RecordDTO, RecordKey
from src.plugin_sdk.testing import FakeHost
from compute_test_helpers import compute_test_host


pytestmark = pytest.mark.unit


def _host() -> FakeHost:
    """构造声明了守卫、GPU 设备、分配、队列条目四张表的沙箱宿主。

    Returns:
        已注册全部调度器模型与具名查询的沙箱宿主实例。
    """
    host = compute_test_host()
    host.declare_model(
        "JobAllocationGuard",
        fields={
            "id": "uuid", "job_id": "str", "version": "int", "idempotency_key": "str",
            "created_at": "datetime", "updated_at": "datetime",
        },
        operations=("list", "create", "update"),
        readable_fields=("job_id", "version", "idempotency_key", "created_at", "updated_at"),
        writable_fields=("job_id",),
        filters={"job_id": ("eq",)},
        ordering=("job_id", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
    )
    host.declare_model(
        "GpuDevice",
        fields={
            "id": "uuid", "node_uuid": "str", "accelerator_id": "str", "vendor": "str",
            "model": "str", "accelerator_backend": "str", "architecture": "str",
            "generation": "str", "sdk_family": "str", "sdk_version": "str",
            "compute_capability": "str", "total_memory_bytes": "int", "mig_enabled": "bool",
            "mig_parent_id": "str", "mig_profile": "str", "state": "str", "version": "int",
            "idempotency_key": "str",
        },
        operations=("get", "list", "create", "update"),
        readable_fields=(
            "node_uuid", "accelerator_id", "vendor", "model", "accelerator_backend",
            "architecture", "generation", "sdk_family", "sdk_version", "compute_capability",
            "total_memory_bytes", "mig_enabled", "mig_parent_id", "mig_profile", "state",
            "version", "idempotency_key",
        ),
        writable_fields=(
            "node_uuid", "accelerator_id", "vendor", "model", "accelerator_backend",
            "architecture", "generation", "sdk_family", "sdk_version", "compute_capability",
            "total_memory_bytes", "mig_enabled", "mig_parent_id", "mig_profile", "state",
        ),
        filters={"node_uuid": ("eq",), "accelerator_id": ("eq",), "state": ("eq",)},
        ordering=("node_uuid", "accelerator_id", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
    )
    host.declare_model(
        "GpuAllocation",
        fields={
            "id": "uuid", "gpu_device": "str", "job_id": "str", "state": "str",
            "mig_slice_id": "str", "reserved_at": "datetime", "released_at": "datetime",
            "version": "int", "idempotency_key": "str",
        },
        operations=("get", "list", "create", "update"),
        readable_fields=(
            "gpu_device", "job_id", "state", "mig_slice_id", "reserved_at", "released_at",
            "version", "idempotency_key",
        ),
        writable_fields=("gpu_device", "job_id", "state", "mig_slice_id", "reserved_at", "released_at"),
        filters={
            "gpu_device": ("eq", "in"),
            "job_id": ("eq",),
            "state": ("eq", "in"),
            "idempotency_key": ("eq",),
        },
        ordering=("id",),
        scope="plugin",
        idempotency_field="idempotency_key",
        named_queries=(
            {
                "name": "active_allocation_counts_by_job",
                "result": "scalar",
                "filters": {"state": ("in",)},
                "aggregate": "count",
                "field": "id",
                "group_fields": ("job_id",),
                "max_groups": 500,
            },
        ),
    )
    host.declare_model(
        "QueueEntry",
        fields={
            "id": "uuid", "job_id": "str", "priority": "int", "submitted_at": "datetime",
            "state": "str", "attempts": "int", "last_error": "str", "state_changed_at": "datetime",
            "gang_id": "str", "version": "int", "idempotency_key": "str",
        },
        operations=("get", "list", "create", "update"),
        readable_fields=(
            "job_id", "priority", "submitted_at", "state", "attempts", "last_error",
            "state_changed_at", "gang_id", "version", "idempotency_key",
        ),
        writable_fields=(
            "job_id", "priority", "submitted_at", "state", "attempts", "last_error",
            "state_changed_at", "gang_id",
        ),
        filters={"job_id": ("eq",), "state": ("eq", "in")},
        ordering=("priority", "submitted_at", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
    )
    return host


def _device() -> dict[str, object]:
    """构造一张在线的 H100 加速器设备快照。

    Returns:
        可直接写入 GpuDevice 的字段字典。
    """
    return {
        "node_uuid": "node-a",
        "accelerator_id": "gpu-0",
        "vendor": "nvidia",
        "model": "H100",
        "accelerator_backend": "cuda",
        "architecture": "hopper",
        "generation": "h100",
        "sdk_family": "cuda",
        "sdk_version": "12.4",
        "compute_capability": "9.0",
        "total_memory_bytes": 80 * 1024**3,
        "mig_enabled": False,
        "mig_parent_id": None,
        "mig_profile": None,
        "state": "online",
    }


def _host_with_allocation_relation() -> FakeHost:
    """在基础宿主上补充 GPU 设备到分配的反向关系声明。

    Returns:
        附带 allocations 关系的沙箱宿主实例。
    """
    return _host().declare_relation(
        "GpuDevice",
        name="allocations",
        target="GpuAllocation",
        direction="reverse",
        local_field="id",
        remote_field="gpu_device",
        cardinality="many",
        max_page_size=500,
    )


def _host_with_gang_allocation_relation() -> FakeHost:
    """在分配关系宿主上补充 Gang 集合与成员派发计划两张表。

    Returns:
        附带 Gang 模型声明的沙箱宿主实例。
    """
    host = _host_with_allocation_relation().declare_model(
        "GangSet",
        fields={
            "id": "uuid", "root_job_id": "str", "expected_members": "int",
            "members_ready": "int", "members_completed": "int",
            "rendezvous_master_addr": "str", "rendezvous_master_port": "int",
            "rendezvous_secret_redacted": "str", "state": "str", "version": "int",
            "idempotency_key": "str",
        },
        operations=("get", "list", "create", "update"),
        readable_fields=(
            "root_job_id", "expected_members", "members_ready", "members_completed",
            "rendezvous_master_addr", "rendezvous_master_port", "rendezvous_secret_redacted",
            "state", "version", "idempotency_key",
        ),
        writable_fields=(
            "root_job_id", "expected_members", "members_ready", "members_completed",
            "rendezvous_master_addr", "rendezvous_master_port", "rendezvous_secret_redacted",
            "state",
        ),
        filters={"root_job_id": ("eq",), "state": ("eq",)},
        ordering=("id",),
        scope="plugin",
        idempotency_field="idempotency_key",
    )
    return host.declare_model(
        "GangMemberDispatchPlan",
        fields={
            "id": "uuid", "gang_id": "str", "rank": "int", "node_uuid": "str",
            "allocation_ids": "json", "runner_kind": "str", "runner_plugin_id": "str",
            "dispatch_id": "str", "queue_entry_version": "int", "version": "int", "idempotency_key": "str",
            "created_at": "datetime", "updated_at": "datetime",
        },
        operations=("list", "create"),
        readable_fields=(
            "gang_id", "rank", "node_uuid", "allocation_ids", "runner_kind",
            "runner_plugin_id", "dispatch_id", "queue_entry_version", "version", "idempotency_key",
            "created_at", "updated_at",
        ),
        writable_fields=(
            "gang_id", "rank", "node_uuid", "allocation_ids", "runner_kind",
            "runner_plugin_id", "dispatch_id", "queue_entry_version",
        ),
        filters={
            "gang_id": ("eq",), "rank": ("eq",), "node_uuid": ("eq",),
            "dispatch_id": ("eq",),
        },
        ordering=("gang_id", "rank", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
        auto_now_add_fields=("created_at",),
        auto_now_fields=("updated_at",),
    )


def test_v3_reconciliation_recovers_terminal_queue_and_gpu_allocation() -> None:
    """对账识别终态任务，完成队列条目并释放其全部 GPU 分配。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.reconciliation_v3 import TerminalJobState, reconcile_terminal_jobs

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="terminal-job", priority=10)
    device = repository.save_gpu_device(_device())
    repository.reserve_gpu_allocation(
        job_id="terminal-job",
        gpu_device_id=device.id,
        mig_slice_id="",
    )

    result = reconcile_terminal_jobs(
        repository,
        resolve_job_state=lambda job_id: TerminalJobState(job_id, "completed"),
    )

    assert result.scanned == result.orphaned == result.recovered == 1
    assert result.errors == 0
    assert result.recovery_intents[0].released_allocations == 1
    assert result.recovery_intents[0].queue_completed is True
    assert repository.get_queue_entry_by_job("terminal-job").state == "done"
    assert repository.list_active_gpu_allocations() == ()


def test_v3_reconciliation_does_not_scan_a_waiting_queue_without_an_active_allocation() -> None:
    """无活跃分配的等待条目不进入扫描范围，也不触发状态解析。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.reconciliation_v3 import reconcile_terminal_jobs

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="missing-job", priority=0)
    resolved: list[str] = []

    result = reconcile_terminal_jobs(
        repository,
        resolve_job_state=lambda job_id: resolved.append(job_id),
    )

    assert result.scanned == result.orphaned == result.recovered == result.errors == 0
    assert result.recovery_intents == ()
    assert resolved == []
    assert repository.get_queue_entry_by_job("missing-job").state == "waiting"


def test_v3_reconciliation_recovers_a_missing_job_only_when_an_active_allocation_exists() -> None:
    """任务状态无法解析时，仅在存在活跃分配的前提下按 missing_job 恢复。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.reconciliation_v3 import reconcile_terminal_jobs

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="missing-job", priority=0)
    device = repository.save_gpu_device(_device())
    repository.reserve_gpu_allocation(
        job_id="missing-job",
        gpu_device_id=device.id,
        mig_slice_id="",
    )

    result = reconcile_terminal_jobs(repository, resolve_job_state=lambda _job_id: None)

    assert result.scanned == result.orphaned == result.recovered == 1
    assert result.errors == 0
    assert result.recovery_intents[0].reason == "missing_job"
    assert repository.get_queue_entry_by_job("missing-job").state == "done"


def test_v3_reconciliation_excludes_released_allocations_from_candidates() -> None:
    """分配已全部释放的任务不再作为对账候选。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.reconciliation_v3 import reconcile_terminal_jobs

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="released-job", priority=0)
    device = repository.save_gpu_device(_device())
    repository.reserve_gpu_allocation(
        job_id="released-job",
        gpu_device_id=device.id,
        mig_slice_id="",
    )
    assert repository.release_job_gpu_allocations("released-job") == 1
    resolved: list[str] = []

    result = reconcile_terminal_jobs(
        repository,
        resolve_job_state=lambda job_id: resolved.append(job_id),
    )

    assert result.scanned == 0
    assert result.recovery_intents == ()
    assert resolved == []
    assert repository.get_queue_entry_by_job("released-job").state == "waiting"


def test_v3_reconciliation_deduplicates_jobs_before_applying_stable_limit() -> None:
    """同一任务的多张分配先去重再应用 limit，恢复意图按任务聚合。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.reconciliation_v3 import TerminalJobState, reconcile_terminal_jobs

    repository = SchedulerDataRepository(_host().context().data)
    first = repository.save_gpu_device(_device())
    second = repository.save_gpu_device({**_device(), "accelerator_id": "gpu-1"})
    third = repository.save_gpu_device({**_device(), "accelerator_id": "gpu-2"})
    repository.reserve_gpu_allocation(job_id="job-b", gpu_device_id=first.id, mig_slice_id="")
    repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id=second.id, mig_slice_id="")
    repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id=third.id, mig_slice_id="")
    resolved: list[str] = []

    result = reconcile_terminal_jobs(
        repository,
        resolve_job_state=lambda job_id: (
            resolved.append(job_id) or TerminalJobState(job_id, "completed")
        ),
        limit=2,
    )

    assert result.scanned == 2
    assert resolved == ["job-a", "job-b"]
    assert result.orphaned == result.recovered == 2
    assert result.errors == 0
    assert tuple(intent.job_id for intent in result.recovery_intents) == ("job-a", "job-b")
    assert result.recovery_intents[0].released_allocations == 2
    assert repository.list_active_gpu_allocations() == ()


def test_v3_reconciliation_applies_limit_after_stable_distinct_job_ordering() -> None:
    """limit 在稳定去重排序之后生效，选取的是排序首位任务。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.reconciliation_v3 import TerminalJobState, reconcile_terminal_jobs

    repository = SchedulerDataRepository(_host().context().data)
    first = repository.save_gpu_device(_device())
    second = repository.save_gpu_device({**_device(), "accelerator_id": "gpu-1"})
    repository.reserve_gpu_allocation(job_id="job-z", gpu_device_id=first.id, mig_slice_id="")
    repository.reserve_gpu_allocation(job_id="job-a", gpu_device_id=second.id, mig_slice_id="")
    resolved: list[str] = []

    result = reconcile_terminal_jobs(
        repository,
        resolve_job_state=lambda job_id: (
            resolved.append(job_id) or TerminalJobState(job_id, "running")
        ),
        limit=1,
    )

    assert result.scanned == 1
    assert resolved == ["job-a"]


@pytest.mark.parametrize(
    ("job_id", "state"),
    (
        ("", "completed"),
        (" job-a", "completed"),
        ("job a", "completed"),
        ("\ud800", "completed"),
        ("job-a", "COMPLETED"),
        ("job-a", "unknown"),
        ("job-a", "\ud800"),
    ),
)
def test_v3_terminal_job_state_is_a_strict_frozen_identity_dto(job_id: str, state: str) -> None:
    """终态身份 DTO 拒绝空白、非法字符与非枚举状态值。"""
    from backend.scheduler.services.reconciliation_v3 import TerminalJobState

    with pytest.raises(ValueError):
        TerminalJobState(job_id, state)


def test_v3_terminal_job_state_cannot_be_mutated() -> None:
    """终态身份 DTO 构造后不可被改写。"""
    from backend.scheduler.services.reconciliation_v3 import TerminalJobState

    resolved = TerminalJobState("job-a", "completed")

    with pytest.raises(AttributeError):
        resolved.state = "running"  # type: ignore[misc]


def test_v3_reconciliation_counts_invalid_resolver_results_per_job_and_continues() -> None:
    """解析器返回非 DTO、身份不符或抛错时按任务计数错误并继续处理。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.reconciliation_v3 import TerminalJobState, reconcile_terminal_jobs

    repository = SchedulerDataRepository(_host().context().data)
    for index, job_id in enumerate(("job-a", "job-b", "job-c", "job-d")):
        device = repository.save_gpu_device({**_device(), "accelerator_id": f"gpu-{index}"})
        repository.reserve_gpu_allocation(job_id=job_id, gpu_device_id=device.id, mig_slice_id="")

    def resolve(job_id: str):
        """按 job id 返回预设的终态、错身份或畸形解析结果。"""
        if job_id == "job-a":
            return "completed"
        if job_id == "job-b":
            return TerminalJobState("other-job", "completed")
        if job_id == "job-c":
            raise RuntimeError("training-core unavailable")
        return TerminalJobState(job_id, "completed")

    result = reconcile_terminal_jobs(repository, resolve_job_state=resolve)

    assert result.scanned == 4
    assert result.errors == 3
    assert result.orphaned == result.recovered == 1
    assert tuple(intent.job_id for intent in result.recovery_intents) == ("job-d",)
    assert len(repository.list_active_gpu_allocations()) == 3


def test_v3_reconciliation_rejects_non_dto_and_wrong_identity_recovery_results_per_job() -> None:
    """恢复结果非 DTO 或身份不符时按任务计错，仅合法结果计入恢复数。"""
    from backend.scheduler.repositories import AllocationLeakRecoveryResult
    from backend.scheduler.services.reconciliation_v3 import TerminalJobState, reconcile_terminal_jobs

    class Repository:
        """按固定候选与逐个恢复结果响应的假调度仓储。"""

        def list_active_gpu_allocation_job_ids(self, *, limit: int):
            """断言候选批次带上限，并返回四个活跃分配任务。"""
            assert limit == 4
            return ("job-a", "job-b", "job-c", "job-d")

        def recover_terminal_job_allocation_leak(self, *, job_id: str):
            """按 job 返回泄漏恢复结果，含错身份与畸形响应场景。"""
            if job_id == "job-a":
                return {"job_id": job_id, "released_allocations": 1}
            if job_id == "job-b":
                return AllocationLeakRecoveryResult(
                    job_id="other-job",
                    entry=None,
                    released_allocations=1,
                    queue_completed=False,
                    already_recovered=False,
                )
            if job_id == "job-c":
                raise RuntimeError("storage unavailable")
            return AllocationLeakRecoveryResult(
                job_id=job_id,
                entry=None,
                released_allocations=1,
                queue_completed=False,
                already_recovered=False,
            )

    result = reconcile_terminal_jobs(
        Repository(),
        resolve_job_state=lambda job_id: TerminalJobState(job_id, "completed"),
        limit=4,
    )

    assert result.scanned == result.orphaned == 4
    assert result.errors == 3
    assert result.recovered == 1
    assert tuple(intent.job_id for intent in result.recovery_intents) == ("job-d",)


@pytest.mark.parametrize(
    ("candidates", "limit"),
    (
        (["job-a"], 1),
        (("job-a", "job-a"), 2),
        (("job-b", "job-a"), 2),
        (("job-a", "job-b"), 1),
        (("job a",), 1),
        (("\ud800",), 1),
    ),
)
def test_v3_reconciliation_rejects_malformed_candidate_batches_before_resolving(
    candidates: object,
    limit: int,
) -> None:
    """畸形候选批次（非元组、重复、乱序、非法 ID）在解析前整体拒绝。"""
    from backend.scheduler.services.reconciliation_v3 import TerminalJobState, reconcile_terminal_jobs

    class Repository:
        """直接吐出畸形候选批次的假调度仓储。"""

        def list_active_gpu_allocation_job_ids(self, *, limit: int):
            """返回待校验的畸形候选批次。"""
            return candidates

        def recover_terminal_job_allocation_leak(self, *, job_id: str):
            """一旦被调用即失败，证明畸形候选在解析阶段就被拒绝。"""
            raise AssertionError("不得恢复畸形候选")

    resolved: list[str] = []

    with pytest.raises(ValueError, match="候选"):
        reconcile_terminal_jobs(
            Repository(),
            resolve_job_state=lambda job_id: (
                resolved.append(job_id) or TerminalJobState(job_id, "running")
            ),
            limit=limit,
        )

    assert resolved == []


@pytest.mark.parametrize(
    "kwargs",
    (
        {"job_id": "job-a", "entry": None, "released_allocations": True,
         "queue_completed": False, "already_recovered": False},
        {"job_id": "job-a", "entry": None, "released_allocations": 5_001,
         "queue_completed": False, "already_recovered": False},
        {"job_id": "job-a", "entry": None, "released_allocations": 0,
         "queue_completed": False, "already_recovered": False},
    ),
)
def test_v3_allocation_recovery_result_has_strict_bounded_invariants(kwargs: dict[str, object]) -> None:
    """分配恢复结果的释放数必须为有界非零整数。"""
    from backend.scheduler.repositories import AllocationLeakRecoveryResult

    with pytest.raises(ValueError):
        AllocationLeakRecoveryResult(**kwargs)


def test_v3_allocation_recovery_result_rejects_mismatched_queue_identity() -> None:
    """恢复结果的 job_id 与其携带队列条目的 job_id 不一致时拒绝。"""
    from backend.scheduler.repositories import AllocationLeakRecoveryResult, SchedulerDataRepository

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="job-b", priority=0)
    recovered = repository.recover_terminal_job_allocation_leak(job_id="job-b")
    assert recovered.entry is not None

    with pytest.raises(ValueError, match="身份"):
        AllocationLeakRecoveryResult(
            job_id="job-a",
            entry=recovered.entry,
            released_allocations=0,
            queue_completed=True,
            already_recovered=False,
        )


@pytest.mark.parametrize(
    "malformation",
    (
        "entry_id",
        "job_id_numeric",
        "state_numeric",
        "state_subclass",
        "version",
        "version_string",
        "version_bool",
        "last_error",
        "last_error_numeric",
        "last_error_subclass",
        "state_changed_at",
        "state_changed_at_naive_datetime",
        "state_changed_at_naive_iso",
        "submitted_at_naive_datetime",
        "submitted_at_naive_iso",
    ),
)
def test_v3_allocation_recovery_rejects_malformed_update_response_and_rolls_back(
    malformation: str,
    monkeypatch,
) -> None:
    """队列条目更新响应畸形（字段类型、时间形态、版本）时整体回滚。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from src.plugin_sdk import time as sdk_time

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    job_id = "7" if malformation == "job_id_numeric" else "job-malformed-update"
    entry = repository.enqueue_queue_entry(job_id=job_id, priority=0)
    device = repository.save_gpu_device(_device())
    repository.reserve_gpu_allocation(
        job_id=job_id,
        gpu_device_id=device.id,
        mig_slice_id="",
    )
    current_before_recovery = repository.get_queue_entry_by_job(job_id)
    assert current_before_recovery is not None
    if "naive" in malformation:
        monkeypatch.setattr(sdk_time, "system_time_zone", lambda: timezone.utc)
    original_call_data = host.gateway.call_data

    def malformed_update_call_data(repository_name, operation, request):
        """在 QueueEntry 更新响应上注入指定的畸形字段。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name != "QueueEntry" or operation != "update":
            return result
        if malformation == "entry_id":
            return RecordDTO(
                key=RecordKey("wrong-entry-id"),
                fields=result.fields,
                version=result.version,
            )
        fields = dict(result.fields)
        if malformation == "job_id_numeric":
            fields["job_id"] = 7
            return RecordDTO(key=result.key, fields=fields, version=result.version)
        if malformation == "state_numeric":
            fields["state"] = 1
            return RecordDTO(key=result.key, fields=fields, version=result.version)
        if malformation == "state_subclass":
            fields["state"] = type("StateText", (str,), {})("done")
            return RecordDTO(key=result.key, fields=fields, version=result.version)
        if malformation == "last_error":
            fields["last_error"] = "forged"
            return RecordDTO(key=result.key, fields=fields, version=result.version)
        if malformation == "last_error_numeric":
            fields["last_error"] = 1
            return RecordDTO(key=result.key, fields=fields, version=result.version)
        if malformation == "last_error_subclass":
            fields["last_error"] = type("ErrorText", (str,), {})(
                "allocation_leak_recovered"
            )
            return RecordDTO(key=result.key, fields=fields, version=result.version)
        if malformation == "state_changed_at":
            fields["state_changed_at"] = datetime(2000, 1, 1, tzinfo=timezone.utc)
            return RecordDTO(key=result.key, fields=fields, version=result.version)
        if malformation == "state_changed_at_naive_datetime":
            fields["state_changed_at"] = fields["state_changed_at"].replace(tzinfo=None)
            return RecordDTO(key=result.key, fields=fields, version=result.version)
        if malformation == "state_changed_at_naive_iso":
            fields["state_changed_at"] = fields["state_changed_at"].replace(
                tzinfo=None
            ).isoformat()
            return RecordDTO(key=result.key, fields=fields, version=result.version)
        if malformation == "submitted_at_naive_datetime":
            fields["submitted_at"] = fields["submitted_at"].replace(tzinfo=None)
            return RecordDTO(key=result.key, fields=fields, version=result.version)
        if malformation == "submitted_at_naive_iso":
            fields["submitted_at"] = fields["submitted_at"].replace(
                tzinfo=None
            ).isoformat()
            return RecordDTO(key=result.key, fields=fields, version=result.version)
        if malformation == "version_string":
            return RecordDTO(
                key=result.key,
                fields=fields,
                version=str(entry.version + 1),  # type: ignore[arg-type]
            )
        if malformation == "version_bool":
            return RecordDTO(key=result.key, fields=fields, version=True)
        return RecordDTO(
            key=result.key,
            fields=fields,
            version=entry.version,
        )

    monkeypatch.setattr(host.gateway, "call_data", malformed_update_call_data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="更新结果"):
        repository.recover_terminal_job_allocation_leak(job_id=job_id)

    current = repository.get_queue_entry_by_job(job_id)
    assert current.state == "waiting"
    assert current.version == current_before_recovery.version
    active = repository.list_active_gpu_allocations()
    assert len(active) == 1
    assert active[0].state == "reserved"
    transaction_calls = [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name.startswith("data:_transaction:")
    ]
    assert transaction_calls == ["data:_transaction:begin", "data:_transaction:rollback"]


@pytest.mark.parametrize(
    "malformation",
    ("id", "job_id", "gpu_device", "mig_slice_id", "state", "version", "released_at"),
)
def test_v3_allocation_recovery_rejects_malformed_allocation_update_and_rolls_back(
    malformation: str,
    monkeypatch,
) -> None:
    """GPU 分配释放响应与预期不符时整体回滚，预占保持原状。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    repository.enqueue_queue_entry(job_id="job-malformed-allocation", priority=0)
    device = repository.save_gpu_device(_device())
    repository.reserve_gpu_allocation(
        job_id="job-malformed-allocation",
        gpu_device_id=device.id,
        mig_slice_id="slice-a",
    )
    second_device = repository.save_gpu_device({**_device(), "accelerator_id": "gpu-1"})
    repository.reserve_gpu_allocation(
        job_id="job-malformed-allocation",
        gpu_device_id=second_device.id,
        mig_slice_id="slice-b",
    )
    current_before_recovery = repository.get_queue_entry_by_job(
        "job-malformed-allocation"
    )
    assert current_before_recovery is not None
    allocations = repository.list_active_gpu_allocations()
    allocations_by_id = {allocation.id: allocation for allocation in allocations}
    original_call_data = host.gateway.call_data
    update_count = 0

    def malformed_update_call_data(repository_name, operation, request):
        """在第二次 GpuAllocation 更新响应上注入指定的畸形字段。"""
        nonlocal update_count
        result = original_call_data(repository_name, operation, request)
        if repository_name != "GpuAllocation" or operation != "update":
            return result
        update_count += 1
        if update_count == 1:
            return result
        allocation = allocations_by_id[str(result.key.id)]
        fields = dict(result.fields)
        key = result.key
        version = result.version
        if malformation == "id":
            key = RecordKey("wrong-allocation-id")
        elif malformation == "job_id":
            fields["job_id"] = "other-job"
        elif malformation == "gpu_device":
            fields["gpu_device"] = "other-device"
        elif malformation == "mig_slice_id":
            fields["mig_slice_id"] = "other-slice"
        elif malformation == "state":
            fields["state"] = "active"
        elif malformation == "version":
            version = allocation.version
        else:
            fields["released_at"] = datetime(2000, 1, 1, tzinfo=timezone.utc)
        return RecordDTO(key=key, fields=fields, version=version)

    monkeypatch.setattr(host.gateway, "call_data", malformed_update_call_data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="GPU 分配释放结果"):
        repository.recover_terminal_job_allocation_leak(job_id="job-malformed-allocation")

    current_entry = repository.get_queue_entry_by_job("job-malformed-allocation")
    assert current_entry.state == "waiting"
    assert current_entry.version == current_before_recovery.version
    active = repository.list_active_gpu_allocations()
    assert tuple(allocation.id for allocation in active) == tuple(
        allocation.id for allocation in allocations
    )
    assert all(allocation.state == "reserved" for allocation in active)
    assert all(allocation.released_at is None for allocation in active)
    transaction_calls = [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name.startswith("data:_transaction:")
    ]
    assert transaction_calls == ["data:_transaction:begin", "data:_transaction:rollback"]


def test_v3_gpu_allocation_record_strictly_parses_aware_released_at() -> None:
    """分配记录的释放时间按带偏移 ISO 串精确换算为 UTC。"""
    from backend.scheduler.repositories import GpuAllocationRecord

    record = GpuAllocationRecord.from_dto(RecordDTO(
        key=RecordKey("allocation-a"),
        fields={
            "gpu_device": "device-a",
            "job_id": "job-a",
            "state": "released",
            "mig_slice_id": "slice-a",
            "released_at": "2026-07-15T13:00:00+08:00",
        },
        version=2,
    ))

    assert record.released_at == datetime(2026, 7, 15, 5, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("id", 1),
        ("gpu_device", 1),
        ("job_id", 1),
        ("state", 1),
        ("mig_slice_id", 1),
        ("version", True),
        ("released_at", "2026-07-15T13:00:00"),
    ),
)
def test_v3_gpu_allocation_record_rejects_coercive_or_naive_fields(
    field: str,
    value: object,
) -> None:
    """分配记录拒绝非精确类型与无时区时间。"""
    from backend.scheduler.repositories import GpuAllocationRecord

    fields: dict[str, object] = {
        "gpu_device": "device-a",
        "job_id": "job-a",
        "state": "released",
        "mig_slice_id": "slice-a",
        "released_at": "2026-07-15T13:00:00+08:00",
    }
    key: object = "allocation-a"
    version: object = 2
    if field == "id":
        key = value
    elif field == "version":
        version = value
    else:
        fields[field] = value

    with pytest.raises(ValueError):
        GpuAllocationRecord.from_dto(RecordDTO(
            key=RecordKey(key),  # type: ignore[arg-type]
            fields=fields,
            version=version,  # type: ignore[arg-type]
        ))


def test_v3_recovery_intent_rejects_non_string_reason_explicitly() -> None:
    """恢复意图的原因字段必须是字符串，显式拒绝非字符串类型。"""
    from backend.scheduler.services.reconciliation_v3 import TerminalJobRecoveryIntent

    with pytest.raises(ValueError, match="原因"):
        TerminalJobRecoveryIntent(
            job_id="job-a",
            reason=1,  # type: ignore[arg-type]
            released_allocations=1,
            queue_completed=False,
        )


def test_v3_reconciliation_result_rejects_recovered_plus_errors_over_scanned() -> None:
    """对账结果的恢复数加错误数不得超过扫描数。"""
    from backend.scheduler.services.reconciliation_v3 import (
        TerminalJobReconciliationResult,
        TerminalJobRecoveryIntent,
    )

    with pytest.raises(ValueError, match="计数"):
        TerminalJobReconciliationResult(
            scanned=1,
            orphaned=1,
            recovered=1,
            errors=1,
            recovery_intents=(TerminalJobRecoveryIntent(
                job_id="job-a",
                reason="terminal_job:completed",
                released_allocations=1,
                queue_completed=False,
            ),),
        )


def test_v3_completion_releases_allocations_and_returns_budget_settlement_intent() -> None:
    """任务完成时释放分配并请求提交后结算预算。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.completion_v3 import (
        TerminalJobCompletion,
        complete_terminal_job,
    )

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="completed-job", priority=10)
    device = repository.save_gpu_device(_device())
    repository.reserve_gpu_allocation(
        job_id="completed-job",
        gpu_device_id=device.id,
        mig_slice_id="",
    )

    result = complete_terminal_job(
        repository,
        completion=TerminalJobCompletion("completed-job", "completed"),
    )

    assert result.state == "completed"
    assert result.completion.entry.state == "done"
    assert result.completion.released_allocations == 1
    assert result.completion.settle_budget_after_commit is True
    assert repository.list_active_gpu_allocations() == ()


def test_v3_completion_replay_does_not_request_duplicate_budget_settlement() -> None:
    """完成流程重放标记为已完成，不再请求重复的预算结算。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.completion_v3 import (
        TerminalJobCompletion,
        complete_terminal_job,
    )

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="completed-replay", priority=0)
    completion = TerminalJobCompletion("completed-replay", "completed")

    first = complete_terminal_job(repository, completion=completion)
    replay = complete_terminal_job(repository, completion=completion)

    assert first.completion.settle_budget_after_commit is True
    assert replay.completion.already_done is True
    assert replay.completion.settle_budget_after_commit is False


def test_v3_cancellation_releases_undispatched_allocations_and_returns_settlement_intent() -> None:
    """未派发任务的取消直接释放分配并返回结算意图，无需请求 Runner 取消。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.cancellation_v3 import (
        JobCancellationRequest,
        request_job_cancellation,
    )

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="cancelled-waiting", priority=10)
    device = repository.save_gpu_device(_device())
    repository.reserve_gpu_allocation(
        job_id="cancelled-waiting",
        gpu_device_id=device.id,
        mig_slice_id="",
    )

    result = request_job_cancellation(
        repository,
        request=JobCancellationRequest("cancelled-waiting"),
    )

    assert result.cancellation.entry.state == "done"
    assert result.cancellation.released_allocations == 1
    assert result.request_runner_cancellation_after_commit is False
    assert result.settle_budget_after_commit is True
    assert repository.list_active_gpu_allocations() == ()


def test_v3_cancellation_of_dispatched_job_defers_runner_cancellation_idempotently() -> None:
    """已派发任务的取消延后到提交后请求 Runner 取消，重放保持同一意图。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.cancellation_v3 import (
        JobCancellationRequest,
        request_job_cancellation,
    )

    repository = SchedulerDataRepository(_host().context().data)
    entry = repository.enqueue_queue_entry(job_id="cancelled-dispatched", priority=10)
    device = repository.save_gpu_device(_device())
    repository.reserve_gpu_allocation(
        job_id="cancelled-dispatched",
        gpu_device_id=device.id,
        mig_slice_id="",
    )
    repository.mark_queue_entry_dispatched(repository.claim_queue_entry(entry.id).id)

    first = request_job_cancellation(
        repository,
        request=JobCancellationRequest("cancelled-dispatched"),
    )
    replay = request_job_cancellation(
        repository,
        request=JobCancellationRequest("cancelled-dispatched"),
    )

    assert first.cancellation.entry.state == "dispatched"
    assert first.cancellation.released_allocations == 0
    assert first.request_runner_cancellation_after_commit is True
    assert first.settle_budget_after_commit is False
    assert replay.request_runner_cancellation_after_commit is True
    assert repository.list_active_gpu_allocations()[0].state == "reserved"


def test_v3_single_node_allocation_selects_the_first_eligible_online_node() -> None:
    """单节点分配在首个满足容量与在线约束的节点上占满所需卡数。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.allocation_v3 import (
        SingleNodeGpuAllocationRequest,
        reserve_single_node_gpu_allocation,
    )

    repository = SchedulerDataRepository(_host_with_allocation_relation().context().data)
    repository.save_gpu_device(_device())
    repository.save_gpu_device({**_device(), "accelerator_id": "gpu-1"})
    repository.save_gpu_device({**_device(), "node_uuid": "node-b", "accelerator_id": "gpu-0"})

    result = reserve_single_node_gpu_allocation(
        repository,
        request=SingleNodeGpuAllocationRequest(
            job_id="allocate-job",
            count=2,
            vendor="nvidia",
            min_memory_bytes=80 * 1024**3,
            online_node_uuids=("node-a", "node-b"),
        ),
    )

    assert result.node_uuid == "node-a"
    assert len(result.allocations) == 2
    assert tuple(item.state for item in result.allocations) == ("reserved", "reserved")


def test_v3_single_node_allocation_rejects_ineligible_or_busy_capacity() -> None:
    """显存不足或卡已被占用时拒绝分配，并给出可行动原因。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.allocation_v3 import (
        GpuCapacityUnavailable,
        SingleNodeGpuAllocationRequest,
        reserve_single_node_gpu_allocation,
    )

    repository = SchedulerDataRepository(_host_with_allocation_relation().context().data)
    first = repository.save_gpu_device(_device())
    repository.save_gpu_device({**_device(), "accelerator_id": "gpu-1", "total_memory_bytes": 40 * 1024**3})
    repository.reserve_gpu_allocation(job_id="occupied-job", gpu_device_id=first.id, mig_slice_id="")

    # 80GB 卡已被占用、另一张仅 40GB 低于 min_memory：容量不足必须拒绝。
    # 拒绝原因会区分「无池 / 全忙 / 型号不匹配」，本用例只保证拒绝发生且
    # 给出可行动原因（不同测试环境是否建池不同，不锁定具体分支）。
    with pytest.raises(GpuCapacityUnavailable) as excinfo:
        reserve_single_node_gpu_allocation(
            repository,
            request=SingleNodeGpuAllocationRequest(
                job_id="allocate-job",
                count=1,
                vendor="nvidia",
                min_memory_bytes=80 * 1024**3,
                online_node_uuids=("node-a",),
            ),
        )
    assert str(excinfo.value), '容量不足必须给出可行动的原因'


def test_v3_queue_claim_and_gpu_reservation_are_atomic_and_idempotent() -> None:
    """队列领取与 GPU 预占在同一操作内原子完成，重放不重复计数。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.allocation_v3 import (
        SingleNodeGpuAllocationRequest,
        claim_and_reserve_single_node_gpu_allocation,
    )

    repository = SchedulerDataRepository(_host_with_allocation_relation().context().data)
    entry = repository.enqueue_queue_entry(job_id="dispatch-job", priority=10)
    repository.save_gpu_device(_device())
    request = SingleNodeGpuAllocationRequest(
        job_id="dispatch-job",
        count=1,
        vendor="nvidia",
        min_memory_bytes=80 * 1024**3,
        online_node_uuids=("node-a",),
    )

    first = claim_and_reserve_single_node_gpu_allocation(
        repository,
        entry_id=entry.id,
        request=request,
    )
    replay = claim_and_reserve_single_node_gpu_allocation(
        repository,
        entry_id=entry.id,
        request=request,
    )

    assert first.entry.state == "allocating"
    assert first.entry.attempts == 1
    assert first.already_claimed is False
    assert replay.already_claimed is True
    assert replay.entry.attempts == 1
    assert tuple(item.id for item in replay.allocations) == tuple(item.id for item in first.allocations)


def test_v3_queue_claim_reactivates_released_idempotent_gpu_allocation() -> None:
    """失败重试时重新激活同一幂等键的已释放分配，而非新建分配。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.allocation_v3 import (
        SingleNodeGpuAllocationRequest,
        claim_and_reserve_single_node_gpu_allocation,
    )

    repository = SchedulerDataRepository(_host_with_allocation_relation().context().data)
    entry = repository.enqueue_queue_entry(job_id="dispatch-retry-job", priority=10)
    repository.save_gpu_device(_device())
    request = SingleNodeGpuAllocationRequest(
        job_id="dispatch-retry-job",
        count=1,
        vendor="nvidia",
        min_memory_bytes=80 * 1024**3,
        online_node_uuids=("node-a",),
    )

    first = claim_and_reserve_single_node_gpu_allocation(
        repository,
        entry_id=entry.id,
        request=request,
    )
    failed = repository.record_queue_entry_failure(
        entry.id,
        error_message="dispatch_prepare_failed",
    )
    retried = claim_and_reserve_single_node_gpu_allocation(
        repository,
        entry_id=entry.id,
        request=request,
    )

    assert failed.released_allocations == 1
    assert retried.entry.state == "allocating"
    assert retried.entry.attempts == 3
    assert retried.already_claimed is False
    assert tuple(item.id for item in retried.allocations) == tuple(
        item.id for item in first.allocations
    )
    assert retried.allocations[0].state == "reserved"
    assert retried.allocations[0].released_at is None
    assert retried.allocations[0].version == first.allocations[0].version + 2


def test_v3_single_node_replay_rechecks_in_transaction_after_recovery(
    monkeypatch,
) -> None:
    """重放路径在事务内复查，对账已恢复的任务导致容量不足而非重复分配。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.allocation_v3 import (
        GpuCapacityUnavailable,
        SingleNodeGpuAllocationRequest,
        claim_and_reserve_single_node_gpu_allocation,
    )

    repository = SchedulerDataRepository(_host_with_allocation_relation().context().data)
    entry = repository.enqueue_queue_entry(job_id="replay-race-job", priority=10)
    repository.save_gpu_device(_device())
    request = SingleNodeGpuAllocationRequest(
        job_id="replay-race-job",
        count=1,
        vendor="nvidia",
        min_memory_bytes=80 * 1024**3,
        online_node_uuids=("node-a",),
    )
    first = claim_and_reserve_single_node_gpu_allocation(
        repository,
        entry_id=entry.id,
        request=request,
    )
    original_claim = SchedulerDataRepository.claim_queue_entry_and_reserve_gpu_allocations
    interleaved = False

    def recover_before_replay_claim(current_repository, **kwargs):
        """在重放认领前插入一次泄漏恢复，制造交错竞争。"""
        nonlocal interleaved
        assert current_repository is repository
        interleaved = True
        recovered = repository.recover_terminal_queue_orphan(
            job_id="replay-race-job",
            expected_entry_id=entry.id,
        )
        assert recovered.status == "recovered"
        return original_claim(current_repository, **kwargs)

    monkeypatch.setattr(
        SchedulerDataRepository,
        "claim_queue_entry_and_reserve_gpu_allocations",
        recover_before_replay_claim,
    )

    with pytest.raises(GpuCapacityUnavailable, match="重试调度"):
        claim_and_reserve_single_node_gpu_allocation(
            repository,
            entry_id=entry.id,
            request=request,
        )

    assert interleaved is True
    current = repository.get_queue_entry_by_job("replay-race-job")
    assert current is not None and current.state == "done"
    allocations = repository.list_job_gpu_allocations("replay-race-job")
    assert tuple(item.id for item in allocations) == tuple(
        item.id for item in first.allocations
    )
    assert all(item.state == "released" for item in allocations)


def test_v3_queue_claim_rolls_back_when_a_selected_device_version_changes() -> None:
    """所选设备版本已变化时整体回滚，队列与分配均保持原状。"""
    from backend.scheduler.repositories import (
        GpuAllocationSelection,
        SchedulerDataRepository,
    )

    repository = SchedulerDataRepository(_host_with_allocation_relation().context().data)
    entry = repository.enqueue_queue_entry(job_id="stale-device-job", priority=10)
    device = repository.save_gpu_device(_device())
    selection = GpuAllocationSelection(
        gpu_device_id=device.id,
        mig_slice_id="",
        expected_device_version=device.version,
    )
    repository.set_gpu_device_state(device.id, state="drain")

    with pytest.raises(ValueError, match="设备版本已变化"):
        repository.claim_queue_entry_and_reserve_gpu_allocations(
            entry_id=entry.id,
            job_id="stale-device-job",
            selections=(selection,),
        )

    assert repository.get_queue_entry_by_job("stale-device-job").state == "waiting"
    assert repository.list_job_gpu_allocations("stale-device-job") == ()


def test_v3_gang_allocation_reserves_all_selected_nodes_in_one_operation() -> None:
    """Gang 分配在单个操作内为全部选定节点预占，重放复用同一批分配。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.allocation_v3 import (
        GpuCapacityUnavailable,
        GangGpuAllocationRequest,
        SingleNodeGpuAllocationRequest,
        reserve_gang_gpu_allocation,
    )

    repository = SchedulerDataRepository(_host_with_allocation_relation().context().data)
    repository.save_gpu_device(_device())
    repository.save_gpu_device({**_device(), "node_uuid": "node-b"})
    request = GangGpuAllocationRequest(
        allocation=SingleNodeGpuAllocationRequest(
            job_id="gang-job",
            count=1,
            vendor="nvidia",
            min_memory_bytes=80 * 1024**3,
            online_node_uuids=("node-a", "node-b"),
        ),
        expected_members=2,
    )

    result = reserve_gang_gpu_allocation(repository, request=request)
    replay = reserve_gang_gpu_allocation(repository, request=request)

    assert tuple(item.node_uuid for item in result.nodes) == ("node-a", "node-b")
    assert tuple(len(item.allocations) for item in result.nodes) == (1, 1)
    assert len(repository.list_job_gpu_allocations("gang-job")) == 2
    assert tuple(
        allocation.id
        for node in replay.nodes
        for allocation in node.allocations
    ) == tuple(
        allocation.id
        for node in result.nodes
        for allocation in node.allocations
    )


def test_v3_gang_allocation_rejects_partial_cluster_capacity_without_reservation() -> None:
    """集群容量不足以支撑全部成员时拒绝，且不留下任何预占。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.allocation_v3 import (
        GangGpuAllocationRequest,
        GpuCapacityUnavailable,
        SingleNodeGpuAllocationRequest,
        reserve_gang_gpu_allocation,
    )

    repository = SchedulerDataRepository(_host_with_allocation_relation().context().data)
    repository.save_gpu_device(_device())
    request = GangGpuAllocationRequest(
        allocation=SingleNodeGpuAllocationRequest(
            job_id="gang-job",
            count=1,
            vendor="nvidia",
            min_memory_bytes=80 * 1024**3,
            online_node_uuids=("node-a", "node-b"),
        ),
        expected_members=2,
    )

    with pytest.raises(GpuCapacityUnavailable, match="多节点 GPU 容量"):
        reserve_gang_gpu_allocation(repository, request=request)

    assert repository.list_job_gpu_allocations("gang-job") == ()


def test_v3_gang_dispatch_preparation_is_atomic_and_idempotent() -> None:
    """Gang 派发准备原子落库且幂等，成员计划与 Runner 类型变更时拒绝。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.allocation_v3 import (
        GpuCapacityUnavailable,
        GangGpuAllocationRequest,
        SingleNodeGpuAllocationRequest,
        prepare_gang_gpu_dispatch,
    )

    repository = SchedulerDataRepository(_host_with_gang_allocation_relation().context().data)
    entry = repository.enqueue_queue_entry(job_id="gang-dispatch", priority=10)
    repository.save_gpu_device(_device())
    repository.save_gpu_device({**_device(), "node_uuid": "node-b"})
    request = GangGpuAllocationRequest(
        allocation=SingleNodeGpuAllocationRequest(
            job_id="gang-dispatch",
            count=1,
            vendor="nvidia",
            min_memory_bytes=80 * 1024**3,
            online_node_uuids=("node-a", "node-b"),
        ),
        expected_members=2,
    )

    first = prepare_gang_gpu_dispatch(
        repository,
        entry_id=entry.id,
        rendezvous_master_port=29500,
        request=request,
        runner_kind="docker",
        runner_plugin_id="training-runner-docker",
    )
    replay = prepare_gang_gpu_dispatch(
        repository,
        entry_id=entry.id,
        rendezvous_master_port=29500,
        request=request,
        runner_kind="docker",
        runner_plugin_id="training-runner-docker",
    )

    assert first.gang.state == "forming"
    assert first.entry.state == "allocating"
    assert first.entry.gang_id == first.gang.id
    assert first.entry.attempts == 1
    assert len(repository.list_job_gpu_allocations("gang-dispatch")) == 2
    assert tuple(plan.rank for plan in first.member_plans) == (0, 1)
    assert tuple(plan.dispatch_id for plan in replay.member_plans) == tuple(
        plan.dispatch_id for plan in first.member_plans
    )
    assert replay.gang.id == first.gang.id
    assert replay.already_prepared is True
    assert replay.entry.attempts == 1
    with pytest.raises(GpuCapacityUnavailable, match="持久成员计划不一致"):
        prepare_gang_gpu_dispatch(
            repository,
            entry_id=entry.id,
            rendezvous_master_port=29500,
            request=request,
            runner_kind="venv",
            runner_plugin_id="training-runner-venv",
        )


def test_v3_gang_dispatch_replay_uses_persisted_multi_gpu_member_order() -> None:
    """多卡成员重放沿用已持久化的成员分配顺序。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.allocation_v3 import (
        GangGpuAllocationRequest,
        SingleNodeGpuAllocationRequest,
        prepare_gang_gpu_dispatch,
    )

    repository = SchedulerDataRepository(_host_with_gang_allocation_relation().context().data)
    entry = repository.enqueue_queue_entry(job_id="gang-multi-gpu", priority=10)
    for node_uuid, accelerator_id in (
        ("node-a", "gpu-a0"),
        ("node-a", "gpu-a1"),
        ("node-b", "gpu-b0"),
        ("node-b", "gpu-b1"),
    ):
        repository.save_gpu_device({
            **_device(),
            "node_uuid": node_uuid,
            "accelerator_id": accelerator_id,
        })
    request = GangGpuAllocationRequest(
        allocation=SingleNodeGpuAllocationRequest(
            job_id="gang-multi-gpu",
            count=2,
            vendor="nvidia",
            min_memory_bytes=80 * 1024**3,
            online_node_uuids=("node-a", "node-b"),
        ),
        expected_members=2,
    )

    first = prepare_gang_gpu_dispatch(
        repository,
        entry_id=entry.id,
        rendezvous_master_port=29500,
        request=request,
        runner_kind="docker",
        runner_plugin_id="training-runner-docker",
    )
    replayed = prepare_gang_gpu_dispatch(
        repository,
        entry_id=entry.id,
        rendezvous_master_port=29500,
        request=request,
        runner_kind="docker",
        runner_plugin_id="training-runner-docker",
    )

    assert tuple(
        tuple(allocation.id for allocation in node.allocations)
        for node in replayed.nodes
    ) == tuple(
        tuple(allocation.id for allocation in node.allocations)
        for node in first.nodes
    )
    assert tuple(plan.allocation_ids for plan in replayed.member_plans) == tuple(
        plan.allocation_ids for plan in first.member_plans
    )


def test_v3_gang_dispatch_preparation_rolls_back_queue_and_gang_on_stale_device() -> None:
    """设备版本过期时回滚队列与 Gang，不留下半成品派发。"""
    from backend.scheduler.repositories import (
        GangMemberPlanSpec,
        GpuAllocationSelection,
        SchedulerDataRepository,
    )

    repository = SchedulerDataRepository(_host_with_gang_allocation_relation().context().data)
    entry = repository.enqueue_queue_entry(job_id="stale-gang", priority=10)
    first = repository.save_gpu_device(_device())
    second = repository.save_gpu_device({**_device(), "node_uuid": "node-b"})
    member_specs = (
        GangMemberPlanSpec(
            0,
            "node-a",
            (GpuAllocationSelection(first.id, "", first.version),),
            "docker",
            "training-runner-docker",
        ),
        GangMemberPlanSpec(
            1,
            "node-b",
            (GpuAllocationSelection(second.id, "", second.version),),
            "docker",
            "training-runner-docker",
        ),
    )
    repository.set_gpu_device_state(second.id, state="drain")

    with pytest.raises(ValueError, match="设备版本已变化"):
        repository.prepare_gang_dispatch_and_reserve_gpu_allocations(
            entry_id=entry.id,
            job_id="stale-gang",
            expected_members=2,
            rendezvous_master_port=29500,
            member_specs=member_specs,
        )

    assert repository.get_queue_entry_by_job("stale-gang").state == "waiting"
    gang = repository.create_gang_set(
        root_job_id="stale-gang",
        expected_members=2,
        rendezvous_master_port=29500,
    )
    assert gang.created is True
    assert repository.list_job_gpu_allocations("stale-gang") == ()


def test_v3_reconciliation_skips_nonterminal_jobs_and_dry_run_keeps_data() -> None:
    """对账跳过非终态任务，dry_run 只统计不改动任何数据。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.reconciliation_v3 import TerminalJobState, reconcile_terminal_jobs

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="running-job", priority=0)
    repository.enqueue_queue_entry(job_id="dry-run-job", priority=0)
    first = repository.save_gpu_device(_device())
    second = repository.save_gpu_device({**_device(), "accelerator_id": "gpu-1"})
    repository.reserve_gpu_allocation(job_id="running-job", gpu_device_id=first.id, mig_slice_id="")
    repository.reserve_gpu_allocation(job_id="dry-run-job", gpu_device_id=second.id, mig_slice_id="")

    result = reconcile_terminal_jobs(
        repository,
        resolve_job_state=lambda job_id: TerminalJobState(
            job_id,
            "running" if job_id == "running-job" else "failed",
        ),
        dry_run=True,
    )

    assert result.scanned == 2
    assert result.orphaned == 1
    assert result.recovered == 0
    assert result.recovery_intents == ()
    assert repository.get_queue_entry_by_job("running-job").state == "waiting"
    assert repository.get_queue_entry_by_job("dry-run-job").state == "waiting"
    assert len(repository.list_active_gpu_allocations()) == 2


@pytest.mark.parametrize("limit", (0, 501, True, 1.0, "1"))
def test_v3_reconciliation_requires_a_bounded_limit(limit: object) -> None:
    """对账 limit 必须是 1–500 的整数，拒绝 0、超限与不精确类型。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.reconciliation_v3 import reconcile_terminal_jobs

    with pytest.raises(ValueError, match="上限"):
        reconcile_terminal_jobs(
            SchedulerDataRepository(_host().context().data),
            resolve_job_state=lambda _job_id: None,
            limit=limit,
        )


def test_capacity_shortage_reason_names_the_pool_problem() -> None:
    """容量不足异常的原因文案要指明具体的池问题。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.allocation_v3 import (
        GpuCapacityUnavailable,
        SingleNodeGpuAllocationRequest,
        reserve_single_node_gpu_allocation,
    )

    repository = SchedulerDataRepository(_host_with_allocation_relation().context().data)
    request = SingleNodeGpuAllocationRequest(
        job_id="reason-job",
        count=1,
        vendor="nvidia",
        min_memory_bytes=80 * 1024**3,
        online_node_uuids=("node-a",),
    )

    with pytest.raises(GpuCapacityUnavailable) as excinfo:
        reserve_single_node_gpu_allocation(repository, request=request)

    message = str(excinfo.value)
    assert "资源池" in message and "没有在线 GPU" in message
    assert "没有启用" not in message
