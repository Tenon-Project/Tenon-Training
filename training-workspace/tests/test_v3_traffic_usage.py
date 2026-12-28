from __future__ import annotations

from uuid import uuid4

import pytest

from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit


def _host() -> FakeHost:
    """创建测试宿主，声明流量使用所需的模型"""
    host = FakeHost(plugin_id="training-workspace")
    host.declare_model(
        "Workspace",
        fields={
            "id": "uuid", "project_id": "uuid", "owner_user_id": "int",
            "runtime_pool_id": "uuid", "deleted_at": "datetime",
        },
        operations=("list",),
        readable_fields=("id", "project_id", "owner_user_id", "runtime_pool_id", "deleted_at"),
        writable_fields=(),
        filters={"id": ("eq",), "deleted_at": ("is_null",)},
        ordering=("id",),
    )
    usage_fields = {
        "id": "uuid", "workspace_id": "uuid", "project_id": "uuid",
        "owner_user_id": "int", "pool_id": "uuid", "lease_id": "uuid",
        "fencing_epoch": "int", "placement_version": "int", "protocol": "str",
        "window_started_at": "datetime", "window_ended_at": "datetime",
        "ingress_bytes": "int", "egress_bytes": "int", "peak_connections": "int",
        "active_milliseconds": "int", "rate_limit_events": "int",
        "backpressure_milliseconds": "int", "abnormal_disconnects": "int",
        "http_429_count": "int", "http_503_count": "int",
        "websocket_close_1009_count": "int", "websocket_close_1013_count": "int",
        "aborted_uploads": "int", "estimated_cost_microunits": "int",
        "idempotency_key": "str",
    }
    return host.declare_model(
        "WorkspaceTrafficUsage",
        fields=usage_fields,
        operations=("list", "create"),
        readable_fields=tuple(usage_fields),
        writable_fields=tuple(
            field for field in usage_fields if field not in {"id", "idempotency_key"}
        ),
        filters={"idempotency_key": ("eq",)},
        ordering=("id",),
        idempotency_field="idempotency_key",
    )


def _event(workspace_id: str, nonce: str, *, ingress_bytes: int = 1024**3):
    """构建流量使用事件的测试数据"""
    return {
        "workspace_id": workspace_id,
        "lease_id": str(uuid4()),
        "fencing_epoch": 2,
        "placement_version": 3,
        "event_type": "traffic_usage",
        "nonce": nonce,
        "deadline": 1,
        "payload": {
            "protocol": "tunnel", "window_started_at_ms": 1_000,
            "window_ended_at_ms": 2_000, "ingress_bytes": ingress_bytes,
            "egress_bytes": 0, "peak_connections": 1, "rate_limit_events": 0,
            "backpressure_milliseconds": 0, "abnormal_disconnects": 0,
            "http_429_count": 0, "http_503_count": 0,
            "websocket_close_1009_count": 0, "websocket_close_1013_count": 0,
            "aborted_uploads": 0,
        },
    }


def test_v3_traffic_usage_ingest_is_transactional_and_nonce_idempotent() -> None:
    """验证 v3 流量使用摄取是事务性的且 nonce 幂等"""
    from backend.repositories import WorkspaceTrafficUsageRepository
    from backend.services.traffic_usage import WorkspaceTrafficUsageService

    host = _host()
    workspace_id = str(uuid4())
    project_id = str(uuid4())
    host.gateway.declared_v3_models["Workspace"].rows.append({
        "id": workspace_id, "project_id": project_id, "owner_user_id": 7,
        "runtime_pool_id": str(uuid4()), "deleted_at": None,
    })
    service = WorkspaceTrafficUsageService(
        WorkspaceTrafficUsageRepository(host.context().data),
        ingress_gib_cost_microunits=11,
    )
    nonce = str(uuid4())
    event = _event(workspace_id, nonce)

    first = service.ingest(event)
    replay = service.ingest(event)

    assert first == replay
    assert first["project_id"] == project_id
    assert len(host.gateway.declared_v3_models["WorkspaceTrafficUsage"].rows) == 1
    assert host.gateway.declared_v3_models["WorkspaceTrafficUsage"].rows[0][
        "estimated_cost_microunits"
    ] == 11
    assert host.gateway.declared_v3_models["WorkspaceTrafficUsage"].rows[0][
        "window_started_at"
    ] == "1970-01-01T00:00:01+00:00"
    assert host.gateway.declared_v3_models["WorkspaceTrafficUsage"].rows[0][
        "window_ended_at"
    ] == "1970-01-01T00:00:02+00:00"


def test_v3_traffic_usage_replay_rejects_changed_payload_and_rolls_back() -> None:
    """验证 v3 流量使用重放拒绝变更载荷并回滚"""
    from backend.repositories import WorkspaceTrafficUsageRepository
    from backend.services.traffic_usage import WorkspaceTrafficUsageService

    host = _host()
    workspace_id = str(uuid4())
    host.gateway.declared_v3_models["Workspace"].rows.append({
        "id": workspace_id, "project_id": str(uuid4()), "owner_user_id": 7,
        "runtime_pool_id": str(uuid4()), "deleted_at": None,
    })
    service = WorkspaceTrafficUsageService(
        WorkspaceTrafficUsageRepository(host.context().data),
    )
    nonce = str(uuid4())
    event = _event(workspace_id, nonce)
    service.ingest(event)
    changed = {**event, "payload": {**event["payload"], "ingress_bytes": 2}}

    with pytest.raises(ValueError, match="idempotency payload differs"):
        service.ingest(changed)
    assert [name for name, _args, _kwargs in host.gateway.calls][-1] == "data:_transaction:rollback"


def test_v3_traffic_usage_rejects_estimated_cost_bigint_overflow_before_write() -> None:
    """验证 v3 流量使用在写入前拒绝估算成本 bigint 溢出"""
    from backend.repositories import WorkspaceTrafficUsageRepository
    from backend.services.traffic_usage import WorkspaceTrafficUsageService

    host = _host()
    workspace_id = str(uuid4())
    host.gateway.declared_v3_models["Workspace"].rows.append({
        "id": workspace_id, "project_id": str(uuid4()), "owner_user_id": 7,
        "runtime_pool_id": str(uuid4()), "deleted_at": None,
    })
    service = WorkspaceTrafficUsageService(
        WorkspaceTrafficUsageRepository(host.context().data),
        ingress_gib_cost_microunits=1_000_000_000_000,
    )

    with pytest.raises(ValueError, match="estimated cost"):
        service.ingest(_event(workspace_id, str(uuid4()), ingress_bytes=2**63 - 1))

    assert host.gateway.declared_v3_models["WorkspaceTrafficUsage"].rows == []
