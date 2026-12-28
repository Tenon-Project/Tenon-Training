"""预缓存镜像守卫测试：构建缓存上限、缓存失效前置拒绝与拉取策略。"""
from __future__ import annotations
from types import SimpleNamespace
import pytest
from .test_agent_runtime import IMAGE_DIGEST,start_payload
from .test_agent_adapters import WORKSPACE_ID
from workspace_runtime_contracts import parse_runtime_start_command
from workspace_runtime_agent.runtime import AgentRuntimePolicy,DockerRuntimePlanCompiler,WorkspaceVolumeMount,RuntimeLifecycleManager,RuntimePolicyError


def compiler():
    """构造使用固定镜像引用的生产运行时计划编译器。"""
    return DockerRuntimePlanCompiler(AgentRuntimePolicy(runtime_executable='/usr/bin/docker',image_references=((IMAGE_DIGEST,f'registry/code-server@{IMAGE_DIGEST}'),),network_name='sm-workspace-runtime'))


def command():
    """构造要求使用已缓存镜像的启动命令。"""
    return parse_runtime_start_command({**start_payload(),'require_cached_image':True})


@pytest.mark.parametrize("memory_mib,tmpfs_mib,expected_mib", [(1024, 512, 128), (4096, 64, 64), (8192, 1024, 512)])
def test_build_cache_is_bounded_without_changing_tmp_or_persistent_home(
    memory_mib, tmpfs_mib, expected_mib,
):
    """验证构建缓存按内存比例受上限约束，且 tmp 与持久 home 保持不变。"""
    from .test_agent_runtime import runtime_spec_payload

    spec = runtime_spec_payload()
    spec["resources"]["memory_max_bytes"] = memory_mib * 1024**2
    spec["resources"]["memory_high_bytes"] = memory_mib * 1024**2 * 3 // 4
    spec["volume"]["tmpfs_bytes"] = tmpfs_mib * 1024**2
    request = parse_runtime_start_command(start_payload(spec=spec))
    mount = WorkspaceVolumeMount(
        workspace_id=WORKSPACE_ID, volume_ref=request.spec.volume.volume_ref,
        host_path=f"/srv/workspaces/{WORKSPACE_ID}", io_device_path="/dev/sda", writer_epoch=7,
    )
    argv = compiler().compile(request, mount).argv
    assert "HOME=/workspace/home" in argv
    assert any(a.startswith(f"/tmp:rw,noexec,nosuid,nodev,size={tmpfs_mib * 1024**2},") for a in argv)
    assert any(a.startswith(f"/var/cache/tenon-build:rw,noexec,nosuid,nodev,size={expected_mib * 1024**2},") for a in argv)


@pytest.mark.asyncio
async def test_eviction_after_panel_prewarm_fails_before_any_user_volume_and_agent_state():
    """验证缓存被逐出后在触达任何卷或状态之前即失败。"""
    class Guard:
        architecture='x86_64'
        async def cached(self,digest,architecture):
            assert digest==IMAGE_DIGEST and architecture=='x86_64';return False
    class NoEffects:
        def __getattr__(self,name):raise AssertionError('Cache miss must not access runtime/volume/state: '+name)
    request=command()
    lifecycle=RuntimeLifecycleManager(state=NoEffects(),runtime=NoEffects(),volumes=NoEffects(),compiler=NoEffects(),clock=lambda:request.lease.issued_at,image_preparer=Guard())
    with pytest.raises(RuntimePolicyError,match='cache is no longer present'):
        await lifecycle.start(request)


def test_prepared_command_roundtrip_uses_pull_never_for_all_compiled_containers():
    """验证预缓存命令往返后所有编译出的容器都禁用镜像拉取。"""
    request=command();assert request.require_cached_image is True
    assert parse_runtime_start_command(request.to_dict()).require_cached_image is True
    mount=WorkspaceVolumeMount(workspace_id=WORKSPACE_ID,volume_ref=f'resource-volume://{WORKSPACE_ID}',host_path=f'/srv/workspaces/{WORKSPACE_ID}',io_device_path='/dev/sda',writer_epoch=7)
    plan=compiler().compile(request,mount)
    assert '--pull=never' in plan.argv and '--pull=never' in plan.egress_proxy_argv
    for args in (plan.broker_argv,plan.broker_egress_proxy_argv):
        if args:assert '--pull=never' in args
    legacy=parse_runtime_start_command(start_payload());assert legacy.require_cached_image is False
    assert 'require_cached_image' not in legacy.to_dict()
    plan=compiler().compile(legacy,mount);assert '--pull=never' not in plan.argv and '--pull=never' not in plan.egress_proxy_argv
    with pytest.raises(ValueError):parse_runtime_start_command({**start_payload(),'require_cached_image':'true'})
