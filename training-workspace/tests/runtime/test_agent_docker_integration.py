"""真实 Docker 集成测试：受限 argv 可运行性、失败重启与进程组/孤儿回收。

仅在 ``WORKSPACE_RUNTIME_DOCKER_INTEGRATION=1`` 时启用，且要求调用方提供本地
已缓存的镜像，测试自身不拉取也不构建镜像。
"""
from __future__ import annotations

import copy
import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import time
import urllib.request
import uuid

import pytest

from .test_agent_runtime import (
    start_payload,
    stop_payload,
)


pytestmark = pytest.mark.skipif(
    os.environ.get("WORKSPACE_RUNTIME_DOCKER_INTEGRATION") != "1",
    reason="set WORKSPACE_RUNTIME_DOCKER_INTEGRATION=1 for real Docker tests",
)


NGINX_IMAGE = os.environ.get(
    "WORKSPACE_RUNTIME_TEST_IMAGE",
    "nginx@sha256:54f2a904c251d5a34adf545a72d32515a15e08418dae0266e23be2e18c66fefa",
)

# 该用例专门验证生产 DockerRuntimePlanCompiler 生成的 argv 可以在真实
# Docker 中运行。必须由调用方提供带 digest 的本地已缓存 code-server 镜像；
# 测试绝不拉取或构建镜像，避免把开发反馈变成重建整套运行环境。
CODE_SERVER_IMAGE = os.environ.get("WORKSPACE_RUNTIME_CODE_SERVER_TEST_IMAGE", "")


class IntegrationVolumeController:
    """集成测试用的卷控制器：在临时目录铺出工作区目录并模拟用量世代。"""

    def __init__(self, root) -> None:
        """以给定根目录初始化控制器与用量世代计数。

        Args:
            root: 卷根目录。
        """
        self.root = root
        self.writer_epoch = None
        self.generation = 0
        self.delivered_generation = 0
        self.pending = None

    async def fence_and_mount(self, spec, fencing_epoch):
        """为工作区建目录并返回带写纪元的路径挂载。

        Args:
            spec: 运行时启动命令的规格部分。
            fencing_epoch: 围栏纪元。

        Returns:
            WorkspaceVolumeMount 实例。
        """
        from workspace_runtime_agent.runtime import WorkspaceVolumeMount

        path = self.root / spec.workspace_id
        path.mkdir(parents=True, exist_ok=True)
        self.writer_epoch = fencing_epoch
        return WorkspaceVolumeMount(
            workspace_id=spec.workspace_id,
            volume_ref=spec.volume.volume_ref,
            host_path=str(path),
            io_device_path="/dev/vda",
            writer_epoch=fencing_epoch,
        )

    async def release_writer(self, workspace_id, fencing_epoch):
        """纪元匹配时释放写者标记。"""
        if self.writer_epoch == fencing_epoch:
            self.writer_epoch = None

    async def usage(self, workspace_id):
        """推进用量世代并返回一份全新的用量快照。"""
        del workspace_id
        self.generation += 1
        self.pending = {
            "logical_bytes_used": 0,
            "physical_bytes_used": 0,
            "inodes_used": 1,
            "generation": self.generation,
            "measured_at": 1_752_355_200,
        }
        return dict(self.pending)

    async def pending_usage(self, workspace_id):
        """返回尚未投递的用量快照；已全部投递时返回 None。"""
        del workspace_id
        if self.pending is None or self.delivered_generation >= self.generation:
            return None
        return dict(self.pending)

    async def mark_usage_delivered(self, workspace_id, generation):
        """标记某世代用量已投递，世代不符或重复标记时返回 False。"""
        del workspace_id
        if generation != self.generation or generation == self.delivered_generation:
            return False
        self.delivered_generation = generation
        return True


class IntegrationPlanCompiler:
    """把启动命令编译为 nginx 容器 argv 的测试用计划编译器。"""

    def __init__(self, executable, image_reference, network_prefix) -> None:
        """记录 docker 可执行文件、镜像引用与网络前缀。

        Args:
            executable: docker CLI 路径。
            image_reference: 镜像引用（含 digest）。
            network_prefix: 工作区网络名前缀。
        """
        self.executable = executable
        self.image_reference = image_reference
        self.network_prefix = network_prefix

    def compile(self, command, mount, *, git_mirror_path=None):
        """按只读根、降权与非特权约束编译出容器创建 argv。

        Args:
            command: 运行时启动命令。
            mount: 工作区卷挂载。
            git_mirror_path: 忽略；测试不涉及 Git 镜像。

        Returns:
            RuntimeLaunchPlan 实例。
        """
        from workspace_runtime_agent.runtime import RuntimeLaunchPlan

        del git_mirror_path

        workspace_id = command.spec.workspace_id
        network = f"{self.network_prefix}-{workspace_id}"
        name = f"sm-ws-it-{workspace_id}-{command.lease.fencing_epoch}"
        argv = [self.executable, "create", "--name", name]
        for label in (
            "sm.workspace.managed=true",
            f"sm.workspace.id={workspace_id}",
            f"sm.runtime.id={command.lease.runtime_id}",
            f"sm.runtime.epoch={command.lease.fencing_epoch}",
            f"sm.runtime.placement_version={command.lease.placement_version}",
            f"sm.runtime.spec_sha256={command.spec_sha256}",
        ):
            argv.extend(("--label", label))
        argv.extend(
            (
                "--network",
                network,
                "--read-only",
                "--user",
                "101:101",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--pids-limit",
                "64",
                "--memory",
                "134217728",
                "--tmpfs",
                "/var/cache/nginx:rw,nosuid,nodev,size=16777216,uid=101,gid=101",
                "--tmpfs",
                "/var/run:rw,nosuid,nodev,size=1048576,uid=101,gid=101",
                "--tmpfs",
                "/tmp:rw,noexec,nosuid,nodev,size=1048576,uid=101,gid=101",
                "--health-cmd",
                "nginx -t",
                "--health-interval",
                "1s",
                "--health-timeout",
                "2s",
                "--health-retries",
                "5",
                self.image_reference,
            )
        )
        return RuntimeLaunchPlan(
            workspace_id=workspace_id,
            runtime_id=command.lease.runtime_id,
            image_reference=self.image_reference,
            fencing_epoch=command.lease.fencing_epoch,
            placement_version=command.lease.placement_version,
            spec_sha256=command.spec_sha256,
            container_name=name,
            network_name=network,
            argv=tuple(argv),
            volume_mount=mount,
        )


def workspace_start_payload(workspace_id):
    """按工作区标识派生一份独立的启动请求载荷并重算规格哈希。

    Args:
        workspace_id: 工作区标识。

    Returns:
        启动请求字典。
    """
    payload = copy.deepcopy(start_payload())
    payload["request_id"] = str(uuid.uuid4())
    payload["idempotency_key"] = f"docker-start-{workspace_id}"
    payload["lease"]["lease_id"] = str(uuid.uuid4())
    payload["lease"]["resource_id"] = workspace_id
    payload["lease"]["placement_id"] = str(uuid.uuid4())
    payload["lease"]["runtime_id"] = f"runtime-{workspace_id[:8]}"
    payload["spec"]["resource_id"] = workspace_id
    payload["spec"]["volume"]["volume_ref"] = f"resource-volume://{workspace_id}"
    payload["spec"]["base_path"] = "/"
    canonical = json.dumps(
        payload["spec"], ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode()
    payload["spec_sha256"] = hashlib.sha256(canonical).hexdigest()
    return payload


def workspace_stop_payload(start):
    """按启动载荷派生对应的停止请求载荷。

    Args:
        start: 已使用的启动请求字典。

    Returns:
        停止请求字典。
    """
    payload = stop_payload(
        lease_id=start["lease"]["lease_id"],
        placement_version=start["lease"]["placement_version"],
        idempotency_key=f"docker-stop-{start['spec']['resource_id']}",
    )
    payload["resource_id"] = start["spec"]["resource_id"]
    return payload


def production_workspace_start_payload(workspace_id):
    """派生贴近生产形态的启动载荷：code-server 镜像、限额、密钥挂载与 Git 环境变量。

    Args:
        workspace_id: 工作区标识。

    Returns:
        启动请求字典，规格哈希已按新规格重算。
    """
    payload = workspace_start_payload(workspace_id)
    spec = payload["spec"]
    spec["image_digest"] = CODE_SERVER_IMAGE.rsplit("@", 1)[-1]
    spec["resources"] = {
        "cpu_millicores": 1000,
        "cpu_weight": 100,
        "memory_high_bytes": 192 * 1024**2,
        "memory_max_bytes": 256 * 1024**2,
        "memory_swap_max_bytes": 0,
        "pids_max": 64,
        "nofile_max": 4096,
        "max_runtime_seconds": 3600,
    }
    spec["volume"].update({
        "tmpfs_bytes": 32 * 1024**2,
        "uid": 1000,
        "gid": 1000,
    })
    spec["io"] = {
        "read_bps": 1024**2,
        "write_bps": 1024**2,
        "read_iops": 100,
        "write_iops": 100,
    }
    spec["secret_files"] = [
        {
            "secret_ref": "plugin-secret://training-workspace/runtime/capability/e2e",
            "mount_path": "/run/secrets/workspace-capability",
            "mode": 0o400,
        },
        {
            "secret_ref": "plugin-secret://training-workspace/workspace-git/e2e-key",
            "mount_path": "/run/secrets/workspace-git/id_ed25519",
            "mode": 0o400,
        },
        {
            "secret_ref": "plugin-secret://training-workspace/workspace-git/e2e-host",
            "mount_path": "/run/secrets/workspace-git/known_hosts",
            "mode": 0o400,
        },
        {
            "secret_ref": "plugin-secret://training-workspace/runtime/inference-capability/e2e",
            "mount_path": "/run/secrets/workspace-inference-capability",
            "mode": 0o400,
        },
    ]
    spec["plugin_environment"].update({
        "SM_WORKSPACE_GIT_AUTHOR_NAME": "Tenon User 42",
        "SM_WORKSPACE_GIT_AUTHOR_EMAIL": "user-42@users.noreply.localhost",
        "SM_WORKSPACE_GIT_REMOTE_URL": "ssh://git@git.panel.example.com:443/team/repository.git",
    })
    spec["container_port"] = 8080
    canonical = json.dumps(
        spec, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode()
    payload["spec_sha256"] = hashlib.sha256(canonical).hexdigest()
    return payload


def docker(*args, check=True):
    """以固定超时与管道捕获方式执行 docker 命令。

    Args:
        *args: docker 命令行参数。
        check: 是否对非零退出码抛出异常。

    Returns:
        CompletedProcess 结果，标准输出与标准错误均被捕获。
    """
    return subprocess.run(
        args,
        check=check,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize("tool,image", [("pip", "python:3.11-slim"), ("npm", "node:24-alpine")])
def test_offline_package_caches_outside_user_home(tool, image):
    """验证 pip 与 npm 的离线包缓存在编译参数指定的目录中，不写入用户 home。"""
    from .test_agent_prepared_image_guard import command, compiler
    from workspace_runtime_agent.runtime import WorkspaceVolumeMount

    executable = shutil.which("docker")
    if not executable or docker(executable, "image", "inspect", image, check=False).returncode:
        pytest.skip("offline package tool image unavailable")
    start = command()
    workspace_id = start.spec.workspace_id
    plan = compiler().compile(start, WorkspaceVolumeMount(
        workspace_id=workspace_id, volume_ref=start.spec.volume.volume_ref,
        host_path=f"/srv/workspaces/{workspace_id}", io_device_path="/dev/sda",
        writer_epoch=start.lease.fencing_epoch,
    ))
    options = []
    for index, arg in enumerate(plan.argv):
        if arg in {"--env", "--tmpfs"}:
            value = plan.argv[index + 1]
            if value.startswith(("HOME=", "/tmp:", "/var/cache/tenon-build:")) or "=/var/cache/tenon-build/" in value:
                options.extend((arg, value))
    setup = """
set -eu
cd /tmp
"""
    if tool == "pip":
        setup += """
export PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_INDEX=1
test "$(pip cache dir)" = /var/cache/tenon-build/pip
printf 'from setuptools import setup\nsetup(name="offline_probe",version="1.0",py_modules=["probe"])\n' > setup.py
echo 'value=42' > probe.py
python setup.py -q sdist
pip install -q --no-build-isolation --no-deps --target /tmp/out dist/offline*tar.gz
test -f /tmp/out/probe.py
pip cache list | grep -q offline_probe
"""
    else:
        setup += """
test "$(npm config get cache)" = /var/cache/tenon-build/npm
echo '{"name":"offline-probe","version":"1.0.0"}' > package.json
npm pack --offline --ignore-scripts --silent
npm cache add --offline --ignore-scripts ./offline-probe-1.0.0.tgz
npm cache ls | grep -q offline-probe
"""
    setup += """
test ! -e "$HOME/.npm"
test ! -e "$HOME/.cache/pip"
"""
    result = docker(
        executable, "run", "--rm", "--pull=never", "--network=none", "--read-only",
        "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user=1000:1000",
        "--tmpfs", "/workspace/home:rw,uid=1000,gid=1000,mode=0700,size=1048576",
        *options, image, "/bin/sh", "-ec", setup, check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.asyncio
async def test_real_docker_production_plan_compiler_starts_code_server(tmp_path):
    """生产编译器的受限 argv 在真实 Docker 中启动已缓存的 code-server。"""
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_agent.runtime import (
        AgentRuntimePolicy,
        DockerRuntimePlanCompiler,
        RuntimeSecretMount,
        WorkspaceVolumeMount,
    )

    executable = shutil.which("docker")
    if executable is None:
        pytest.skip("Docker CLI is unavailable")
    if docker(executable, "info", check=False).returncode != 0:
        pytest.skip("Docker daemon is unavailable")
    if "@sha256:" not in CODE_SERVER_IMAGE:
        pytest.skip(
            "set WORKSPACE_RUNTIME_CODE_SERVER_TEST_IMAGE to a cached immutable image"
        )
    if docker(executable, "image", "inspect", CODE_SERVER_IMAGE, check=False).returncode != 0:
        pytest.skip("configured immutable code-server image is unavailable")

    workspace_id = str(uuid.uuid4())
    prefix = "sm-workspace-production-it"
    workspace_root = tmp_path / "workspaces"
    workspace_path = workspace_root / workspace_id
    for relative_path in (
        "project",
        "home",
        "code-server/config",
        "code-server/user-data",
        "code-server/extensions",
    ):
        path = workspace_path / relative_path
        path.mkdir(parents=True)
        path.chmod(0o777)
    project = workspace_path / "project"
    subprocess.run(["git", "init", "-b", "main", str(project)], check=True, capture_output=True)
    subprocess.run([
        "git", "-C", str(project), "-c", "user.name=Runtime Acceptance",
        "-c", "user.email=runtime@example.test", "commit", "--allow-empty", "-m", "Initial workspace",
    ], check=True, capture_output=True)
    subprocess.run([
        "git", "-C", str(project), "remote", "add", "origin",
        "ssh://git@git.panel.example.com:443/team/repository.git",
    ], check=True, capture_output=True)
    secret_root = tmp_path / "secrets"
    secret_directory = secret_root / workspace_id / "7"
    secret_directory.mkdir(parents=True)
    secret_paths = (
        secret_directory / "secret-0000",
        secret_directory / "secret-0001",
        secret_directory / "secret-0002",
        secret_directory / "secret-0003",
    )
    secret_paths[0].write_text("integration-capability\n", encoding="utf-8")
    secret_paths[1].write_text("integration-private-key\n", encoding="utf-8")
    secret_paths[2].write_text(
        "git.example.test ssh-ed25519 "
        "AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\n",
        encoding="utf-8",
    )
    secret_paths[3].write_text("integration-inference-capability\n", encoding="utf-8")
    for secret_path in secret_paths:
        secret_path.chmod(0o400)

    command = parse_runtime_start_command(
        production_workspace_start_payload(workspace_id)
    )
    compiler = DockerRuntimePlanCompiler(
        AgentRuntimePolicy(
            runtime_executable=executable,
            image_references=((command.spec.image_digest, CODE_SERVER_IMAGE),),
            network_name=prefix,
            workspace_root=str(workspace_root),
            secret_root=str(secret_root),
        )
    )
    plan = compiler.compile(
        command,
        WorkspaceVolumeMount(
            workspace_id=workspace_id,
            volume_ref=command.spec.volume.volume_ref,
            host_path=str(workspace_path),
            io_device_path="",
            writer_epoch=command.lease.fencing_epoch,
        ),
            secret_mounts=(
                RuntimeSecretMount(
                    host_path=secret_paths[0],
                    mount_path="/run/secrets/workspace-capability",
                    mode=0o400,
                ),
                RuntimeSecretMount(
                    host_path=secret_paths[1],
                    mount_path="/run/secrets/workspace-git/id_ed25519",
                    mode=0o400,
                ),
                RuntimeSecretMount(
                    host_path=secret_paths[2],
                    mount_path="/run/secrets/workspace-git/known_hosts",
                    mode=0o400,
                ),
                RuntimeSecretMount(
                    host_path=secret_paths[3],
                    mount_path="/run/secrets/workspace-inference-capability",
                    mode=0o400,
                ),
            ),
        )

    container_id = ""
    network_created = False
    try:
        docker(
            executable,
            "network",
            "create",
            "--label",
            "sm.workspace.network=true",
            "--label",
            f"sm.workspace.id={workspace_id}",
            plan.network_name,
        )
        network_created = True
        container_id = docker(*plan.argv).stdout.strip()
        docker(executable, "start", container_id)

        deadline = time.monotonic() + 30
        health = ""
        while time.monotonic() < deadline:
            health = docker(
                executable,
                "inspect",
                "--format",
                "{{.State.Health.Status}}",
                container_id,
            ).stdout.strip()
            if health == "healthy":
                break
            await asyncio.sleep(0.25)
        if health != "healthy":
            logs = docker(
                executable, "logs", container_id, check=False
            )
            health_log = docker(
                executable,
                "inspect",
                "--format",
                "{{json .State.Health.Log}}",
                container_id,
                check=False,
            )
            pytest.fail(
                "code-server did not become healthy; "
                f"stdout={logs.stdout[-4000:]!r} "
                f"stderr={logs.stderr[-4000:]!r} "
                f"health={health_log.stdout[-4000:]!r}"
            )
        assert "--read-only" in plan.argv
        assert "no-new-privileges" in plan.argv
        assert "--privileged" not in plan.argv
        probe = """
import os
from pathlib import Path
home = Path(os.environ["HOME"])
root = Path("/var/cache/tenon-build")
assert root.is_mount() and root.stat().st_dev != home.stat().st_dev
assert root.stat().st_mode & 0o777 == 0o700
for name in ("PIP_CACHE_DIR", "UV_CACHE_DIR", "NPM_CONFIG_CACHE", "GOCACHE"):
    path = Path(os.environ[name])
    assert path.parent == root
    path.mkdir(exist_ok=True)
    artifact = path / "test-cache"
    if artifact.exists():
        assert artifact.read_bytes() == b"x" * 1048576
    else:
        assert os.environ["PROBE"] == "write"
        artifact.write_bytes(b"x" * 1048576)
"""
        for mode in ("write", "reuse"):
            docker(executable, "exec", "-e", f"PROBE={mode}", container_id, "python3", "-c", probe)
        assert not list(workspace_path.rglob("test-cache"))
        # 生产架构中 code-server 容器不发布端口(由 egress proxy 通过
        # 127.0.0.1::{container_port} 发布)。容器 bridge IP 在 Docker
        # Desktop for Mac 上不能从宿主直接访问,因此在容器内验证
        # code-server 真实监听 8080 并提供 /healthz。
        health = docker(
            executable,
            "exec",
            container_id,
            "python3",
            "-c",
            (
                "import urllib.request; "
                "urllib.request.urlopen("
                "'http://127.0.0.1:8080/healthz', timeout=5).read(1)"
            ),
        )
        assert health.returncode == 0, health.stderr
    finally:
        if container_id:
            docker(executable, "rm", "--force", container_id, check=False)
        if network_created:
            docker(executable, "network", "rm", plan.network_name, check=False)


@pytest.mark.asyncio
async def test_real_docker_failure_restart_process_group_and_orphan_reconcile(tmp_path):
    """验证真实 Docker 下的幂等重启、强制停止、启动失败回滚与孤儿容器回收。"""
    from workspace_runtime_contracts import (
        parse_runtime_start_command,
        parse_runtime_stop_command,
    )
    from workspace_runtime_agent.adapters import (
        DockerRuntimeAdapter,
        RuntimeCommandError,
    )
    from workspace_runtime_agent.runtime import RuntimeLifecycleManager
    from workspace_runtime_agent.state import AgentStateStore

    executable = shutil.which("docker")
    if executable is None:
        pytest.skip("Docker CLI is unavailable")
    if docker(executable, "info", check=False).returncode != 0:
        pytest.skip("Docker daemon is unavailable")
    if docker(executable, "image", "inspect", NGINX_IMAGE, check=False).returncode != 0:
        pytest.skip("fixed integration image is unavailable")

    prefix = "sm-workspace-it"
    adapter = DockerRuntimeAdapter(
        runtime_executable=executable,
        network_prefix=prefix,
        command_timeout_seconds=20,
        health_timeout_seconds=20,
        health_poll_seconds=0.25,
        require_egress_proxy=False,
        observe_image_cache=True,
    )
    workspaces: set[str] = set()
    usage_reports = []

    async def report_volume_usage(workspace_id, fencing_epoch, usage):
        """记录用量上报调用，供后续断言次数与世代。"""
        usage_reports.append((workspace_id, fencing_epoch, dict(usage)))

    derived_image = None
    seed_container = None
    try:
        healthy_workspace = str(uuid.uuid4())
        workspaces.add(healthy_workspace)
        healthy_start = workspace_start_payload(healthy_workspace)
        healthy_start_command = parse_runtime_start_command(healthy_start)
        volume = IntegrationVolumeController(tmp_path / "volumes")
        compiler = IntegrationPlanCompiler(executable, NGINX_IMAGE, prefix)
        state_path = tmp_path / "healthy-agent.sqlite3"
        first_manager = RuntimeLifecycleManager(
            state=AgentStateStore(state_path),
            runtime=adapter,
            volumes=volume,
            compiler=compiler,
            clock=lambda: 1_752_355_200,
            report_volume_usage=report_volume_usage,
        )
        started = await first_manager.start(healthy_start_command)
        assert tuple(
            (item.cache_kind, item.result) for item in started.cache_observations
        ) == (("image", "hit"),)
        top = docker(executable, "top", started.container_id, "-eo", "pid,ppid,comm")
        assert len(top.stdout.splitlines()) >= 3

        restarted_manager = RuntimeLifecycleManager(
            state=AgentStateStore(state_path),
            runtime=adapter,
            volumes=volume,
            compiler=compiler,
            clock=lambda: 1_752_355_200,
            report_volume_usage=report_volume_usage,
        )
        resumed = await restarted_manager.start(healthy_start_command)
        assert resumed.reused is True
        assert resumed.container_id == started.container_id
        # nginx 测试镜像不含编辑器扩展，因此只有显式强制拆除才能证明容器
        # 被移除（安全保存路径会被阻断）。
        from workspace_runtime_agent.runtime import RuntimeStopSaveBlocked

        stop_request = workspace_stop_payload(healthy_start)
        with pytest.raises(RuntimeStopSaveBlocked):
            await restarted_manager.stop(parse_runtime_stop_command(stop_request))
        forced = await restarted_manager.stop(parse_runtime_stop_command({
            **stop_request, "reason": "admin_forced",
            "idempotency_key": f"docker-forced-stop-{healthy_workspace}",
        }))
        assert forced.forced_with_unsaved_risk
        await adapter.assert_absent(healthy_workspace, 7)
        assert docker(executable, "inspect", started.container_id, check=False).returncode != 0

        seed_container = docker(executable, "create", NGINX_IMAGE).stdout.strip()
        derived_image = docker(
            executable,
            "commit",
            "--change",
            'ENTRYPOINT ["/definitely-missing-entrypoint"]',
            seed_container,
        ).stdout.strip()
        docker(executable, "rm", "--force", seed_container)
        seed_container = None

        failing_workspace = str(uuid.uuid4())
        workspaces.add(failing_workspace)
        failing_start = workspace_start_payload(failing_workspace)
        failing_start_command = parse_runtime_start_command(failing_start)
        failing_volume = IntegrationVolumeController(tmp_path / "failing-volumes")
        failing_manager = RuntimeLifecycleManager(
            state=AgentStateStore(tmp_path / "failing-agent.sqlite3"),
            runtime=adapter,
            volumes=failing_volume,
            compiler=IntegrationPlanCompiler(executable, derived_image, prefix),
            clock=lambda: 1_752_355_200,
            report_volume_usage=report_volume_usage,
        )
        with pytest.raises((RuntimeCommandError, TimeoutError)):
            await failing_manager.start(failing_start_command)
        assert failing_volume.writer_epoch is None
        assert (
            AgentStateStore(tmp_path / "failing-agent.sqlite3")
            .get(failing_workspace)
            .state
            == "failed"
        )
        await adapter.assert_absent(failing_workspace, 7)

        orphan_workspace = str(uuid.uuid4())
        workspaces.add(orphan_workspace)
        orphan_start = workspace_start_payload(orphan_workspace)
        command = parse_runtime_start_command(orphan_start)
        orphan_volume = IntegrationVolumeController(tmp_path / "orphan-volumes")
        mount = await orphan_volume.fence_and_mount(command.spec, 7)
        orphan_plan = compiler.compile(command, mount)
        orphan = await adapter.start(orphan_plan)
        await adapter.wait_healthy(orphan)
        assert await adapter.reconcile({}) == (orphan_workspace,)
        await adapter.assert_absent(orphan_workspace, 7)
        assert len(usage_reports) == 4
        assert all(report[2]["generation"] >= 1 for report in usage_reports)
    finally:
        for workspace_id in workspaces:
            await adapter.stop_workspace(workspace_id, 2**31 - 1, 0)
        if seed_container:
            docker(executable, "rm", "--force", seed_container, check=False)
        if derived_image:
            docker(executable, "image", "rm", "--force", derived_image, check=False)
