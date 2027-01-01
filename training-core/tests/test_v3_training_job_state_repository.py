from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import MappingProxyType

import pytest

from src.plugin_sdk.data import (
    CreateRecord,
    DataClient,
    PageDTO,
    RecordDTO,
    RecordKey,
)
from src.plugin_sdk.errors import PluginConflictError
from src.plugin_sdk.testing import FakeHost


_DISPATCH_ID = "a" * 64
_TRANSITIONED_AT = datetime(2026, 7, 16, 8, 30, tzinfo=timezone.utc)


def _job_host() -> FakeHost:
    host = FakeHost(plugin_id="training-core").declare_model(
        "TrainingJob",
        fields={
            "id": "uuid",
            "project_id": "str",
            "experiment_id": "str",
            "submitted_by_user_id": "int",
            "state": "str",
            "version": "int",
            "runner_kind": "str",
            "runner_exec_handle": "str",
            "assigned_node_uuids_json": "json",
            "assigned_gpu_alloc_ids_json": "json",
            "state_changed_at": "datetime",
            "idempotency_key": "str",
        },
        operations=("list", "create", "update"),
        readable_fields=(
            "project_id",
            "experiment_id",
            "submitted_by_user_id",
            "state",
            "version",
            "runner_kind",
            "runner_exec_handle",
            "assigned_node_uuids_json",
            "assigned_gpu_alloc_ids_json",
            "state_changed_at",
            "idempotency_key",
        ),
        writable_fields=(
            "project_id",
            "experiment_id",
            "submitted_by_user_id",
            "state",
            "runner_kind",
            "runner_exec_handle",
            "assigned_node_uuids_json",
            "assigned_gpu_alloc_ids_json",
            "state_changed_at",
        ),
        filters={"id": ("eq",), "project_id": ("eq",)},
        ordering=("id",),
        idempotency_field="idempotency_key",
    )
    host.declare_model(
        "TrainingJobAttempt",
        fields={
            "id": "uuid",
            "job_id": "str",
            "project_id": "str",
            "experiment_id": "str",
            "attempt_no": "int",
            "version": "int",
            "runner_exec_handle": "str",
            "runner_kind": "str",
            "state": "str",
            "assigned_node_uuids_json": "json",
            "assigned_gpu_alloc_ids_json": "json",
            "idempotency_key": "str",
        },
        operations=("list", "create", "update"),
        readable_fields=(
            "job_id",
            "project_id",
            "experiment_id",
            "attempt_no",
            "version",
            "runner_exec_handle",
            "runner_kind",
            "state",
            "assigned_node_uuids_json",
            "assigned_gpu_alloc_ids_json",
            "idempotency_key",
        ),
        writable_fields=(
            "job_id",
            "project_id",
            "experiment_id",
            "attempt_no",
            "runner_exec_handle",
            "runner_kind",
            "state",
            "assigned_node_uuids_json",
            "assigned_gpu_alloc_ids_json",
        ),
        filters={
            "job_id": ("eq",),
            "project_id": ("eq",),
            "runner_exec_handle": ("eq",),
        },
        ordering=("attempt_no",),
        idempotency_field="idempotency_key",
    )
    host.declare_model(
        "JobOutboxEvent",
        fields={
            "id": "uuid",
            "aggregate_id": "str",
            "project_id": "str",
            "event_type": "str",
            "version": "int",
            "idempotency_key": "str",
            "payload_json": "json",
            "published": "bool",
            "published_at": "datetime",
            "failure_count": "int",
            "last_error": "str",
            "last_attempted_at": "datetime",
            "dead_lettered_at": "datetime",
            "created_at": "datetime",
        },
        operations=("list", "create"),
        readable_fields=(
            "aggregate_id",
            "project_id",
            "event_type",
            "version",
            "idempotency_key",
            "payload_json",
            "published",
            "published_at",
            "failure_count",
            "last_error",
            "last_attempted_at",
            "dead_lettered_at",
            "created_at",
        ),
        writable_fields=(
            "aggregate_id",
            "project_id",
            "event_type",
            "payload_json",
            "published",
            "published_at",
            "failure_count",
            "last_error",
            "last_attempted_at",
            "dead_lettered_at",
        ),
        filters={"idempotency_key": ("eq",)},
        ordering=("id",),
        idempotency_field="idempotency_key",
    )
    return host


def _create_job(
    host: FakeHost,
    *,
    project_id: str = "project-a",
    state: str = "queued",
    key: str = "job-a",
):
    job = host.context().data.repository("TrainingJob").create(
        CreateRecord({
            "project_id": project_id,
            "experiment_id": f"experiment-{project_id}",
            "submitted_by_user_id": 41,
            "state": state,
            "runner_kind": "",
            "runner_exec_handle": "",
            "assigned_node_uuids_json": [],
            "assigned_gpu_alloc_ids_json": [],
            "state_changed_at": None,
        }),
        idempotency_key=key,
    )
    host.context().data.repository("TrainingJobAttempt").create(
        CreateRecord({
            "job_id": str(job.key.id),
            "project_id": project_id,
            "experiment_id": f"experiment-{project_id}",
            "attempt_no": 1,
            "runner_exec_handle": "",
            "runner_kind": "",
            "state": "running",
            "assigned_node_uuids_json": [],
            "assigned_gpu_alloc_ids_json": [],
        }),
        idempotency_key=f"{job.key.id}:1",
    )
    return job


def _request(
    *,
    job_id: str,
    expected_job_version: int,
    **overrides,
):
    from backend.services.v3_scheduler_job_state import SchedulerDispatchBinding

    values = {
        "project_id": "project-a",
        "job_id": job_id,
        "node_uuid": "node-a",
        "expected_job_version": expected_job_version,
        "dispatch_id": _DISPATCH_ID,
        "runner_kind": "docker",
        "runner_plugin_id": "training-runner-docker",
        "exec_handle_id": f"dispatch-{_DISPATCH_ID}",
        "allocation_ids": ("allocation-1", "allocation-2"),
        "transitioned_at": _TRANSITIONED_AT,
    }
    values.update(overrides)
    return SchedulerDispatchBinding(
        **values,
    )


def _job_row(host: FakeHost, job_id: str) -> dict:
    return next(
        row
        for row in host.gateway.declared_v3_models["TrainingJob"].rows
        if row["id"] == job_id
    )


def _attempt_rows(host: FakeHost, job_id: str) -> list[dict]:
    return [
        row
        for row in host.gateway.declared_v3_models["TrainingJobAttempt"].rows
        if row["job_id"] == job_id
    ]


def _outbox_rows(host: FakeHost, job_id: str) -> list[dict]:
    return [
        row
        for row in host.gateway.declared_v3_models["JobOutboxEvent"].rows
        if row["aggregate_id"] == job_id
    ]


def _data_operation_names(host: FakeHost, start: int = 0) -> list[str]:
    return [
        operation
        for operation, _args, _kwargs in host.gateway.calls[start:]
        if operation.startswith("data:")
    ]


def _set_job_dispatch_binding(
    row: dict,
    request: object,
    *,
    state: str,
    version: int,
    transitioned_at: datetime = _TRANSITIONED_AT,
) -> None:
    row.update({
        "state": state,
        "version": version,
        "runner_kind": request.runner_kind,
        "runner_exec_handle": request.exec_handle_id,
        "assigned_node_uuids_json": [request.node_uuid],
        "assigned_gpu_alloc_ids_json": list(request.allocation_ids),
        "state_changed_at": transitioned_at,
    })


def test_prepare_dispatch_moves_queued_job_to_exact_allocating_binding() -> None:
    from backend.services.v3_scheduler_job_state import SchedulerJobStateV3Service

    host = _job_host()
    job = _create_job(host)
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )

    result = service.prepare_dispatch(
        _request(job_id=str(job.key.id), expected_job_version=job.version),
    )

    assert result.phase == "prepared"
    assert result.replayed is False
    assert result.job.job_id == job.key.id
    assert result.job.project_id == "project-a"
    assert result.job.experiment_id == "experiment-project-a"
    assert result.job.state == "allocating"
    assert result.job.version == job.version + 1
    assert result.job.runner_kind == "docker"
    assert result.job.runner_plugin_id == "training-runner-docker"
    assert result.job.dispatch_id == _DISPATCH_ID
    assert result.job.exec_handle_id == f"dispatch-{_DISPATCH_ID}"
    assert result.job.node_uuid == "node-a"
    assert result.job.allocation_ids == ("allocation-1", "allocation-2")
    assert result.job.state_changed_at == _TRANSITIONED_AT


def test_ensure_after_local_allocation_prepares_queued_job_exactly_once() -> None:
    from backend.services.v3_scheduler_job_state import SchedulerJobStateV3Service

    host = _job_host()
    job = _create_job(host)
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    request = _request(
        job_id=str(job.key.id),
        expected_job_version=job.version,
    )
    start = len(host.gateway.calls)

    result = service.ensure_dispatch(request)

    assert result.phase == "prepared"
    assert result.replayed is False
    assert result.job.job_id == job.key.id
    assert result.job.project_id == request.project_id
    assert result.job.state == "allocating"
    assert result.job.version == request.expected_job_version + 1
    assert result.job.runner_kind == request.runner_kind
    assert result.job.runner_plugin_id == request.runner_plugin_id
    assert result.job.dispatch_id == request.dispatch_id
    assert result.job.exec_handle_id == request.exec_handle_id
    assert result.job.node_uuid == request.node_uuid
    assert result.job.allocation_ids == request.allocation_ids
    assert result.job.state_changed_at == request.transitioned_at
    assert _data_operation_names(host, start) == [
        "data:_transaction:begin",
        "data:TrainingJob:list",
        "data:TrainingJob:update",
        "data:_transaction:commit",
    ]


@pytest.mark.parametrize(
    "timestamp_delta",
    (timedelta(0), timedelta(minutes=1)),
)
def test_ensure_after_core_prepare_replays_without_runner_or_outbox_access(
    timestamp_delta: timedelta,
) -> None:
    from backend.services.v3_scheduler_job_state import (
        SchedulerDispatchBinding,
        SchedulerJobStateV3Service,
    )

    host = _job_host()
    job = _create_job(host)
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    request = _request(
        job_id=str(job.key.id),
        expected_job_version=job.version,
    )
    prepared = service.ensure_dispatch(request)
    replay_request = SchedulerDispatchBinding(
        *tuple(request)[:-1],
        request.transitioned_at + timestamp_delta,
    )
    start = len(host.gateway.calls)

    replayed = service.ensure_dispatch(replay_request)

    assert replayed.phase == "prepared"
    assert replayed.replayed is True
    assert replayed.job.version == request.expected_job_version + 1
    # 重放响应回显本次绑定的时间戳（调度器侧按请求 epoch 严格校验）。
    # delta>0 即补偿重试形态：条目重新领取推进 ts，若回显行内旧值，
    # 调度器校验每轮必失败，任务永久卡 allocating（实测三任务死锁）。
    # 行本身不重写——下方数据操作序列断言（无 update）守护该目标。
    assert replayed.job.state_changed_at == replay_request.transitioned_at
    assert (
        replayed.job.job_id,
        replayed.job.dispatch_id,
        replayed.job.exec_handle_id,
        replayed.job.allocation_ids,
    ) == (
        prepared.job.job_id,
        prepared.job.dispatch_id,
        prepared.job.exec_handle_id,
        prepared.job.allocation_ids,
    )
    assert _data_operation_names(host, start) == [
        "data:_transaction:begin",
        "data:TrainingJob:list",
        "data:_transaction:commit",
    ]


def test_ensure_after_core_commit_before_queue_ack_discovers_committed_replay() -> None:
    from backend.services.v3_scheduler_job_state import (
        SchedulerDispatchBinding,
        SchedulerJobStateV3Service,
    )

    host = _job_host()
    job = _create_job(host)
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    ensure_request = _request(
        job_id=str(job.key.id),
        expected_job_version=job.version,
    )
    prepared = service.prepare_dispatch(ensure_request)
    committed_at = ensure_request.transitioned_at + timedelta(minutes=1)
    service.commit_dispatch(SchedulerDispatchBinding(
        project_id=ensure_request.project_id,
        job_id=ensure_request.job_id,
        node_uuid=ensure_request.node_uuid,
        expected_job_version=job.version,
        dispatch_id=ensure_request.dispatch_id,
        runner_kind=ensure_request.runner_kind,
        runner_plugin_id=ensure_request.runner_plugin_id,
        exec_handle_id=ensure_request.exec_handle_id,
        allocation_ids=ensure_request.allocation_ids,
        transitioned_at=committed_at,
    ))
    replay_request = SchedulerDispatchBinding(
        *tuple(ensure_request)[:-1],
        ensure_request.transitioned_at + timedelta(minutes=2),
    )
    start = len(host.gateway.calls)

    replayed = service.ensure_dispatch(replay_request)

    assert replayed.phase == "committed"
    assert replayed.replayed is True
    assert replayed.job.state == "dispatching"
    assert replayed.job.version == ensure_request.expected_job_version + 2
    assert replayed.job.state_changed_at == committed_at
    assert _data_operation_names(host, start) == [
        "data:_transaction:begin",
        "data:TrainingJob:list",
        "data:_transaction:commit",
    ]


@pytest.mark.parametrize(
    "case",
    (
        "dispatching_original_plus_one",
        "allocating_original_plus_two",
        "queued_other_version",
        "terminal_state",
        "unknown_dispatch_state",
        "partial_binding",
        "foreign_binding",
    ),
)
def test_ensure_dispatch_conflicts_on_inexact_state_version_or_binding(
    case: str,
) -> None:
    from backend.repositories.training_job_states import TrainingJobDispatchConflict
    from backend.services.v3_scheduler_job_state import SchedulerJobStateV3Service

    host = _job_host()
    job = _create_job(host)
    request = _request(
        job_id=str(job.key.id),
        expected_job_version=job.version,
    )
    row = _job_row(host, str(job.key.id))
    state = "allocating"
    version = request.expected_job_version + 1
    if case == "dispatching_original_plus_one":
        state = "dispatching"
    elif case == "allocating_original_plus_two":
        version = request.expected_job_version + 2
    elif case == "queued_other_version":
        state = "queued"
    elif case == "terminal_state":
        state = "completed"
    elif case == "unknown_dispatch_state":
        state = "running"
    _set_job_dispatch_binding(row, request, state=state, version=version)
    if case == "partial_binding":
        row["runner_exec_handle"] = ""
    elif case == "foreign_binding":
        row["assigned_node_uuids_json"] = ["node-b"]
    before = dict(row)
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    start = len(host.gateway.calls)

    with pytest.raises(TrainingJobDispatchConflict) as raised:
        service.ensure_dispatch(request)

    assert str(raised.value) == "训练作业 ensure 前置状态、版本或派发绑定冲突"
    assert row == before
    assert _data_operation_names(host, start) == [
        "data:_transaction:begin",
        "data:TrainingJob:list",
        "data:_transaction:rollback",
    ]


def test_ensure_missing_and_cross_project_are_identical_non_disclosing_conflicts() -> None:
    from backend.repositories.training_job_states import TrainingJobDispatchConflict
    from backend.services.v3_scheduler_job_state import SchedulerJobStateV3Service

    host = _job_host()
    foreign = _create_job(host, project_id="project-b", key="foreign-job")
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    messages = []

    for job_id in (str(foreign.key.id), "missing-job"):
        with pytest.raises(TrainingJobDispatchConflict) as raised:
            service.ensure_dispatch(
                _request(job_id=job_id, expected_job_version=1),
            )
        messages.append(str(raised.value))

    assert messages == [
        "训练作业不存在或不属于当前项目",
        "训练作业不存在或不属于当前项目",
    ]


def test_public_dispatch_projection_excludes_submission_idempotency_key() -> None:
    from backend.services.v3_scheduler_job_state import SchedulerJobStateV3Service

    host = _job_host()
    job = _create_job(host, key="submission-secret-correlation")
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )

    result = service.prepare_dispatch(
        _request(job_id=str(job.key.id), expected_job_version=job.version),
    )

    assert len(tuple(result.job)) == 13
    assert result.job.submitted_by_user_id == 41
    assert "idempotency_key" not in vars(type(result.job))
    assert "submission-secret-correlation" not in tuple(result.job)


def test_prepare_dispatch_exact_replay_does_not_update_or_rewrite_timestamp() -> None:
    from backend.services.v3_scheduler_job_state import (
        SchedulerDispatchBinding,
        SchedulerJobStateV3Service,
    )

    host = _job_host()
    job = _create_job(host)
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    first_request = _request(
        job_id=str(job.key.id),
        expected_job_version=job.version,
    )
    first = service.prepare_dispatch(first_request)
    update_count = sum(
        operation == "data:TrainingJob:update"
        for operation, _args, _kwargs in host.gateway.calls
    )
    replay_request = SchedulerDispatchBinding(
        project_id=first_request.project_id,
        job_id=first_request.job_id,
        node_uuid=first_request.node_uuid,
        expected_job_version=first_request.expected_job_version,
        dispatch_id=first_request.dispatch_id,
        runner_kind=first_request.runner_kind,
        runner_plugin_id=first_request.runner_plugin_id,
        exec_handle_id=first_request.exec_handle_id,
        allocation_ids=first_request.allocation_ids,
        transitioned_at=first_request.transitioned_at + timedelta(seconds=30),
    )

    replay = service.prepare_dispatch(replay_request)

    assert replay.phase == "prepared"
    assert replay.replayed is True
    assert replay.job == first.job
    assert replay.job.version == job.version + 1
    assert replay.job.state_changed_at == _TRANSITIONED_AT
    assert sum(
        operation == "data:TrainingJob:update"
        for operation, _args, _kwargs in host.gateway.calls
    ) == update_count


def test_commit_dispatch_moves_exact_allocating_binding_to_dispatching() -> None:
    from backend.services.v3_scheduler_job_state import (
        SchedulerDispatchBinding,
        SchedulerJobStateV3Service,
    )

    host = _job_host()
    job = _create_job(host)
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    prepare_request = _request(
        job_id=str(job.key.id),
        expected_job_version=job.version,
    )
    prepared = service.prepare_dispatch(prepare_request)
    committed_at = _TRANSITIONED_AT + timedelta(minutes=1)
    commit_request = SchedulerDispatchBinding(
        project_id=prepare_request.project_id,
        job_id=prepare_request.job_id,
        node_uuid=prepare_request.node_uuid,
        expected_job_version=job.version,
        dispatch_id=prepare_request.dispatch_id,
        runner_kind=prepare_request.runner_kind,
        runner_plugin_id=prepare_request.runner_plugin_id,
        exec_handle_id=prepare_request.exec_handle_id,
        allocation_ids=prepare_request.allocation_ids,
        transitioned_at=committed_at,
    )

    committed = service.commit_dispatch(commit_request)

    assert committed.phase == "committed"
    assert committed.replayed is False
    assert committed.job.state == "dispatching"
    assert committed.job.version == prepared.job.version + 1
    assert committed.job.runner_kind == prepared.job.runner_kind
    assert committed.job.runner_plugin_id == prepared.job.runner_plugin_id
    assert committed.job.dispatch_id == prepared.job.dispatch_id
    assert committed.job.exec_handle_id == prepared.job.exec_handle_id
    assert committed.job.node_uuid == prepared.job.node_uuid
    assert committed.job.allocation_ids == prepared.job.allocation_ids
    assert committed.job.state_changed_at == committed_at
    attempt = _attempt_rows(host, str(job.key.id))[0]
    assert attempt["version"] == 2
    assert attempt["runner_kind"] == "docker"
    assert attempt["runner_exec_handle"] == f"dispatch-{_DISPATCH_ID}"
    assert attempt["assigned_node_uuids_json"] == ["node-a"]
    assert attempt["assigned_gpu_alloc_ids_json"] == [
        "allocation-1",
        "allocation-2",
    ]
    outbox = _outbox_rows(host, str(job.key.id))
    assert len(outbox) == 1
    assert outbox[0]["idempotency_key"] == f"scheduler-dispatch:{_DISPATCH_ID}"
    assert outbox[0]["event_type"] == "training.job.dispatch_committed.v3"
    assert outbox[0]["payload_json"] == {
        "allocation_ids": ["allocation-1", "allocation-2"],
        "attempt_id": attempt["id"],
        "attempt_no": 1,
        "dispatch_id": _DISPATCH_ID,
        "exec_handle_id": f"dispatch-{_DISPATCH_ID}",
        "experiment_id": "experiment-project-a",
        "job_id": str(job.key.id),
        "new_state": "dispatching",
        "node_uuid": "node-a",
        "old_state": "allocating",
        "project_id": "project-a",
        "runner_kind": "docker",
        "runner_plugin_id": "training-runner-docker",
        "transitioned_at": committed_at.isoformat(),
    }


def test_ensure_then_commit_uses_one_original_queued_job_version_contract() -> None:
    from backend.services.v3_scheduler_job_state import (
        SchedulerDispatchBinding,
        SchedulerJobStateV3Service,
    )

    host = _job_host()
    job = _create_job(host)
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    ensure_request = _request(
        job_id=str(job.key.id),
        expected_job_version=job.version,
    )
    prepared = service.ensure_dispatch(ensure_request)
    committed_at = ensure_request.transitioned_at + timedelta(minutes=1)
    commit_request = SchedulerDispatchBinding(
        project_id=ensure_request.project_id,
        job_id=ensure_request.job_id,
        node_uuid=ensure_request.node_uuid,
        expected_job_version=ensure_request.expected_job_version,
        dispatch_id=ensure_request.dispatch_id,
        runner_kind=ensure_request.runner_kind,
        runner_plugin_id=ensure_request.runner_plugin_id,
        exec_handle_id=ensure_request.exec_handle_id,
        allocation_ids=ensure_request.allocation_ids,
        transitioned_at=committed_at,
    )

    committed = service.commit_dispatch(commit_request)

    assert prepared.job.version == job.version + 1
    assert committed.phase == "committed"
    assert committed.replayed is False
    assert committed.job.state == "dispatching"
    assert committed.job.version == job.version + 2
    assert committed.job.state_changed_at == committed_at


def test_prepare_dispatch_accepts_exact_utc_iso_datetime_from_real_host_shape() -> None:
    from backend.services.v3_scheduler_job_state import SchedulerJobStateV3Service

    host = _job_host()
    job = _create_job(host)
    original_call_data = host.gateway.call_data

    def call_data(repository: str, operation: str, request: object):
        response = original_call_data(repository, operation, request)
        if repository != "TrainingJob" or operation != "update":
            return response
        fields = dict(response.fields)
        fields["state_changed_at"] = fields["state_changed_at"].isoformat()
        return RecordDTO(
            key=response.key,
            fields=fields,
            version=response.version,
            relations=response.relations,
            created=response.created,
        )

    host.gateway.call_data = call_data
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )

    result = service.prepare_dispatch(
        _request(job_id=str(job.key.id), expected_job_version=job.version),
    )

    assert result.job.state_changed_at == _TRANSITIONED_AT


def test_commit_dispatch_exact_replay_does_not_update_or_rewrite_timestamp() -> None:
    from backend.services.v3_scheduler_job_state import (
        SchedulerDispatchBinding,
        SchedulerJobStateV3Service,
    )

    host = _job_host()
    job = _create_job(host)
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    prepare_request = _request(
        job_id=str(job.key.id),
        expected_job_version=job.version,
    )
    prepared = service.prepare_dispatch(prepare_request)
    commit_request = SchedulerDispatchBinding(
        project_id=prepare_request.project_id,
        job_id=prepare_request.job_id,
        node_uuid=prepare_request.node_uuid,
        expected_job_version=job.version,
        dispatch_id=prepare_request.dispatch_id,
        runner_kind=prepare_request.runner_kind,
        runner_plugin_id=prepare_request.runner_plugin_id,
        exec_handle_id=prepare_request.exec_handle_id,
        allocation_ids=prepare_request.allocation_ids,
        transitioned_at=_TRANSITIONED_AT + timedelta(minutes=1),
    )
    committed = service.commit_dispatch(commit_request)
    update_count = sum(
        operation in {"data:TrainingJob:update", "data:TrainingJobAttempt:update"}
        for operation, _args, _kwargs in host.gateway.calls
    )
    outbox_count = len(_outbox_rows(host, str(job.key.id)))
    replay_request = SchedulerDispatchBinding(
        project_id=commit_request.project_id,
        job_id=commit_request.job_id,
        node_uuid=commit_request.node_uuid,
        expected_job_version=commit_request.expected_job_version,
        dispatch_id=commit_request.dispatch_id,
        runner_kind=commit_request.runner_kind,
        runner_plugin_id=commit_request.runner_plugin_id,
        exec_handle_id=commit_request.exec_handle_id,
        allocation_ids=commit_request.allocation_ids,
        transitioned_at=commit_request.transitioned_at + timedelta(seconds=30),
    )

    replayed = service.commit_dispatch(replay_request)

    assert replayed.phase == "committed"
    assert replayed.replayed is True
    assert replayed.job == committed.job
    assert replayed.job.version == prepared.job.version + 1
    assert replayed.job.state_changed_at == commit_request.transitioned_at
    assert sum(
        operation in {"data:TrainingJob:update", "data:TrainingJobAttempt:update"}
        for operation, _args, _kwargs in host.gateway.calls
    ) == update_count
    assert len(_outbox_rows(host, str(job.key.id))) == outbox_count == 1


def test_commit_dispatch_missing_attempt_rolls_back_job_and_outbox() -> None:
    from backend.repositories.training_job_states import (
        TrainingJobDispatchConflict,
    )
    from backend.services.v3_scheduler_job_state import (
        SchedulerDispatchBinding,
        SchedulerJobStateV3Service,
    )

    host = _job_host()
    job = _create_job(host)
    host.gateway.declared_v3_models["TrainingJobAttempt"].rows.clear()
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    prepared = service.prepare_dispatch(
        _request(job_id=str(job.key.id), expected_job_version=job.version),
    )
    request = SchedulerDispatchBinding(
        *_request(
            job_id=str(job.key.id),
            expected_job_version=job.version,
            transitioned_at=_TRANSITIONED_AT + timedelta(minutes=1),
        )
    )

    with pytest.raises(TrainingJobDispatchConflict, match="Attempt"):
        service.commit_dispatch(request)

    current = _job_row(host, str(job.key.id))
    assert (current["state"], current["version"]) == (
        "allocating",
        prepared.job.version,
    )
    assert _outbox_rows(host, str(job.key.id)) == []
    assert _data_operation_names(host)[-1] == "data:_transaction:rollback"


@pytest.mark.parametrize(
    ("repository_name", "error_type", "expected_kind", "message"),
    (
        ("TrainingJobAttempt", PluginConflictError, "conflict", "Attempt CAS"),
        ("JobOutboxEvent", PluginConflictError, "access", "Outbox 创建并发"),
        ("JobOutboxEvent", RuntimeError, "access", "Outbox 创建"),
    ),
)
def test_commit_dispatch_durable_write_failure_rolls_back_all_rows(
    repository_name: str,
    error_type: type[Exception],
    expected_kind: str,
    message: str,
) -> None:
    from backend.repositories.training_job_states import (
        TrainingJobDataAccessFailure,
        TrainingJobDispatchConflict,
    )
    from backend.services.v3_scheduler_job_state import (
        SchedulerDispatchBinding,
        SchedulerJobStateV3Service,
    )

    host = _job_host()
    job = _create_job(host)
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    prepared = service.prepare_dispatch(
        _request(job_id=str(job.key.id), expected_job_version=job.version),
    )
    request = SchedulerDispatchBinding(
        *_request(
            job_id=str(job.key.id),
            expected_job_version=job.version,
            transitioned_at=_TRANSITIONED_AT + timedelta(minutes=1),
        )
    )
    original_call_data = host.gateway.call_data

    def call_data(repository: str, operation: str, payload: object):
        if repository == repository_name and operation in {"update", "create"}:
            raise error_type("sensitive-storage-detail")
        return original_call_data(repository, operation, payload)

    host.gateway.call_data = call_data
    expected_error = (
        TrainingJobDispatchConflict
        if expected_kind == "conflict"
        else TrainingJobDataAccessFailure
    )
    with pytest.raises(expected_error, match=message) as exc_info:
        service.commit_dispatch(request)

    assert "sensitive-storage-detail" not in str(exc_info.value)
    current = _job_row(host, str(job.key.id))
    attempt = _attempt_rows(host, str(job.key.id))[0]
    assert (current["state"], current["version"]) == (
        "allocating",
        prepared.job.version,
    )
    assert attempt["version"] == 1
    assert attempt["runner_exec_handle"] == ""
    assert attempt["assigned_node_uuids_json"] == []
    assert attempt["assigned_gpu_alloc_ids_json"] == []
    assert _outbox_rows(host, str(job.key.id)) == []
    assert _data_operation_names(host)[-1] == "data:_transaction:rollback"


def test_outbox_existing_different_facts_is_idempotency_conflict() -> None:
    from backend.repositories.training_job_states import (
        TrainingJobDispatchConflict,
    )
    from backend.services.v3_scheduler_job_state import (
        SchedulerDispatchBinding,
        SchedulerJobStateV3Service,
    )

    host = _job_host()
    job = _create_job(host)
    attempt = _attempt_rows(host, str(job.key.id))[0]
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    prepared = service.prepare_dispatch(
        _request(job_id=str(job.key.id), expected_job_version=job.version),
    )
    request = SchedulerDispatchBinding(
        *_request(
            job_id=str(job.key.id),
            expected_job_version=job.version,
            transitioned_at=_TRANSITIONED_AT + timedelta(minutes=1),
        )
    )
    host.context().data.repository("JobOutboxEvent").create(
        CreateRecord({
            "aggregate_id": str(job.key.id),
            "project_id": "project-a",
            "event_type": "training.job.dispatch_committed.v3",
            "payload_json": {
                "allocation_ids": ["allocation-foreign"],
                "attempt_id": attempt["id"],
                "attempt_no": 1,
                "dispatch_id": _DISPATCH_ID,
                "exec_handle_id": request.exec_handle_id,
                "experiment_id": "experiment-project-a",
                "job_id": str(job.key.id),
                "new_state": "dispatching",
                "node_uuid": "node-foreign",
                "old_state": "allocating",
                "project_id": "project-a",
                "runner_kind": "docker",
                "runner_plugin_id": "training-runner-docker",
                "transitioned_at": request.transitioned_at.isoformat(),
            },
            "published": False,
            "published_at": None,
            "failure_count": 0,
            "last_error": "",
            "last_attempted_at": None,
            "dead_lettered_at": None,
        }),
        idempotency_key=f"scheduler-dispatch:{_DISPATCH_ID}",
    )

    with pytest.raises(TrainingJobDispatchConflict, match="Outbox 幂等"):
        service.commit_dispatch(request)

    current = _job_row(host, str(job.key.id))
    current_attempt = _attempt_rows(host, str(job.key.id))[0]
    assert (current["state"], current["version"]) == (
        "allocating",
        prepared.job.version,
    )
    assert current_attempt["version"] == 1
    assert current_attempt["runner_exec_handle"] == ""
    assert len(_outbox_rows(host, str(job.key.id))) == 1
    assert _data_operation_names(host)[-1] == "data:_transaction:rollback"


def test_outbox_create_conflict_with_exact_existing_facts_is_replay_success() -> None:
    from backend.services.v3_scheduler_job_state import (
        SchedulerDispatchBinding,
        SchedulerJobStateV3Service,
    )

    host = _job_host()
    job = _create_job(host)
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    prepared = service.prepare_dispatch(
        _request(job_id=str(job.key.id), expected_job_version=job.version),
    )
    request = SchedulerDispatchBinding(
        *_request(
            job_id=str(job.key.id),
            expected_job_version=job.version,
            transitioned_at=_TRANSITIONED_AT + timedelta(minutes=1),
        )
    )
    committed = service.commit_dispatch(request)
    original_call_data = host.gateway.call_data

    def call_data(repository: str, operation: str, payload: object):
        if (repository, operation) == ("JobOutboxEvent", "create"):
            raise PluginConflictError("generic-create-race")
        return original_call_data(repository, operation, payload)

    host.gateway.call_data = call_data
    update_count = sum(
        operation.endswith(":update")
        for operation, _args, _kwargs in host.gateway.calls
    )

    replayed = service.commit_dispatch(
        SchedulerDispatchBinding(
            request.project_id,
            request.job_id,
            request.node_uuid,
            request.expected_job_version,
            request.dispatch_id,
            request.runner_kind,
            request.runner_plugin_id,
            request.exec_handle_id,
            request.allocation_ids,
            request.transitioned_at + timedelta(minutes=5),
        )
    )

    assert replayed.replayed is True
    assert replayed.job == committed.job
    assert len(_outbox_rows(host, str(job.key.id))) == 1
    assert sum(
        operation.endswith(":update")
        for operation, _args, _kwargs in host.gateway.calls
    ) == update_count
    assert _data_operation_names(host)[-1] == "data:_transaction:commit"


@pytest.mark.parametrize(
    ("malformed_repository", "malformation"),
    (
        ("TrainingJobAttempt", "attempt_no_bool"),
        ("JobOutboxEvent", "payload_dispatch"),
        ("JobOutboxEvent", "payload_attempt_no_bool"),
        ("JobOutboxEvent", "payload_alloc_tuple"),
    ),
)
def test_commit_dispatch_malformed_durable_response_rolls_back_all_rows(
    malformed_repository: str,
    malformation: str,
) -> None:
    from backend.repositories.training_job_states import (
        TrainingJobDataContractViolation,
    )
    from backend.services.v3_scheduler_job_state import (
        SchedulerDispatchBinding,
        SchedulerJobStateV3Service,
    )

    host = _job_host()
    job = _create_job(host)
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    prepared = service.prepare_dispatch(
        _request(job_id=str(job.key.id), expected_job_version=job.version),
    )
    request = SchedulerDispatchBinding(
        *_request(
            job_id=str(job.key.id),
            expected_job_version=job.version,
            transitioned_at=_TRANSITIONED_AT + timedelta(minutes=1),
        )
    )
    original_call_data = host.gateway.call_data

    def call_data(repository: str, operation: str, payload: object):
        response = original_call_data(repository, operation, payload)
        if repository != malformed_repository or operation not in {"update", "create"}:
            return response
        fields = dict(response.fields)
        if malformation == "attempt_no_bool":
            fields["attempt_no"] = True
        elif malformation == "payload_dispatch":
            fields["payload_json"] = {"dispatch_id": "tampered"}
        else:
            forged_payload = dict(fields["payload_json"])
            if malformation == "payload_attempt_no_bool":
                forged_payload["attempt_no"] = True
            else:
                forged_payload["allocation_ids"] = tuple(
                    forged_payload["allocation_ids"]
                )
            fields["payload_json"] = forged_payload
        return RecordDTO(
            key=response.key,
            fields=fields,
            version=response.version,
            relations=response.relations,
            created=response.created,
        )

    host.gateway.call_data = call_data
    with pytest.raises(TrainingJobDataContractViolation):
        service.commit_dispatch(request)

    current = _job_row(host, str(job.key.id))
    attempt = _attempt_rows(host, str(job.key.id))[0]
    assert (current["state"], current["version"]) == (
        "allocating",
        prepared.job.version,
    )
    assert attempt["version"] == 1
    assert attempt["runner_exec_handle"] == ""
    assert _outbox_rows(host, str(job.key.id)) == []
    assert _data_operation_names(host)[-1] == "data:_transaction:rollback"


def test_commit_replay_finds_original_handle_bound_attempt_after_later_retry() -> None:
    from backend.services.v3_scheduler_job_state import (
        SchedulerDispatchBinding,
        SchedulerJobStateV3Service,
    )

    host = _job_host()
    job = _create_job(host)
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    prepared = service.prepare_dispatch(
        _request(job_id=str(job.key.id), expected_job_version=job.version),
    )
    request = SchedulerDispatchBinding(
        *_request(
            job_id=str(job.key.id),
            expected_job_version=job.version,
            transitioned_at=_TRANSITIONED_AT + timedelta(minutes=1),
        )
    )
    committed = service.commit_dispatch(request)
    later_handle = f"dispatch-{'b' * 64}"
    host.context().data.repository("TrainingJobAttempt").create(
        CreateRecord({
            "job_id": str(job.key.id),
            "project_id": "project-a",
            "experiment_id": "experiment-project-a",
            "attempt_no": 2,
            "runner_exec_handle": later_handle,
            "runner_kind": "docker",
            "state": "running",
            "assigned_node_uuids_json": ["node-b"],
            "assigned_gpu_alloc_ids_json": ["allocation-b"],
        }),
        idempotency_key=f"{job.key.id}:2",
    )
    update_count = _data_operation_names(host).count(
        "data:TrainingJobAttempt:update"
    )

    replayed = service.commit_dispatch(
        SchedulerDispatchBinding(
            request.project_id,
            request.job_id,
            request.node_uuid,
            request.expected_job_version,
            request.dispatch_id,
            request.runner_kind,
            request.runner_plugin_id,
            request.exec_handle_id,
            request.allocation_ids,
            request.transitioned_at + timedelta(minutes=10),
        )
    )

    assert replayed.replayed is True
    assert replayed.job == committed.job
    attempts = sorted(_attempt_rows(host, str(job.key.id)), key=lambda row: row["attempt_no"])
    assert [(row["attempt_no"], row["version"], row["runner_exec_handle"]) for row in attempts] == [
        (1, 2, request.exec_handle_id),
        (2, 1, later_handle),
    ]
    assert _data_operation_names(host).count(
        "data:TrainingJobAttempt:update"
    ) == update_count
    assert len(_outbox_rows(host, str(job.key.id))) == 1


@pytest.mark.parametrize(
    "case",
    (
        "page_subclass",
        "page_short",
        "total_bool",
        "record_subclass",
        "key_subclass",
        "key_unsafe",
        "raw_fields",
        "missing_field",
        "extra_field",
        "project_mismatch",
        "experiment_mismatch",
        "attempt_no_bool",
        "record_version_bool",
        "field_version_bool",
        "unknown_state",
        "json_tuple",
        "json_duplicate",
        "relations_nonempty",
        "created_true",
    ),
)
def test_commit_rejects_forged_attempt_query_page_record_and_key(case: str) -> None:
    from backend.repositories.training_job_states import (
        TrainingJobDataContractViolation,
    )
    from backend.services.v3_scheduler_job_state import (
        SchedulerDispatchBinding,
        SchedulerJobStateV3Service,
    )

    host = _job_host()
    job = _create_job(host)
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    prepared = service.prepare_dispatch(
        _request(job_id=str(job.key.id), expected_job_version=job.version),
    )
    request = SchedulerDispatchBinding(
        *_request(
            job_id=str(job.key.id),
            expected_job_version=job.version,
            transitioned_at=_TRANSITIONED_AT + timedelta(minutes=1),
        )
    )
    original_call_data = host.gateway.call_data

    def call_data(repository: str, operation: str, payload: object):
        response = original_call_data(repository, operation, payload)
        if (
            repository != "TrainingJobAttempt"
            or operation != "list"
            or not response.records
        ):
            return response
        raw_page = tuple(response)
        if case == "page_subclass":
            class PageSubclass(PageDTO):
                __slots__ = ()

            return tuple.__new__(PageSubclass, raw_page)
        if case == "page_short":
            return tuple.__new__(PageDTO, raw_page[:-1])
        if case == "total_bool":
            return tuple.__new__(
                PageDTO,
                (response.records, True, response.page, response.page_size),
            )
        record = response.records[0]
        raw_record = tuple(record)
        if case == "record_subclass":
            class RecordSubclass(RecordDTO):
                __slots__ = ()

            forged_record = tuple.__new__(RecordSubclass, raw_record)
            return PageDTO((forged_record,), 1, 1, 1)
        key = record.key
        fields = dict(record.fields)
        version = record.version
        relations = record.relations
        created = record.created
        if case == "key_subclass":
            class KeySubclass(RecordKey):
                __slots__ = ()

            key = tuple.__new__(KeySubclass, tuple(key))
        elif case == "key_unsafe":
            key = RecordKey("attempt\nforeign")
        elif case == "missing_field":
            fields.pop("attempt_no")
        elif case == "extra_field":
            fields["secret"] = "must-not-pass"
        elif case == "project_mismatch":
            fields["project_id"] = "project-b"
        elif case == "experiment_mismatch":
            fields["experiment_id"] = "experiment-project-b"
        elif case == "attempt_no_bool":
            fields["attempt_no"] = True
        elif case == "record_version_bool":
            version = True
        elif case == "field_version_bool":
            fields["version"] = True
        elif case == "unknown_state":
            fields["state"] = "unknown"
        elif case == "json_tuple":
            fields["assigned_node_uuids_json"] = ()
        elif case == "json_duplicate":
            fields["assigned_gpu_alloc_ids_json"] = ["allocation-a"] * 2
        elif case == "relations_nonempty":
            relations = MappingProxyType({"other": record})
        elif case == "created_true":
            created = True
        if case == "raw_fields":
            forged_record = tuple.__new__(
                RecordDTO,
                (key, fields, version, relations, created),
            )
        else:
            forged_record = RecordDTO(
                key=key,
                fields=fields,
                version=version,
                relations=relations,
                created=created,
            )
        return PageDTO((forged_record,), 1, 1, 1)

    host.gateway.call_data = call_data
    with pytest.raises(TrainingJobDataContractViolation):
        service.commit_dispatch(request)

    current = _job_row(host, str(job.key.id))
    attempt = _attempt_rows(host, str(job.key.id))[0]
    assert (current["state"], current["version"]) == (
        "allocating",
        prepared.job.version,
    )
    assert attempt["version"] == 1
    assert attempt["runner_exec_handle"] == ""
    assert _outbox_rows(host, str(job.key.id)) == []
    assert _data_operation_names(host)[-1] == "data:_transaction:rollback"


@pytest.mark.parametrize(
    "case",
    (
        "record_subclass",
        "key_subclass",
        "key_unsafe",
        "raw_fields",
        "missing_field",
        "extra_field",
        "record_version_bool",
        "field_version_bool",
        "idempotency_mismatch",
        "relations_nonempty",
        "published_true",
        "failure_count_bool",
        "created_at_naive",
        "payload_attempt_no_float",
        "payload_attempt_no_subclass",
        "payload_alloc_list_subclass",
    ),
)
def test_commit_rejects_forged_outbox_create_record_and_facts(case: str) -> None:
    from backend.repositories.training_job_states import (
        TrainingJobDataContractViolation,
    )
    from backend.services.v3_scheduler_job_state import (
        SchedulerDispatchBinding,
        SchedulerJobStateV3Service,
    )

    host = _job_host()
    job = _create_job(host)
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    prepared = service.prepare_dispatch(
        _request(job_id=str(job.key.id), expected_job_version=job.version),
    )
    request = SchedulerDispatchBinding(
        *_request(
            job_id=str(job.key.id),
            expected_job_version=job.version,
            transitioned_at=_TRANSITIONED_AT + timedelta(minutes=1),
        )
    )
    original_call_data = host.gateway.call_data

    def call_data(repository: str, operation: str, payload: object):
        response = original_call_data(repository, operation, payload)
        if (repository, operation) != ("JobOutboxEvent", "create"):
            return response
        raw_record = tuple(response)
        if case == "record_subclass":
            class RecordSubclass(RecordDTO):
                __slots__ = ()

            return tuple.__new__(RecordSubclass, raw_record)
        key = response.key
        fields = dict(response.fields)
        version = response.version
        relations = response.relations
        if case == "key_subclass":
            class KeySubclass(RecordKey):
                __slots__ = ()

            key = tuple.__new__(KeySubclass, tuple(key))
        elif case == "key_unsafe":
            key = RecordKey("outbox\nforeign")
        elif case == "missing_field":
            fields.pop("event_type")
        elif case == "extra_field":
            fields["secret"] = "must-not-pass"
        elif case == "record_version_bool":
            version = True
        elif case == "field_version_bool":
            fields["version"] = True
        elif case == "idempotency_mismatch":
            fields["idempotency_key"] = f"scheduler-dispatch:{'b' * 64}"
        elif case == "relations_nonempty":
            relations = MappingProxyType({"other": response})
        elif case == "published_true":
            fields["published"] = True
        elif case == "failure_count_bool":
            fields["failure_count"] = False
        elif case == "created_at_naive":
            fields["created_at"] = "2026-07-16T08:31:00"
        elif case.startswith("payload_"):
            forged_payload = dict(fields["payload_json"])
            if case == "payload_attempt_no_float":
                forged_payload["attempt_no"] = 1.0
            elif case == "payload_attempt_no_subclass":
                class IntSubclass(int):
                    pass

                forged_payload["attempt_no"] = IntSubclass(1)
            else:
                class ListSubclass(list):
                    pass

                forged_payload["allocation_ids"] = ListSubclass(
                    forged_payload["allocation_ids"]
                )
            fields["payload_json"] = forged_payload
        if case == "raw_fields":
            return tuple.__new__(
                RecordDTO,
                (key, fields, version, relations, response.created),
            )
        return RecordDTO(
            key=key,
            fields=fields,
            version=version,
            relations=relations,
            created=response.created,
        )

    host.gateway.call_data = call_data
    with pytest.raises(TrainingJobDataContractViolation):
        service.commit_dispatch(request)

    current = _job_row(host, str(job.key.id))
    attempt = _attempt_rows(host, str(job.key.id))[0]
    assert (current["state"], current["version"]) == (
        "allocating",
        prepared.job.version,
    )
    assert attempt["version"] == 1
    assert attempt["runner_exec_handle"] == ""
    assert _outbox_rows(host, str(job.key.id)) == []
    assert _data_operation_names(host)[-1] == "data:_transaction:rollback"


def test_service_deeply_rebuilds_repository_result_projection(monkeypatch) -> None:
    import backend.services.v3_scheduler_job_state as service_module
    from backend.repositories.training_job_states import (
        SchedulerJobDispatchResult,
        TrainingJobDispatchProjection,
    )

    request = _request(job_id="job-a", expected_job_version=1)
    repository_result = SchedulerJobDispatchResult(
        TrainingJobDispatchProjection(
            job_id=request.job_id,
            project_id=request.project_id,
            experiment_id="experiment-a",
            state="allocating",
            version=request.expected_job_version + 1,
            runner_kind=request.runner_kind,
            runner_plugin_id=request.runner_plugin_id,
            dispatch_id=request.dispatch_id,
            exec_handle_id=request.exec_handle_id,
            node_uuid=request.node_uuid,
            allocation_ids=request.allocation_ids,
            state_changed_at=request.transitioned_at,
        ),
        "prepared",
        False,
    )

    class StubRepository:
        def __init__(self, _data) -> None:
            pass

        def prepare_dispatch(self, _request):
            return repository_result

    monkeypatch.setattr(
        service_module,
        "TrainingJobDispatchStateRepository",
        StubRepository,
    )
    service = service_module.SchedulerJobStateV3Service(
        _job_host().context().data,
        caller_plugin_id="training-scheduler",
    )

    result = service.prepare_dispatch(request)

    assert result is not repository_result
    assert result.job is not repository_result.job
    assert result.job == repository_result.job


def test_service_rejects_exact_first_prepared_result_with_replayed_true(
    monkeypatch,
) -> None:
    import backend.services.v3_scheduler_job_state as service_module
    from backend.repositories.training_job_states import (
        SchedulerJobDispatchResult,
        TrainingJobDispatchProjection,
    )

    request = _request(job_id="job-a", expected_job_version=1)
    forged_result = SchedulerJobDispatchResult(
        TrainingJobDispatchProjection(
            job_id=request.job_id,
            project_id=request.project_id,
            experiment_id="experiment-a",
            state="allocating",
            version=request.expected_job_version + 1,
            runner_kind=request.runner_kind,
            runner_plugin_id=request.runner_plugin_id,
            dispatch_id=request.dispatch_id,
            exec_handle_id=request.exec_handle_id,
            node_uuid=request.node_uuid,
            allocation_ids=request.allocation_ids,
            state_changed_at=request.transitioned_at,
        ),
        "prepared",
        True,
    )

    class StubRepository:
        def __init__(self, _data) -> None:
            pass

        def ensure_dispatch(self, _request):
            return forged_result

    monkeypatch.setattr(
        service_module,
        "TrainingJobDispatchStateRepository",
        StubRepository,
    )
    service = service_module.SchedulerJobStateV3Service(
        _job_host().context().data,
        caller_plugin_id="training-scheduler",
    )

    with pytest.raises((TypeError, ValueError), match="repository ensure"):
        service.ensure_dispatch(request)


@pytest.mark.parametrize(
    "case",
    (
        "phase",
        "replayed",
        "version",
        "timestamp",
        "nested_projection",
        "committed_not_replayed",
        "raw_exposed",
        "nested_raw_exposed",
    ),
)
def test_service_rejects_forged_ensure_result_boundary(
    monkeypatch,
    case: str,
) -> None:
    import backend.services.v3_scheduler_job_state as service_module
    from backend.repositories.training_job_states import (
        SchedulerJobDispatchResult,
        TrainingJobDispatchProjection,
    )

    request = _request(job_id="job-a", expected_job_version=1)
    state = "dispatching" if case == "committed_not_replayed" else "allocating"
    version = request.expected_job_version + (2 if state == "dispatching" else 1)
    timestamp = request.transitioned_at
    node_uuid = request.node_uuid
    if case == "version":
        version += 1
    elif case == "timestamp":
        timestamp += timedelta(seconds=1)
    elif case == "nested_projection":
        node_uuid = "node-b"
    projection = TrainingJobDispatchProjection(
        job_id=request.job_id,
        project_id=request.project_id,
        experiment_id="experiment-a",
        state=state,
        version=version,
        runner_kind=request.runner_kind,
        runner_plugin_id=request.runner_plugin_id,
        dispatch_id=request.dispatch_id,
        exec_handle_id=request.exec_handle_id,
        node_uuid=node_uuid,
        allocation_ids=request.allocation_ids,
        state_changed_at=timestamp,
    )
    if case == "phase":
        repository_result = tuple.__new__(
            SchedulerJobDispatchResult,
            (projection, "committed", True),
        )
    elif case == "replayed":
        repository_result = tuple.__new__(
            SchedulerJobDispatchResult,
            (projection, "prepared", "true"),
        )
    else:
        repository_result = SchedulerJobDispatchResult(
            projection,
            "committed" if state == "dispatching" else "prepared",
            False if case in {"timestamp", "committed_not_replayed"} else True,
        )

    class StubRepository:
        def __init__(self, _data) -> None:
            pass

        def ensure_dispatch(self, _request):
            return repository_result

    monkeypatch.setattr(
        service_module,
        "TrainingJobDispatchStateRepository",
        StubRepository,
    )
    if case == "raw_exposed":
        monkeypatch.setattr(
            SchedulerJobDispatchResult,
            "phase",
            property(lambda _self: "forged"),
        )
    elif case == "nested_raw_exposed":
        monkeypatch.setattr(
            TrainingJobDispatchProjection,
            "node_uuid",
            property(lambda _self: "node-b"),
        )
    service = service_module.SchedulerJobStateV3Service(
        _job_host().context().data,
        caller_plugin_id="training-scheduler",
    )

    with pytest.raises((TypeError, ValueError), match="repository ensure"):
        service.ensure_dispatch(request)


def test_service_rejects_repository_projection_with_wrong_requested_version(
    monkeypatch,
) -> None:
    import backend.services.v3_scheduler_job_state as service_module
    from backend.repositories.training_job_states import (
        SchedulerJobDispatchResult,
        TrainingJobDispatchProjection,
    )

    request = _request(job_id="job-a", expected_job_version=1)
    repository_result = SchedulerJobDispatchResult(
        TrainingJobDispatchProjection(
            job_id=request.job_id,
            project_id=request.project_id,
            experiment_id="experiment-a",
            state="allocating",
            version=request.expected_job_version + 2,
            runner_kind=request.runner_kind,
            runner_plugin_id=request.runner_plugin_id,
            dispatch_id=request.dispatch_id,
            exec_handle_id=request.exec_handle_id,
            node_uuid=request.node_uuid,
            allocation_ids=request.allocation_ids,
            state_changed_at=request.transitioned_at,
        ),
        "prepared",
        False,
    )

    class StubRepository:
        def __init__(self, _data) -> None:
            pass

        def prepare_dispatch(self, _request):
            return repository_result

    monkeypatch.setattr(
        service_module,
        "TrainingJobDispatchStateRepository",
        StubRepository,
    )
    service = service_module.SchedulerJobStateV3Service(
        _job_host().context().data,
        caller_plugin_id="training-scheduler",
    )

    with pytest.raises(ValueError, match="repository result"):
        service.prepare_dispatch(request)


@pytest.mark.parametrize("shape", ("short", "trailing"))
def test_service_rejects_forged_exact_repository_result_shape(
    monkeypatch,
    shape: str,
) -> None:
    import backend.services.v3_scheduler_job_state as service_module
    from backend.repositories.training_job_states import (
        SchedulerJobDispatchResult,
        TrainingJobDispatchProjection,
    )

    request = _request(job_id="job-a", expected_job_version=1)
    projection = TrainingJobDispatchProjection(
        job_id=request.job_id,
        project_id=request.project_id,
        experiment_id="experiment-a",
        state="allocating",
        version=request.expected_job_version + 1,
        runner_kind=request.runner_kind,
        runner_plugin_id=request.runner_plugin_id,
        dispatch_id=request.dispatch_id,
        exec_handle_id=request.exec_handle_id,
        node_uuid=request.node_uuid,
        allocation_ids=request.allocation_ids,
        state_changed_at=request.transitioned_at,
    )
    raw = (projection, "prepared")
    if shape == "trailing":
        raw = (*raw, False, "unexpected")
    forged = tuple.__new__(SchedulerJobDispatchResult, raw)

    class StubRepository:
        def __init__(self, _data) -> None:
            pass

        def prepare_dispatch(self, _request):
            return forged

    monkeypatch.setattr(
        service_module,
        "TrainingJobDispatchStateRepository",
        StubRepository,
    )
    service = service_module.SchedulerJobStateV3Service(
        _job_host().context().data,
        caller_plugin_id="training-scheduler",
    )

    with pytest.raises((TypeError, ValueError), match="repository result"):
        service.prepare_dispatch(request)


@pytest.mark.parametrize(
    "overrides",
    (
        {"project_id": " project-a"},
        {"job_id": "job\u200b-a"},
        {"node_uuid": "node\n-a"},
        {"expected_job_version": True},
        {"expected_job_version": -1},
        {"expected_job_version": 2**63},
        {"dispatch_id": "A" * 64},
        {"dispatch_id": "a" * 63},
        {"runner_kind": "process"},
        {"runner_plugin_id": "training-runner-venv"},
        {"exec_handle_id": "dispatch-forged"},
        {"allocation_ids": ["allocation-1"]},
        # CPU 任务零 GPU 分派允许空 allocation_ids（见 test_cpu_job_submission.py）。
        {"allocation_ids": ("allocation-1", "allocation-1")},
        {"allocation_ids": (["nested-mutable"],)},
        {"allocation_ids": tuple(f"allocation-{index}" for index in range(501))},
        {"transitioned_at": datetime(2026, 7, 16, 8, 30)},
        {
            "transitioned_at": datetime(
                2026,
                7,
                16,
                16,
                30,
                tzinfo=timezone(timedelta(hours=8)),
            ),
        },
    ),
)
def test_dispatch_binding_rejects_malformed_or_mutable_request_values(
    overrides: dict,
) -> None:
    values = {
        "job_id": "job-a",
        "expected_job_version": 1,
    }
    values.update(overrides)
    with pytest.raises((TypeError, ValueError)):
        _request(**values)


def test_service_rejects_forged_request_shape_and_subclass_before_data_access() -> None:
    from backend.services.v3_scheduler_job_state import (
        SchedulerDispatchBinding,
        SchedulerJobStateV3Service,
    )

    host = _job_host()
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    valid = _request(job_id="job-a", expected_job_version=1)
    forged_shape = tuple.__new__(SchedulerDispatchBinding, tuple(valid)[:-1])

    class BindingSubclass(SchedulerDispatchBinding):
        __slots__ = ()

    forged_subclass = tuple.__new__(BindingSubclass, tuple(valid))

    for forged in (forged_shape, forged_subclass):
        with pytest.raises((TypeError, ValueError)):
            service.prepare_dispatch(forged)
        with pytest.raises((TypeError, ValueError)):
            service.ensure_dispatch(forged)
    assert _data_operation_names(host) == []


def test_service_accepts_only_exact_scheduler_caller_and_data_client() -> None:
    from backend.services.v3_scheduler_job_state import SchedulerJobStateV3Service

    host = _job_host()

    class CallerId(str):
        pass

    class DataClientSubclass(DataClient):
        pass

    with pytest.raises(PermissionError, match="training-scheduler"):
        SchedulerJobStateV3Service(
            host.context().data,
            caller_plugin_id=CallerId("training-scheduler"),
        )
    with pytest.raises(TypeError, match="精确 DataClient"):
        SchedulerJobStateV3Service(
            DataClientSubclass(host.gateway),
            caller_plugin_id="training-scheduler",
        )
    assert {
        name
        for name in vars(SchedulerJobStateV3Service)
        if not name.startswith("_")
    } == {"prepare_dispatch", "ensure_dispatch", "commit_dispatch"}


@pytest.mark.parametrize("phase", ("prepare", "commit"))
@pytest.mark.parametrize(
    ("field", "bad_value"),
    (
        ("state", "running"),
        ("version", 999),
        ("runner_kind", "venv"),
        ("runner_exec_handle", f"dispatch-{'b' * 64}"),
        ("assigned_node_uuids_json", ["node-b"]),
        ("assigned_gpu_alloc_ids_json", ["allocation-x"]),
        ("state_changed_at", None),
    ),
)
def test_exact_replays_fail_closed_on_partial_or_conflicting_persisted_state(
    phase: str,
    field: str,
    bad_value: object,
) -> None:
    from backend.repositories.training_job_states import (
        TrainingJobDataContractViolation,
        TrainingJobDispatchConflict,
    )
    from backend.services.v3_scheduler_job_state import (
        SchedulerDispatchBinding,
        SchedulerJobStateV3Service,
    )

    host = _job_host()
    job = _create_job(host)
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    prepare_request = _request(
        job_id=str(job.key.id),
        expected_job_version=job.version,
    )
    prepared = service.prepare_dispatch(prepare_request)
    replay_request = prepare_request
    if phase == "commit":
        replay_request = SchedulerDispatchBinding(
            project_id=prepare_request.project_id,
            job_id=prepare_request.job_id,
            node_uuid=prepare_request.node_uuid,
            expected_job_version=job.version,
            dispatch_id=prepare_request.dispatch_id,
            runner_kind=prepare_request.runner_kind,
            runner_plugin_id=prepare_request.runner_plugin_id,
            exec_handle_id=prepare_request.exec_handle_id,
            allocation_ids=prepare_request.allocation_ids,
            transitioned_at=_TRANSITIONED_AT + timedelta(minutes=1),
        )
        service.commit_dispatch(replay_request)
    row = _job_row(host, str(job.key.id))
    row[field] = bad_value
    update_count = _data_operation_names(host).count("data:TrainingJob:update")

    with pytest.raises((TrainingJobDispatchConflict, TrainingJobDataContractViolation)):
        if phase == "prepare":
            service.prepare_dispatch(replay_request)
        else:
            service.commit_dispatch(replay_request)

    assert _data_operation_names(host).count("data:TrainingJob:update") == update_count


@pytest.mark.parametrize(
    ("operation", "failure"),
    (
        ("prepare", "state"),
        ("prepare", "version"),
        ("commit", "state"),
        ("commit", "version"),
    ),
)
def test_first_transition_rejects_wrong_state_or_stale_cas(
    operation: str,
    failure: str,
) -> None:
    from backend.repositories.training_job_states import TrainingJobDispatchConflict
    from backend.services.v3_scheduler_job_state import SchedulerJobStateV3Service

    host = _job_host()
    initial_state = "running" if operation == "prepare" and failure == "state" else "queued"
    job = _create_job(host, state=initial_state)
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    request = _request(
        job_id=str(job.key.id),
        expected_job_version=(
            job.version + 1
            if operation == "prepare" and failure == "version"
            else job.version
        ),
    )
    if operation == "commit" and failure == "version":
        prepared = service.prepare_dispatch(request)
        request = _request(
            job_id=str(job.key.id),
            expected_job_version=prepared.job.version,
            transitioned_at=_TRANSITIONED_AT + timedelta(minutes=1),
        )
    before_updates = _data_operation_names(host).count("data:TrainingJob:update")

    with pytest.raises(TrainingJobDispatchConflict):
        if operation == "prepare":
            service.prepare_dispatch(request)
        else:
            service.commit_dispatch(request)

    assert _data_operation_names(host).count("data:TrainingJob:update") == before_updates


def test_prepared_replay_with_new_dispatch_id_commits_and_persists_the_new_handle() -> None:
    """dispatch_id 漂移后 commit 必须成功，并把 Core 记录同步为新执行句柄。

    回归背景：prepared 重放放宽了 handle 比对，但 commit 的 CAS 更新没有一并
    写入 ``runner_exec_handle``。结果变成「ensure 通过、commit 必炸」——严格
    响应重建仍按旧 handle 校验新句柄。即使勉强放过 CAS，Core 记录停留在旧
    handle，Runner 的 register / 日志摄取 / 产物交付三条链路都会按
    ``runner_exec_handle`` 严格比对而全部报冲突。
    """
    from backend.services.v3_scheduler_job_state import SchedulerJobStateV3Service

    host = _job_host()
    job = _create_job(host)
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    first = _request(job_id=str(job.key.id), expected_job_version=job.version)
    prepared = service.prepare_dispatch(first)
    assert prepared.job.exec_handle_id == first.exec_handle_id

    # 真实漂移形态：job_version 不变（still v0 → ensure 期待 +1），但 Scheduler
    # 侧 dispatch_id 因队列条目版本推进而重算，派生句柄随之不同。
    second_dispatch_id = "b" * 64
    second_handle = f"dispatch-{second_dispatch_id}"
    drifted = _request(
        job_id=str(job.key.id),
        expected_job_version=job.version,
        dispatch_id=second_dispatch_id,
        exec_handle_id=second_handle,
        transitioned_at=_TRANSITIONED_AT + timedelta(minutes=1),
    )

    replayed = service.ensure_dispatch(drifted)
    assert replayed.replayed is True
    # 补偿重试回归：条目重新领取后绑定推进（新 dispatch_id/句柄/时间戳），
    # prepared 重放必须回显本次绑定的时间戳；若回显行内首次 ensure 的旧值，
    # 调度器侧按请求 epoch 的严格校验每轮必失败，任务永久卡 allocating
    # （实测三任务死锁且无任何日志）。
    assert replayed.job.state_changed_at == drifted.transitioned_at
    assert replayed.job.exec_handle_id == second_handle
    committed = service.commit_dispatch(drifted)

    assert committed.replayed is False
    assert committed.job.exec_handle_id == second_handle
    row = _job_row(host, str(job.key.id))
    assert row["runner_exec_handle"] == second_handle
    assert row["state"] == "dispatching"


def test_missing_and_cross_project_job_have_identical_non_disclosing_failure() -> None:
    from backend.repositories.training_job_states import TrainingJobDispatchConflict
    from backend.services.v3_scheduler_job_state import SchedulerJobStateV3Service

    host = _job_host()
    foreign = _create_job(host, project_id="project-b", key="foreign-job")
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    messages = []
    for job_id in (str(foreign.key.id), "missing-job"):
        with pytest.raises(TrainingJobDispatchConflict) as raised:
            service.prepare_dispatch(
                _request(job_id=job_id, expected_job_version=1),
            )
        messages.append(str(raised.value))

    assert messages == [
        "训练作业不存在或不属于当前项目",
        "训练作业不存在或不属于当前项目",
    ]


def test_each_operation_uses_one_transaction_and_replay_uses_no_update() -> None:
    from backend.services.v3_scheduler_job_state import (
        SchedulerDispatchBinding,
        SchedulerJobStateV3Service,
    )

    host = _job_host()
    job = _create_job(host)
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    prepare_request = _request(
        job_id=str(job.key.id),
        expected_job_version=job.version,
    )
    prepared = None
    commit_request = None
    expected_sequences = (
        [
            "data:_transaction:begin",
            "data:TrainingJob:list",
            "data:TrainingJob:update",
            "data:_transaction:commit",
        ],
        [
            "data:_transaction:begin",
            "data:TrainingJob:list",
            "data:_transaction:commit",
        ],
        [
            "data:_transaction:begin",
            "data:JobOutboxEvent:list",
            "data:TrainingJob:list",
            "data:TrainingJob:update",
            "data:TrainingJobAttempt:list",
            "data:TrainingJobAttempt:list",
            "data:TrainingJobAttempt:update",
            "data:JobOutboxEvent:create",
            "data:_transaction:commit",
        ],
        [
            "data:_transaction:begin",
            "data:JobOutboxEvent:list",
            "data:TrainingJob:list",
            "data:TrainingJobAttempt:list",
            "data:JobOutboxEvent:create",
            "data:_transaction:commit",
        ],
    )
    for index in range(4):
        start = len(host.gateway.calls)
        if index == 0:
            prepared = service.prepare_dispatch(prepare_request)
        elif index == 1:
            service.prepare_dispatch(prepare_request)
        elif index == 2:
            commit_request = SchedulerDispatchBinding(
                project_id=prepare_request.project_id,
                job_id=prepare_request.job_id,
                node_uuid=prepare_request.node_uuid,
                expected_job_version=job.version,
                dispatch_id=prepare_request.dispatch_id,
                runner_kind=prepare_request.runner_kind,
                runner_plugin_id=prepare_request.runner_plugin_id,
                exec_handle_id=prepare_request.exec_handle_id,
                allocation_ids=prepare_request.allocation_ids,
                transitioned_at=_TRANSITIONED_AT + timedelta(minutes=1),
            )
            service.commit_dispatch(commit_request)
        else:
            service.commit_dispatch(commit_request)
        assert _data_operation_names(host, start) == expected_sequences[index]


def test_prepare_and_commit_write_only_fixed_phase_fields() -> None:
    from backend.services.v3_scheduler_job_state import (
        SchedulerDispatchBinding,
        SchedulerJobStateV3Service,
    )

    host = _job_host()
    job = _create_job(host)
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    prepare_request = _request(
        job_id=str(job.key.id),
        expected_job_version=job.version,
    )
    prepared = service.prepare_dispatch(prepare_request)
    commit_request = SchedulerDispatchBinding(
        *tuple(prepare_request)[:3],
        prepare_request.expected_job_version,
        *tuple(prepare_request)[4:9],
        _TRANSITIONED_AT + timedelta(minutes=1),
    )
    service.commit_dispatch(commit_request)
    updates = [
        args[0]
        for operation, args, _kwargs in host.gateway.calls
        if operation == "data:TrainingJob:update"
    ]

    assert dict(updates[0].payload.changes) == {
        "state": "allocating",
        "runner_kind": "docker",
        "runner_exec_handle": f"dispatch-{_DISPATCH_ID}",
        "assigned_node_uuids_json": ["node-a"],
        "assigned_gpu_alloc_ids_json": ["allocation-1", "allocation-2"],
        "state_changed_at": _TRANSITIONED_AT,
    }
    assert dict(updates[1].payload.changes) == {
        "state": "dispatching",
        # commit 必须把执行句柄同步为本次派发的值：Runner 的 register / 日志
        # 摄取 / 产物交付三条链路都按它严格比对，停留在旧句柄会全部冲突。
        "runner_exec_handle": f"dispatch-{_DISPATCH_ID}",
        "state_changed_at": _TRANSITIONED_AT + timedelta(minutes=1),
    }


def test_ordinary_update_failure_is_sanitized_data_access_failure_and_rolls_back() -> None:
    from backend.services.v3_scheduler_job_state import SchedulerJobStateV3Service

    host = _job_host()
    job = _create_job(host)
    original_call_data = host.gateway.call_data

    def call_data(repository: str, operation: str, request: object):
        response = original_call_data(repository, operation, request)
        if repository == "TrainingJob" and operation == "update":
            raise RuntimeError("secret-token=do-not-leak")
        return response

    host.gateway.call_data = call_data
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )

    with pytest.raises(RuntimeError) as raised:
        service.prepare_dispatch(
            _request(job_id=str(job.key.id), expected_job_version=job.version),
        )

    row = _job_row(host, str(job.key.id))
    assert row["state"] == "queued"
    assert row["version"] == job.version
    assert type(raised.value).__name__ == "TrainingJobDataAccessFailure"
    assert str(raised.value) == "训练作业 prepare 数据访问失败"
    assert "secret-token" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert _data_operation_names(host)[-1] == "data:_transaction:rollback"


@pytest.mark.parametrize(
    ("failure_point", "secret"),
    (
        ("list", "secret-list-token"),
        ("transaction_begin", "secret-begin-token"),
        ("transaction_commit", "secret-commit-token"),
    ),
)
def test_non_update_host_failures_are_sanitized_data_access_failures(
    failure_point: str,
    secret: str,
) -> None:
    from backend.services.v3_scheduler_job_state import SchedulerJobStateV3Service

    host = _job_host()
    job = _create_job(host)
    original_call_data = host.gateway.call_data

    def call_data(repository: str, operation: str, request: object):
        if failure_point == "transaction_begin" and (
            repository,
            operation,
        ) == ("_transaction", "begin"):
            raise PluginConflictError(secret)
        if failure_point == "list" and (
            repository,
            operation,
        ) == ("TrainingJob", "list"):
            raise RuntimeError(secret)
        response = original_call_data(repository, operation, request)
        if failure_point == "transaction_commit" and (
            repository,
            operation,
        ) == ("_transaction", "commit"):
            raise PluginConflictError(secret)
        return response

    host.gateway.call_data = call_data
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )

    with pytest.raises(RuntimeError) as raised:
        service.prepare_dispatch(
            _request(job_id=str(job.key.id), expected_job_version=job.version),
        )

    assert type(raised.value).__name__ == "TrainingJobDataAccessFailure"
    assert str(raised.value) == "训练作业 prepare 数据访问失败"
    assert secret not in str(raised.value)
    assert raised.value.__cause__ is None


def test_update_plugin_conflict_is_sanitized_dispatch_cas_conflict() -> None:
    from backend.repositories.training_job_states import TrainingJobDispatchConflict
    from backend.services.v3_scheduler_job_state import SchedulerJobStateV3Service

    host = _job_host()
    job = _create_job(host)
    original_call_data = host.gateway.call_data

    def call_data(repository: str, operation: str, request: object):
        if (repository, operation) == ("TrainingJob", "update"):
            raise PluginConflictError("secret-cas-token")
        return original_call_data(repository, operation, request)

    host.gateway.call_data = call_data
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )

    with pytest.raises(TrainingJobDispatchConflict) as raised:
        service.prepare_dispatch(
            _request(job_id=str(job.key.id), expected_job_version=job.version),
        )

    assert str(raised.value) == "训练作业 prepare CAS 更新冲突"
    assert "secret-cas-token" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert _data_operation_names(host)[-1] == "data:_transaction:rollback"


def test_result_does_not_share_mutable_host_json_values_or_expose_host_dto() -> None:
    from backend.services.v3_scheduler_job_state import SchedulerJobStateV3Service

    host = _job_host()
    job = _create_job(host)
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    result = service.prepare_dispatch(
        _request(job_id=str(job.key.id), expected_job_version=job.version),
    )
    row = _job_row(host, str(job.key.id))
    row["assigned_node_uuids_json"].append("node-mutated")
    row["assigned_gpu_alloc_ids_json"].append("allocation-mutated")

    assert result.job.node_uuid == "node-a"
    assert result.job.allocation_ids == ("allocation-1", "allocation-2")
    assert not any(
        isinstance(value, (dict, list, PageDTO, RecordDTO))
        for value in (*tuple(result), *tuple(result.job))
    )


@pytest.mark.parametrize(
    "case",
    (
        "subclass",
        "short",
        "trailing",
        "records_list",
        "total_bool",
        "duplicate_rows",
        "wrong_page",
        "wrong_page_size",
    ),
)
def test_repository_rejects_forged_page_dto_and_metadata(case: str) -> None:
    from backend.repositories.training_job_states import TrainingJobDataContractViolation
    from backend.services.v3_scheduler_job_state import SchedulerJobStateV3Service

    host = _job_host()
    job = _create_job(host)
    original_call_data = host.gateway.call_data

    def call_data(repository: str, operation: str, request: object):
        response = original_call_data(repository, operation, request)
        if repository != "TrainingJob" or operation != "list":
            return response
        raw = tuple(response)
        if case == "subclass":
            class PageSubclass(PageDTO):
                __slots__ = ()

            return tuple.__new__(PageSubclass, raw)
        if case == "short":
            return tuple.__new__(PageDTO, raw[:-1])
        if case == "trailing":
            return tuple.__new__(PageDTO, (*raw, "unexpected"))
        if case == "records_list":
            return tuple.__new__(
                PageDTO,
                (list(response.records), response.total, 1, 1),
            )
        if case == "total_bool":
            return tuple.__new__(PageDTO, (response.records, True, 1, 1))
        if case == "duplicate_rows":
            return tuple.__new__(
                PageDTO,
                ((response.records[0], response.records[0]), 2, 1, 1),
            )
        if case == "wrong_page":
            return tuple.__new__(PageDTO, (response.records, 1, 2, 1))
        return tuple.__new__(PageDTO, (response.records, 1, 1, 2))

    host.gateway.call_data = call_data
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )

    with pytest.raises(TrainingJobDataContractViolation):
        service.prepare_dispatch(
            _request(job_id=str(job.key.id), expected_job_version=job.version),
        )
    assert _data_operation_names(host)[-1] == "data:_transaction:rollback"
    assert "data:TrainingJob:update" not in _data_operation_names(host)


@pytest.mark.parametrize(
    "case",
    (
        "record_subclass",
        "record_short",
        "record_trailing",
        "key_subclass",
        "key_short",
        "key_trailing",
        "key_mismatch",
        "raw_fields",
        "missing_field",
        "extra_field",
        "project_mismatch",
        "unsafe_experiment",
        "unknown_state",
        "record_version_bool",
        "field_version_bool",
        "version_mismatch",
        "json_tuple",
        "json_duplicate",
        "naive_iso_time",
        "noncanonical_iso_time",
        "non_utc_iso_time",
        "unsafe_idempotency",
        "relations_nonempty",
        "created_true",
    ),
)
def test_repository_rejects_forged_record_key_fields_and_version(case: str) -> None:
    from backend.repositories.training_job_states import TrainingJobDataContractViolation
    from backend.services.v3_scheduler_job_state import SchedulerJobStateV3Service

    host = _job_host()
    job = _create_job(host)
    original_call_data = host.gateway.call_data

    def call_data(repository: str, operation: str, request: object):
        response = original_call_data(repository, operation, request)
        if repository != "TrainingJob" or operation != "list":
            return response
        record = response.records[0]
        raw = tuple(record)
        if case == "record_subclass":
            class RecordSubclass(RecordDTO):
                __slots__ = ()

            forged = tuple.__new__(RecordSubclass, raw)
            return PageDTO((forged,), 1, 1, 1)
        if case == "record_short":
            forged = tuple.__new__(RecordDTO, raw[:-1])
            return PageDTO((forged,), 1, 1, 1)
        if case == "record_trailing":
            forged = tuple.__new__(RecordDTO, (*raw, "unexpected"))
            return PageDTO((forged,), 1, 1, 1)
        key = record.key
        fields = dict(record.fields)
        version = record.version
        relations = record.relations
        created = record.created
        if case == "key_subclass":
            class KeySubclass(RecordKey):
                __slots__ = ()

            key = tuple.__new__(KeySubclass, tuple(key))
        elif case == "key_short":
            key = tuple.__new__(RecordKey, ())
        elif case == "key_trailing":
            key = tuple.__new__(RecordKey, (key.id, "unexpected"))
        elif case == "key_mismatch":
            key = RecordKey("another-job")
        elif case == "missing_field":
            fields.pop("experiment_id")
        elif case == "extra_field":
            fields["secret"] = "must-not-pass"
        elif case == "project_mismatch":
            fields["project_id"] = "project-b"
        elif case == "unsafe_experiment":
            fields["experiment_id"] = "experiment\u200b-a"
        elif case == "unknown_state":
            fields["state"] = "unknown"
        elif case == "record_version_bool":
            version = True
        elif case == "field_version_bool":
            fields["version"] = True
        elif case == "version_mismatch":
            fields["version"] = version + 1
        elif case == "json_tuple":
            fields["assigned_node_uuids_json"] = ()
        elif case == "json_duplicate":
            fields["assigned_gpu_alloc_ids_json"] = ["allocation-1"] * 2
        elif case == "naive_iso_time":
            fields["state_changed_at"] = "2026-07-16T08:30:00"
        elif case == "noncanonical_iso_time":
            fields["state_changed_at"] = " 2026-07-16T08:30:00+00:00 "
        elif case == "non_utc_iso_time":
            fields["state_changed_at"] = "2026-07-16T16:30:00+08:00"
        elif case == "unsafe_idempotency":
            fields["idempotency_key"] = "job\n-a"
        elif case == "relations_nonempty":
            relations = MappingProxyType({"other": record})
        elif case == "created_true":
            created = True
        if case == "raw_fields":
            forged = tuple.__new__(
                RecordDTO,
                (key, fields, version, relations, created),
            )
        else:
            forged = RecordDTO(
                key=key,
                fields=fields,
                version=version,
                relations=relations,
                created=created,
            )
        return PageDTO((forged,), 1, 1, 1)

    host.gateway.call_data = call_data
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )

    with pytest.raises(TrainingJobDataContractViolation):
        service.prepare_dispatch(
            _request(job_id=str(job.key.id), expected_job_version=job.version),
        )
    assert _data_operation_names(host)[-1] == "data:_transaction:rollback"
    assert "data:TrainingJob:update" not in _data_operation_names(host)


def test_malformed_update_response_rolls_back_the_persisted_update() -> None:
    from backend.repositories.training_job_states import TrainingJobDataContractViolation
    from backend.services.v3_scheduler_job_state import SchedulerJobStateV3Service

    host = _job_host()
    job = _create_job(host)
    original_call_data = host.gateway.call_data

    def call_data(repository: str, operation: str, request: object):
        response = original_call_data(repository, operation, request)
        if repository != "TrainingJob" or operation != "update":
            return response
        fields = dict(response.fields)
        fields["version"] = response.version + 1
        return RecordDTO(
            key=response.key,
            fields=fields,
            version=response.version,
            relations=response.relations,
            created=response.created,
        )

    host.gateway.call_data = call_data
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )

    with pytest.raises(TrainingJobDataContractViolation):
        service.prepare_dispatch(
            _request(job_id=str(job.key.id), expected_job_version=job.version),
        )

    row = _job_row(host, str(job.key.id))
    assert row["state"] == "queued"
    assert row["version"] == job.version
    assert _data_operation_names(host)[-1] == "data:_transaction:rollback"


@pytest.mark.parametrize("operation", ("prepare", "ensure", "commit"))
def test_first_transition_rejects_different_valid_update_response_timestamp(
    operation: str,
) -> None:
    from backend.repositories.training_job_states import TrainingJobDataContractViolation
    from backend.services.v3_scheduler_job_state import (
        SchedulerDispatchBinding,
        SchedulerJobStateV3Service,
    )

    host = _job_host()
    job = _create_job(host)
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    request = _request(
        job_id=str(job.key.id),
        expected_job_version=job.version,
    )
    if operation == "commit":
        prepared = service.prepare_dispatch(request)
        request = SchedulerDispatchBinding(
            project_id=request.project_id,
            job_id=request.job_id,
            node_uuid=request.node_uuid,
            expected_job_version=job.version,
            dispatch_id=request.dispatch_id,
            runner_kind=request.runner_kind,
            runner_plugin_id=request.runner_plugin_id,
            exec_handle_id=request.exec_handle_id,
            allocation_ids=request.allocation_ids,
            transitioned_at=request.transitioned_at + timedelta(minutes=1),
        )
    row_before = dict(_job_row(host, str(job.key.id)))
    original_call_data = host.gateway.call_data

    def call_data(repository: str, data_operation: str, data_request: object):
        response = original_call_data(repository, data_operation, data_request)
        if (repository, data_operation) != ("TrainingJob", "update"):
            return response
        fields = dict(response.fields)
        fields["state_changed_at"] = request.transitioned_at + timedelta(seconds=1)
        return RecordDTO(
            key=response.key,
            fields=fields,
            version=response.version,
            relations=response.relations,
            created=response.created,
        )

    host.gateway.call_data = call_data

    with pytest.raises(TrainingJobDataContractViolation):
        if operation == "prepare":
            service.prepare_dispatch(request)
        elif operation == "ensure":
            service.ensure_dispatch(request)
        else:
            service.commit_dispatch(request)

    row_after = _job_row(host, str(job.key.id))
    assert row_after["state"] == row_before["state"]
    assert row_after["version"] == row_before["version"]
    assert row_after["state_changed_at"] == row_before["state_changed_at"]
    assert _data_operation_names(host)[-1] == "data:_transaction:rollback"


@pytest.mark.parametrize(
    "failure_point",
    ("transaction_begin", "list", "update", "transaction_commit"),
)
def test_ensure_host_failures_are_sanitized_and_roll_back(
    failure_point: str,
) -> None:
    from backend.repositories.training_job_states import TrainingJobDataAccessFailure
    from backend.services.v3_scheduler_job_state import SchedulerJobStateV3Service

    host = _job_host()
    job = _create_job(host)
    original_call_data = host.gateway.call_data
    secret = f"secret-{failure_point}-detail"

    def call_data(repository: str, operation: str, request: object):
        if failure_point == "transaction_begin" and (
            repository,
            operation,
        ) == ("_transaction", "begin"):
            raise PluginConflictError(secret)
        if failure_point == "list" and (
            repository,
            operation,
        ) == ("TrainingJob", "list"):
            raise RuntimeError(secret)
        if failure_point == "update" and (
            repository,
            operation,
        ) == ("TrainingJob", "update"):
            raise RuntimeError(secret)
        if failure_point == "transaction_commit" and (
            repository,
            operation,
        ) == ("_transaction", "commit"):
            original_call_data("_transaction", "rollback", request)
            raise PluginConflictError(secret)
        response = original_call_data(repository, operation, request)
        return response

    host.gateway.call_data = call_data
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )

    with pytest.raises(TrainingJobDataAccessFailure) as raised:
        service.ensure_dispatch(
            _request(job_id=str(job.key.id), expected_job_version=job.version),
        )

    row = _job_row(host, str(job.key.id))
    assert (row["state"], row["version"]) == ("queued", job.version)
    assert str(raised.value) == "训练作业 ensure 数据访问失败"
    assert secret not in str(raised.value)
    assert raised.value.__cause__ is None


def test_ensure_update_plugin_conflict_is_sanitized_cas_conflict() -> None:
    from backend.repositories.training_job_states import TrainingJobDispatchConflict
    from backend.services.v3_scheduler_job_state import SchedulerJobStateV3Service

    host = _job_host()
    job = _create_job(host)
    original_call_data = host.gateway.call_data

    def call_data(repository: str, operation: str, request: object):
        if (repository, operation) == ("TrainingJob", "update"):
            raise PluginConflictError("secret-cas-detail")
        return original_call_data(repository, operation, request)

    host.gateway.call_data = call_data
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )

    with pytest.raises(TrainingJobDispatchConflict) as raised:
        service.ensure_dispatch(
            _request(job_id=str(job.key.id), expected_job_version=job.version),
        )

    row = _job_row(host, str(job.key.id))
    assert (row["state"], row["version"]) == ("queued", job.version)
    assert str(raised.value) == "训练作业 ensure CAS 更新冲突"
    assert "secret-cas-detail" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert _data_operation_names(host)[-1] == "data:_transaction:rollback"


@pytest.mark.parametrize("case", ("page", "record", "key", "update"))
def test_ensure_malformed_host_dto_fails_closed_and_rolls_back(case: str) -> None:
    from backend.repositories.training_job_states import TrainingJobDataContractViolation
    from backend.services.v3_scheduler_job_state import SchedulerJobStateV3Service

    host = _job_host()
    job = _create_job(host)
    original_call_data = host.gateway.call_data

    def call_data(repository: str, operation: str, request: object):
        response = original_call_data(repository, operation, request)
        if repository != "TrainingJob":
            return response
        if operation == "list" and case == "page":
            class PageSubclass(PageDTO):
                __slots__ = ()

            return tuple.__new__(PageSubclass, tuple(response))
        if operation == "list" and case == "record":
            record = response.records[0]

            class RecordSubclass(RecordDTO):
                __slots__ = ()

            forged = tuple.__new__(RecordSubclass, tuple(record))
            return PageDTO((forged,), 1, 1, 1)
        if operation == "list" and case == "key":
            record = response.records[0]

            class KeySubclass(RecordKey):
                __slots__ = ()

            forged = RecordDTO(
                key=tuple.__new__(KeySubclass, tuple(record.key)),
                fields=record.fields,
                version=record.version,
                relations=record.relations,
                created=record.created,
            )
            return PageDTO((forged,), 1, 1, 1)
        if operation == "update" and case == "update":
            fields = dict(response.fields)
            fields["version"] = response.version + 1
            return RecordDTO(
                key=response.key,
                fields=fields,
                version=response.version,
                relations=response.relations,
                created=response.created,
            )
        return response

    host.gateway.call_data = call_data
    service = SchedulerJobStateV3Service(
        host.context().data,
        caller_plugin_id="training-scheduler",
    )
    start = len(host.gateway.calls)

    with pytest.raises(TrainingJobDataContractViolation):
        service.ensure_dispatch(
            _request(job_id=str(job.key.id), expected_job_version=job.version),
        )

    row = _job_row(host, str(job.key.id))
    assert (row["state"], row["version"]) == ("queued", job.version)
    operations = _data_operation_names(host, start)
    assert operations[-1] == "data:_transaction:rollback"
    assert not any("TrainingJobAttempt" in name for name in operations)
    assert not any("JobOutboxEvent" in name for name in operations)


@pytest.mark.unit

@pytest.mark.parametrize("blocker", ("none", "cancel", "identity", "ledger", "attempt", "cursor",
                                        "no_witness", "wrong_project", "wrong_node", "stale_version"))
def test_preissue_requeue_proof_is_fail_closed(monkeypatch, blocker):
    from types import SimpleNamespace
    from backend.repositories import cancellation_fence, dispatch_ledger

    intent = SimpleNamespace(entry_id="queue", job_id="job", project_id="project", node_uuid="node",
        runner_kind="venv", job_version=0, entry_version=5, transitioned_at=_TRANSITIONED_AT, allocations=())
    entry = SimpleNamespace(id="queue", job_id="job", gang_id=None, state="allocating", version=5,
        state_changed_at=_TRANSITIONED_AT, last_error="")
    job = SimpleNamespace(version=1, fields={"project_id": "project", "state": "allocating",
        "runner_kind": "venv", "runner_exec_handle": "dispatch-" + "a" * 64,
        "assigned_node_uuids_json": ["node"], "assigned_gpu_alloc_ids_json": [],
        "started_at": None, "finished_at": None, "exit_code": None})
    witness = {"job_id": "job", "project_id": "project", "runner_kind": "venv",
        "exec_handle": "dispatch-" + "a" * 64, "job_version": 1,
        "node_uuid": "node", "allocation_ids": []}

    if blocker == "wrong_project":
        intent.project_id = "different"
    elif blocker == "wrong_node":
        intent.node_uuid = "different"
    elif blocker == "stale_version":
        entry.version = 6

    def row(_tx, key, event):
        if event == cancellation_fence._PREPARED_EVENT:
            return None if blocker == "no_witness" else witness
        if blocker == "identity" and event == cancellation_fence._DISPATCH_EVENT:
            return object()
        return None

    monkeypatch.setattr(cancellation_fence, "_row", row)
    monkeypatch.setattr(cancellation_fence, "_payload", lambda row, _: row)
    monkeypatch.setattr(cancellation_fence, "pending_fence", lambda *_: object() if blocker == "cancel" else None)
    monkeypatch.setattr(cancellation_fence, "cleanup_receipt", lambda *_: None)
    monkeypatch.setattr(dispatch_ledger, "_lookup", lambda *_: object() if blocker == "ledger" else None)

    class Transaction:
        def repository(self, model):
            if model == "TrainingJob":
                return SimpleNamespace(get=lambda **_: job)
            blocked = (blocker, model) in {("attempt", "TrainingJobAttempt"), ("cursor", "TrainingReliableOutputCursor")}
            return SimpleNamespace(list=lambda _: SimpleNamespace(total=int(blocked), records=(object(),) if blocked else ()))

    result = cancellation_fence.preissue_requeue_proof(Transaction(), entry=entry, intent=intent, dispatch_id="b"*64)
    assert result == ("dispatch-" + "a"*64 if blocker == "none" else None)
