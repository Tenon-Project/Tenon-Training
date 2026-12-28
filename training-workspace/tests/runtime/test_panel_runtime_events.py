"""校验面板运行时事件端点的签名鉴权、重放防护、绑定新鲜度与宿主归属约束。

覆盖活动事件只派发给归属插件、错误签名与重放与过期绑定分别被拒、流量用量
只接受释放后的近期尾包、卷用量必须绑定宿主且接受获取中与释放尾包，以及
插件 SDK 只能解析自己归属且在尾窗内的用量租约。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.core.cache.backends.locmem import LocMemCache

from runtime_control.support import (
    FakeGateway,
    create_runtime_inventory,
)
from .test_agent_runtime import runtime_spec_payload


SECRET = b"panel-runtime-event-secret-value-000000000000000"
PATH = "/_internal/runtime/events"


def _headers(body: bytes, *, nonce: str, timestamp: int | None = None):
    """按规范化串生成事件端点要求的 HMAC 签名请求头。

    Args:
        body: 待签名的请求体字节。
        nonce: 请求 nonce，参与规范化串与重放去重。
        timestamp: 签发时间戳（秒）；缺省取当前时间。

    Returns:
        含时间戳、nonce 与签名三个 HTTP 头的字典。
    """
    issued_at = int(time.time()) if timestamp is None else timestamp
    digest = hashlib.sha256(body).hexdigest()
    canonical = f"v1\nPOST\n{PATH}\n{issued_at}\n{nonce}\n{digest}".encode()
    return {
        "HTTP_X_SM_CONTROL_TIMESTAMP": str(issued_at),
        "HTTP_X_SM_CONTROL_NONCE": nonce,
        "HTTP_X_SM_CONTROL_SIGNATURE": hmac.new(
            SECRET, canonical, hashlib.sha256
        ).hexdigest(),
    }


def _event(
    binding,
    *,
    fencing_epoch=None,
    event_type="activity",
    traffic_ended_at_ms=None,
):
    """构造一条与给定绑定对齐的运行时事件；流量用量类型附带协议与窗口字段。"""
    event = {
        "resource_id": binding.resource_id,
        "lease_id": binding.lease_id,
        "fencing_epoch": fencing_epoch or binding.fencing_epoch,
        "placement_version": binding.placement_version,
        "event_type": event_type,
        "nonce": str(uuid.uuid4()),
        "deadline": int(time.time() * 1000) + 10_000,
        "payload": {"kind": "focus"},
    }
    if event_type == "traffic_usage":
        now_ms = (
            int(time.time() * 1000)
            if traffic_ended_at_ms is None
            else traffic_ended_at_ms
        )
        event["payload"] = {
            "protocol": "websocket",
            "window_started_at_ms": now_ms - 1_000,
            "window_ended_at_ms": now_ms,
        }
    return event


def _volume_event(binding, lease, *, generation=1, measured_at=None):
    """构造一条卷用量事件，附带宿主标识与代次、测量时间等负载字段。"""
    now = int(time.time()) if measured_at is None else measured_at
    return {
        "resource_id": binding.resource_id,
        "lease_id": binding.lease_id,
        "fencing_epoch": binding.fencing_epoch,
        "placement_version": binding.placement_version,
        "event_type": "volume_usage",
        "nonce": str(uuid.uuid4()),
        "deadline": int(time.time() * 1000) + 10_000,
        "payload": {
            "logical_bytes_used": 1024,
            "physical_bytes_used": 4096,
            "inodes_used": 8,
            "generation": generation,
            "measured_at": now,
        },
        "host_id": str(lease.host_id),
        "host_instance_id": str(lease.host.host_instance_id),
    }


@pytest.mark.django_db(transaction=True)
def test_panel_runtime_event_endpoint_authenticates_and_dispatches_only_to_owner(
    client, settings, tmp_path, monkeypatch
):
    """验证签名合法的事件返回成功包裹结构，且只派发给绑定归属插件的处理器。"""
    from src.apps.core.runtime_control.control_plane import RuntimeControlService
    from src.apps.core.runtime_control.events import default_runtime_event_registry

    secret_file = tmp_path / "control-hmac"
    secret_file.write_bytes(SECRET)
    settings.RUNTIME_CONTROL_SECRET_FILE = str(secret_file)
    monkeypatch.setattr(
        "src.apps.core.runtime_control.views.RUNTIME_CONTROL_SECRET_FILE",
        str(secret_file),
    )
    monkeypatch.setattr(
        "src.apps.core.runtime_control.views.load_control_secret",
        lambda _path: SECRET,
    )
    monkeypatch.setattr(
        "src.apps.core.runtime_control.views.cache",
        LocMemCache(f"runtime-event-{uuid.uuid4()}", {}),
    )
    pool, _host = create_runtime_inventory()
    binding = RuntimeControlService(gateway_client=FakeGateway()).start(
        owner_plugin_id="owner-plugin",
        pool_id=str(pool.id),
        request_id=str(uuid.uuid4()),
        idempotency_key="runtime-event-owner-start-0001",
        spec_value=runtime_spec_payload(),
        resolve_secret=lambda ref: pytest.fail(f"unexpected secret {ref}"),
    )
    received = []

    def handler(event):
        received.append(event)
        return {"accepted": True}

    registry = default_runtime_event_registry
    registry.register("owner-plugin", handler)
    try:
        event = _event(binding)
        body = json.dumps(event, separators=(",", ":"), sort_keys=True).encode()
        response = client.post(
            PATH,
            data=body,
            content_type="application/json",
            **_headers(body, nonce=f"panel-event-owner-{uuid.uuid4()}"),
        )
    finally:
        registry.unregister("owner-plugin", expected_handler=handler)

    assert response.status_code == 200, response.json()
    assert response.json() == {"ok": True, "data": {"accepted": True}}
    assert len(received) == 1
    assert received[0].owner_plugin_id == "owner-plugin"
    assert received[0].resource_id == binding.resource_id
    assert received[0].to_dict() == event


@pytest.mark.django_db(transaction=True)
def test_panel_runtime_event_endpoint_rejects_bad_signature_replay_and_stale_binding(
    client, settings, tmp_path, monkeypatch
):
    """验证错误签名返回 403、nonce 重放与过期 fencing epoch 返回 409，且处理器只被调用一次。"""
    from src.apps.core.runtime_control.control_plane import RuntimeControlService
    from src.apps.core.runtime_control.events import default_runtime_event_registry

    secret_file = tmp_path / "control-hmac"
    secret_file.write_bytes(SECRET)
    settings.RUNTIME_CONTROL_SECRET_FILE = str(secret_file)
    monkeypatch.setattr(
        "src.apps.core.runtime_control.views.RUNTIME_CONTROL_SECRET_FILE",
        str(secret_file),
    )
    monkeypatch.setattr(
        "src.apps.core.runtime_control.views.load_control_secret",
        lambda _path: SECRET,
    )
    monkeypatch.setattr(
        "src.apps.core.runtime_control.views.cache",
        LocMemCache(f"runtime-event-{uuid.uuid4()}", {}),
    )
    pool, _host = create_runtime_inventory()
    binding = RuntimeControlService(gateway_client=FakeGateway()).start(
        owner_plugin_id="owner-plugin",
        pool_id=str(pool.id),
        request_id=str(uuid.uuid4()),
        idempotency_key="runtime-event-replay-start-0001",
        spec_value=runtime_spec_payload(),
        resolve_secret=lambda ref: pytest.fail(f"unexpected secret {ref}"),
    )
    calls = []

    def handler(event):
        calls.append(event)
        return {"accepted": True}

    registry = default_runtime_event_registry
    registry.register("owner-plugin", handler)
    try:
        event = _event(binding)
        body = json.dumps(event, separators=(",", ":"), sort_keys=True).encode()
        bad = client.post(
            PATH,
            data=body,
            content_type="application/json",
            HTTP_X_SM_CONTROL_TIMESTAMP=str(int(time.time())),
            HTTP_X_SM_CONTROL_NONCE="panel-event-request-nonce-bad-0001",
            HTTP_X_SM_CONTROL_SIGNATURE="0" * 64,
        )
        headers = _headers(body, nonce=f"panel-event-replay-{uuid.uuid4()}")
        accepted = client.post(
            PATH, data=body, content_type="application/json", **headers
        )
        replay = client.post(
            PATH, data=body, content_type="application/json", **headers
        )

        stale_event = _event(binding, fencing_epoch=binding.fencing_epoch + 1)
        stale_body = json.dumps(
            stale_event, separators=(",", ":"), sort_keys=True
        ).encode()
        stale = client.post(
            PATH,
            data=stale_body,
            content_type="application/json",
                **_headers(stale_body, nonce=f"panel-event-stale-{uuid.uuid4()}"),
        )
    finally:
        registry.unregister("owner-plugin", expected_handler=handler)

    assert bad.status_code == 403
    assert bad.json() == {"ok": False, "error_code": "authentication_failed"}
    assert accepted.status_code == 200
    assert replay.status_code == 409
    assert replay.json() == {"ok": False, "error_code": "request_replayed"}
    assert stale.status_code == 409
    assert stale.json() == {"ok": False, "error_code": "binding_stale"}
    assert len(calls) == 1


@pytest.mark.django_db(transaction=True)
def test_panel_runtime_event_accepts_recent_released_traffic_tail_only(
    client,
    settings,
    tmp_path,
    monkeypatch,
):
    """验证租约释放后窗口内的流量尾包被接受，而 epoch 不符或超出尾窗的被拒绝。"""
    from django.utils import timezone

    from src.apps.core.runtime_control.control_plane import RuntimeControlService
    from src.apps.core.runtime_control.events import default_runtime_event_registry
    from src.apps.core.runtime_control.models import (
        RuntimeLeaseState,
        RuntimeLease,
    )

    secret_file = tmp_path / "control-hmac"
    secret_file.write_bytes(SECRET)
    settings.RUNTIME_CONTROL_SECRET_FILE = str(secret_file)
    monkeypatch.setattr(
        "src.apps.core.runtime_control.views.RUNTIME_CONTROL_SECRET_FILE",
        str(secret_file),
    )
    monkeypatch.setattr(
        "src.apps.core.runtime_control.views.load_control_secret",
        lambda _path: SECRET,
    )
    monkeypatch.setattr(
        "src.apps.core.runtime_control.views.cache",
        LocMemCache(f"runtime-event-{uuid.uuid4()}", {}),
    )
    pool, _host = create_runtime_inventory()
    binding = RuntimeControlService(gateway_client=FakeGateway()).start(
        owner_plugin_id="owner-plugin",
        pool_id=str(pool.id),
        request_id=str(uuid.uuid4()),
        idempotency_key="runtime-event-traffic-tail-start-0001",
        spec_value=runtime_spec_payload(),
        resolve_secret=lambda ref: pytest.fail(f"unexpected secret {ref}"),
    )
    lease = RuntimeLease.objects.get(pk=binding.lease_id)
    lease.state = RuntimeLeaseState.RELEASED
    lease.released_at = timezone.now()
    lease.save(update_fields=["state", "released_at", "updated_at"])
    released_at_ms = int(lease.released_at.timestamp() * 1000)
    calls = []

    def handler(event):
        calls.append(event)
        return {"accepted": True, "usage_id": event.nonce}

    registry = default_runtime_event_registry
    registry.register("owner-plugin", handler)
    try:
        event = _event(
            binding,
            event_type="traffic_usage",
            traffic_ended_at_ms=released_at_ms,
        )
        body = json.dumps(event, separators=(",", ":"), sort_keys=True).encode()
        accepted = client.post(
            PATH,
            data=body,
            content_type="application/json",
            **_headers(body, nonce=f"panel-event-traffic-{uuid.uuid4()}"),
        )

        stale_epoch_event = _event(
            binding,
            fencing_epoch=binding.fencing_epoch + 1,
            event_type="traffic_usage",
            traffic_ended_at_ms=released_at_ms,
        )
        stale_epoch_body = json.dumps(
            stale_epoch_event, separators=(",", ":"), sort_keys=True
        ).encode()
        stale_epoch = client.post(
            PATH,
            data=stale_epoch_body,
            content_type="application/json",
            **_headers(
                stale_epoch_body,
                nonce=f"panel-event-traffic-epoch-{uuid.uuid4()}",
            ),
        )

        lease.released_at = timezone.now() - timedelta(hours=25)
        lease.save(update_fields=["released_at", "updated_at"])
        expired_event = _event(
            binding,
            event_type="traffic_usage",
            traffic_ended_at_ms=int(lease.released_at.timestamp() * 1000),
        )
        expired_body = json.dumps(
            expired_event, separators=(",", ":"), sort_keys=True
        ).encode()
        expired = client.post(
            PATH,
            data=expired_body,
            content_type="application/json",
            **_headers(
                expired_body,
                nonce=f"panel-event-traffic-old-{uuid.uuid4()}",
            ),
        )
    finally:
        registry.unregister("owner-plugin", expected_handler=handler)

    assert accepted.status_code == 200
    assert accepted.json()["data"]["usage_id"] == event["nonce"]
    assert stale_epoch.status_code == 409
    assert stale_epoch.json() == {"ok": False, "error_code": "binding_stale"}
    assert expired.status_code == 409
    assert expired.json() == {"ok": False, "error_code": "binding_stale"}
    assert len(calls) == 1
    assert calls[0].event_type == "traffic_usage"


@pytest.mark.django_db(transaction=True)
def test_panel_volume_usage_is_host_bound_and_accepts_acquiring_and_released_tail(
    client,
    settings,
    tmp_path,
    monkeypatch,
):
    """验证卷用量必须携带匹配的宿主标识，接受获取中与释放尾包，缺少宿主字段判为负载非法。"""
    from django.utils import timezone

    from src.apps.core.runtime_control.control_plane import RuntimeControlService
    from src.apps.core.runtime_control.events import default_runtime_event_registry
    from src.apps.core.runtime_control.models import (
        RuntimeLeaseState,
        RuntimeLease,
    )

    secret_file = tmp_path / "control-hmac"
    secret_file.write_bytes(SECRET)
    settings.RUNTIME_CONTROL_SECRET_FILE = str(secret_file)
    monkeypatch.setattr(
        "src.apps.core.runtime_control.views.RUNTIME_CONTROL_SECRET_FILE",
        str(secret_file),
    )
    monkeypatch.setattr(
        "src.apps.core.runtime_control.views.load_control_secret",
        lambda _path: SECRET,
    )
    monkeypatch.setattr(
        "src.apps.core.runtime_control.views.cache",
        LocMemCache(f"runtime-event-{uuid.uuid4()}", {}),
    )
    pool, _host = create_runtime_inventory()
    binding = RuntimeControlService(gateway_client=FakeGateway()).start(
        owner_plugin_id="owner-plugin",
        pool_id=str(pool.id),
        request_id=str(uuid.uuid4()),
        idempotency_key="runtime-event-volume-tail-start-0001",
        spec_value=runtime_spec_payload(),
        resolve_secret=lambda ref: pytest.fail(f"unexpected secret {ref}"),
    )
    lease = RuntimeLease.objects.select_related("host").get(
        pk=binding.lease_id
    )
    lease.state = RuntimeLeaseState.ACQUIRING
    lease.save(update_fields=["state", "updated_at"])
    calls = []

    def handler(event):
        calls.append(event)
        return {"accepted": True}

    def post(event, label):
        """序列化事件并带签名头投递到事件端点，nonce 按标签区分以避免重放干扰。"""
        body = json.dumps(event, separators=(",", ":"), sort_keys=True).encode()
        return client.post(
            PATH,
            data=body,
            content_type="application/json",
            **_headers(body, nonce=f"panel-event-volume-{label}-{uuid.uuid4()}"),
        )

    registry = default_runtime_event_registry
    registry.register("owner-plugin", handler)
    try:
        acquiring_event = _volume_event(binding, lease, generation=1)
        acquiring = post(acquiring_event, "acquiring")

        lease.state = RuntimeLeaseState.RELEASED
        lease.released_at = timezone.now()
        lease.save(update_fields=["state", "released_at", "updated_at"])
        released_event = _volume_event(binding, lease, generation=2)
        released = post(released_event, "released")

        forged_event = {
            **_volume_event(binding, lease, generation=3),
            "host_instance_id": str(uuid.uuid4()),
        }
        forged = post(forged_event, "forged")
        missing_host_event = _volume_event(binding, lease, generation=3)
        missing_host_event.pop("host_id")
        missing_host = post(missing_host_event, "missing-host")

        lease.released_at = timezone.now() - timedelta(hours=25)
        lease.save(update_fields=["released_at", "updated_at"])
        expired_event = _volume_event(
            binding,
            lease,
            generation=4,
            measured_at=int(lease.released_at.timestamp()),
        )
        expired = post(expired_event, "expired")
    finally:
        registry.unregister("owner-plugin", expected_handler=handler)

    assert acquiring.status_code == 200, acquiring.json()
    assert released.status_code == 200, released.json()
    assert forged.status_code == 409
    assert forged.json() == {"ok": False, "error_code": "binding_stale"}
    assert missing_host.status_code == 400
    assert missing_host.json() == {"ok": False, "error_code": "payload_invalid"}
    assert expired.status_code == 409
    assert expired.json() == {"ok": False, "error_code": "binding_stale"}
    assert len(calls) == 2
    assert calls[0].event_type == "volume_usage"
    assert "host_id" not in calls[0].to_dict()


@pytest.mark.django_db(transaction=True)
def test_plugin_sdk_resolves_only_owned_usage_lease_within_tail_window():
    """验证插件 SDK 只能解析自身归属且在尾窗内的用量租约，越权与超窗均降级为不可用。"""
    from django.utils import timezone

    from src.apps.core.runtime_control.control_plane import RuntimeControlService
    from src.apps.core.runtime_control.models import (
        RuntimeLeaseState,
        RuntimeLease,
    )
    from src.apps.plugin.core.sdk_adapter import PluginCapabilityGateway

    pool, _host = create_runtime_inventory()
    binding = RuntimeControlService(gateway_client=FakeGateway()).start(
        owner_plugin_id="owner-plugin",
        pool_id=str(pool.id),
        request_id=str(uuid.uuid4()),
        idempotency_key="runtime-usage-lease-resolver-start-0001",
        spec_value=runtime_spec_payload(),
        resolve_secret=lambda ref: pytest.fail(f"unexpected secret {ref}"),
    )
    lease = RuntimeLease.objects.get(pk=binding.lease_id)
    lease.state = RuntimeLeaseState.RELEASED
    lease.released_at = timezone.now()
    lease.save(update_fields=["state", "released_at", "updated_at"])

    def gateway(plugin_id: str) -> PluginCapabilityGateway:
        """构造仅持有租约读权限的插件能力网关，用于模拟不同插件身份。"""
        plugin = SimpleNamespace(
            plugin_id=plugin_id,
            context=SimpleNamespace(
                capability_set=None,
                permissions={"runtime.lease.read"},
            ),
        )
        return PluginCapabilityGateway(plugin, {"api_version": 2})

    result = gateway("owner-plugin")._runtime_usage_lease_resolve(
        binding.resource_id,
        binding.lease_id,
    )
    assert result["resource_id"] == binding.resource_id
    assert result["lease_id"] == binding.lease_id
    assert result["fencing_epoch"] == binding.fencing_epoch
    assert result["placement_version"] == binding.placement_version
    assert result["state"] == RuntimeLeaseState.RELEASED
    assert result["terminal_at"] == lease.released_at.isoformat()

    cross_plugin = gateway(
        "other-plugin"
    )._runtime_usage_lease_resolve(
        binding.resource_id,
        binding.lease_id,
    )
    assert cross_plugin["lease_id"] is None
    assert cross_plugin["state"] == "unavailable"

    lease.released_at = timezone.now() - timedelta(hours=25)
    lease.save(update_fields=["released_at", "updated_at"])
    expired = gateway("owner-plugin")._runtime_usage_lease_resolve(
        binding.resource_id,
        binding.lease_id,
    )
    assert expired["lease_id"] is None
    assert expired["state"] == "unavailable"
