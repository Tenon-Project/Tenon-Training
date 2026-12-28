"""V3 任务自动重试服务测试。

验证失败任务自动重试的判定与提交：成功标记 handled 且重放安全、
不可重试失败类型与退避未到的明确跳过、耗尽标记与 outbox 的原子性、
崩溃间隙后复用既有子任务、扫描游标越过首批已处理任务，以及 handler
对非法 payload 的拒绝。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost
from src.plugin_sdk.testing.fake_host import FakeHostGateway


pytestmark = pytest.mark.unit
NOW = datetime(2026, 7, 17, 8, 0, tzinfo=timezone.utc)


class _FailingOutboxGateway(FakeHostGateway):
    """可注入故障的宿主网关桩：按需让 JobOutboxEvent 创建失败。"""

    fail_outbox = False

    def call_data(self, repository: str, operation: str, request: object):
        if self.fail_outbox and repository == "JobOutboxEvent" and operation == "create":
            raise RuntimeError("injected outbox failure")
        return super().call_data(repository, operation, request)


def _host(gateway: FakeHostGateway | None = None) -> FakeHost:
    """构造声明自动重试相关 v3 模型的 FakeHost。

    Args:
        gateway: 可选的自定义网关桩，缺省使用默认 FakeHostGateway。

    Returns:
        已声明 TrainingJob 与 JobOutboxEvent 模型的 FakeHost。
    """
    fields = {
        "id": "uuid", "project_id": "uuid", "submitted_by_user_id": "int",
        "state": "str", "retry_attempt": "int", "auto_retry_enabled": "bool",
        "auto_retry_max_attempts": "int", "auto_retry_backoff_seconds": "int",
        "auto_retry_failure_types_json": "json", "auto_retry_exhausted_at": "datetime",
        "auto_retry_handled_at": "datetime", "failure_type": "str",
        "failure_reason": "str", "actual_gpu_hours": "str", "exit_code": "int",
        "state_changed_at": "datetime", "finished_at": "datetime",
        "submitted_at": "datetime", "derived_from_job_id": "uuid",
        "lineage_kind": "str", "version": "int",
    }
    return FakeHost(plugin_id="training-core", gateway=gateway).declare_model(
        "TrainingJob",
        fields=fields,
        operations=("list", "create", "update"),
        readable_fields=tuple(
            field for field in fields
            if field not in {"id", "derived_from_job_id", "lineage_kind", "version"}
        ),
        writable_fields=tuple(field for field in fields if field not in {"id", "version"}),
        filters={
            "id": ("eq",), "state": ("in",), "auto_retry_enabled": ("eq",),
            "actual_gpu_hours": ("is_null",), "auto_retry_exhausted_at": ("is_null",),
            "auto_retry_handled_at": ("is_null",), "derived_from_job_id": ("eq",),
            "lineage_kind": ("eq",), "retry_attempt": ("eq",),
        },
        ordering=("state_changed_at", "finished_at", "submitted_at", "id"),
    ).declare_model(
        "JobOutboxEvent",
        fields={
            "id": "uuid", "aggregate_id": "uuid", "project_id": "uuid",
            "event_type": "str", "payload_json": "json", "published": "bool",
            "idempotency_key": "str",
        },
        operations=("list", "create"),
        readable_fields=(
            "aggregate_id", "project_id", "event_type", "payload_json", "published",
        ),
        writable_fields=(
            "aggregate_id", "project_id", "event_type", "payload_json", "published",
        ),
        filters={"id": ("eq",), "event_type": ("eq",)},
        ordering=("id",),
        idempotency_field="idempotency_key",
    )


def _job(
    host: FakeHost,
    *,
    state: str = "failed",
    failure_type: str = "infrastructure",
    failure_types: list[str] | None = None,
    retry_attempt: int = 0,
    max_attempts: int = 2,
    backoff_seconds: int = 0,
    handled_at: datetime | None = None,
    exhausted_at: datetime | None = None,
    derived_from_job_id: str | None = None,
    lineage_kind: str = "original",
) -> str:
    """创建具有自动重试配置的存量失败任务。

    Args:
        host: FakeHost 实例。
        state: 任务状态，缺省 failed。
        failure_type: 失败类型，缺省 infrastructure。
        failure_types: 可重试失败类型列表，缺省仅 infrastructure。
        retry_attempt: 已重试次数，缺省 0。
        max_attempts: 最大重试次数，缺省 2。
        backoff_seconds: 重试退避秒数，缺省 0。
        handled_at: 已处理标记时间，缺省 None。
        exhausted_at: 耗尽标记时间，缺省 None。
        derived_from_job_id: 血缘父任务 ID，缺省 None。
        lineage_kind: 血缘类型，缺省 original。

    Returns:
        创建出的任务 ID 字符串。
    """
    record = host.context().data.repository("TrainingJob").create(CreateRecord({
        "project_id": str(uuid4()), "submitted_by_user_id": 7, "state": state,
        "retry_attempt": retry_attempt, "auto_retry_enabled": True,
        "auto_retry_max_attempts": max_attempts,
        "auto_retry_backoff_seconds": backoff_seconds,
        "auto_retry_failure_types_json": failure_types or ["infrastructure"],
        "auto_retry_exhausted_at": exhausted_at,
        "auto_retry_handled_at": handled_at,
        "failure_type": failure_type, "failure_reason": "node offline",
        "actual_gpu_hours": "0.25", "exit_code": 1,
        "state_changed_at": NOW - timedelta(minutes=5),
        "finished_at": NOW - timedelta(minutes=5),
        "submitted_at": NOW - timedelta(hours=1),
        "derived_from_job_id": derived_from_job_id,
        "lineage_kind": lineage_kind,
    }), idempotency_key=f"job-{uuid4()}")
    return str(record.key.id)


def _result(job_id: str):
    """构造重试提交后的标准 SubmissionResult。

    Args:
        job_id: 重试任务 ID。

    Returns:
        queued 状态、保留 1 GPU 小时的 SubmissionResult。
    """
    from backend.dtos import SubmissionResult

    return SubmissionResult(
        job_id=job_id,
        state="queued",
        reserved_gpu_hours=Decimal("1"),
        estimated_gpu_hours=Decimal("1"),
        repro_bundle={},
        submitted_at=NOW,
    )


def test_v3_auto_retry_success_is_marked_handled_and_replay_safe() -> None:
    """验证自动重试成功后标记 handled，重放时复用结果且不重复提交。"""
    from backend.services.auto_retry import attempt_auto_retry

    host = _host()
    source_id = _job(host)
    retry_id = str(uuid4())
    calls: list[tuple[object, str, str]] = []

    def submit(actor, job_id: str, *, idempotency_key: str):
        calls.append((actor, job_id, idempotency_key))
        return _result(retry_id)

    first = attempt_auto_retry(host.context().data, source_id, now=NOW, retry_submitter=submit)
    second = attempt_auto_retry(host.context().data, source_id, now=NOW, retry_submitter=submit)

    assert first.action == "retried"
    assert first.retry_job_id == retry_id
    assert second.reason == "handled"
    assert len(calls) == 1
    source = next(row for row in host.gateway.declared_v3_models["TrainingJob"].rows if row["id"] == source_id)
    assert source["auto_retry_handled_at"] == NOW
    outbox = host.gateway.declared_v3_models["JobOutboxEvent"].rows
    assert [row["event_type"] for row in outbox] == ["training.job.auto_retry_created"]


def test_v3_auto_retry_marks_definitive_skip_but_preserves_backoff_candidate() -> None:
    """验证不可重试失败类型标记 handled 跳过，而退避未到的任务保留候选资格。"""
    from backend.services.auto_retry import attempt_auto_retry

    host = _host()
    user_failure = _job(host, failure_type="user_code")
    waiting = _job(host, backoff_seconds=3600)
    data = host.context().data

    skipped = attempt_auto_retry(data, user_failure, now=NOW, retry_submitter=lambda *_a, **_kw: None)
    deferred = attempt_auto_retry(data, waiting, now=NOW, retry_submitter=lambda *_a, **_kw: None)

    assert skipped.reason == "failure_type_not_retryable"
    assert deferred.reason == "backoff_not_due"
    rows = {row["id"]: row for row in host.gateway.declared_v3_models["TrainingJob"].rows}
    assert rows[user_failure]["auto_retry_handled_at"] == NOW
    assert rows[waiting]["auto_retry_handled_at"] is None


def test_v3_auto_retry_exhaustion_and_outbox_are_atomic() -> None:
    """验证重试耗尽标记与 outbox 事件原子提交：outbox 失败则全部回滚。"""
    from backend.services.auto_retry import attempt_auto_retry

    gateway = _FailingOutboxGateway(plugin_id="training-core")
    host = _host(gateway)
    source_id = _job(host, retry_attempt=1, max_attempts=1)
    gateway.fail_outbox = True

    with pytest.raises(RuntimeError, match="injected"):
        attempt_auto_retry(host.context().data, source_id, now=NOW)

    source = host.gateway.declared_v3_models["TrainingJob"].rows[0]
    assert source["auto_retry_exhausted_at"] is None
    assert source["auto_retry_handled_at"] is None
    assert host.gateway.declared_v3_models["JobOutboxEvent"].rows == []


def test_v3_auto_retry_recovers_existing_child_after_crash_gap() -> None:
    """验证崩溃间隙后重试提交器不再被调用，直接复用既有子任务并标记 handled。"""
    from backend.services.auto_retry import attempt_auto_retry

    host = _host()
    source_id = _job(host)
    child_id = _job(
        host,
        state="queued",
        retry_attempt=1,
        derived_from_job_id=source_id,
        lineage_kind="retry",
    )

    decision = attempt_auto_retry(
        host.context().data,
        source_id,
        now=NOW,
        retry_submitter=lambda *_a, **_kw: pytest.fail("existing retry must be reused"),
    )

    assert decision.reason == "retry_already_created"
    assert decision.retry_job_id == child_id
    source = next(row for row in host.gateway.declared_v3_models["TrainingJob"].rows if row["id"] == source_id)
    assert source["auto_retry_handled_at"] == NOW


def test_v3_auto_retry_scan_advances_past_handled_first_batch() -> None:
    """验证扫描游标越过首批已处理任务，后续扫描推进到新候选。"""
    from backend.services.auto_retry import scan_auto_retries

    host = _host()
    first_id = _job(host, failure_type="user_code")
    second_id = _job(host)
    retry_id = str(uuid4())
    submitted: list[str] = []

    def submit(_actor, job_id: str, *, idempotency_key: str):
        submitted.append(job_id)
        return _result(retry_id)

    first = scan_auto_retries(host.context().data, limit=1, now=NOW, retry_submitter=submit)
    second = scan_auto_retries(host.context().data, limit=1, now=NOW, retry_submitter=submit)

    assert first == {"scanned": 1, "retried": 0, "skipped": 1, "exhausted": 0, "errors": 0}
    assert second == {"scanned": 1, "retried": 1, "skipped": 0, "exhausted": 0, "errors": 0}
    assert first_id != second_id
    assert submitted == [second_id]


@pytest.mark.parametrize("payload", ([], {"limit": True}, {"limit": 0}, {"unknown": 1}))
def test_v3_auto_retry_handler_rejects_invalid_payload_before_context(payload) -> None:
    """验证 handler 在访问上下文前拒绝非法 payload（列表/非法类型/零值/未知键）。"""
    from backend.services.auto_retry import scan_auto_retries_handler

    with pytest.raises(ValueError):
        scan_auto_retries_handler(payload)
