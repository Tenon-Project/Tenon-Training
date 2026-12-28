"""预览 Runtime 标记的生产编译器隔离测试：出站全拒、凭据与网络注入拒绝。"""
from e2e.runtime_test_support import IMAGE_DIGEST, WORKSPACE_ID, runtime_spec_payload, start_payload


def test_preview_plan_uses_deny_all_and_never_injects_storage_gateway():
    """验证预览环境编译出的计划出站全拒、只读，且不注入存储网关与密钥挂载。"""
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_agent.runtime import AgentRuntimePolicy, DockerRuntimePlanCompiler, WorkspaceVolumeMount

    spec = runtime_spec_payload(
        project_id=WORKSPACE_ID, secret_files=[],
        plugin_environment={"SM_WORKSPACE_ENV_PREVIEW": "1"},
        environment={"SM_RUNTIME_IDLE_TIMEOUT_SECONDS": "300"},
    )
    spec["network"] = {**spec["network"], "dns_policy": "deny_all", "allowed_hosts": [], "allowed_ports": []}
    command = parse_runtime_start_command(start_payload(spec=spec))
    mount = WorkspaceVolumeMount(
        workspace_id=WORKSPACE_ID, volume_ref=f"resource-volume://{WORKSPACE_ID}",
        host_path=f"/srv/workspaces/{WORKSPACE_ID}", io_device_path="", writer_epoch=7,
    )
    plan = DockerRuntimePlanCompiler(AgentRuntimePolicy(
        runtime_executable="/usr/bin/docker",
        image_references=((IMAGE_DIGEST, f"registry.internal/code-server@{IMAGE_DIGEST}"),),
        network_name="sm-workspace-runtime",
        local_storage_host_gateway_host="storage.localhost",
    )).compile(command, mount)
    assert "SM_WORKSPACE_ENV_PREVIEW=1" in plan.argv
    assert not any(arg.startswith("VSCODE_OPTIONS=") for arg in plan.argv)
    assert "--read-only" in plan.argv
    assert plan.local_storage_host_gateway_host is None
    assert not any("SM_EGRESS_HOST_GATEWAY_MAP" in arg or "storage.localhost" in arg for arg in plan.egress_proxy_argv)
    assert "SM_EGRESS_ALLOWED_HOSTS=" in plan.egress_proxy_argv
    assert "SM_EGRESS_ALLOWED_PORTS=" in plan.egress_proxy_argv
    assert not plan.secret_mounts
    assert plan.broker_name is None


def test_preview_wire_contract_rejects_accidental_credentials_and_network():
    """验证预览环境的线上契约拒绝误带凭据、放行网络或非法预览标记。"""
    import pytest
    from workspace_runtime_contracts import parse_runtime_start_command

    spec = runtime_spec_payload(
        project_id=WORKSPACE_ID, secret_files=[],
        plugin_environment={"SM_WORKSPACE_ENV_PREVIEW": "1"},
        environment={"SM_RUNTIME_IDLE_TIMEOUT_SECONDS": "300"},
    )
    spec["network"] = {**spec["network"], "dns_policy": "deny_all", "allowed_hosts": [], "allowed_ports": []}
    for patch in (
        {"secret_files": runtime_spec_payload()["secret_files"]},
        {"network": runtime_spec_payload()["network"]},
        {"plugin_environment": {"SM_WORKSPACE_ENV_PREVIEW": "2"}},
        {"plugin_environment": {"SM_WORKSPACE_ENV_PREVIEW": "1", "SM_WORKSPACE_PROJECT_ID": WORKSPACE_ID}},
    ):
        with pytest.raises(ValueError):
            parse_runtime_start_command(start_payload(spec=spec | patch))
