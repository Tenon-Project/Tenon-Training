"""网关指标测试：标签有界性、身份字段隔离、启动观测解析与用量去重。"""
from __future__ import annotations

import copy
import uuid

import pytest


HOST_ID = "123e4567-e89b-12d3-a456-426614174031"


def test_gateway_metrics_expose_only_bounded_infrastructure_labels():
    """验证渲染出的指标只带基础设施标签，不含工作区/用户/仓库身份。"""
    from workspace_runtime_gateway.metrics import GatewayMetrics

    metrics = GatewayMetrics()
    metrics.connection_started(host_id=HOST_ID, protocol="websocket")
    metrics.bytes_transferred(
        host_id=HOST_ID,
        protocol="websocket",
        direction="ingress",
        size=1024,
    )
    metrics.pending_changed(
        host_id=HOST_ID,
        protocol="websocket",
        pending_bytes_delta=512,
        queue_depth_delta=1,
    )
    metrics.observe_backpressure(
        host_id=HOST_ID,
        protocol="websocket",
        seconds=0.25,
    )
    metrics.pending_changed(
        host_id=HOST_ID,
        protocol="websocket",
        pending_bytes_delta=-512,
        queue_depth_delta=-1,
    )
    metrics.websocket_closed(
        host_id=HOST_ID,
        close_code="1013",
        result="limited",
    )
    for phase in (
        "placement",
        "lease",
        "volume_mount",
        "volume_scan",
        "container",
        "extension",
        "route",
        "ready",
    ):
        metrics.observe_startup_phase(
            host_id=HOST_ID,
            phase=phase,
            mode="new_cached",
            result="success",
            error_type="none",
            seconds=0.25,
        )
    metrics.startup_finished(
        host_id=HOST_ID,
        mode="new_cached",
        result="success",
        error_type="none",
    )
    metrics.startup_rollback(
        host_id=HOST_ID,
        scope="route",
        result="success",
        error_type="none",
    )
    metrics.cache_observed(host_id=HOST_ID, cache_kind="image", result="hit")
    metrics.volume_usage_observed(
        host_id=HOST_ID,
        workspace_id="123e4567-e89b-12d3-a456-426614174032",
        generation=1,
        logical_bytes=1024,
        physical_bytes=4096,
        inodes=8,
        measured_at=1_752_355_200,
    )
    metrics.tunnel_disconnected(
        host_id=HOST_ID,
        result="closed",
        error_type="disconnected",
    )
    metrics.connection_finished(
        host_id=HOST_ID,
        protocol="websocket",
        result="closed",
        error_type="none",
        duration_seconds=1.5,
    )
    rendered = metrics.render()

    assert 'protocol="websocket"' in rendered
    assert f'host="{HOST_ID}"' in rendered
    assert 'direction="ingress"' in rendered
    assert 'close_code="1013"' in rendered
    assert "workspace_id" not in rendered
    assert "user_id" not in rendered
    assert "repository_id" not in rendered
    assert "workspace_gateway_active_connections" in rendered
    assert "workspace_gateway_connection_duration_seconds_bucket" in rendered
    assert "workspace_gateway_pending_bytes" in rendered
    assert "workspace_gateway_queue_depth" in rendered
    assert "workspace_gateway_backpressure_seconds_total" in rendered
    assert "workspace_runtime_startup_phase_duration_seconds" in rendered
    assert "workspace_runtime_startups_total" in rendered
    assert "workspace_runtime_startup_rollbacks_total" in rendered
    assert "workspace_runtime_cache_requests_total" in rendered
    assert "workspace_runtime_volume_scans_total" in rendered
    assert "workspace_gateway_tunnel_disconnects_total" in rendered
    assert 'mode="new_cached"' in rendered
    assert 'le="10.0"' in rendered
    assert 'le="15.0"' in rendered


def test_gateway_metrics_reject_unbounded_or_unknown_label_values():
    """验证宿主、协议、错误类型、启动阶段与缓存类型等未知或越界标签值被拒绝。"""
    from workspace_runtime_gateway.metrics import GatewayMetrics

    metrics = GatewayMetrics()
    with pytest.raises(ValueError, match="host"):
        metrics.connection_started(host_id="workspace-user-controlled", protocol="http")
    with pytest.raises(ValueError, match="protocol"):
        metrics.connection_started(host_id=HOST_ID, protocol="user-protocol")
    with pytest.raises(ValueError, match="error type"):
        metrics.connection_rejected(
            host_id=HOST_ID,
            protocol="http",
            error_type=str(uuid.uuid4()),
        )
    with pytest.raises(ValueError, match="underflow"):
        metrics.pending_changed(
            host_id=HOST_ID,
            protocol="http",
            pending_bytes_delta=-1,
            queue_depth_delta=0,
        )
    with pytest.raises(ValueError, match="startup phase"):
        metrics.observe_startup_phase(
            host_id=HOST_ID,
            phase=str(uuid.uuid4()),
            mode="new_cached",
            result="success",
            error_type="none",
            seconds=1.0,
        )
    with pytest.raises(ValueError, match="cache kind"):
        metrics.cache_observed(
            host_id=HOST_ID,
            cache_kind="workspace-controlled-cache",
            result="hit",
        )


def test_agent_start_observability_parser_rejects_identity_and_unknown_labels():
    """验证启动观测按阶段与缓存推导启动模式，并拒绝身份字段与未知观测值。"""
    from workspace_runtime_gateway.metrics import GatewayMetrics
    from workspace_runtime_gateway.upstreams import (
        GatewayHostTunnelConnection,
        TunnelProtocolError,
    )

    connection = object.__new__(GatewayHostTunnelConnection)
    connection.host_id = HOST_ID
    connection._metrics = GatewayMetrics()
    mode = connection._observe_runtime_start(
        {
            "startup_phases": [
                {"phase": "volume_mount", "duration_seconds": 0.25},
                {"phase": "volume_scan", "duration_seconds": 0.1},
                {"phase": "container", "duration_seconds": 1.25},
                {"phase": "extension", "duration_seconds": 0.5},
            ],
            "cache": [
                {"cache_kind": "image", "result": "hit"},
                {"cache_kind": "volume", "result": "miss"},
            ],
            "failure": None,
            "rollback": None,
        },
        reused=False,
    )
    assert mode == "new_cached"
    rendered = connection._metrics.render()
    assert 'phase="container"' in rendered
    assert 'cache="image",result="hit"' in rendered
    assert "workspace_id" not in rendered
    assert connection._observe_runtime_start(
        {
            "startup_phases": [
                {"phase": "volume_mount", "duration_seconds": 0.25},
                {"phase": "volume_scan", "duration_seconds": 0.1},
                {"phase": "container", "duration_seconds": 1.25},
                {"phase": "extension", "duration_seconds": 0.5},
            ],
            "cache": [
                {"cache_kind": "image", "result": "hit"},
                {"cache_kind": "volume", "result": "hit"},
            ],
            "failure": None,
            "rollback": None,
        },
        reused=False,
    ) == "hot_restore"
    assert connection._observe_runtime_start(
        {
            "startup_phases": [
                {"phase": "container", "duration_seconds": 0.25},
                {"phase": "volume_scan", "duration_seconds": 0.1},
                {"phase": "extension", "duration_seconds": 0.5},
            ],
            "cache": [{"cache_kind": "volume", "result": "hit"}],
            "failure": None,
            "rollback": None,
        },
        reused=True,
    ) == "idempotent"

    restore_uncached = {
        "startup_phases": [
            {"phase": "volume_mount", "duration_seconds": 0.25},
            {"phase": "volume_scan", "duration_seconds": 0.1},
            {"phase": "container", "duration_seconds": 1.25},
            {"phase": "extension", "duration_seconds": 0.5},
        ],
        "cache": [
            {"cache_kind": "image", "result": "miss"},
            {"cache_kind": "volume", "result": "hit"},
        ],
        "failure": None,
        "rollback": None,
    }
    assert connection._observe_runtime_start(
        restore_uncached,
        reused=False,
    ) == "restore_uncached"

    with pytest.raises(TunnelProtocolError, match="incomplete"):
        connection._observe_runtime_start(
            {
                "startup_phases": [],
                "cache": [],
                "failure": None,
                "rollback": None,
            },
            reused=False,
        )

    unknown_cache = copy.deepcopy(restore_uncached)
    unknown_cache["cache"][0]["result"] = "unknown"
    with pytest.raises(TunnelProtocolError, match="cache observation"):
        connection._observe_runtime_start(unknown_cache, reused=False)

    with pytest.raises(TunnelProtocolError, match="startup observation"):
        connection._observe_runtime_start(
            {
                "startup_phases": [
                    {
                        "phase": "container",
                        "duration_seconds": 1.0,
                        "workspace_id": str(uuid.uuid4()),
                    }
                ],
                "cache": [],
                "failure": None,
                "rollback": None,
            },
            reused=False,
        )


def test_volume_usage_generation_deduplicates_across_tunnel_connections():
    """验证同一用量世代跨连接去重，且冲突重试与过期世代被拒绝。"""
    from workspace_runtime_gateway.metrics import GatewayMetrics

    metrics = GatewayMetrics()
    observation = {
        "host_id": HOST_ID,
        "workspace_id": "123e4567-e89b-12d3-a456-426614174032",
        "generation": 7,
        "logical_bytes": 1024,
        "physical_bytes": 4096,
        "inodes": 8,
        "measured_at": 1_752_355_200,
    }
    assert metrics.volume_usage_observed(**observation) is True
    assert metrics.volume_usage_observed(**observation) is False
    rendered = metrics.render()
    assert (
        f'workspace_runtime_volume_scans_total{{host="{HOST_ID}",'
        'result="success",error_type="none"} 1'
        in rendered
    )

    conflicting = dict(observation)
    conflicting["logical_bytes"] = 2048
    with pytest.raises(ValueError, match="retry differs"):
        metrics.volume_usage_observed(**conflicting)
    stale = dict(observation)
    stale["generation"] = 6
    with pytest.raises(ValueError, match="stale"):
        metrics.volume_usage_observed(**stale)


@pytest.mark.asyncio
async def test_gateway_metrics_endpoint_uses_prometheus_text_format(tmp_path):
    """验证 /metrics 端点以 Prometheus 文本格式返回并带 TYPE 声明。"""
    import aiohttp
    from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PrivateKey
    from .test_gateway_proxy import (
        StaticResolver,
        gateway_fixture,
        running_app,
    )

    app = gateway_fixture(
        tmp_path / "gateway.sqlite3",
        signing_key=MLDSA87PrivateKey.generate(),
        resolver=StaticResolver("http://127.0.0.1:65534"),
    )
    async with running_app(app) as url, aiohttp.ClientSession() as client:
        response = await client.get(f"{url}/metrics")

        assert response.status == 200
        assert response.headers["Content-Type"].startswith("text/plain")
        body = await response.text()
        assert "workspace_gateway_active_connections" in body
        assert "# TYPE workspace_gateway_connections_total counter" in body


def test_gateway_observability_and_usage_are_release_gated_by_security_matrix():
    """验证安全矩阵已把网关可观测性与用量的关键覆盖项列为发布门。"""
    from scripts.generate_security_matrix import security_matrix

    entry = next(
        item
        for item in security_matrix()
        if item["id"] == "runtime_control.gateway_observability_traffic"
    )
    coverage = " ".join(entry["must_cover"])
    assert "bounded labels" in coverage
    assert "resource or user identity" in coverage
    assert "persistent outbox" in coverage
    assert "429" in coverage
    assert "tunnel RTT" in coverage
    assert "placement, lease" in coverage
    assert "startup rollback" in coverage
    assert "unknown phases" in coverage
