"""校验 v3 提交投影的幂等性、优先级回填与强类型事件校验。

投影入口 ``project_submitted_training_job`` 要求事件对象在构造时即完成类型与
取值校验（非法值直接抛 ValueError），落库时按 job_id 幂等：首次创建条目、
重放更新优先级，非 queued 状态的任务则完全忽略且不产生任何写入。
"""

from __future__ import annotations

import pytest

from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit


def _host() -> FakeHost:
    """构造声明了分配守卫与队列条目模型的插件沙箱宿主。

    Returns:
        已注册 QueueEntry 模型声明的沙箱宿主实例。
    """
    fields = {
        "id": "uuid",
        "job_id": "str",
        "priority": "int",
        "submitted_at": "datetime",
        "state": "str",
        "attempts": "int",
        "last_error": "str",
        "state_changed_at": "datetime",
        "gang_id": "str",
        "version": "int",
        "idempotency_key": "str",
    }
    host = FakeHost(plugin_id="training-scheduler")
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
    return host.declare_model(
        "QueueEntry",
        fields=fields,
        operations=("get", "list", "create", "update"),
        readable_fields=tuple(field for field in fields if field != "id"),
        writable_fields=(
            "job_id",
            "priority",
            "submitted_at",
            "state",
            "attempts",
            "last_error",
            "state_changed_at",
            "gang_id",
        ),
        filters={"job_id": ("eq",), "state": ("eq", "in")},
        ordering=("priority", "submitted_at", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
    )


def test_v3_submission_projection_is_idempotent_and_backfills_priority() -> None:
    """校验重复提交同一任务命中同一条目并回填最新优先级，且不产生第二条等待记录。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.submission_v3 import (
        SubmittedTrainingJob,
        project_submitted_training_job,
    )

    repository = SchedulerDataRepository(_host().context().data)
    created = project_submitted_training_job(
        repository,
        SubmittedTrainingJob(job_id="job-submitted", priority=10),
    )
    replayed = project_submitted_training_job(
        repository,
        SubmittedTrainingJob(job_id="job-submitted", priority=20),
    )

    assert created.created is True
    assert created.entry is not None
    assert replayed.created is False
    assert replayed.entry is not None
    assert replayed.entry.id == created.entry.id
    assert replayed.entry.priority == 20
    assert repository.list_queue_entries(states=("waiting",)) == (replayed.entry,)


def test_v3_submission_projection_ignores_nonqueued_job_without_writing() -> None:
    """校验非 queued 状态的任务被忽略，投影不返回条目也不写入队列。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.submission_v3 import (
        SubmittedTrainingJob,
        project_submitted_training_job,
    )

    repository = SchedulerDataRepository(_host().context().data)
    result = project_submitted_training_job(
        repository,
        SubmittedTrainingJob(job_id="job-running", priority=0, state="running"),
    )

    assert result.entry is None
    assert result.created is False
    assert result.ignored_reason == "not_queued"
    assert repository.list_queue_entries(states=("waiting",)) == ()


@pytest.mark.parametrize(
    ("job_id", "priority", "state", "message"),
    (
        ("", 0, "queued", "任务 ID"),
        (" job-a", 0, "queued", "任务 ID"),
        ("job-a", True, "queued", "优先级"),
        ("job-a", "10", "queued", "优先级"),
        ("job-a", 0, "", "状态"),
        ("job-a", 0, "QUEUED", "状态"),
    ),
)
def test_v3_submission_requires_a_typed_validated_event(
    job_id: str,
    priority: object,
    state: str,
    message: str,
) -> None:
    """校验构造提交事件时对空值、前后空格、错误类型与非法状态值的拒绝。"""
    from backend.scheduler.services.submission_v3 import SubmittedTrainingJob

    with pytest.raises(ValueError, match=message):
        SubmittedTrainingJob(job_id=job_id, priority=priority, state=state)
