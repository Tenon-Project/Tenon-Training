"""校验提交桥接把 API v2 的提交事件经声明式仓储投影为队列条目。

桥接层要求投影完全走 ``SchedulerDataRepository`` 声明的字段、过滤器与幂等键，
不得绕过仓储直接写库；重放同一事件时必须命中已有条目而非新建。
"""

from __future__ import annotations

from src.plugin_sdk.runtime import bind_context
from src.plugin_sdk.testing import FakeHost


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


def test_submission_bridge_projects_api_v2_events_through_declared_repository():
    """校验 API v2 提交事件经声明式仓储投影，首次创建、重放幂等且状态归一为 waiting。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.submission_v3 import (
        SubmittedTrainingJob,
        project_submitted_training_job,
    )

    host = _host()
    payload = {"job_id": "job-1", "priority": 10, "state": "queued"}

    with bind_context(host.context()):
        repository = SchedulerDataRepository(host.context().data)
        created_result = project_submitted_training_job(
            repository,
            SubmittedTrainingJob(**payload),
        )
        replayed_result = project_submitted_training_job(
            repository,
            SubmittedTrainingJob(**{**payload, "priority": 20}),
        )

    created = created_result.entry
    replayed = replayed_result.entry
    assert created is not None
    assert replayed is not None

    assert created_result.created is True
    assert replayed_result.created is False
    assert replayed.id == created.id
    assert replayed.job_id == "job-1"
    assert replayed.state == "waiting"
