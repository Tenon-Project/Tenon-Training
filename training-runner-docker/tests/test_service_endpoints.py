"""Runner 公开服务端口契约测试。"""

from __future__ import annotations

import pytest

from _docker_helpers import make_allocation, make_job_spec


def test_job_spec_rejects_invalid_service_endpoint_protocol() -> None:
    """公开服务协议必须限制为 SDK 声明的安全枚举。"""
    from src.apps.plugin.ports.workload_runner import ServiceEndpointForRunner

    with pytest.raises(ValueError, match="protocol"):
        ServiceEndpointForRunner(
            name="ide",
            protocol="file",
            container_port=8888,
            base_path="/",
        )


def test_docker_payload_uses_node_supported_dynamic_ports() -> None:
    """Docker payload 必须使用节点 Docker SDK 已支持的 ports 字段。"""
    from src.apps.plugin.ports.workload_runner import ServiceEndpointForRunner
    from backend.services.docker_spec import build_docker_run_spec

    endpoint = ServiceEndpointForRunner(
        name="ide",
        protocol="http",
        container_port=8888,
        base_path="/api/plugins/training-core/workspaces/ws-1/proxy/",
    )
    job = make_job_spec(
        timeout_seconds=7200,
        service_endpoints=(endpoint,),
        env_vars=(("SM_WORKSPACE_KIND", "jupyter"),),
    )

    spec = build_docker_run_spec(job, make_allocation())
    payload = spec.to_node_payload()

    assert payload["ports"] == {"8888/tcp": None}
    assert "port_mappings" not in payload
    assert spec.timeout_seconds == 7200
    assert spec.service_endpoints == (endpoint,)


def test_regular_job_cannot_become_workspace_via_environment_variable() -> None:
    """用户环境变量不得隐式改变 Runner 生命周期语义。"""
    from backend.services.docker_spec import build_docker_run_spec

    job = make_job_spec(
        timeout_seconds=1234,
        env_vars=(
            ("SM_WORKSPACE_KIND", "jupyter"),
            ("SM_WORKSPACE_PROXY_PORT", "2999"),
        ),
        service_endpoints=(),
    )

    spec = build_docker_run_spec(job, make_allocation())
    payload = spec.to_node_payload()

    assert spec.timeout_seconds == 1234
    assert payload["ports"] == {}
