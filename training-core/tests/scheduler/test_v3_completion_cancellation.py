"""终态完成与取消的输入校验、DTO 不变量与事务回滚回归。"""
from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

import ast
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.plugin_sdk.data import PageDTO, RecordDTO, RecordKey
from src.plugin_sdk.testing import FakeHost
from compute_test_helpers import compute_test_host


pytestmark = pytest.mark.unit


_NOW = datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc)


class _IntSubclass(int):
    """int 子类，用于验证类型必须是精确 int 而非可强转子类。"""

    pass


def _host() -> FakeHost:
    """构造声明分配守卫、设备、分配与队列条目模型的测试宿主。"""
    host = compute_test_host()
    host.declare_model(
        "JobAllocationGuard",
        fields={"id": "uuid", "job_id": "str", "version": "int", "idempotency_key": "str", "created_at": "datetime", "updated_at": "datetime"},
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
        writable_fields=(
            "gpu_device", "job_id", "state", "mig_slice_id", "reserved_at", "released_at",
        ),
        filters={"gpu_device": ("eq", "in"), "job_id": ("eq",), "state": ("eq", "in")},
        ordering=("id",),
        scope="plugin",
        idempotency_field="idempotency_key",
    )
    return host.declare_model(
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


def _device(accelerator_id: str) -> dict[str, object]:
    """返回一台在线 H100 设备的快照字典。"""
    return {
        "node_uuid": "node-a",
        "accelerator_id": accelerator_id,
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


def _seed_two_allocations(repository, job_id: str) -> None:
    """为指定作业预留两块 GPU 分配。"""
    for index in range(2):
        device = repository.save_gpu_device(_device(f"gpu-{index}"))
        repository.reserve_gpu_allocation(
            job_id=job_id,
            gpu_device_id=device.id,
            mig_slice_id="",
        )


def _entry(
    *,
    job_id: str = "job-a",
    state: str = "done",
    last_error: str = "",
    created: bool = False,
):
    """构造便于篡改对照的队列条目记录。"""
    from backend.scheduler.repositories import QueueEntryRecord

    return QueueEntryRecord(
        id="entry-a",
        job_id=job_id,
        priority=1,
        submitted_at=_NOW,
        state_changed_at=_NOW,
        state=state,
        attempts=0,
        last_error=last_error,
        gang_id=None,
        version=2,
        created=created,
    )


@pytest.mark.parametrize(
    "job_id",
    (
        None,
        True,
        1,
        "",
        " job-a",
        "job-a ",
        "job a",
        "job\ta",
        "job\na",
        "\ud800",
        "j" * 129,
    ),
)
def test_v3_terminal_inputs_reject_non_exact_or_unsafe_job_ids(job_id: object) -> None:
    """非精确类型、带空白、含控制字符或超长的 job_id 在完成与取消入口都被拒。"""
    from backend.scheduler.services.cancellation_v3 import JobCancellationRequest
    from backend.scheduler.services.completion_v3 import TerminalJobCompletion

    with pytest.raises((TypeError, ValueError)):
        TerminalJobCompletion(job_id, "completed")  # type: ignore[arg-type]
    with pytest.raises((TypeError, ValueError)):
        JobCancellationRequest(job_id)  # type: ignore[arg-type]


@pytest.mark.parametrize("state", (None, 1, True, "", "COMPLETED", "killed", "unknown", "\ud800"))
def test_v3_completion_rejects_non_exact_or_unknown_terminal_state(state: object) -> None:
    """非精确类型或不在声明集合内的终态被拒绝。"""
    from backend.scheduler.services.completion_v3 import TerminalJobCompletion

    with pytest.raises((TypeError, ValueError)):
        TerminalJobCompletion("job-a", state)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "last_error",
    (
        None,
        1,
        True,
        "failure\nsecret",
        "failure\x00secret",
        "\ud800",
        "x" * 1_001,
        "🙂" * 751,
        "界" * 999 + "🙂",
    ),
)
def test_v3_completion_rejects_non_exact_or_unsafe_last_error(last_error: object) -> None:
    """含换行、空字节、代理对或超出字符与字节上限的失败原因被拒绝。"""
    from backend.scheduler.services.completion_v3 import TerminalJobCompletion

    with pytest.raises((TypeError, ValueError)):
        TerminalJobCompletion("job-a", "failed", last_error)  # type: ignore[arg-type]


def test_v3_completion_rejects_reserved_cancel_marker_prefix() -> None:
    """普通失败原因不得使用取消意图的保留前缀伪造取消语义。"""
    from backend.scheduler.services.completion_v3 import TerminalJobCompletion

    with pytest.raises(ValueError, match="保留|取消"):
        TerminalJobCompletion(
            "job-a",
            "failed",
            "__scheduler_cancel_intent_v1__:forged",
        )


def test_v3_ordinary_completion_error_cannot_replay_cancel_settlement() -> None:
    """带普通失败原因的完成不会被后续取消重复结算预算。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    repository = SchedulerDataRepository(_host().context().data)
    repository.enqueue_queue_entry(job_id="job-marker-collision", priority=1)
    completed = repository.complete_terminal_queue_entry(
        job_id="job-marker-collision",
        last_error="cancelled_by_admin",
    )

    replay = repository.cancel_queue_entry(job_id="job-marker-collision")

    assert completed.entry.last_error == "cancelled_by_admin"
    assert replay.already_done is True
    assert replay.settle_budget_after_commit is False


def test_v3_terminal_input_dtos_are_frozen_and_accept_all_declared_terminal_states() -> None:
    """终态输入 DTO 不可变，且四个声明终态都能构造。"""
    from backend.scheduler.services.cancellation_v3 import JobCancellationRequest
    from backend.scheduler.services.completion_v3 import TerminalJobCompletion

    for state in ("completed", "failed", "cancelled", "preempted"):
        completion = TerminalJobCompletion("job-a", state, "safe failure reason")
        with pytest.raises(FrozenInstanceError):
            completion.state = "failed"  # type: ignore[misc]
    request = JobCancellationRequest("job-a")
    with pytest.raises(FrozenInstanceError):
        request.job_id = "job-b"  # type: ignore[misc]


@pytest.mark.parametrize("last_error", ("x" * 1_000, "界" * 1_000))
def test_v3_terminal_inputs_accept_exact_character_and_utf8_byte_boundaries(
    last_error: str,
) -> None:
    """恰好处于字符与 UTF-8 字节上限的输入被正常接受。"""
    from backend.scheduler.services.cancellation_v3 import JobCancellationRequest
    from backend.scheduler.services.completion_v3 import TerminalJobCompletion

    job_id = "j" * 128
    completion = TerminalJobCompletion(job_id, "failed", last_error)
    cancellation = JobCancellationRequest(job_id)

    assert completion.job_id == cancellation.job_id == job_id
    assert completion.last_error == last_error
    assert len(last_error) == 1_000
    assert len(last_error.encode("utf-8")) in {1_000, 3_000}


@pytest.mark.parametrize(
    "changes",
    (
        {"job_id": "job-b"},
        {"entry": {"job_id": "job-a"}},
        {"entry": _entry(state="waiting")},
        {"entry": _entry(created=True)},
        {"released_allocations": True},
        {"released_allocations": _IntSubclass(0)},
        {"released_allocations": -1},
        {"released_allocations": 5_001},
        {"settle_budget_after_commit": 1},
        {"already_done": 0},
        {"settle_budget_after_commit": False, "already_done": False},
        {"settle_budget_after_commit": True, "already_done": True},
    ),
)
def test_v3_queue_completion_result_rejects_identity_type_and_flag_invariant_violations(
    changes: dict[str, object],
) -> None:
    """完成结果的标识不符或标志位组合违反不变量时被拒绝。"""
    from backend.scheduler.repositories import QueueCompletionResult

    values: dict[str, object] = {
        "job_id": "job-a",
        "entry": _entry(),
        "released_allocations": 1,
        "settle_budget_after_commit": True,
        "already_done": False,
    }
    values.update(changes)
    with pytest.raises((TypeError, ValueError)):
        QueueCompletionResult(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "changes",
    (
        {"job_id": "job-b"},
        {"entry": {"job_id": "job-a"}},
        {"entry": _entry(state="dispatched", last_error="__scheduler_cancel_intent_v1__:runner", created=True)},
        {"previous_state": "unknown"},
        {"released_allocations": True},
        {"released_allocations": _IntSubclass(0)},
        {"released_allocations": -1},
        {"request_runner_cancellation_after_commit": 1},
        {"settle_budget_after_commit": 0},
        {"already_done": 0},
        {"request_runner_cancellation_after_commit": True, "settle_budget_after_commit": True},
        {"request_runner_cancellation_after_commit": True, "released_allocations": 1},
        {"request_runner_cancellation_after_commit": True, "previous_state": "waiting"},
        {"request_runner_cancellation_after_commit": True, "entry": _entry(last_error="wrong")},
        {"already_done": True, "previous_state": "waiting"},
        {"already_done": True, "settle_budget_after_commit": True},
    ),
)
def test_v3_queue_cancellation_result_rejects_identity_type_and_flag_invariant_violations(
    changes: dict[str, object],
) -> None:
    """取消结果的标识、前态与标志位组合违反不变量时被拒绝。"""
    from backend.scheduler.repositories import QueueCancellationResult

    values: dict[str, object] = {
        "job_id": "job-a",
        "entry": _entry(state="dispatched", last_error="__scheduler_cancel_intent_v1__:runner"),
        "previous_state": "dispatched",
        "released_allocations": 0,
        "request_runner_cancellation_after_commit": True,
        "settle_budget_after_commit": False,
        "already_done": False,
    }
    values.update(changes)
    with pytest.raises((TypeError, ValueError)):
        QueueCancellationResult(**values)  # type: ignore[arg-type]


def test_v3_result_dtos_are_frozen_and_accept_each_valid_cancellation_branch() -> None:
    """各合法取消分支都能构造，且结果 DTO 不可变。"""
    from backend.scheduler.repositories import QueueCancellationResult, QueueCompletionResult
    from backend.scheduler.services.cancellation_v3 import JobCancellationResult
    from backend.scheduler.services.completion_v3 import TerminalJobCompletionResult

    completed = QueueCompletionResult(
        job_id="job-a",
        entry=_entry(),
        released_allocations=1,
        settle_budget_after_commit=True,
        already_done=False,
    )
    replay = QueueCompletionResult(
        job_id="job-a",
        entry=_entry(),
        released_allocations=0,
        settle_budget_after_commit=False,
        already_done=True,
    )
    runner = QueueCancellationResult(
        job_id="job-a",
        entry=_entry(state="dispatched", last_error="__scheduler_cancel_intent_v1__:runner"),
        previous_state="dispatched",
        released_allocations=0,
        request_runner_cancellation_after_commit=True,
        settle_budget_after_commit=False,
        already_done=False,
    )
    settled = QueueCancellationResult(
        job_id="job-a",
        entry=_entry(last_error="__scheduler_cancel_intent_v1__:settlement"),
        previous_state="waiting",
        released_allocations=1,
        request_runner_cancellation_after_commit=False,
        settle_budget_after_commit=True,
        already_done=False,
    )
    done = QueueCancellationResult(
        job_id="job-a",
        entry=_entry(),
        previous_state="done",
        released_allocations=0,
        request_runner_cancellation_after_commit=False,
        settle_budget_after_commit=False,
        already_done=True,
    )

    assert replay.already_done is True
    assert settled.settle_budget_after_commit is True
    assert done.already_done is True
    completion_result = TerminalJobCompletionResult(completion=completed, state="completed")
    cancellation_result = JobCancellationResult(
        cancellation=runner,
        request_runner_cancellation_after_commit=True,
        settle_budget_after_commit=False,
    )
    with pytest.raises(FrozenInstanceError):
        completion_result.state = "failed"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        cancellation_result.settle_budget_after_commit = True  # type: ignore[misc]


def test_v3_completion_wrapper_revalidates_directly_forged_nested_result() -> None:
    """绕过构造器直接篡改嵌套完成结果时，包装层重新校验并拒绝。"""
    from backend.scheduler.repositories import QueueCompletionResult
    from backend.scheduler.services.completion_v3 import TerminalJobCompletionResult

    completion = QueueCompletionResult(
        job_id="job-a",
        entry=_entry(),
        released_allocations=0,
        settle_budget_after_commit=True,
        already_done=False,
    )
    object.__setattr__(completion, "settle_budget_after_commit", False)
    with pytest.raises(ValueError, match="完成"):
        TerminalJobCompletionResult(completion=completion, state="completed")


def test_v3_cancellation_wrapper_revalidates_directly_forged_nested_result() -> None:
    """绕过构造器直接篡改嵌套取消结果时，包装层重新校验并拒绝。"""
    from backend.scheduler.repositories import QueueCancellationResult
    from backend.scheduler.services.cancellation_v3 import JobCancellationResult

    cancellation = QueueCancellationResult(
        job_id="job-a",
        entry=_entry(state="dispatched", last_error="__scheduler_cancel_intent_v1__:runner"),
        previous_state="dispatched",
        released_allocations=0,
        request_runner_cancellation_after_commit=True,
        settle_budget_after_commit=False,
        already_done=False,
    )
    object.__setattr__(cancellation, "settle_budget_after_commit", True)
    with pytest.raises(ValueError, match="取消"):
        JobCancellationResult(
            cancellation=cancellation,
            request_runner_cancellation_after_commit=True,
            settle_budget_after_commit=True,
        )


def test_v3_repository_results_reject_created_entry_projection() -> None:
    """仓储结果拒绝携带 created 标记的条目投影。"""
    from backend.scheduler.repositories import QueueCancellationResult, QueueCompletionResult

    with pytest.raises(ValueError, match="完成"):
        QueueCompletionResult(
            job_id="job-a",
            entry=_entry(created=True),
            released_allocations=0,
            settle_budget_after_commit=True,
            already_done=False,
        )
    with pytest.raises(ValueError, match="取消"):
        QueueCancellationResult(
            job_id="job-a",
            entry=_entry(
                state="dispatched",
                last_error="__scheduler_cancel_intent_v1__:runner",
                created=True,
            ),
            previous_state="dispatched",
            released_allocations=0,
            request_runner_cancellation_after_commit=True,
            settle_budget_after_commit=False,
            already_done=False,
        )


def test_v3_completion_service_fails_closed_on_non_dto_mismatched_identity_or_error() -> None:
    """完成服务对非 DTO、标识不符或失败原因被篡改的仓储结果一律拒绝。"""
    from backend.scheduler.repositories import QueueCompletionResult
    from backend.scheduler.services.completion_v3 import TerminalJobCompletion, complete_terminal_job

    mutated_flags = QueueCompletionResult(
        job_id="job-a",
        entry=_entry(last_error="expected"),
        released_allocations=0,
        settle_budget_after_commit=True,
        already_done=False,
    )
    object.__setattr__(mutated_flags, "settle_budget_after_commit", False)
    results = (
        {"job_id": "job-a"},
        QueueCompletionResult(
            job_id="job-b",
            entry=_entry(job_id="job-b"),
            released_allocations=0,
            settle_budget_after_commit=True,
            already_done=False,
        ),
        mutated_flags,
        QueueCompletionResult(
            job_id="job-a",
            entry=_entry(last_error="forged"),
            released_allocations=0,
            settle_budget_after_commit=True,
            already_done=False,
        ),
    )

    class Repository:
        """返回预设结果的仓储替身。"""

        result: object

        def complete_terminal_queue_entry(self, *, job_id: str, last_error: str):
            """直接返回待校验的预设结果。"""
            return self.result

    repository = Repository()
    for repository.result in results:
        with pytest.raises((TypeError, ValueError)):
            complete_terminal_job(
                repository,  # type: ignore[arg-type]
                completion=TerminalJobCompletion("job-a", "failed", "expected"),
            )


def test_v3_cancellation_service_fails_closed_on_non_dto_or_mismatched_identity() -> None:
    """取消服务对非 DTO 或标识不符的仓储结果一律拒绝。"""
    from backend.scheduler.repositories import QueueCancellationResult
    from backend.scheduler.services.cancellation_v3 import JobCancellationRequest, request_job_cancellation

    mutated_flags = QueueCancellationResult(
        job_id="job-a",
        entry=_entry(state="dispatched", last_error="__scheduler_cancel_intent_v1__:runner"),
        previous_state="dispatched",
        released_allocations=0,
        request_runner_cancellation_after_commit=True,
        settle_budget_after_commit=False,
        already_done=False,
    )
    object.__setattr__(mutated_flags, "settle_budget_after_commit", True)
    results = (
        {"job_id": "job-a"},
        QueueCancellationResult(
            job_id="job-b",
            entry=_entry(job_id="job-b", state="dispatched", last_error="__scheduler_cancel_intent_v1__:runner"),
            previous_state="dispatched",
            released_allocations=0,
            request_runner_cancellation_after_commit=True,
            settle_budget_after_commit=False,
            already_done=False,
        ),
        mutated_flags,
    )

    class Repository:
        """返回预设取消结果的仓储替身。"""

        result: object

        def cancel_queue_entry(self, *, job_id: str):
            """直接返回待校验的预设取消结果。"""
            return self.result

    repository = Repository()
    for repository.result in results:
        with pytest.raises((TypeError, ValueError)):
            request_job_cancellation(
                repository,  # type: ignore[arg-type]
                request=JobCancellationRequest("job-a"),
            )


def test_v3_terminal_services_reject_input_dto_subclasses_before_repository_call() -> None:
    """输入 DTO 的子类在触达仓储之前就被拒绝。"""
    from backend.scheduler.services.cancellation_v3 import (
        JobCancellationRequest,
        request_job_cancellation,
    )
    from backend.scheduler.services.completion_v3 import TerminalJobCompletion, complete_terminal_job

    class CompletionSubclass(TerminalJobCompletion):
        """完成输入的伪造子类。"""

        pass

    class CancellationSubclass(JobCancellationRequest):
        """取消请求的伪造子类。"""

        pass

    class Repository:
        """任何调用都视为失败的仓储替身。"""

        def complete_terminal_queue_entry(self, **_kwargs: object):
            """被调用即失败：完成服务不得在入参校验前触达仓储。"""
            raise AssertionError("不得调用 completion repository")

        def cancel_queue_entry(self, **_kwargs: object):
            """被调用即失败：取消服务不得在入参校验前触达仓储。"""
            raise AssertionError("不得调用 cancellation repository")

    with pytest.raises(TypeError, match="TerminalJobCompletion"):
        complete_terminal_job(
            Repository(),  # type: ignore[arg-type]
            completion=CompletionSubclass("job-a", "completed"),
        )
    with pytest.raises(TypeError, match="JobCancellationRequest"):
        request_job_cancellation(
            Repository(),  # type: ignore[arg-type]
            request=CancellationSubclass("job-a"),
        )


def _forged_queue_update(record: RecordDTO, malformation: str) -> RecordDTO:
    """按指定畸形类型篡改队列更新返回的 DTO。"""
    key = record.key
    fields = dict(record.fields)
    version = record.version
    if malformation == "entry_id":
        key = RecordKey("wrong-entry")
    elif malformation == "job_id":
        fields["job_id"] = "wrong-job"
    elif malformation == "state":
        fields["state"] = "waiting"
    elif malformation == "version":
        version = (record.version or 1) + 1
    elif malformation == "submitted_at":
        fields["submitted_at"] = datetime(2000, 1, 1, tzinfo=timezone.utc)
    elif malformation == "state_changed_at":
        fields["state_changed_at"] = datetime(2000, 1, 1, tzinfo=timezone.utc)
    elif malformation == "last_error":
        fields["last_error"] = "forged"
    elif malformation == "priority":
        fields["priority"] += 1
    elif malformation == "attempts":
        fields["attempts"] += 1
    elif malformation == "gang_id":
        fields["gang_id"] = "forged-gang"
    else:
        raise AssertionError(f"unknown malformation: {malformation}")
    return RecordDTO(key=key, fields=fields, version=version)


@pytest.mark.parametrize(
    "malformation",
    (
        "entry_id", "job_id", "state", "version", "submitted_at", "state_changed_at",
        "last_error", "priority", "attempts", "gang_id",
    ),
)
def test_v3_completion_rejects_forged_queue_update_and_rolls_back_all_allocations(
    malformation: str,
    monkeypatch,
) -> None:
    """队列更新被篡改时完成流程整体回滚，分配与队列状态不变。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    repository.enqueue_queue_entry(job_id="completion-rollback", priority=0)
    _seed_two_allocations(repository, "completion-rollback")
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        """对队列更新响应注入指定畸形。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name == "QueueEntry" and operation == "update":
            assert type(result) is RecordDTO
            return _forged_queue_update(result, malformation)
        return result

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="队列"):
        repository.complete_terminal_queue_entry(
            job_id="completion-rollback",
            last_error="terminal failure",
        )

    current = repository.get_queue_entry_by_job("completion-rollback")
    assert current is not None
    assert (current.state, current.last_error) == ("waiting", "")
    assert len(repository.list_active_gpu_allocations()) == 2
    assert [
        name for name, _args, _kwargs in host.gateway.calls if name.startswith("data:_transaction:")
    ][:2] == ["data:_transaction:begin", "data:_transaction:rollback"]


@pytest.mark.parametrize(
    "malformation",
    (
        "entry_id", "job_id", "state", "version", "submitted_at", "state_changed_at",
        "last_error", "priority", "attempts", "gang_id",
    ),
)
def test_v3_undispatched_cancellation_rejects_forged_done_update_and_rolls_back_all_allocations(
    malformation: str,
    monkeypatch,
) -> None:
    """未派发任务的取消在更新被篡改时整体回滚。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    repository.enqueue_queue_entry(job_id="cancel-rollback", priority=0)
    _seed_two_allocations(repository, "cancel-rollback")
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        """对队列更新响应注入指定畸形。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name == "QueueEntry" and operation == "update":
            assert type(result) is RecordDTO
            return _forged_queue_update(result, malformation)
        return result

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="队列"):
        repository.cancel_queue_entry(job_id="cancel-rollback")

    current = repository.get_queue_entry_by_job("cancel-rollback")
    assert current is not None
    assert (current.state, current.last_error) == ("waiting", "")
    assert len(repository.list_active_gpu_allocations()) == 2
    assert [
        name for name, _args, _kwargs in host.gateway.calls if name.startswith("data:_transaction:")
    ][:2] == ["data:_transaction:begin", "data:_transaction:rollback"]


@pytest.mark.parametrize(
    "malformation",
    (
        "entry_id", "job_id", "state", "version", "submitted_at", "state_changed_at",
        "last_error", "priority", "attempts", "gang_id",
    ),
)
def test_v3_dispatched_cancellation_rejects_forged_marker_update_and_rolls_back(
    malformation: str,
    monkeypatch,
) -> None:
    """已派发任务的取消在取消标记写入被篡改时整体回滚。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    queued = repository.enqueue_queue_entry(job_id="cancel-marker-rollback", priority=0)
    _seed_two_allocations(repository, "cancel-marker-rollback")
    claimed = repository.claim_queue_entry(queued.id)
    repository.mark_queue_entry_dispatched(claimed.id)
    before = repository.get_queue_entry_by_job("cancel-marker-rollback")
    assert before is not None
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        """对队列更新响应注入指定畸形。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name == "QueueEntry" and operation == "update":
            assert type(result) is RecordDTO
            return _forged_queue_update(result, malformation)
        return result

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="队列"):
        repository.cancel_queue_entry(job_id="cancel-marker-rollback")

    current = repository.get_queue_entry_by_job("cancel-marker-rollback")
    assert current is not None
    assert (current.state, current.last_error) == ("dispatched", "")
    assert current.state_changed_at == before.state_changed_at
    assert len(repository.list_active_gpu_allocations()) == 2
    assert [
        name for name, _args, _kwargs in host.gateway.calls if name.startswith("data:_transaction:")
    ][:2] == ["data:_transaction:begin", "data:_transaction:rollback"]


@pytest.mark.parametrize(
    "malformation",
    (
        "numeric_job_id", "priority_subclass", "attempts_subclass", "version_subclass",
        "created_true",
    ),
)
def test_v3_terminal_repository_rejects_non_exact_current_queue_record_before_any_write(
    malformation: str,
    monkeypatch,
) -> None:
    """当前队列记录字段非精确或标记异常时，在任何写操作前拒绝。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    repository.enqueue_queue_entry(job_id="7", priority=0)
    _seed_two_allocations(repository, "7")
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        """对队列 list 响应注入非精确类型或 created 标记。"""
        result = original_call_data(repository_name, operation, request)
        if repository_name == "QueueEntry" and operation == "list":
            assert type(result) is PageDTO and result.records
            record = result.records[0]
            fields = dict(record.fields)
            version = record.version
            if malformation == "numeric_job_id":
                fields["job_id"] = 7
            elif malformation == "priority_subclass":
                fields["priority"] = _IntSubclass(fields["priority"])
            elif malformation == "attempts_subclass":
                fields["attempts"] = _IntSubclass(fields["attempts"])
            elif malformation == "version_subclass":
                version = _IntSubclass(record.version)
            forged = RecordDTO(
                key=record.key,
                fields=fields,
                version=version,
                created=malformation == "created_true",
            )
            return PageDTO((forged,), result.total, result.page, result.page_size)
        return result

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="队列"):
        repository.complete_terminal_queue_entry(job_id="7")

    monkeypatch.setattr(host.gateway, "call_data", original_call_data)
    current = repository.get_queue_entry_by_job("7")
    assert current is not None and current.state == "waiting"
    assert len(repository.list_active_gpu_allocations()) == 2
    assert "data:JobAllocationGuard:update" in {
        name for name, _args, _kwargs in host.gateway.calls
    }
    assert not [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name in {"data:QueueEntry:update", "data:GpuAllocation:update"}
    ]


def test_v3_completion_and_cancellation_sources_have_no_host_or_external_side_effect_escape() -> None:
    """完成与取消源码不得触达宿主 DB、事件发布或动态属性访问。"""
    service_root = plugin_paths_for(__file__).root / "backend" / "scheduler" / "services"
    forbidden = (
        "src.plugin_sdk.database",
        "django",
        ".objects",
        "get_context",
        "publish_event",
        "call_training_core",
    )
    for name in ("completion_v3.py", "cancellation_v3.py"):
        source = (service_root / name).read_text(encoding="utf-8")
        assert not [item for item in forbidden if item in source]
        tree = ast.parse(source)
        assert not [
            node.func.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in {"getattr", "setattr", "hasattr"}
        ]
