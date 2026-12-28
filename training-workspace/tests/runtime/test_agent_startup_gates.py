"""Agent 启动前置门测试：宿主命名空间探针与 IPC 卷挂载校验。

覆盖共享 PID/可写 cgroup 通过路径，以及宿主 PID 不可见、cgroup 目录缺失、
内存控制器缺失、cgroupfs 只读、探针容器创建失败、镜像引用非法、卷未挂载、
探针内容不匹配、卷名非法等拒绝路径。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Sequence

import pytest

from workspace_runtime_agent.adapters import CommandResult
from workspace_runtime_agent.startup_gates import (
    StartupGateError,
    verify_host_runtime_namespace,
    verify_ipc_volume_mount,
)

IMAGE = "registry/tenon/workspace-runtime-agent@sha256:" + "a" * 64
DOCKER = "/usr/bin/docker"
VOLUME = "sm1214e_wsrt_ipc"
PROBE_PID = "1234"


def result(returncode=0, stdout="", stderr=""):
    """构造指定退出码与输出的命令结果。

    Args:
        returncode: 退出码。
        stdout: 标准输出内容。
        stderr: 标准错误内容。

    Returns:
        CommandResult 实例。
    """
    return CommandResult(returncode=returncode, stdout=stdout, stderr=stderr)


class FakeNamespaceRunner:
    """模拟 docker create/start/inspect/rm 的宿主命名空间探针调用。"""

    def __init__(self, *, inspect_pid: str = PROBE_PID, create_rc: int = 0):
        """初始化调用记录与可注入的探针返回值。

        Args:
            inspect_pid: inspect 阶段返回的探针进程号。
            create_rc: docker create 的退出码，非零模拟创建失败。
        """
        self.calls: list[tuple[str, ...]] = []
        self.inspect_pid = inspect_pid
        self.create_rc = create_rc

    async def run(self, argv: Sequence[str], *, timeout: float):
        """记录 argv 并按子命令返回模拟结果。

        Args:
            argv: 待执行的 docker 命令行。
            timeout: 执行超时秒数。

        Returns:
            对应 create/inspect 或其他子命令的模拟 CommandResult。
        """
        self.calls.append(tuple(argv))
        action = argv[1]
        if action == "create":
            return result(self.create_rc, stderr="create failed" if self.create_rc else "")
        if action == "inspect":
            return result(0, stdout=self.inspect_pid + "\n")
        return result(0)


class FakeIpcRunner:
    """模拟 IPC 卷探针：cat 从 ipc_root 回读（卷与 ipc_root 同底）。"""

    def __init__(self, *, ipc_root: Path | None = None, returncode: int = 0,
                 stdout: str | None = None, stderr: str = ""):
        """初始化调用记录与回读行为开关。

        Args:
            ipc_root: 模拟的 IPC 根目录；为 None 表示卷未挂载。
            returncode: 命令退出码。
            stdout: 直接指定的标准输出；给出时跳过真实回读。
            stderr: 直接指定的标准错误。
        """
        self.calls: list[tuple[str, ...]] = []
        self.ipc_root = ipc_root
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr

    async def run(self, argv: Sequence[str], *, timeout: float):
        """记录 argv，探针命令回读 ipc_root 下的文件，其余命令返回成功。

        Args:
            argv: 待执行的命令行。
            timeout: 执行超时秒数。

        Returns:
            模拟的 CommandResult。
        """
        self.calls.append(tuple(argv))
        if self.stdout is not None:
            return result(self.returncode, stdout=self.stdout, stderr=self.stderr)
        # 默认模拟：卷与 ipc_root 同一底层存储，回读探针文件内容。
        if "sm_ipc_probe" in " ".join(argv):
            if self.ipc_root is None:
                return result(
                    self.returncode,
                    stdout="",
                    stderr="cat: No such file or directory",
                )
            probe_name = argv[-1].rsplit("/", 1)[-1]
            probe_file = self.ipc_root / probe_name
            if not probe_file.is_file():
                return result(1, stderr=f"cat: {probe_name}: No such file or directory")
            return result(0, stdout=probe_file.read_text(encoding="ascii") + "\n")
        return result(0)


def _setup_namespace_fs(tmp_path: Path) -> tuple[Path, Path]:
    """在临时目录铺出 proc 与 cgroup 目录，返回二者根路径。

    Args:
        tmp_path: pytest 临时目录。

    Returns:
        ``(proc_root, cgroup_root)`` 二元组，其中 cgroup 已含探针容器的
        ``memory.high`` 文件。
    """
    proc_root = tmp_path / "proc"
    cgroup_root = tmp_path / "cgroup"
    (proc_root / PROBE_PID).mkdir(parents=True)
    (proc_root / PROBE_PID / "cgroup").write_text(
        "12:cpu:/\n0::/docker/abc123\n", encoding="ascii"
    )
    (cgroup_root / "docker" / "abc123").mkdir(parents=True)
    (cgroup_root / "docker" / "abc123" / "memory.high").write_text("max\n", encoding="ascii")
    return proc_root, cgroup_root


@pytest.mark.asyncio
async def test_namespace_gate_passes_with_shared_pid_and_writable_cgroup(tmp_path):
    """验证共享 PID 与可写 cgroup 时门通过，且探针容器走完 create/start/inspect/rm。"""
    proc_root, cgroup_root = _setup_namespace_fs(tmp_path)
    runner = FakeNamespaceRunner()
    await verify_host_runtime_namespace(
        docker_executable=DOCKER,
        image_reference=IMAGE,
        runner=runner,
        proc_root=proc_root,
        cgroup_root=cgroup_root,
    )
    actions = [call[1] for call in runner.calls]
    assert actions == ["create", "start", "inspect", "rm"]
    assert runner.calls[0][2:4] == ("--name", runner.calls[0][3])
    assert "--network" in runner.calls[0] and "none" in runner.calls[0]


@pytest.mark.asyncio
async def test_namespace_gate_fails_when_host_pid_invisible(tmp_path):
    """验证宿主 PID 不可见时报错并给出 --pid host 与 --cgroupns host 修复提示，且清理探针容器。"""
    proc_root, cgroup_root = _setup_namespace_fs(tmp_path)
    (proc_root / PROBE_PID / "cgroup").unlink()
    (proc_root / PROBE_PID).rmdir()
    runner = FakeNamespaceRunner()
    with pytest.raises(StartupGateError) as excinfo:
        await verify_host_runtime_namespace(
            docker_executable=DOCKER,
            image_reference=IMAGE,
            runner=runner,
            proc_root=proc_root,
            cgroup_root=cgroup_root,
        )
    message = str(excinfo.value)
    assert PROBE_PID in message
    assert "--pid host" in message and "--cgroupns host" in message
    # 探针容器必须被清理
    assert runner.calls[-1][1] == "rm" and runner.calls[-1][2] == "-f"


@pytest.mark.asyncio
async def test_namespace_gate_fails_when_cgroup_directory_missing(tmp_path):
    """验证 cgroup 目录缺失时报错并提示 --cgroupns host。"""
    proc_root, cgroup_root = _setup_namespace_fs(tmp_path)
    (cgroup_root / "docker" / "abc123" / "memory.high").unlink()
    (cgroup_root / "docker" / "abc123").rmdir()
    runner = FakeNamespaceRunner()
    with pytest.raises(StartupGateError) as excinfo:
        await verify_host_runtime_namespace(
            docker_executable=DOCKER,
            image_reference=IMAGE,
            runner=runner,
            proc_root=proc_root,
            cgroup_root=cgroup_root,
        )
    assert "--cgroupns host" in str(excinfo.value)


@pytest.mark.asyncio
async def test_namespace_gate_fails_when_memory_controller_absent(tmp_path):
    """验证 memory 控制器缺失时给出控制器不可用的明确报错。"""
    proc_root, cgroup_root = _setup_namespace_fs(tmp_path)
    (cgroup_root / "docker" / "abc123" / "memory.high").unlink()
    runner = FakeNamespaceRunner()
    with pytest.raises(StartupGateError) as excinfo:
        await verify_host_runtime_namespace(
            docker_executable=DOCKER,
            image_reference=IMAGE,
            runner=runner,
            proc_root=proc_root,
            cgroup_root=cgroup_root,
        )
    assert "memory controller is not available" in str(excinfo.value)


@pytest.mark.asyncio
@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="权限位探针对 root 无效（CAP_DAC_OVERRIDE 绕过）",
)
async def test_namespace_gate_fails_when_cgroupfs_readonly(tmp_path):
    """验证 cgroupfs 只读时报错并提示以 rw 挂载 /sys/fs/cgroup。"""
    proc_root, cgroup_root = _setup_namespace_fs(tmp_path)
    (cgroup_root / "docker" / "abc123" / "memory.high").chmod(0o444)
    try:
        runner = FakeNamespaceRunner()
        with pytest.raises(StartupGateError) as excinfo:
            await verify_host_runtime_namespace(
                docker_executable=DOCKER,
                image_reference=IMAGE,
                runner=runner,
                proc_root=proc_root,
                cgroup_root=cgroup_root,
            )
        message = str(excinfo.value)
        assert "cgroup filesystem is not writable" in message
        assert "/sys/fs/cgroup:/sys/fs/cgroup:rw" in message
    finally:
        (cgroup_root / "docker" / "abc123" / "memory.high").chmod(0o644)


@pytest.mark.asyncio
async def test_namespace_gate_fails_when_probe_container_create_fails(tmp_path):
    """验证探针容器创建失败时报错，且不发起多余的 rm。"""
    proc_root, cgroup_root = _setup_namespace_fs(tmp_path)
    runner = FakeNamespaceRunner(create_rc=125)
    with pytest.raises(StartupGateError) as excinfo:
        await verify_host_runtime_namespace(
            docker_executable=DOCKER,
            image_reference=IMAGE,
            runner=runner,
            proc_root=proc_root,
            cgroup_root=cgroup_root,
        )
    assert "--pid host" in str(excinfo.value)
    # 容器未创建成功时不发起 rm
    assert [call[1] for call in runner.calls] == ["create"]


@pytest.mark.asyncio
async def test_namespace_gate_rejects_invalid_image_reference(tmp_path):
    """验证镜像引用非法时在执行任何 docker 命令之前就拒绝。"""
    proc_root, cgroup_root = _setup_namespace_fs(tmp_path)
    runner = FakeNamespaceRunner()
    with pytest.raises(StartupGateError):
        await verify_host_runtime_namespace(
            docker_executable=DOCKER,
            image_reference="bad image ref",
            runner=runner,
            proc_root=proc_root,
            cgroup_root=cgroup_root,
        )
    assert runner.calls == []


@pytest.mark.asyncio
async def test_ipc_gate_passes_when_volume_backs_ipc_root(tmp_path):
    """验证 IPC 卷确实承载 ipc_root 时门通过，探针文件被清理。"""
    ipc_root = tmp_path / "ipc"
    ipc_root.mkdir(mode=0o700)
    runner = FakeIpcRunner(ipc_root=ipc_root)
    await verify_ipc_volume_mount(
        docker_executable=DOCKER,
        image_reference=IMAGE,
        volume_name=VOLUME,
        ipc_root=ipc_root,
        runner=runner,
    )
    assert len(runner.calls) == 1
    argv = runner.calls[0]
    assert argv[1] == "run" and "--rm" in argv
    assert f"{VOLUME}:/sm_ipc_probe:ro" in argv
    assert IMAGE in argv and argv[-1].startswith("/sm_ipc_probe/.sm-ipc-mount-probe-")
    # 探针文件已清理
    assert list(ipc_root.iterdir()) == []


@pytest.mark.asyncio
async def test_ipc_gate_fails_when_volume_not_mounted(tmp_path):
    """验证卷未挂载时给出卷名、目录与正确 -v 参数的修复提示。"""
    ipc_root = tmp_path / "ipc"
    ipc_root.mkdir(mode=0o700)
    runner = FakeIpcRunner(returncode=1, stderr="No such file or directory")
    with pytest.raises(StartupGateError) as excinfo:
        await verify_ipc_volume_mount(
            docker_executable=DOCKER,
            image_reference=IMAGE,
            volume_name=VOLUME,
            ipc_root=ipc_root,
            runner=runner,
        )
    message = str(excinfo.value)
    assert VOLUME in message and str(ipc_root) in message
    assert f"-v {VOLUME}:{ipc_root}" in message
    assert list(ipc_root.iterdir()) == []


@pytest.mark.asyncio
async def test_ipc_gate_fails_on_content_mismatch(tmp_path):
    """验证探针回读内容与预期不符时拒绝，并清理干净。"""
    ipc_root = tmp_path / "ipc"
    ipc_root.mkdir(mode=0o700)
    runner = FakeIpcRunner(stdout="sm-ipc-mount-probe:ffffffff\n")
    with pytest.raises(StartupGateError):
        await verify_ipc_volume_mount(
            docker_executable=DOCKER,
            image_reference=IMAGE,
            volume_name=VOLUME,
            ipc_root=ipc_root,
            runner=runner,
        )
    assert list(ipc_root.iterdir()) == []


@pytest.mark.asyncio
async def test_ipc_gate_rejects_invalid_volume_name_before_running(tmp_path):
    """验证卷名非法时在执行任何命令之前就拒绝。"""
    ipc_root = tmp_path / "ipc"
    ipc_root.mkdir(mode=0o700)
    runner = FakeIpcRunner(ipc_root=ipc_root)
    for bad_name in ("", "with space", "colon:name", "slash/name"):
        with pytest.raises(StartupGateError):
            await verify_ipc_volume_mount(
                docker_executable=DOCKER,
                image_reference=IMAGE,
                volume_name=bad_name,
                ipc_root=ipc_root,
                runner=runner,
            )
    assert runner.calls == []
