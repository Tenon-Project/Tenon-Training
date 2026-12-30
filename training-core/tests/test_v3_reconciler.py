"""V3 任务状态对账服务测试。

验证无 Runner 时任务置 blocked_no_runner 并在恢复后解除（事件幂等）、
积压 queued 任务的周期性重发（同窗口幂等）、仅回退停滞的中间态且
不回退已有派发绑定的任务、终态任务一次性结算 GPU 小时、outbox 失败
整体回滚状态。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost
from src.plugin_sdk.testing.fake_host import FakeHostGateway

pytestmark = pytest.mark.unit

NOW = datetime(2026, 7, 17, 15, 0, tzinfo=timezone.utc)


class _FailingOutboxGateway(FakeHostGateway):
    """可注入故障的宿主网关桩：按需让对账 outbox 创建失败。"""

    fail_outbox = False

    def call_data(self, repository: str, operation: str, request: object):
        if self.fail_outbox and repository == "JobOutboxEvent" and operation == "create":
            raise RuntimeError("injected reconcile outbox failure")
        return super().call_data(repository, operation, request)


def _host(gateway: FakeHostGateway | None = None) -> FakeHost:
    """构造声明对账相关 v3 模型的 FakeHost。

    Args:
        gateway: 可选的自定义网关桩，缺省使用默认 FakeHostGateway。

    Returns:
        已声明 TrainingJob（含版本与幂等键）、EnvPresetVersion 与
        JobOutboxEvent 的 FakeHost。
    """
    return FakeHost(plugin_id="training-core", gateway=gateway).declare_model(
        "TrainingJob",
        fields={
            "id": "uuid", "project_id": "uuid", "env_preset_version_id": "uuid",
            "state": "str", "submitted_at": "datetime", "state_changed_at": "datetime",
            "started_at": "datetime", "finished_at": "datetime", "gpu_request_json": "json",
            "node_constraint_json": "json", "actual_gpu_hours": "decimal", "version": "int",
            "priority": "int", "idempotency_key": "str",
            "runner_exec_handle": "str",
        },
        operations=("list", "get", "create", "update"),
        readable_fields=(
            "project_id", "env_preset_version_id", "state", "submitted_at", "state_changed_at",
            "started_at", "finished_at", "gpu_request_json", "node_constraint_json",
            "actual_gpu_hours", "version",
            "priority",
            "runner_exec_handle",
        ),
        writable_fields=(
            "project_id", "env_preset_version_id", "state", "submitted_at", "state_changed_at",
            "started_at", "finished_at", "gpu_request_json", "node_constraint_json",
            "actual_gpu_hours",
            "priority",
            "runner_exec_handle",
        ),
        filters={
            "state": ("eq", "in"), "submitted_at": ("lt",), "state_changed_at": ("is_null", "lt"),
            "actual_gpu_hours": ("is_null",), "finished_at": ("lt",),
        }, ordering=("submitted_at", "id"), version_field="version",
        idempotency_field="idempotency_key",
    ).declare_model(
        "EnvPresetVersion",
        fields={"id": "uuid", "project_id": "uuid", "kind": "str"},
        operations=("list", "create"), readable_fields=("project_id", "kind"),
        writable_fields=("project_id", "kind"), filters={"id": ("eq",)}, version_field="",
    ).declare_model(
        "JobOutboxEvent",
        fields={
            "id": "uuid", "aggregate_id": "uuid", "project_id": "uuid",
            "event_type": "str", "payload_json": "json", "published": "bool",
            "version": "int", "idempotency_key": "str",
        },
        operations=("create", "list"), readable_fields=("event_type", "idempotency_key"),
        writable_fields=("aggregate_id", "project_id", "event_type", "payload_json", "published"),
        filters={"idempotency_key": ("eq",)}, version_field="version",
        idempotency_field="idempotency_key",
    )


def _env(host: FakeHost, *, kind: str = "docker") -> str:
    """创建环境预设版本并返回其 ID。

    Args:
        host: FakeHost 实例。
        kind: 环境种类，缺省 docker。

    Returns:
        环境预设版本 ID 字符串。
    """
    record = host.context().data.repository("EnvPresetVersion").create(CreateRecord({
        "project_id": "project-a", "kind": kind,
    }), idempotency_key=f"env-{kind}")
    return str(record.key.id)


def _job(host: FakeHost, env_id: str, *, state: str, key: str, **overrides) -> str:
    """创建指定状态与覆盖字段的训练任务。

    Args:
        host: FakeHost 实例。
        env_id: 环境预设版本 ID。
        state: 任务状态。
        key: 幂等键。
        **overrides: 覆盖默认字段的键值（如时间戳、优先级、执行句柄）。

    Returns:
        创建出的任务 ID 字符串。
    """
    values = {
        "project_id": "project-a", "env_preset_version_id": env_id, "state": state,
        "submitted_at": NOW - timedelta(minutes=10), "state_changed_at": None,
        "started_at": None, "finished_at": None, "gpu_request_json": {"count": 1},
        "node_constraint_json": {}, "actual_gpu_hours": None,
        "priority": 0, "runner_exec_handle": "",
    }
    values.update(overrides)
    record = host.context().data.repository("TrainingJob").create(
        CreateRecord(values), idempotency_key=key,
    )
    return str(record.key.id)


def test_v3_reconciler_blocks_and_unblocks_with_idempotent_events() -> None:
    """验证无 Runner 阻塞与恢复解除，重复对账幂等且恢复时重发提交事件。"""
    from backend.services.reconciler_v3 import JobReconcilerV3Service

    host = _host()
    env_id = _env(host)
    queued = _job(host, env_id, state="queued", key="queued")
    service = JobReconcilerV3Service(host.context().data, has_runner=lambda _kind: False, settle=lambda *_: None)
    first = service.reconcile({}, now=NOW)
    second = service.reconcile({}, now=NOW)
    assert first["blocked_count"] == 1 and second["blocked_count"] == 0
    assert first["submission_reemitted"] == 0 and second["submission_reemitted"] == 0
    assert host.gateway.declared_v3_models["TrainingJob"].rows[0]["state"] == "blocked_no_runner"

    service = JobReconcilerV3Service(host.context().data, has_runner=lambda _kind: True, settle=lambda *_: None)
    recovered = service.reconcile({}, now=NOW)
    assert recovered["unblocked_count"] == 1
    assert host.gateway.declared_v3_models["TrainingJob"].rows[0]["state"] == "queued"
    assert recovered["submission_reemitted"] == 1
    assert len(host.gateway.declared_v3_models["JobOutboxEvent"].rows) == 3


def test_v3_reconciler_periodically_reemits_stale_queued_submission() -> None:
    """验证积压 queued 任务周期性重发提交事件，同窗口重放幂等。"""
    from backend.services.reconciler_v3 import JobReconcilerV3Service

    host = _host()
    env_id = _env(host)
    job_id = _job(host, env_id, state="queued", key="missing-queue", priority=17)
    service = JobReconcilerV3Service(
        host.context().data, has_runner=lambda _kind: True, settle=lambda *_: None,
    )

    first = service.reconcile({}, now=NOW)
    same_bucket = service.reconcile({}, now=NOW + timedelta(seconds=30))
    next_bucket = service.reconcile({}, now=NOW + timedelta(minutes=5))

    assert first["submission_reemitted"] == 1
    assert same_bucket["submission_reemitted"] == 1
    assert next_bucket["submission_reemitted"] == 1
    rows = host.gateway.declared_v3_models["JobOutboxEvent"].rows
    assert len(rows) == 2
    assert all(row["event_type"] == "training.job.submitted" for row in rows)
    assert all(row["payload_json"] == {
        "job_id": job_id, "priority": 17, "state": "queued",
    } for row in rows)


def test_v3_reconciler_recovers_only_stale_mid_state() -> None:
    """验证仅停滞超阈值的中间态任务被回退 queued，新鲜中间态保持不动。"""
    from backend.services.reconciler_v3 import JobReconcilerV3Service

    host = _host()
    env_id = _env(host)
    _job(
        host, env_id, state="allocating", key="stale",
        state_changed_at=NOW - timedelta(minutes=10),
    )
    _job(
        host, env_id, state="dispatching", key="fresh",
        state_changed_at=NOW - timedelta(seconds=10),
    )
    result = JobReconcilerV3Service(
        host.context().data, has_runner=lambda _kind: True, settle=lambda *_: None,
    ).reconcile({}, now=NOW)
    assert result["stuck_mid_recovered"] == 1
    assert [row["state"] for row in host.gateway.declared_v3_models["TrainingJob"].rows] == [
        "queued", "dispatching",
    ]


def test_v3_reconciler_never_reverts_jobs_that_already_have_a_dispatch_binding() -> None:
    """已建立派发绑定的中间态任务不得被 reconciler 回退到 queued。

    回归背景：Scheduler 派发失败时任务停在 allocating，reconciler 每 60 秒把它
    回退 queued，Scheduler 立刻重新 prepare 并再次失败，形成无限循环；每次回退
    都推进任务版本，使派发身份摘要持续变化，任务永远无法收敛。
    """
    from backend.services.reconciler_v3 import JobReconcilerV3Service

    host = _host()
    env_id = _env(host)
    _job(
        host, env_id, state="allocating", key="bound",
        state_changed_at=NOW - timedelta(minutes=30),
        runner_exec_handle="dispatch-" + "a" * 64,
    )
    _job(
        host, env_id, state="allocating", key="unbound",
        state_changed_at=NOW - timedelta(minutes=30),
    )
    result = JobReconcilerV3Service(
        host.context().data, has_runner=lambda _kind: True, settle=lambda *_: None,
    ).reconcile({}, now=NOW)

    assert result["stuck_mid_recovered"] == 1
    states = [row["state"] for row in host.gateway.declared_v3_models["TrainingJob"].rows]
    assert states == ["allocating", "queued"]


@pytest.mark.parametrize(("request_data", "expected"), [
    ({"count": 2}, Decimal("3.666667")),
    ({"kind": "cpu", "vendor": "cpu", "count": 1}, Decimal("0")),
])
def test_v3_reconciler_calculates_unsettled_gpu_hours_once(request_data, expected) -> None:
    """验证终态任务按实际资源类型一次性结算 GPU 小时。"""
    from backend.services.reconciler_v3 import JobReconcilerV3Service

    host = _host()
    env_id = _env(host)
    job_id = _job(
        host, env_id, state="completed", key="terminal",
        started_at=NOW - timedelta(hours=2), finished_at=NOW - timedelta(minutes=10),
        gpu_request_json=request_data,
    )
    settlements = []
    result = JobReconcilerV3Service(
        host.context().data, has_runner=lambda _kind: True,
        settle=lambda candidate, actual: settlements.append((candidate.id, actual)),
    ).reconcile({}, now=NOW)
    assert result["settled"] == 1
    assert settlements == [(job_id, expected)]


def test_v3_reconciler_outbox_failure_rolls_back_state() -> None:
    """验证对账 outbox 创建失败时任务状态回滚且不留部分事件。"""
    from backend.services.reconciler_v3 import JobReconcilerV3Service

    gateway = _FailingOutboxGateway(plugin_id="training-core")
    host = _host(gateway)
    env_id = _env(host)
    _job(host, env_id, state="queued", key="rollback")
    gateway.fail_outbox = True

    with pytest.raises(RuntimeError, match="injected reconcile outbox"):
        JobReconcilerV3Service(
            host.context().data, has_runner=lambda _kind: False, settle=lambda *_: None,
        ).reconcile({}, now=NOW)
    assert host.gateway.declared_v3_models["TrainingJob"].rows[0]["state"] == "queued"
    assert host.gateway.declared_v3_models["JobOutboxEvent"].rows == []


def test_v3_reconciler_same_bucket_reemit_after_outbox_consumed_is_idempotent() -> None:
    """同 5 分钟窗口内，事件被 outbox 消费（published=True）后再次重放不得冲突或重复。"""
    from backend.services.reconciler_v3 import JobReconcilerV3Service

    host = _host()
    env_id = _env(host)
    _job(host, env_id, state="queued", key="recovered-queued", priority=5)
    service = JobReconcilerV3Service(
        host.context().data, has_runner=lambda _kind: True, settle=lambda *_: None,
    )

    first = service.reconcile({}, now=NOW)
    assert first["submission_reemitted"] == 1

    # 模拟真实 Host 的 outbox 发布器：把同一窗口事件标记为已发布
    model = host.gateway.declared_v3_models["JobOutboxEvent"]
    (event,) = model.rows
    event["published"] = True
    event["published_at"] = "2026-07-17T15:00:05+00:00"

    # 同窗口再次重放：不得抛出幂等冲突，也不得创建重复事件
    same_bucket = service.reconcile({}, now=NOW + timedelta(seconds=30))
    assert same_bucket["submission_reemitted"] == 1
    assert len(model.rows) == 1
    assert model.rows[0]["published"] is True
