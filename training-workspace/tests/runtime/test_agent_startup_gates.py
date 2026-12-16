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
    return CommandResult(returncode=returncode, stdout=stdout, stderr=stderr)


class FakeNamespaceRunner:
    """模拟 docker create/start/inspect/rm 的宿主命名空间探针调用。"""

    def __init__(self, *, inspect_pid: str = PROBE_PID, create_rc: int = 0):
        self.calls: list[tuple[str, ...]] = []
        self.inspect_pid = inspect_pid
        self.create_rc = create_rc

    async def run(self, argv: Sequence[str], *, timeout: float):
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
        self.calls: list[tuple[str, ...]] = []
        self.ipc_root = ipc_root
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr

    async def run(self, argv: Sequence[str], *, timeout: float):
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
