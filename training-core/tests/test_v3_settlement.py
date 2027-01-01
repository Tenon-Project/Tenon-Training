"""作业结算服务 V3 的行为测试。

覆盖 GPU 时长的双预算核销、幂等重放、精度归整、多尝试记录的选择、取消意图保留，
以及 outbox 写入失败时的全量回滚。
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost
from src.plugin_sdk.testing.fake_host import FakeHostGateway


pytestmark = pytest.mark.unit
NOW = datetime(2026, 7, 17, 13, 0, tzinfo=timezone.utc)


class _FailingOutboxGateway(FakeHostGateway):
    """在指定开关打开时让 JobOutboxEvent 写入失败的网关替身。"""

    fail_outbox = False

    def call_data(self, repository: str, operation: str, request: object):
        """仅拦截结算 outbox 创建操作并注入失败，其余调用透传父类实现。"""
        if self.fail_outbox and repository == "JobOutboxEvent" and operation == "create":
            raise RuntimeError("injected settlement outbox failure")
        return super().call_data(repository, operation, request)


def _host(gateway: FakeHostGateway | None = None) -> FakeHost:
    """声明结算流程涉及的全部门禁模型并返回宿主实例。"""
    return FakeHost(plugin_id="training-core", gateway=gateway).declare_model(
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
    ).declare_model(
        "TrainingJob",
        fields={
            "id": "uuid", "project_id": "uuid", "state": "str",
            "reserved_gpu_hours": "decimal", "actual_gpu_hours": "decimal", "gpu_request_json": "json",
            "entrypoint": "str", "failure_type": "str", "failure_reason": "str",
            "assigned_gpu_alloc_ids_json": "json",
            "exit_code": "int", "finished_at": "datetime", "version": "int",
            "idempotency_key": "str",
        },
        operations=("get", "create", "update"),
        readable_fields=(
            "project_id", "state", "reserved_gpu_hours", "actual_gpu_hours", "entrypoint", "gpu_request_json",
            "failure_type", "failure_reason", "exit_code", "finished_at", "version", "assigned_gpu_alloc_ids_json",
        ),
        writable_fields=(
            "project_id", "state", "reserved_gpu_hours", "actual_gpu_hours", "entrypoint", "gpu_request_json",
            "failure_type", "failure_reason", "exit_code", "finished_at", "assigned_gpu_alloc_ids_json",
        ),
        filters={}, version_field="version", idempotency_field="idempotency_key",
    ).declare_model(
        "Project",
        fields={
            "id": "uuid", "budget_source_user_id": "int", "pool_total_gpu_hours": "decimal",
            "pool_used_gpu_hours": "decimal", "pool_reserved_gpu_hours": "decimal",
            "over_committed": "bool", "version": "int", "idempotency_key": "str",
        },
        operations=("list", "create", "update"),
        readable_fields=(
            "budget_source_user_id", "pool_total_gpu_hours", "pool_used_gpu_hours",
            "pool_reserved_gpu_hours", "over_committed", "version",
        ),
        writable_fields=(
            "budget_source_user_id", "pool_total_gpu_hours", "pool_used_gpu_hours",
            "pool_reserved_gpu_hours", "over_committed",
        ),
        filters={"id": ("eq",)}, version_field="version", idempotency_field="idempotency_key",
    ).declare_model(
        "UserResourcePool",
        fields={
            "id": "uuid", "user_id": "int", "used_this_cycle": "decimal",
            "reserved_this_cycle": "decimal", "version": "int", "idempotency_key": "str",
        },
        operations=("list", "create", "update"),
        readable_fields=("user_id", "used_this_cycle", "reserved_this_cycle", "version"),
        writable_fields=("user_id", "used_this_cycle", "reserved_this_cycle"),
        filters={"user_id": ("eq",)}, version_field="version", idempotency_field="idempotency_key",
    ).declare_model(
        "GpuAllocation",
        fields={"id": "uuid", "job_id": "uuid", "idempotency_key": "str"},
        operations=("list", "create"),
        readable_fields=("job_id",), writable_fields=("job_id",),
        filters={"job_id": ("eq",)}, idempotency_field="idempotency_key",
    ).declare_model(
        "TrainingJobAttempt",
        fields={
            "id": "uuid", "job_id": "uuid", "attempt_no": "int", "state": "str",
            "failure_type": "str", "failure_reason": "str", "exit_code": "int",
            "finished_at": "datetime", "version": "int", "idempotency_key": "str",
            "assigned_gpu_alloc_ids_json": "json", "artifact_delivery_json": "json",
        },
        operations=("list", "create", "update"),
        readable_fields=(
            "job_id", "attempt_no", "state", "failure_type", "failure_reason", "exit_code",
            "finished_at", "version", "assigned_gpu_alloc_ids_json", "artifact_delivery_json",
        ),
        writable_fields=(
            "job_id", "attempt_no", "state", "failure_type", "failure_reason", "exit_code",
            "finished_at", "assigned_gpu_alloc_ids_json", "artifact_delivery_json",
        ),
        filters={"job_id": ("eq",)}, ordering=("attempt_no",),
        version_field="version", idempotency_field="idempotency_key",
    ).declare_model(
        "JobOutboxEvent",
        fields={
            "id": "uuid", "aggregate_id": "uuid", "project_id": "uuid",
            "event_type": "str", "payload_json": "json", "published": "bool",
            "version": "int", "idempotency_key": "str",
        },
        operations=("list", "create"), readable_fields=("id", "aggregate_id", "project_id", "event_type", "payload_json", "idempotency_key"),
        writable_fields=("aggregate_id", "project_id", "event_type", "payload_json", "published"),
        filters={"aggregate_id": ("eq",), "event_type": ("in",), "idempotency_key": ("eq",)},
        version_field="version", idempotency_field="idempotency_key",
    ).declare_model(
        "TrackingRun",
        fields={
            "id": "uuid", "job_id": "uuid", "status": "str",
            "ended_at": "datetime", "created_at": "datetime",
            "version": "int", "idempotency_key": "str",
        },
        operations=("list", "update"),
        readable_fields=("job_id", "status", "ended_at", "version"),
        writable_fields=("job_id", "status", "ended_at"),
        filters={"job_id": ("eq",)},
        ordering=("created_at", "id"),
        version_field="version", idempotency_field="idempotency_key",
    )


def _facts(
    host: FakeHost, *, state: str = "running", project_reserved: str = "2",
    project_total: str = "100", over_committed: bool = False, cpu: bool = False,
) -> tuple[str, str]:
    """铺设项目、用户资源池、作业与尝试记录，返回项目与作业标识。"""
    data = host.context().data
    project = data.repository("Project").create(CreateRecord({
        "budget_source_user_id": 7, "pool_total_gpu_hours": project_total,
        "pool_used_gpu_hours": "10", "pool_reserved_gpu_hours": project_reserved,
        "over_committed": over_committed,
    }), idempotency_key="project")
    data.repository("UserResourcePool").create(CreateRecord({
        "user_id": 7, "used_this_cycle": "10", "reserved_this_cycle": "2",
    }), idempotency_key="pool")
    job = data.repository("TrainingJob").create(CreateRecord({
        "project_id": str(project.key.id), "state": state, "reserved_gpu_hours": "0" if cpu else "2",
        "gpu_request_json": {"kind": "cpu", "count": 1} if cpu else {"kind": "gpu", "count": 1},
        "actual_gpu_hours": None, "entrypoint": "train.py", "failure_type": "", "assigned_gpu_alloc_ids_json": [],
        "failure_reason": "", "exit_code": None, "finished_at": None,
    }), idempotency_key="job")
    data.repository("TrainingJobAttempt").create(CreateRecord({
        "job_id": str(job.key.id), "attempt_no": 1, "state": "running",
        "failure_type": "", "failure_reason": "", "exit_code": None, "finished_at": None,
        "artifact_delivery_json": {}, "assigned_gpu_alloc_ids_json": [],
    }), idempotency_key="attempt")
    return str(project.key.id), str(job.key.id)


def _service(host: FakeHost, published: list[str]):
    """构造结算服务，并把事件发布回调收集到给定列表。"""
    from backend.services.settlement_v3 import SettlementV3Service

    return SettlementV3Service(host.context().data, published.append)


def _settle(service, job_id: str, *, actual: object = "1.5", outcome: str = "completed"):
    """以固定调度器身份与时间戳发起一次结算调用。"""
    from backend.dtos import ActorContext

    return service.settle(
        caller_plugin_id="training-scheduler",
        actor=ActorContext(user_id=7, service_caller_plugin_id="training-scheduler", _is_service=True),
        job_id=job_id, actual_gpu_hours=actual, outcome=outcome, now=NOW,
    )


def test_v3_settlement_updates_two_budgets_attempt_and_outbox_once() -> None:
    """验证结算同时核销项目池与用户池、收口最新尝试，且重放不重复发布事件。"""
    host = _host()
    _project_id, job_id = _facts(host)
    published: list[str] = []
    service = _service(host, published)

    first = _settle(service, job_id)
    replay = _settle(service, job_id, actual="99")

    assert first.actual_gpu_hours == replay.actual_gpu_hours == Decimal("1.5")
    assert first.refund_amount == Decimal("0.5")
    assert len(published) == 1
    project = host.gateway.declared_v3_models["Project"].rows[0]
    pool = host.gateway.declared_v3_models["UserResourcePool"].rows[0]
    attempt = host.gateway.declared_v3_models["TrainingJobAttempt"].rows[0]
    assert Decimal(str(project["pool_reserved_gpu_hours"])) == 0
    assert Decimal(str(project["pool_used_gpu_hours"])) == Decimal("11.5")
    assert Decimal(str(pool["reserved_this_cycle"])) == 0
    assert Decimal(str(pool["used_this_cycle"])) == Decimal("11.5")
    assert attempt["state"] == "completed" and attempt["finished_at"] == NOW


def test_v3_settlement_quantizes_runtime_fraction_to_declared_six_decimals() -> None:
    """验证运行时长分数按声明的六位小数归整后落库。"""
    host = _host()
    _project_id, job_id = _facts(host)

    result = _settle(
        _service(host, []),
        job_id,
        actual=str(Decimal(7) / Decimal(3600)),
        outcome="failed",
    )

    assert result.actual_gpu_hours == Decimal("0.001944")
    job = host.gateway.declared_v3_models["TrainingJob"].rows[0]
    assert job["actual_gpu_hours"] == Decimal("0.001944")


def test_v3_settlement_updates_only_latest_attempt_when_history_has_multiple_rows() -> None:
    """验证存在多次尝试时只收口最后一次，历史尝试保持原状态。"""
    host = _host()
    _project_id, job_id = _facts(host)
    host.context().data.repository("TrainingJobAttempt").create(CreateRecord({
        "job_id": job_id,
        "attempt_no": 2,
        "state": "running",
        "failure_type": "",
        "failure_reason": "",
        "exit_code": None,
        "finished_at": None,
    }), idempotency_key="attempt-2")

    _settle(_service(host, []), job_id, actual="0", outcome="cancelled")

    attempts = sorted(
        host.gateway.declared_v3_models["TrainingJobAttempt"].rows,
        key=lambda item: item["attempt_no"],
    )
    assert attempts[0]["state"] == "running"
    assert attempts[1]["state"] == "cancelled"
    assert attempts[1]["finished_at"] == NOW
    assert len(host.gateway.declared_v3_models["JobOutboxEvent"].rows) == 1


def test_v3_settlement_preserves_cancel_intent_and_clears_over_commit() -> None:
    """验证结算保留既有取消意图，并在超额承诺时发出清除事件。"""
    host = _host()
    project_id, job_id = _facts(
        host, state="failed", project_reserved="2", project_total="1", over_committed=True,
    )
    host.context().data.repository("JobOutboxEvent").create(CreateRecord({
        "aggregate_id": job_id, "project_id": project_id,
        "event_type": "training.job.cancel_requested", "payload_json": {"job_id": job_id},
        "published": True,
    }), idempotency_key="cancel-request")
    published: list[str] = []

    result = _settle(_service(host, published), job_id, actual="0.25", outcome="failed")

    assert result.final_state == "cancelled"
    assert result.over_commit_cleared is True
    job = host.gateway.declared_v3_models["TrainingJob"].rows[0]
    attempt = host.gateway.declared_v3_models["TrainingJobAttempt"].rows[0]
    assert job["state"] == attempt["state"] == "cancelled"
    assert host.gateway.declared_v3_models["Project"].rows[0]["over_committed"] is False
    event_types = [row["event_type"] for row in host.gateway.declared_v3_models["JobOutboxEvent"].rows]
    assert event_types == [
        "training.job.cancel_requested", "training.job.state_changed",
        "training.job.settled", "training.project.over_commit_cleared",
    ]
    assert len(published) == 3


def test_v3_settlement_rejects_wrong_caller_and_invalid_amount_without_writes() -> None:
    """验证非授权调用方与非法时长被拒绝且不产生任何写入。"""
    from backend.dtos import ActorContext
    from backend.exceptions import CrossPluginAuthzError, ValidationError

    host = _host()
    _project_id, job_id = _facts(host)
    service = _service(host, [])
    with pytest.raises(CrossPluginAuthzError):
        service.settle(
            caller_plugin_id="training-runner-docker", actor=ActorContext(user_id=7),
            job_id=job_id, actual_gpu_hours="1", outcome="completed", now=NOW,
        )
    with pytest.raises(ValidationError, match="非负数字"):
        _settle(service, job_id, actual="NaN")
    assert host.gateway.declared_v3_models["TrainingJob"].rows[0]["actual_gpu_hours"] is None


def test_v3_settlement_outbox_failure_rolls_back_every_record() -> None:
    """验证 outbox 写入失败时结算涉及的所有记录整体回滚。"""
    gateway = _FailingOutboxGateway(plugin_id="training-core")
    host = _host(gateway)
    _project_id, job_id = _facts(host)
    gateway.fail_outbox = True

    with pytest.raises(RuntimeError, match="injected settlement outbox"):
        _settle(_service(host, []), job_id)

    assert host.gateway.declared_v3_models["TrainingJob"].rows[0]["actual_gpu_hours"] is None
    assert host.gateway.declared_v3_models["Project"].rows[0]["pool_reserved_gpu_hours"] == "2"
    assert host.gateway.declared_v3_models["UserResourcePool"].rows[0]["reserved_this_cycle"] == "2"
    assert host.gateway.declared_v3_models["TrainingJobAttempt"].rows[0]["state"] == "running"
    assert host.gateway.declared_v3_models["JobOutboxEvent"].rows == []


def test_cpu_settlement_never_charges_gpu_or_changes_other_reservations():
    host = _host()
    _pid, jid = _facts(host, project_total="0", over_committed=True, cpu=True)
    project = host.gateway.declared_v3_models["Project"].rows[0]
    pool = host.gateway.declared_v3_models["UserResourcePool"].rows[0]
    before_project = dict(project)
    before_pool = dict(pool)
    published = []
    service = _service(host, published)
    settled = _settle(service, jid, actual="0.000278")
    assert settled.actual_gpu_hours == Decimal("0")
    assert settled.charge_amount == Decimal("0")
    assert settled.refund_amount == Decimal("0")
    assert not settled.over_commit_cleared
    assert project == before_project
    assert pool == before_pool
    assert _settle(service, jid, actual="99").actual_gpu_hours == Decimal("0")
    assert len(published) == 1
    job = host.gateway.declared_v3_models["TrainingJob"].rows[0]
    assert job["state"] == "completed"
    assert job["actual_gpu_hours"] == Decimal("0")


def test_existing_misbilled_cpu_settlement_replay_does_not_rewrite_history():
    host = _host()
    _pid, jid = _facts(host, cpu=True)
    job = host.gateway.declared_v3_models["TrainingJob"].rows[0]
    job["actual_gpu_hours"] = Decimal("0.000278")
    job["state"] = "completed"
    result = _settle(_service(host, []), jid, actual="0")
    assert result.actual_gpu_hours == Decimal("0.000278")
    assert job["actual_gpu_hours"] == Decimal("0.000278")


@pytest.mark.parametrize("evidence", ["reservation", "job_binding", "allocation", "attempt_binding", "reliable_exit"])
def test_cpu_settlement_rejects_conflicting_gpu_evidence(evidence):
    from backend.exceptions import ValidationError

    host = _host()
    _pid, jid = _facts(host, cpu=True)
    gateway = host.gateway.declared_v3_models
    job = gateway["TrainingJob"].rows[0]
    attempt = gateway["TrainingJobAttempt"].rows[0]
    if evidence == "reservation":
        job["reserved_gpu_hours"] = Decimal("2")
    elif evidence == "job_binding":
        job["assigned_gpu_alloc_ids_json"] = ["gpu-allocation"]
    elif evidence == "allocation":
        host.context().data.repository("GpuAllocation").create(
            CreateRecord({"job_id": jid}), idempotency_key="real-allocation",
        )
    elif evidence == "attempt_binding":
        attempt["assigned_gpu_alloc_ids_json"] = ["gpu-allocation"]
    else:
        attempt["artifact_delivery_json"] = {"reliable_exit": {"allocation_ids": [], "actual_gpu_hours": "0.03"}}
    before_project = dict(gateway["Project"].rows[0])
    before_pool = dict(gateway["UserResourcePool"].rows[0])
    with pytest.raises(ValidationError, match="GPU"):
        _settle(_service(host, []), jid, actual="0.03")
    assert gateway["TrainingJob"].rows[0]["actual_gpu_hours"] is None
    assert gateway["TrainingJob"].rows[0]["state"] == "running"
    assert gateway["Project"].rows[0] == before_project
    assert gateway["UserResourcePool"].rows[0] == before_pool
    assert gateway["JobOutboxEvent"].rows == []
