"""Agent 启动前部署自检（fail-fast 门禁）。

Agent 依赖容器运行时启动 Workspace 运行时容器。有三类部署缺失若不在
启动时拦截，只会以晦涩形态在运行时 start 链中暴露（见 R21/R21b）：

1. IPC 卷未挂载到 IPC 根目录 —— Agent 在本地文件系统创建工作区 IPC
   纪元目录，运行时容器却从 Docker 卷挂载同路径，start 必然失败
   （docker start: cannot access path ... volume-subpath）；
2. PID 命名空间未与宿主共享 —— ``docker inspect`` 返回的宿主 PID 在
   Agent 的 ``/proc`` 中不可见，memory.high 应用必失败；
3. cgroup 命名空间未与宿主共享或 cgroupfs 只读挂载 —— 运行时容器
   的 cgroup 路径无法在 Agent 的 ``/sys/fs/cgroup`` 下解析，或
   memory.high 写入被 EROFS 拒绝。

因此启动时用一次性探针容器验证这三项能力；失败即抛
:class:`StartupGateError` 终止进程（宿主保持未就绪，Panel 不会误报
ready），错误信息给出可直接执行的修复命令。
"""

from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path
from typing import Protocol, Sequence

from .adapters import CommandResult, SubprocessCommandRunner

_PROBE_TIMEOUT_SECONDS = 30.0
_PROBE_CONTAINER_TTL_SECONDS = 30
_NAMESPACE_FIX = (
    "recreate the Agent with --pid host --cgroupns host "
    "(see deploy/workspace-runtime-agent/docker-compose.yml)"
)
_IPC_FIX = (
    "recreate the Agent with -v {volume}:{root} "
    "(see deploy/workspace-runtime-agent/docker-compose.yml)"
)


class StartupGateError(RuntimeError):
    """部署自检失败；消息包含可直接执行的修复路径。"""


class StartupProbeRunner(Protocol):
    """启动自检使用的有界命令执行器（与 adapters 同一契约）。"""

    async def run(self, argv: Sequence[str], *, timeout: float) -> CommandResult:
        """执行单条命令并返回有界输出结果。"""
        ...


def _validate_image_reference(image_reference: str) -> None:
    """校验启动探测镜像引用为有界、无空白的字符串。

    镜像引用后续会拼进 ``docker run`` 参数；超长或含空白会破坏命令边界，
    因此在执行探测前先行拒绝。

    Args:
        image_reference: 待校验的镜像引用（含 tag/digest 的完整形态）。

    Raises:
        StartupGateError: 引用为空、超过 512 字符或含空白字符。
    """
    if (
        not image_reference
        or len(image_reference) > 512
        or any(character.isspace() for character in image_reference)
    ):
        raise StartupGateError("startup probe image reference is invalid")


def _validate_volume_name(volume_name: str) -> None:
    """校验启动探测临时卷名不携带可被 docker 解释的元字符。

    卷名会用于 ``docker volume create``；冒号/空格/斜杠/NUL 会被卷命名
    规则或 shell 边界解释，执行探测前先行拒绝。

    Args:
        volume_name: 待校验的临时卷名。

    Raises:
        StartupGateError: 名称为空、超过 200 字符或含 ``:``, 空格, ``/``, NUL。
    """
    if not volume_name or len(volume_name) > 200 or any(
        character in volume_name for character in (":", " ", "/", "\x00")
    ):
        raise StartupGateError("startup probe volume name is invalid")


async def verify_host_runtime_namespace(
    *,
    docker_executable: str,
    image_reference: str,
    runner: StartupProbeRunner,
    proc_root: Path = Path("/proc"),
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    timeout_seconds: float = _PROBE_TIMEOUT_SECONDS,
) -> None:
    """验证宿主 PID 与 cgroup 命名空间对 Agent 可见且可写。

    用一个一次性探针容器（``sleep`` 占位、无网络）验证：
    ``docker inspect`` 得到的宿主 PID 在 Agent 的 ``/proc`` 中可见，
    该 PID 的统一 cgroup 路径可在 Agent 的 ``/sys/fs/cgroup`` 下
    解析，且 cgroupfs 可写（memory.high 以只试写能力方式打开）。
    这正是 ``_apply_memory_high`` 需要的能力；缺失时运行时 start
    会以 "cgroup identity unavailable / invalid" 或
    "memory.high could not be applied" 失败。

    :param docker_executable: docker CLI 绝对路径。
    :param image_reference: 本机必在的镜像引用（Agent 自身镜像）。
    :param runner: 有界命令执行器（测试注入用）。
    :param proc_root: ``/proc`` 根目录（测试注入用）。
    :param cgroup_root: cgroup v2 挂载根（测试注入用）。
    :param timeout_seconds: 单条 docker 命令超时。
    :raises StartupGateError: 探针容器无法创建/启动，或宿主 PID /
        统一 cgroup 路径不可见。
    """
    _validate_image_reference(image_reference)
    probe_name = f"sm-agent-nsprobe-{uuid.uuid4().hex}"
    created = await runner.run(
        (
            docker_executable,
            "create",
            "--name",
            probe_name,
            "--network",
            "none",
            image_reference,
            "sleep",
            str(_PROBE_CONTAINER_TTL_SECONDS),
        ),
        timeout=timeout_seconds,
    )
    if created.returncode != 0:
        raise StartupGateError(
            "host namespace probe container could not be created; "
            + _NAMESPACE_FIX
        )
    try:
        started = await runner.run(
            (docker_executable, "start", probe_name), timeout=timeout_seconds
        )
        if started.returncode != 0:
            raise StartupGateError(
                "host namespace probe container could not be started; "
                + _NAMESPACE_FIX
            )
        inspected = await runner.run(
            (
                docker_executable,
                "inspect",
                "--format",
                "{{.State.Pid}}",
                probe_name,
            ),
            timeout=timeout_seconds,
        )
        if inspected.returncode != 0:
            raise StartupGateError(
                "host namespace probe container state is unavailable; "
                + _NAMESPACE_FIX
            )
        pid_text = inspected.stdout.strip()
        if not pid_text.isdigit() or int(pid_text) < 2:
            raise StartupGateError(
                "host namespace probe container pid is invalid; "
                + _NAMESPACE_FIX
            )
        pid = int(pid_text)
        cgroup_file = proc_root / str(pid) / "cgroup"
        try:
            content = cgroup_file.read_text(encoding="ascii")
        except (OSError, UnicodeDecodeError) as error:
            raise StartupGateError(
                f"host PID {pid} is not visible in the Agent /proc "
                "(PID namespace is not shared); " + _NAMESPACE_FIX
            ) from error
        unified = [
            line.removeprefix("0::")
            for line in content.splitlines()
            if line.startswith("0::")
        ]
        if len(unified) != 1:
            raise StartupGateError(
                "probe container unified cgroup identity is invalid; "
                + _NAMESPACE_FIX
            )
        relative = Path(unified[0])
        if (
            not relative.is_absolute()
            or any(part in {".", ".."} for part in relative.parts)
        ):
            raise StartupGateError(
                "probe container unified cgroup path is invalid; "
                + _NAMESPACE_FIX
            )
        try:
            root = cgroup_root.resolve(strict=True)
            directory = root.joinpath(*relative.parts[1:]).resolve(strict=True)
            directory.relative_to(root)
        except (OSError, ValueError) as error:
            raise StartupGateError(
                "probe container cgroup directory is not visible under the "
                "Agent cgroup root (cgroup namespace is not shared); "
                + _NAMESPACE_FIX
            ) from error
        # 打开 memory.high（只试写能力，不落值）：cgroupfs 只读挂载时
        # open 即 EROFS，这正是 _apply_memory_high 会在运行时 start
        # 中失败的那一项能力（R21c：缺 -v /sys/fs/cgroup:rw）。
        high_path = directory / "memory.high"
        try:
            descriptor = os.open(high_path, os.O_WRONLY | os.O_NOFOLLOW)
            os.close(descriptor)
        except FileNotFoundError as error:
            raise StartupGateError(
                "memory controller is not available in the cgroup hierarchy "
                "(probe memory.high is missing); " + _NAMESPACE_FIX
            ) from error
        except OSError as error:
            raise StartupGateError(
                "cgroup filesystem is not writable in the Agent "
                f"(errno {error.errno}); recreate the Agent with "
                "-v /sys/fs/cgroup:/sys/fs/cgroup:rw "
                "(see deploy/workspace-runtime-agent/docker-compose.yml)"
            ) from error
    finally:
        await _best_effort_remove(docker_executable, probe_name, runner)


async def verify_ipc_volume_mount(
    *,
    docker_executable: str,
    image_reference: str,
    volume_name: str,
    ipc_root: Path,
    runner: StartupProbeRunner,
    timeout_seconds: float = _PROBE_TIMEOUT_SECONDS,
) -> None:
    """验证 IPC 卷确实挂载在 IPC 根目录上。

    在 ``ipc_root`` 写入一次性探针文件，再以 ``docker run`` 把该卷
    只读挂载进一次性容器并回读探针内容；内容一致才证明 Agent 写入
    ``ipc_root`` 的 IPC 纪元目录对运行时容器的 ``volume-subpath``
    挂载可见。缺失该挂载时，运行时 start 会以
    "cannot access path ... volume-subpath" 失败。

    :param docker_executable: docker CLI 绝对路径。
    :param image_reference: 本机必在的镜像引用（Agent 自身镜像）。
    :param volume_name: IPC 卷名（``WORKSPACE_RUNTIME_IPC_VOLUME_NAME``）。
    :param ipc_root: Agent IPC 根目录（探针文件落点）。
    :param runner: 有界命令执行器（测试注入用）。
    :param timeout_seconds: docker run 超时。
    :raises StartupGateError: 卷名/镜像引用非法，或回读内容与探针
        不一致（卷未挂载到 ``ipc_root``）。
    """
    _validate_image_reference(image_reference)
    _validate_volume_name(volume_name)
    if not ipc_root.is_absolute():
        raise StartupGateError("IPC root must be absolute")
    token = f"sm-ipc-mount-probe:{uuid.uuid4().hex}"
    probe_name = f".sm-ipc-mount-probe-{uuid.uuid4().hex}"
    probe_path = ipc_root / probe_name
    probe_path.write_text(token, encoding="ascii")
    probe_path.chmod(0o600)
    probe_container = f"sm-agent-ipcprobe-{uuid.uuid4().hex}"
    try:
        result = await runner.run(
            (
                docker_executable,
                "run",
                "--rm",
                "--name",
                probe_container,
                "--network",
                "none",
                "-v",
                f"{volume_name}:/sm_ipc_probe:ro",
                image_reference,
                "cat",
                f"/sm_ipc_probe/{probe_name}",
            ),
            timeout=timeout_seconds,
        )
        if result.returncode != 0 or result.stdout.rstrip("\n") != token:
            raise StartupGateError(
                f"IPC volume '{volume_name}' is not mounted at IPC root "
                f"'{ipc_root}': the Agent writes workspace IPC epoch "
                "directories to its local filesystem while runtime "
                "containers mount them from the Docker volume; "
                + _IPC_FIX.format(volume=volume_name, root=ipc_root)
            )
    finally:
        probe_path.unlink(missing_ok=True)


async def _best_effort_remove(
    docker_executable: str,
    container_name: str,
    runner: StartupProbeRunner,
) -> None:
    """清理探针容器；清理失败只告警级降级（不影响自检结论）。"""
    try:
        await runner.run(
            (docker_executable, "rm", "-f", container_name),
            timeout=_PROBE_TIMEOUT_SECONDS,
        )
    except (OSError, asyncio.TimeoutError):
        # 探针容器带 sleep 上限，即使清理失败也会在 TTL 内自行退出。
        pass
