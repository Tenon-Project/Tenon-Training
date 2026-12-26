from __future__ import annotations

import json

import pytest


WORKSPACE_ID = "123e4567-e89b-12d3-a456-426614174001"
RUNTIME_ID = "runtime-0007"
SPEC_SHA256 = "a" * 64


class FakeCommandRunner:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[tuple[str, ...]] = []

    async def run(self, argv, *, timeout):
        self.calls.append(tuple(argv))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class FakeMemoryHighController:
    def __init__(self):
        self.calls = []

    def apply(self, **values):
        self.calls.append(values)


def result(returncode=0, stdout="", stderr=""):
    from workspace_runtime_agent.adapters import CommandResult

    return CommandResult(returncode=returncode, stdout=stdout, stderr=stderr)


@pytest.mark.asyncio
async def test_docker_adapter_image_cache_probe_reports_real_hit_and_miss():
    from workspace_runtime_agent.adapters import DockerRuntimeAdapter

    image = "registry/code-server@sha256:" + "c" * 64
    runner = FakeCommandRunner(
        [
            result(stdout="sha256:" + "d" * 64 + "\n"),
            result(returncode=1, stderr="No such image"),
        ]
    )
    adapter = DockerRuntimeAdapter(
        runtime_executable="/usr/bin/docker",
        network_prefix="sm-workspace-runtime",
        runner=runner,
        observe_image_cache=True,
    )

    assert await adapter._image_cache_hit(image) is True
    assert await adapter._image_cache_hit(image) is False
    assert runner.calls == [
        ("/usr/bin/docker", "image", "inspect", "--format", "{{.Id}}", image),
        ("/usr/bin/docker", "image", "inspect", "--format", "{{.Id}}", image),
    ]


@pytest.mark.asyncio
async def test_docker_adapter_image_size_bytes_parses_valid_size():
    """R48：_image_size_bytes 正确解析 docker image inspect 返回的字节数。"""
    from workspace_runtime_agent.adapters import DockerRuntimeAdapter

    image = "registry/code-server@sha256:" + "c" * 64
    runner = FakeCommandRunner([result(stdout="482684928\n")])
    adapter = DockerRuntimeAdapter(
        runtime_executable="/usr/bin/docker",
        network_prefix="sm-workspace-runtime",
        runner=runner,
        observe_image_cache=True,
    )

    assert await adapter._image_size_bytes(image) == 482_684_928
    assert runner.calls == [
        ("/usr/bin/docker", "image", "inspect", "--format", "{{.Size}}", image),
    ]


@pytest.mark.asyncio
async def test_docker_adapter_image_size_bytes_returns_none_on_failure():
    """R48：镜像不存在或 inspect 失败时返回 None，不阻断启动流程。"""
    from workspace_runtime_agent.adapters import DockerRuntimeAdapter

    image = "registry/code-server@sha256:" + "c" * 64
    runner = FakeCommandRunner([result(returncode=1, stderr="No such image")])
    adapter = DockerRuntimeAdapter(
        runtime_executable="/usr/bin/docker",
        network_prefix="sm-workspace-runtime",
        runner=runner,
        observe_image_cache=True,
    )

    assert await adapter._image_size_bytes(image) is None


@pytest.mark.asyncio
async def test_docker_adapter_image_size_bytes_rejects_non_digit_stdout():
    """R48：非数字、前导零或非 ascii 输出返回 None，避免错误字节数。"""
    from workspace_runtime_agent.adapters import DockerRuntimeAdapter

    image = "registry/code-server@sha256:" + "c" * 64
    # strip() 会先归一化首尾空白，因此 "  123 \n" 合法返回 123；
    # 这里只覆盖真正无法解析为无符号纯整数的输入。
    for stdout in ("", "abc\n", "0123\n", "-1\n", "1.5\n", "12a\n"):
        runner = FakeCommandRunner([result(stdout=stdout)])
        adapter = DockerRuntimeAdapter(
            runtime_executable="/usr/bin/docker",
            network_prefix="sm-workspace-runtime",
            runner=runner,
            observe_image_cache=True,
        )
        assert await adapter._image_size_bytes(image) is None, f"expected None for stdout={stdout!r}"


@pytest.mark.asyncio
async def test_docker_adapter_collect_pull_progress_uses_stream_when_hook_present():
    """R48：注入 pull 流钩子时，miss 路径聚合逐层字节数而非近似值。"""
    from workspace_runtime_agent.adapters import DockerRuntimeAdapter

    image = "registry/code-server@sha256:" + "c" * 64
    pull_lines = [
        '{"status":"Pulling fs layer","id":"layer-1","progressDetail":{"total":1024}}',
        '{"status":"Downloading","id":"layer-1","progressDetail":{"current":512,"total":1024}}',
        '{"status":"Download complete","id":"layer-1","progressDetail":{"current":1024,"total":1024}}',
    ]

    async def pull_source():
        return list(pull_lines)

    adapter = DockerRuntimeAdapter(
        runtime_executable="/usr/bin/docker",
        network_prefix="sm-workspace-runtime",
        runner=FakeCommandRunner([]),
        observe_image_cache=True,
        image_pull_lines=pull_source,
    )

    summary = await adapter._collect_pull_progress(image)
    assert summary is not None
    assert summary.downloaded_bytes == 512 + 1024
    assert summary.total_bytes == 1024 + 1024
    assert summary.layers["layer-1"].status == "Download complete"


@pytest.mark.asyncio
async def test_docker_adapter_collect_pull_progress_returns_none_without_hook():
    """R48：未注入钩子时返回 None，调用方回退到 _image_size_bytes 近似值。"""
    from workspace_runtime_agent.adapters import DockerRuntimeAdapter

    adapter = DockerRuntimeAdapter(
        runtime_executable="/usr/bin/docker",
        network_prefix="sm-workspace-runtime",
        runner=FakeCommandRunner([]),
        observe_image_cache=True,
    )
    assert await adapter._collect_pull_progress("any") is None


@pytest.mark.asyncio
async def test_docker_adapter_collect_pull_progress_tolerates_hook_failure():
    """R48：钩子抛异常时返回 None，不阻断启动流程。"""
    from workspace_runtime_agent.adapters import DockerRuntimeAdapter

    async def failing_source():
        raise RuntimeError("docker pull stream unavailable")

    adapter = DockerRuntimeAdapter(
        runtime_executable="/usr/bin/docker",
        network_prefix="sm-workspace-runtime",
        runner=FakeCommandRunner([]),
        observe_image_cache=True,
        image_pull_lines=failing_source,
    )
    assert await adapter._collect_pull_progress("any") is None


def inspect_payload(
    *, epoch=7, running=True, health="healthy", container_id=None,
    container_port=None, local_port=None, spec_sha256=SPEC_SHA256,
):
    labels = {
        "sm.workspace.managed": "true",
        "sm.workspace.id": WORKSPACE_ID,
        "sm.runtime.id": RUNTIME_ID,
        "sm.runtime.epoch": str(epoch),
        "sm.runtime.placement_version": "3",
        "sm.runtime.spec_sha256": spec_sha256,
    }
    ports = {}
    if container_port is not None:
        labels["sm.runtime.container_port"] = str(container_port)
        ports[f"{container_port}/tcp"] = [{
            "HostIp": "127.0.0.1",
            "HostPort": str(local_port),
        }]
    return json.dumps(
        {
            "Id": container_id or "a" * 64,
            "Config": {"Labels": labels},
            "State": {"Running": running, "Health": {"Status": health}},
            "NetworkSettings": {"Ports": ports},
        }
    )


def egress_proxy_inspect_payload(
    *, container_id="c" * 64, epoch=7, spec_sha256=SPEC_SHA256,
    container_port=3000, local_port=49152,
):
    return json.dumps({
        "Id": container_id,
        "Config": {"Labels": {
            "sm.workspace.egress_proxy": "true",
            "sm.workspace.id": WORKSPACE_ID,
            "sm.runtime.epoch": str(epoch),
            "sm.runtime.spec_sha256": spec_sha256,
            "sm.runtime.container_port": str(container_port),
        }},
        "State": {"Running": True},
        "NetworkSettings": {"Ports": {
            f"{container_port}/tcp": [{
                "HostIp": "127.0.0.1",
                "HostPort": str(local_port),
            }]
        }},
    })


@pytest.mark.asyncio
async def test_inference_companion_exit_is_reported_with_bounded_logs():
    from workspace_runtime_agent.adapters import DockerRuntimeAdapter, RuntimeCommandError

    container_id = "e" * 64
    runner = FakeCommandRunner([
        result(stdout=container_id + "\n"),
        result(),
        result(stdout=json.dumps({"Running": False, "ExitCode": 1})),
        result(stdout="ValueError: SM_INGRESS_TARGET_HOST is invalid\n"),
        result(),
    ])
    adapter = DockerRuntimeAdapter(
        runtime_executable="/usr/bin/docker",
        network_prefix="sm-workspace-runtime",
        runner=runner,
        require_egress_proxy=False,
    )

    with pytest.raises(RuntimeCommandError, match="SM_INGRESS_TARGET_HOST"):
        await adapter._start_companion(
            ("/usr/bin/docker", "create", "broker"),
            action="start inference egress proxy",
            connect_egress=False,
        )

    assert runner.calls == [
        ("/usr/bin/docker", "create", "broker"),
        ("/usr/bin/docker", "start", container_id),
        ("/usr/bin/docker", "inspect", "--format", "{{json .State}}", container_id),
        ("/usr/bin/docker", "logs", "--tail", "20", container_id),
        ("/usr/bin/docker", "rm", "--force", container_id),
    ]


@pytest.mark.asyncio
async def test_production_adapter_starts_verified_proxy_on_internal_workspace_network():
    from workspace_runtime_contracts import parse_runtime_start_command
    from .test_agent_runtime import IMAGE_DIGEST, start_payload
    from workspace_runtime_agent.adapters import DockerRuntimeAdapter
    from workspace_runtime_agent.runtime import (
        AgentRuntimePolicy,
        DockerRuntimePlanCompiler,
        WorkspaceVolumeMount,
    )

    command = parse_runtime_start_command(start_payload())
    compiler = DockerRuntimePlanCompiler(AgentRuntimePolicy(
        runtime_executable="/usr/bin/docker",
        image_references=((IMAGE_DIGEST, f"registry/code-server@{IMAGE_DIGEST}"),),
        network_name="sm-workspace-runtime",
    ))
    plan = compiler.compile(command, WorkspaceVolumeMount(
        workspace_id=WORKSPACE_ID,
        volume_ref=f"resource-volume://{WORKSPACE_ID}",
        host_path=f"/srv/workspaces/{WORKSPACE_ID}",
        io_device_path="/dev/sda",
        writer_epoch=7,
    ))
    proxy_id = "c" * 64
    runtime_id = "b" * 64
    memory = FakeMemoryHighController()
    runner = FakeCommandRunner([
        result(stdout=json.dumps({
            "Labels": {
                "sm.workspace.network": "true",
                "sm.workspace.id": WORKSPACE_ID,
            },
            "Internal": True,
        })),
        result(stdout=json.dumps({
            "Labels": {"sm.workspace.egress_network": "true"},
            "Internal": False,
        })),
        result(stdout=proxy_id + "\n"),
        result(),
        result(),
        result(stdout=proxy_id + "\n"),
        result(stdout=egress_proxy_inspect_payload(
            container_id=proxy_id,
            spec_sha256=plan.spec_sha256,
        )),
        result(stdout=runtime_id + "\n"),
        result(),
        result(stdout="4242\n"),
        result(stdout=runtime_id + "\n"),
        result(stdout=inspect_payload(
            container_id=runtime_id,
            container_port=3000,
            local_port=49152,
            spec_sha256=plan.spec_sha256,
        )),
    ])
    adapter = DockerRuntimeAdapter(
        runtime_executable="/usr/bin/docker",
        network_prefix="sm-workspace-runtime",
        runner=runner,
        memory_high_controller=memory,
    )

    observation = await adapter.start(plan)

    assert observation.local_port == 49152
    assert runner.calls[0] == (
        "/usr/bin/docker", "network", "inspect", "--format", "{{json .}}",
        plan.network_name,
    )
    assert runner.calls[2] == plan.egress_proxy_argv
    assert runner.calls[3] == (
        "/usr/bin/docker", "network", "connect",
        "sm-workspace-runtime-egress", proxy_id,
    )
    assert runner.calls[7] == plan.argv
    assert runner.calls[9] == (
        "/usr/bin/docker", "inspect", "--format", "{{.State.Pid}}", runtime_id,
    )
    assert memory.calls == [{
        "container_id": runtime_id,
        "pid": 4242,
        "memory_high_bytes": plan.memory_high_bytes,
    }]


@pytest.mark.asyncio
async def test_docker_adapter_reports_exited_runtime_instead_of_generic_memory_error():
    # 容器在 start 与 inspect 之间秒退（入口脚本 exec EAGAIN 等）时，
    # State.Pid 为 0；必须报「容器未存活」并清理容器，而不是落到泛化的
    # memory.high 参数校验错误掩盖真正的启动失败。
    from workspace_runtime_contracts import parse_runtime_start_command
    from .test_agent_runtime import IMAGE_DIGEST, start_payload
    from workspace_runtime_agent.adapters import (
        DockerRuntimeAdapter,
        RuntimePolicyError,
    )
    from workspace_runtime_agent.runtime import (
        AgentRuntimePolicy,
        DockerRuntimePlanCompiler,
        WorkspaceVolumeMount,
    )

    command = parse_runtime_start_command(start_payload())
    compiler = DockerRuntimePlanCompiler(AgentRuntimePolicy(
        runtime_executable="/usr/bin/docker",
        image_references=((IMAGE_DIGEST, f"registry/code-server@{IMAGE_DIGEST}"),),
        network_name="sm-workspace-runtime",
    ))
    plan = compiler.compile(command, WorkspaceVolumeMount(
        workspace_id=WORKSPACE_ID,
        volume_ref=f"resource-volume://{WORKSPACE_ID}",
        host_path=f"/srv/workspaces/{WORKSPACE_ID}",
        io_device_path="/dev/sda",
        writer_epoch=7,
    ))
    proxy_id = "c" * 64
    runtime_id = "b" * 64
    memory = FakeMemoryHighController()
    runner = FakeCommandRunner([
        result(stdout=json.dumps({
            "Labels": {
                "sm.workspace.network": "true",
                "sm.workspace.id": WORKSPACE_ID,
            },
            "Internal": True,
        })),
        result(stdout=json.dumps({
            "Labels": {"sm.workspace.egress_network": "true"},
            "Internal": False,
        })),
        result(stdout=proxy_id + "\n"),
        result(),
        result(),
        result(stdout=proxy_id + "\n"),
        result(stdout=egress_proxy_inspect_payload(
            container_id=proxy_id,
            spec_sha256=plan.spec_sha256,
        )),
        result(stdout=runtime_id + "\n"),
        result(),
        result(stdout="0\n"),
        result(),
        result(),
    ])
    adapter = DockerRuntimeAdapter(
        runtime_executable="/usr/bin/docker",
        network_prefix="sm-workspace-runtime",
        runner=runner,
        memory_high_controller=memory,
    )

    with pytest.raises(RuntimePolicyError, match="not running when applying memory.high"):
        await adapter.start(plan)

    assert memory.calls == []
    assert runner.calls[-2] == (
        "/usr/bin/docker", "rm", "--force", runtime_id,
    )
    assert runner.calls[-1] == (
        "/usr/bin/docker", "rm", "--force", proxy_id,
    )


def test_cgroup_v2_memory_high_controller_applies_and_verifies_limit(tmp_path):
    from workspace_runtime_agent.adapters import CgroupV2MemoryHighController

    container_id = "d" * 64
    pid = 4242
    relative = f"/system.slice/docker-{container_id}.scope"
    proc = tmp_path / "proc"
    cgroup = tmp_path / "cgroup"
    (proc / str(pid)).mkdir(parents=True)
    (proc / str(pid) / "cgroup").write_text(
        f"0::{relative}\n",
        encoding="ascii",
    )
    directory = cgroup / relative.removeprefix("/")
    directory.mkdir(parents=True)
    (directory / "memory.max").write_text("268435456\n", encoding="ascii")
    (directory / "memory.high").write_text("max\n", encoding="ascii")

    CgroupV2MemoryHighController(
        proc_root=proc,
        cgroup_root=cgroup,
    ).apply(
        container_id=container_id,
        pid=pid,
        memory_high_bytes=134217728,
    )

    assert (directory / "memory.high").read_text(encoding="ascii") == "134217728"


@pytest.mark.parametrize(
    "cgroup_value",
    (
        "0::/../../etc\n",
        "0::/system.slice/docker-" + "e" * 64 + ".scope\n",
        "1:memory:/docker/" + "d" * 64 + "\n",
    ),
)
def test_cgroup_v2_memory_high_controller_rejects_unbound_paths(
    tmp_path,
    cgroup_value,
):
    from workspace_runtime_agent.adapters import (
        CgroupV2MemoryHighController,
        RuntimePolicyError,
    )

    proc = tmp_path / "proc"
    cgroup = tmp_path / "cgroup"
    (proc / "4242").mkdir(parents=True)
    (proc / "4242" / "cgroup").write_text(cgroup_value, encoding="ascii")
    cgroup.mkdir()

    with pytest.raises(RuntimePolicyError, match="cgroup"):
        CgroupV2MemoryHighController(
            proc_root=proc,
            cgroup_root=cgroup,
        ).apply(
            container_id="d" * 64,
            pid=4242,
            memory_high_bytes=134217728,
        )


def test_cgroup_v2_memory_high_controller_rejects_symlink_target(tmp_path):
    from workspace_runtime_agent.adapters import (
        CgroupV2MemoryHighController,
        RuntimePolicyError,
    )

    container_id = "d" * 64
    proc = tmp_path / "proc"
    cgroup = tmp_path / "cgroup"
    relative = f"system.slice/docker-{container_id}.scope"
    (proc / "4242").mkdir(parents=True)
    (proc / "4242" / "cgroup").write_text(f"0::/{relative}\n", encoding="ascii")
    directory = cgroup / relative
    directory.mkdir(parents=True)
    (directory / "memory.max").write_text("268435456\n", encoding="ascii")
    (directory / "memory.high").symlink_to(directory / "memory.max")

    with pytest.raises(RuntimePolicyError, match="memory.high"):
        CgroupV2MemoryHighController(
            proc_root=proc,
            cgroup_root=cgroup,
        ).apply(
            container_id=container_id,
            pid=4242,
            memory_high_bytes=134217728,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("prepared", [True, False])
async def test_docker_adapter_starts_only_compiled_plan_and_verifies_labels(tmp_path, prepared):
    from workspace_runtime_agent.adapters import DockerRuntimeAdapter
    from workspace_runtime_agent.runtime import RuntimeLaunchPlan, WorkspaceVolumeMount

    runner = FakeCommandRunner(
        [
            result(
                stdout=json.dumps(
                    {
                        "sm.workspace.network": "true",
                        "sm.workspace.id": WORKSPACE_ID,
                    }
                )
            ),
            result(stdout="b" * 64 + "\n"),
            result(),
            result(stdout="b" * 64 + "\n"),
            result(stdout=inspect_payload(
                container_id="b" * 64,
                container_port=8080,
                local_port=49152,
            )),
        ]
    )
    adapter = DockerRuntimeAdapter(
        runtime_executable="/usr/bin/docker",
        network_prefix="sm-workspace-runtime",
        runner=runner,
        health_timeout_seconds=2,
        observe_image_cache=prepared,
        require_egress_proxy=False,
    )
    plan = RuntimeLaunchPlan(
        workspace_id=WORKSPACE_ID,
        runtime_id=RUNTIME_ID,
        image_reference="registry/code-server@sha256:" + "c" * 64,
        fencing_epoch=7,
        placement_version=3,
        spec_sha256=SPEC_SHA256,
        container_name=f"sm-ws-{WORKSPACE_ID}-7",
        network_name=f"sm-workspace-runtime-{WORKSPACE_ID}",
        argv=(
            "/usr/bin/docker",
            "create",
            *(("--pull=never",) if prepared else ()),
            "--label",
            "sm.workspace.managed=true",
            "--label",
            f"sm.workspace.id={WORKSPACE_ID}",
            "--label",
            f"sm.runtime.id={RUNTIME_ID}",
            "--label",
            "sm.runtime.epoch=7",
            "--label",
            "sm.runtime.placement_version=3",
            "--label",
            f"sm.runtime.spec_sha256={SPEC_SHA256}",
            "--label",
            "sm.runtime.container_port=8080",
            "--publish",
            "127.0.0.1::8080",
            "registry/code-server@sha256:" + "c" * 64,
        ),
        container_port=8080,
        volume_mount=WorkspaceVolumeMount(
            workspace_id=WORKSPACE_ID,
            volume_ref=f"workspace-volume://{WORKSPACE_ID}",
            host_path=str(tmp_path / WORKSPACE_ID),
            io_device_path="/dev/sda",
            writer_epoch=7,
        ),
    )

    observation = await adapter.start(plan)

    assert observation.image_cache_hit is (True if prepared else None)
    assert observation.healthy is True
    assert observation.container_port == 8080
    assert observation.local_port == 49152
    assert runner.calls[0] == (
        "/usr/bin/docker",
        "network",
        "inspect",
        "--format",
        "{{json .Labels}}",
        plan.network_name,
    )
    assert runner.calls[1] == plan.argv
    assert runner.calls[2] == ("/usr/bin/docker", "start", "b" * 64)


@pytest.mark.asyncio
async def test_docker_adapter_waits_for_loopback_port_publication_after_start(tmp_path):
    from workspace_runtime_agent.adapters import DockerRuntimeAdapter
    from workspace_runtime_agent.runtime import RuntimeLaunchPlan, WorkspaceVolumeMount

    container_id = "b" * 64
    pending = json.loads(
        inspect_payload(
            container_id=container_id,
            container_port=8080,
            local_port=49152,
        )
    )
    pending["NetworkSettings"]["Ports"]["8080/tcp"] = []
    runner = FakeCommandRunner(
        [
            result(
                stdout=json.dumps(
                    {
                        "sm.workspace.network": "true",
                        "sm.workspace.id": WORKSPACE_ID,
                    }
                )
            ),
            result(stdout=container_id + "\n"),
            result(),
            result(stdout=container_id + "\n"),
            result(stdout=json.dumps(pending)),
            result(stdout=container_id + "\n"),
            result(
                stdout=inspect_payload(
                    container_id=container_id,
                    container_port=8080,
                    local_port=49152,
                )
            ),
        ]
    )
    adapter = DockerRuntimeAdapter(
        runtime_executable="/usr/bin/docker",
        network_prefix="sm-workspace-runtime",
        runner=runner,
        command_timeout_seconds=2,
        health_poll_seconds=0.001,
        require_egress_proxy=False,
    )
    plan = RuntimeLaunchPlan(
        workspace_id=WORKSPACE_ID,
        runtime_id=RUNTIME_ID,
        image_reference="registry/code-server@sha256:" + "c" * 64,
        fencing_epoch=7,
        placement_version=3,
        spec_sha256=SPEC_SHA256,
        container_name=f"sm-ws-{WORKSPACE_ID}-7",
        network_name=f"sm-workspace-runtime-{WORKSPACE_ID}",
        argv=(
            "/usr/bin/docker",
            "create",
            "--label",
            "sm.workspace.managed=true",
            "--label",
            f"sm.workspace.id={WORKSPACE_ID}",
            "--label",
            f"sm.runtime.id={RUNTIME_ID}",
            "--label",
            "sm.runtime.epoch=7",
            "--label",
            "sm.runtime.placement_version=3",
            "--label",
            f"sm.runtime.spec_sha256={SPEC_SHA256}",
            "--label",
            "sm.runtime.container_port=8080",
            "--publish",
            "127.0.0.1::8080",
            "registry/code-server@sha256:" + "c" * 64,
        ),
        container_port=8080,
        volume_mount=WorkspaceVolumeMount(
            workspace_id=WORKSPACE_ID,
            volume_ref=f"workspace-volume://{WORKSPACE_ID}",
            host_path=str(tmp_path / WORKSPACE_ID),
            io_device_path="/dev/sda",
            writer_epoch=7,
        ),
    )

    observation = await adapter.start(plan)

    assert observation.local_port == 49152
    assert runner.calls.count(
        (
            "/usr/bin/docker",
            "ps",
            "-a",
            "--no-trunc",
            "--filter",
            "label=sm.workspace.managed=true",
            "--filter",
            f"label=sm.workspace.id={WORKSPACE_ID}",
            "--format",
            "{{.ID}}",
        )
    ) == 2


@pytest.mark.asyncio
async def test_docker_adapter_fences_old_container_and_confirms_absence():
    from workspace_runtime_agent.adapters import DockerRuntimeAdapter

    runner = FakeCommandRunner(
        [
            result(stdout="a" * 64 + "\n"),
            result(stdout=inspect_payload(epoch=6)),
            result(stdout=""),
            result(stdout=""),
            result(),
            result(),
            result(stdout=""),
            result(stdout=""),
            result(stdout=""),
        ]
    )
    adapter = DockerRuntimeAdapter(
        runtime_executable="/usr/bin/docker",
        network_prefix="sm-workspace-runtime",
        runner=runner,
        require_egress_proxy=False,
    )

    await adapter.fence_workspace(WORKSPACE_ID, 7)
    await adapter.assert_absent(WORKSPACE_ID, 6)

    assert ("/usr/bin/docker", "stop", "--time", "10", "a" * 64) in runner.calls
    assert ("/usr/bin/docker", "rm", "--force", "a" * 64) in runner.calls


@pytest.mark.asyncio
async def test_terminate_accepts_remove_race_only_after_container_is_absent():
    from workspace_runtime_agent.adapters import DockerRuntimeAdapter

    container_id = "a" * 64
    runner = FakeCommandRunner(
        [
            result(),
            result(
                returncode=1,
                stderr=f"removal of container {container_id} is already in progress",
            ),
            result(stdout=""),
        ]
    )
    adapter = DockerRuntimeAdapter(
        runtime_executable="/usr/bin/docker",
        network_prefix="sm-workspace-runtime",
        runner=runner,
        require_egress_proxy=False,
    )

    await adapter._terminate(container_id, grace_seconds=0)

    assert runner.calls[-1] == (
        "/usr/bin/docker",
        "ps",
        "-aq",
        "--no-trunc",
        "--filter",
        f"id={container_id}",
        "--format",
        "{{.ID}}",
    )


@pytest.mark.asyncio
async def test_terminate_rejects_remove_failure_when_absence_cannot_be_confirmed():
    from workspace_runtime_agent.adapters import DockerRuntimeAdapter, RuntimeCommandError

    container_id = "a" * 64
    runner = FakeCommandRunner(
        [
            result(),
            result(returncode=1, stderr="runtime remove failed"),
            result(returncode=1, stderr="runtime daemon unavailable"),
        ]
    )
    adapter = DockerRuntimeAdapter(
        runtime_executable="/usr/bin/docker",
        network_prefix="sm-workspace-runtime",
        runner=runner,
        require_egress_proxy=False,
    )

    with pytest.raises(RuntimeCommandError, match="could not confirm runtime removal"):
        await adapter._terminate(container_id, grace_seconds=0)


@pytest.mark.asyncio
async def test_checked_runtime_error_includes_bounded_normalized_stderr():
    from workspace_runtime_agent.adapters import DockerRuntimeAdapter, RuntimeCommandError

    adapter = DockerRuntimeAdapter(
        runtime_executable="/usr/bin/docker",
        network_prefix="sm-workspace-runtime",
        runner=FakeCommandRunner([result(returncode=17, stderr="  daemon\n rejected  ")]),
        require_egress_proxy=False,
    )

    with pytest.raises(
        RuntimeCommandError,
        match="create runtime: exit 17: daemon rejected",
    ):
        await adapter._checked(("/usr/bin/docker", "create"), action="create runtime")


@pytest.mark.asyncio
async def test_stop_cleans_exited_managed_runtime_after_docker_drops_port_binding():
    from workspace_runtime_agent.adapters import DockerRuntimeAdapter

    container_id = "a" * 64
    inspected = json.loads(
        inspect_payload(
            container_id=container_id,
            epoch=7,
            running=False,
            health="unhealthy",
            container_port=8080,
            local_port=49152,
        )
    )
    inspected["NetworkSettings"]["Ports"] = {}
    runner = FakeCommandRunner(
        [
            result(stdout=container_id + "\n"),
            result(stdout=json.dumps(inspected)),
            result(stdout=""),
            result(stdout=""),
            result(returncode=1, stderr="container is not running"),
            result(returncode=1, stderr="container is not running"),
            result(),
            result(),
        ]
    )
    adapter = DockerRuntimeAdapter(
        runtime_executable="/usr/bin/docker",
        network_prefix="sm-workspace-runtime",
        runner=runner,
        require_egress_proxy=False,
    )

    await adapter.stop_workspace(WORKSPACE_ID, fencing_epoch=7, grace_seconds=0)

    assert ("/usr/bin/docker", "rm", "--force", container_id) in runner.calls


@pytest.mark.asyncio
async def test_stop_rejects_newer_proxy_before_terminating_any_container():
    from workspace_runtime_agent.adapters import DockerRuntimeAdapter
    from workspace_runtime_agent.runtime import RuntimePolicyError

    runtime_id = "a" * 64
    proxy_id = "c" * 64
    runner = FakeCommandRunner([
        result(stdout=runtime_id + "\n"),
        result(stdout=inspect_payload(container_id=runtime_id, epoch=7)),
        result(stdout=proxy_id + "\n"),
        result(stdout=egress_proxy_inspect_payload(
            container_id=proxy_id,
            epoch=8,
        )),
        result(stdout=""),
        result(stdout=""),
    ])
    adapter = DockerRuntimeAdapter(
        runtime_executable="/usr/bin/docker",
        network_prefix="sm-workspace-runtime",
        runner=runner,
    )

    with pytest.raises(RuntimePolicyError, match="newer egress proxy"):
        await adapter.stop_workspace(WORKSPACE_ID, fencing_epoch=7, grace_seconds=0)

    assert not any(call[1:2] in {("stop",), ("kill",), ("rm",)} for call in runner.calls)


@pytest.mark.asyncio
async def test_docker_adapter_reconcile_removes_orphan_and_rejects_newer_epoch():
    from workspace_runtime_agent.adapters import DockerRuntimeAdapter
    from workspace_runtime_agent.runtime import RuntimePolicyError

    orphan_runner = FakeCommandRunner(
        [
            result(stdout="a" * 64 + "\n"),
            result(stdout=inspect_payload(epoch=7)),
            result(stdout=""),
            result(stdout=""),
            result(),
            result(),
            result(),
        ]
    )
    adapter = DockerRuntimeAdapter(
        runtime_executable="/usr/bin/docker",
        network_prefix="sm-workspace-runtime",
        runner=orphan_runner,
        require_egress_proxy=False,
    )
    removed = await adapter.reconcile({})
    assert removed == (WORKSPACE_ID,)

    newer_runner = FakeCommandRunner(
        [
            result(stdout="a" * 64 + "\n"),
            result(stdout=inspect_payload(epoch=8)),
            result(stdout=""),
            result(stdout=""),
        ]
    )
    newer = DockerRuntimeAdapter(
        runtime_executable="/usr/bin/docker",
        network_prefix="sm-workspace-runtime",
        runner=newer_runner,
        require_egress_proxy=False,
    )
    with pytest.raises(RuntimePolicyError, match="newer"):
        await newer.fence_workspace(WORKSPACE_ID, 7)


def test_subprocess_runner_rejects_non_absolute_or_shell_argv():
    from workspace_runtime_agent.adapters import RuntimeCommandError, SubprocessCommandRunner

    runner = SubprocessCommandRunner()
    with pytest.raises(RuntimeCommandError, match="absolute"):
        runner.validate(("docker", "ps"))
    with pytest.raises(RuntimeCommandError, match="shell"):
        runner.validate(("/bin/sh", "-c", "id"))


@pytest.mark.asyncio
async def test_subprocess_runner_bounded_stdin_and_output():
    import asyncio
    import sys
    from workspace_runtime_agent.adapters import RuntimeCommandError, SubprocessCommandRunner
    runner = SubprocessCommandRunner()
    payload = b"x" * 9000
    command = (sys.executable, "-c", "import sys; print(len(sys.stdin.buffer.read()))")
    result = await runner.run(command, timeout=3, input_bytes=payload)
    assert result.returncode == 0 and result.stdout.strip() == "9000"
    assert (await runner.run(command, timeout=3)).stdout.strip() == "0"
    with pytest.raises(RuntimeCommandError, match="input exceeded"):
        await runner.run(command, timeout=3, input_bytes=b"x" * (64 * 1024 + 1))
    with pytest.raises(asyncio.TimeoutError):
        await runner.run((sys.executable,"-c","import time; time.sleep(10)"), timeout=0.1, input_bytes=payload)


@pytest.mark.asyncio
async def test_runner_reaps_child_with_paused_output(monkeypatch):
    import asyncio
    from workspace_runtime_agent.adapters import RuntimeCommandError, SubprocessCommandRunner

    class Child:
        returncode = None
        stdout = asyncio.StreamReader(limit=1024)
        stderr = asyncio.StreamReader(limit=1024)

        def kill(self):
            self.returncode = -9
            self.stdout.feed_eof()
            self.stderr.feed_eof()

        async def wait(self):
            while self.returncode is None or not self.stdout.at_eof():
                await asyncio.sleep(0.001)
            return self.returncode

    child = Child()
    child.stdout.feed_data(b"x" * 131072)

    async def launch(*args, **kwargs):
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    runner = SubprocessCommandRunner(maximum_output_bytes=1024)
    with pytest.raises(RuntimeCommandError, match="output exceeded"):
        await asyncio.wait_for(runner.run(("/bin/example",), timeout=1), timeout=2)
    assert child.returncode == -9
    assert child.stdout.at_eof()
