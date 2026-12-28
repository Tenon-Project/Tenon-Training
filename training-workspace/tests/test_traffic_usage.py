from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest


WORKSPACE_ID = "123e4567-e89b-12d3-a456-426614174001"
PROJECT_ID = "123e4567-e89b-12d3-a456-426614174002"
LEASE_ID = "123e4567-e89b-12d3-a456-426614174006"
USAGE_ID = "123e4567-e89b-42d3-a456-426614174091"


def _non_preview_data():
    """构建非预览数据的测试夹具"""
    def repository(kind):
        assert kind == "WorkspaceEnvPreview"
        return SimpleNamespace(list=lambda query: SimpleNamespace(records=[]))

    return SimpleNamespace(repository=repository)


def traffic_event(**payload_overrides):
    """构建流量使用事件的测试数据"""
    payload = {
        "protocol": "http", "window_started_at_ms": 1_752_355_200_000,
        "window_ended_at_ms": 1_752_355_201_500, "ingress_bytes": 1024,
        "egress_bytes": 2048, "peak_connections": 2, "rate_limit_events": 1,
        "backpressure_milliseconds": 250, "abnormal_disconnects": 0,
        "http_429_count": 1, "http_503_count": 0,
        "websocket_close_1009_count": 0, "websocket_close_1013_count": 0,
        "aborted_uploads": 0,
    }
    payload.update(payload_overrides)
    return {
        "workspace_id": WORKSPACE_ID, "lease_id": LEASE_ID, "fencing_epoch": 7,
        "placement_version": 3, "event_type": "traffic_usage", "nonce": USAGE_ID,
        "deadline": 1_752_355_232_000, "payload": payload,
    }


def test_traffic_usage_payload_rejects_unknown_fields_and_unbounded_values():
    """验证流量使用载荷拒绝未知字段和无界值"""
    from backend.services.traffic_usage import parse_traffic_usage_event

    unknown = traffic_event()
    unknown["payload"]["workspace_id"] = str(uuid4())
    with pytest.raises(ValueError, match="fields"):
        parse_traffic_usage_event(unknown)
    with pytest.raises(ValueError, match="protocol"):
        parse_traffic_usage_event(traffic_event(protocol="user-defined"))
    with pytest.raises(ValueError, match="ingress"):
        parse_traffic_usage_event(traffic_event(ingress_bytes=2**63))
    with pytest.raises(ValueError, match="peak"):
        parse_traffic_usage_event(traffic_event(peak_connections=2**31))


def test_runtime_event_handler_only_enqueues_valid_traffic_usage(monkeypatch):
    """验证运行时事件处理器仅入队有效流量使用"""
    import backend

    calls = []

    class Plugin:
        ctx = SimpleNamespace(data=_non_preview_data())

        def host_enqueue_task(self, queue, task_type, payload, *, idempotency_key):
            calls.append((queue, task_type, payload, idempotency_key))

    monkeypatch.setattr(backend, "get_plugin", lambda _plugin_id: Plugin())
    event = traffic_event()

    assert backend.runtime_event_handler(event) == {"accepted": True, "usage_id": USAGE_ID}
    assert calls == [(
        "default", "training_workspace.traffic_usage", event,
        f"workspace-traffic-usage:{USAGE_ID}",
    )]


def test_runtime_event_handler_broker_admission_resolves_transient_secret_only(monkeypatch):
    """验证运行时事件处理器代理接受仅解析临时密钥"""
    import backend
    from backend.api import _helpers
    from backend.dtos import ActorContext
    from backend import repositories
    from backend.services import runtime_events

    calls = []
    actor = ActorContext(user_id=42, username="workspace-user")

    class Plugin:
        ctx = SimpleNamespace(data=_non_preview_data())

        def host_resolve_secret(self, namespace, key):
            calls.append(("resolve", namespace, key))
            return SimpleNamespace(value="company-key-only-for-broker")

        def write_audit(self, user_id, action, resource_type, content):
            calls.append(("audit", user_id, action, resource_type, json.loads(content)))

    class CapabilityService:
        def authenticate_inference(self, capability):
            assert capability == "c" * 43
            return {
                "workspace_id": WORKSPACE_ID,
                "project_id": PROJECT_ID,
                "owner_user_id": actor.user_id,
                "actor": actor,
            }

    class InferenceService:
        def admit_run(self, received_actor, **kwargs):
            assert received_actor is actor
            assert kwargs["workspace"]["id"] == WORKSPACE_ID
            return {
                "run_id": "run-1",
                "model_id": "company/gpt",
                "credential_ref": "plugin-secret://training-workspace/workspace-inference/company-key",
            }

    class RuntimeHost:
        resolve_runtime_lease = staticmethod(lambda _workspace_id: {})
        resolve_runtime_usage_lease = staticmethod(lambda *_args: {})

    class CapturingRuntimeEventService:
        def __init__(self, _repository, *, inference_broker_action, **_kwargs):
            self._broker_action = inference_broker_action

        def handle(self, event):
            return self._broker_action(event, event["payload"]["input"])

    monkeypatch.setattr(backend, "get_plugin", lambda _plugin_id: Plugin())
    monkeypatch.setattr(backend, "workspace_runtime_host", lambda _plugin: RuntimeHost())
    monkeypatch.setattr(backend, "_storage_accounting_service", lambda _plugin: object())
    monkeypatch.setattr(_helpers, "capability_service", lambda: CapabilityService())
    monkeypatch.setattr(_helpers, "inference_service", lambda: InferenceService())
    monkeypatch.setattr(repositories, "WorkspaceRuntimeEventRepository", lambda _data: object())
    monkeypatch.setattr(runtime_events, "WorkspaceRuntimeEventService", CapturingRuntimeEventService)

    result = backend.runtime_event_handler({
        "workspace_id": WORKSPACE_ID,
        "payload": {"name": "inference_broker_admit", "input": {
            "capability": "c" * 43,
            "protocol": "openai_chat",
            "model_id": "company/gpt",
            "request_sha256": "a" * 64,
            "stream": False,
        }},
    })

    assert result == {
        "run_id": "run-1",
        "model_id": "company/gpt",
        "credential": "company-key-only-for-broker",
    }
    assert calls == [
        ("resolve", "workspace-inference", "company-key"),
        ("audit", 42, "training.workspace.inference.broker_admitted", "WorkspaceInferenceRun", {
            "run_id": "run-1", "workspace_id": WORKSPACE_ID, "model_id": "company/gpt",
        }),
    ]


def test_runtime_event_handler_broker_admission_rejects_mismatched_capability_without_secret(monkeypatch):
    """验证运行时事件处理器代理接受拒绝不匹配能力且无密钥"""
    import backend
    from backend.api import _helpers
    from backend.dtos import ActorContext
    from backend import repositories
    from backend.services import runtime_events

    calls = []

    class Plugin:
        ctx = SimpleNamespace(data=_non_preview_data())

        def host_resolve_secret(self, *_args):
            calls.append("resolve")
            pytest.fail("mismatched capability must not resolve a credential")

    class CapabilityService:
        def authenticate_inference(self, _capability):
            return {
                "workspace_id": str(uuid4()), "project_id": PROJECT_ID,
                "owner_user_id": 42, "actor": ActorContext(user_id=42),
            }

    class RuntimeHost:
        resolve_runtime_lease = staticmethod(lambda _workspace_id: {})
        resolve_runtime_usage_lease = staticmethod(lambda *_args: {})

    class CapturingRuntimeEventService:
        def __init__(self, _repository, *, inference_broker_action, **_kwargs):
            self._broker_action = inference_broker_action

        def handle(self, event):
            return self._broker_action(event, event["payload"]["input"])

    monkeypatch.setattr(backend, "get_plugin", lambda _plugin_id: Plugin())
    monkeypatch.setattr(backend, "workspace_runtime_host", lambda _plugin: RuntimeHost())
    monkeypatch.setattr(backend, "_storage_accounting_service", lambda _plugin: object())
    monkeypatch.setattr(_helpers, "capability_service", lambda: CapabilityService())
    monkeypatch.setattr(repositories, "WorkspaceRuntimeEventRepository", lambda _data: object())
    monkeypatch.setattr(runtime_events, "WorkspaceRuntimeEventService", CapturingRuntimeEventService)

    with pytest.raises(ValueError, match="binding differs"):
        backend.runtime_event_handler({
            "workspace_id": WORKSPACE_ID,
            "payload": {"name": "inference_broker_admit", "input": {
                "capability": "c" * 43,
                "protocol": "openai_chat",
                "model_id": "company/gpt",
                "request_sha256": "a" * 64,
                "stream": False,
            }},
        })
    assert calls == []


def test_runtime_event_handler_broker_settlement_uses_agent_bound_workspace(monkeypatch):
    """验证运行时事件处理器代理结算使用 Agent 绑定的工作区"""
    import backend
    from backend.api import _helpers
    from backend import repositories
    from backend.services import runtime_events

    calls = []

    class Plugin:
        ctx = SimpleNamespace(data=_non_preview_data())

        @staticmethod
        def host_get_system_audit_user_id():
            return 9001

        def write_audit(self, user_id, action, resource_type, content):
            calls.append((user_id, action, resource_type, json.loads(content)))

    class InferenceService:
        def settle_runtime_broker_run(self, **kwargs):
            assert kwargs["workspace_id"] == WORKSPACE_ID
            assert kwargs["usage"] == {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3}
            return {"run_id": kwargs["run_id"], "state": "settled"}

    class RuntimeHost:
        resolve_runtime_lease = staticmethod(lambda _workspace_id: {})
        resolve_runtime_usage_lease = staticmethod(lambda *_args: {})

    class CapturingRuntimeEventService:
        def __init__(self, _repository, *, inference_broker_action, **_kwargs):
            self._broker_action = inference_broker_action

        def handle(self, event):
            return self._broker_action(event, event["payload"]["input"])

    monkeypatch.setattr(backend, "get_plugin", lambda _plugin_id: Plugin())
    monkeypatch.setattr(backend, "workspace_runtime_host", lambda _plugin: RuntimeHost())
    monkeypatch.setattr(backend, "_storage_accounting_service", lambda _plugin: object())
    monkeypatch.setattr(_helpers, "inference_service", lambda: InferenceService())
    monkeypatch.setattr(repositories, "WorkspaceRuntimeEventRepository", lambda _data: object())
    monkeypatch.setattr(runtime_events, "WorkspaceRuntimeEventService", CapturingRuntimeEventService)

    run_id = str(uuid4())
    assert backend.runtime_event_handler({
        "workspace_id": WORKSPACE_ID,
        "payload": {"name": "inference_broker_settle", "input": {
            "run_id": run_id,
            "usage": {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
            "outcome": "completed",
        }},
    }) == {"run_id": run_id, "state": "settled"}
    assert calls == [(9001, "training.workspace.inference.broker_settled", "WorkspaceInferenceRun", {
        "run_id": run_id, "workspace_id": WORKSPACE_ID, "outcome": "completed",
    })]


def test_runtime_event_handler_broker_settlement_rejects_extra_capability(monkeypatch):
    """验证运行时事件处理器代理结算拒绝额外能力"""
    import backend
    from backend.api import _helpers
    from backend import repositories
    from backend.services import runtime_events

    class Plugin:
        ctx = SimpleNamespace(data=_non_preview_data())

    class RuntimeHost:
        resolve_runtime_lease = staticmethod(lambda _workspace_id: {})
        resolve_runtime_usage_lease = staticmethod(lambda *_args: {})

    class CapturingRuntimeEventService:
        def __init__(self, _repository, *, inference_broker_action, **_kwargs):
            self._broker_action = inference_broker_action

        def handle(self, event):
            return self._broker_action(event, event["payload"]["input"])

    monkeypatch.setattr(backend, "get_plugin", lambda _plugin_id: Plugin())
    monkeypatch.setattr(backend, "workspace_runtime_host", lambda _plugin: RuntimeHost())
    monkeypatch.setattr(backend, "_storage_accounting_service", lambda _plugin: object())
    monkeypatch.setattr(_helpers, "inference_service", lambda: pytest.fail("invalid payload reached inference service"))
    monkeypatch.setattr(repositories, "WorkspaceRuntimeEventRepository", lambda _data: object())
    monkeypatch.setattr(runtime_events, "WorkspaceRuntimeEventService", CapturingRuntimeEventService)

    with pytest.raises(ValueError, match="payload is invalid"):
        backend.runtime_event_handler({
            "workspace_id": WORKSPACE_ID,
            "payload": {"name": "inference_broker_settle", "input": {
                "capability": "c" * 43,
                "run_id": str(uuid4()),
                "usage": {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
                "outcome": "completed",
            }},
        })


def _traffic_host():
    """构建流量测试的宿主夹具"""
    from test_v3_traffic_usage import _host

    host = _host()
    host.declare_cache_namespace(
        "traffic_alerts", operations=("get", "add", "delete"),
        key_fields=(("workspace_id", "str"), ("slot", "str")),
        default_ttl_seconds=600, max_ttl_seconds=600, max_value_bytes=256,
        recovery="recompute_from_traffic_events",
    )
    host.gateway.declared_v3_models["Workspace"].rows.append({
        "id": WORKSPACE_ID, "project_id": PROJECT_ID, "owner_user_id": 42,
        "runtime_pool_id": str(uuid4()), "deleted_at": None,
    })
    return host


def test_traffic_worker_records_anomaly_audit_and_owner_notification(monkeypatch):
    """验证流量 Worker 记录异常审计和所有者通知"""
    import backend
    from backend.services import traffic_usage
    from time import time

    calls = []

    class Plugin:
        ctx = _traffic_host().context()

        def get_setting(self, key, default=None):
            return {
                "traffic_ingress_gib_cost_microunits": 1000,
                "traffic_egress_gib_cost_microunits": 2000,
            }.get(key, default)

        def host_get_system_audit_user_id(self):
            return 9001

        def write_audit(self, user, action, module, content):
            calls.append(("audit", user, action, module, json.loads(content)))

        def host_send_notification(self, user_ids, title, content, level):
            calls.append(("notification", user_ids, title, content, level))

    class Service:
        def __init__(self, repository, **kwargs):
            calls.append(("service", repository, kwargs))

        def ingest(self, payload):
            calls.append(("ingest", payload))
            return {
                "accepted": True, "usage_id": USAGE_ID, "workspace_id": WORKSPACE_ID,
                "project_id": PROJECT_ID, "owner_user_id": 42, "alert": True,
            }

    monkeypatch.setattr(backend, "get_plugin", lambda _plugin_id: Plugin())
    monkeypatch.setattr(traffic_usage, "WorkspaceTrafficUsageService", Service)

    now = int(time() * 1000)
    result = backend.traffic_usage_worker_handler(traffic_event(window_started_at_ms=now-1000, window_ended_at_ms=now))

    from backend.repositories import WorkspaceTrafficUsageRepository

    assert result["accepted"] is True
    assert type(calls[0][1]) is WorkspaceTrafficUsageRepository
    assert calls[0][2] == {
        "ingress_gib_cost_microunits": 1000,
        "egress_gib_cost_microunits": 2000,
    }
    assert calls[2][0:4] == (
        "audit", 9001, "training.workspace.traffic_limited", "TrainingWorkspace",
    )
    assert calls[3][0] == "notification"
    assert calls[3][1] == [42]
    assert calls[3][2] == "工作区访问触发限流"


def test_traffic_worker_groups_disconnects_and_limits_separately(monkeypatch):
    """验证流量 Worker 分别分组断开连接和限流"""
    import backend
    from time import time

    host = _traffic_host()
    sent = []
    plugin = SimpleNamespace(
        ctx=host.context(), get_setting=lambda _, default: default,
        host_get_system_audit_user_id=lambda: 1, write_audit=lambda *_: None,
        host_send_notification=lambda *args: sent.append(args),
    )
    monkeypatch.setattr(backend, "get_plugin", lambda _: plugin)
    now = int(time() * 1000)

    def report(offset, limited=False, lease=LEASE_ID):
        end = now + offset * 1000
        event = traffic_event(window_started_at_ms=end-1000, window_ended_at_ms=end,
                              rate_limit_events=int(limited), http_429_count=int(limited),
                              abnormal_disconnects=int(not limited), http_503_count=int(not limited))
        event.update(nonce=str(uuid4()), lease_id=lease)
        return backend.traffic_usage_worker_handler(event)["alert"]

    assert not report(-180)
    assert not report(-120)
    assert not report(-120)
    assert not report(-60)
    assert not report(0, lease=str(uuid4()))
    assert not sent
    assert report(0)
    assert not report(0)
    assert report(0, True)
    assert not report(0, True)
    assert [item[1] for item in sent] == ["工作区连接持续异常", "工作区访问触发限流"]
    host.gateway.fixed_time += 601
    assert not report(-601, True)
    assert report(0, True)
