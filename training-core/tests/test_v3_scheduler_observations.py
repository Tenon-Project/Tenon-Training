"""训练调度器观测服务的 V3 行为测试。

覆盖观测入口的幂等投递、聚合标识缺失时的跳过策略，以及超大载荷的拒绝行为。
"""

from __future__ import annotations

import pytest

from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit
JOB_ID = "11111111-1111-1111-1111-111111111111"
PROJECT_ID = "22222222-2222-2222-2222-222222222222"


def _host() -> FakeHost:
    """构造声明了 JobOutboxEvent 模型的门禁宿主，供观测服务写入事件。"""
    return FakeHost(plugin_id="training-core").declare_model(
        "JobOutboxEvent",
        fields={
            "id": "uuid", "aggregate_id": "uuid", "project_id": "uuid",
            "event_type": "str", "payload_json": "json", "published": "bool",
            "version": "int", "idempotency_key": "str",
        },
        operations=("create",), readable_fields=("event_type",),
        writable_fields=("aggregate_id", "project_id", "event_type", "payload_json", "published"),
        filters={}, version_field="version", idempotency_field="idempotency_key",
    )


def test_v3_scheduler_observation_is_idempotent_and_enqueues_once() -> None:
    """验证同一载荷重复投递时返回同一事件且不重复入队作业。"""
    from backend.services.scheduler_observations_v3 import SchedulerObservationV3Service

    host = _host()
    enqueued = []
    service = SchedulerObservationV3Service(
        host.context().data, lambda job_id, reason: enqueued.append((job_id, reason)),
    )
    payload = {"job_id": JOB_ID, "project_id": PROJECT_ID, "state": "running"}

    first = service.observe("runner.exec.state_changed", payload)
    replay = service.observe("runner.exec.state_changed", payload)

    assert first["observed"] is True and first["replayed"] is False
    assert replay["event_id"] == first["event_id"] and replay["replayed"] is True
    assert enqueued == [(JOB_ID, "hook.runner.exec.state_changed")]
    assert len(host.gateway.declared_v3_models["JobOutboxEvent"].rows) == 1


@pytest.mark.parametrize("payload", ({"project_id": PROJECT_ID}, {"job_id": "not-a-uuid"}))
def test_v3_scheduler_observation_skips_untraceable_payload(payload) -> None:
    """验证缺少或非法聚合标识的载荷被跳过且不落任何事件。"""
    from backend.services.scheduler_observations_v3 import SchedulerObservationV3Service

    host = _host()
    result = SchedulerObservationV3Service(
        host.context().data, lambda _job_id, _reason: None,
    ).observe("training.scheduler.gpu.allocated", payload)
    assert result == {"observed": False, "reason": "missing_or_invalid_aggregate"}
    assert host.gateway.declared_v3_models["JobOutboxEvent"].rows == []


def test_v3_scheduler_observation_rejects_oversized_payload() -> None:
    """验证超过 64KiB 的载荷被拒绝并抛出 ValueError。"""
    from backend.services.scheduler_observations_v3 import SchedulerObservationV3Service

    with pytest.raises(ValueError, match="64KiB"):
        SchedulerObservationV3Service(
            _host().context().data, lambda _job_id, _reason: None,
        ).observe("training.scheduler.job.completed", {"job_id": JOB_ID, "content": "x" * 70000})
