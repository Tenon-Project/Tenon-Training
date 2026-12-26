from __future__ import annotations

import asyncio
import json
import os
import re
import stat
from dataclasses import dataclass, replace
from pathlib import Path
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Protocol
from uuid import UUID

from .runtime import RuntimeLaunchPlan, RuntimeObservation, RuntimePolicyError
from .image_pull_progress import PullStreamSummary, aggregate_pull_stream
from .renderer_process import container_listener_source, namespace_identity, verify_listener


_CONTAINER_ID = re.compile(r"^[0-9a-f]{12,64}$")
_IMAGE_ID = re.compile(r"^sha256:[0-9a-f]{64}$")
_NETWORK_PREFIX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_OPEN_NOFOLLOW = os.O_NOFOLLOW


class RuntimeCommandError(RuntimeError):
    pass


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class _EgressProxyObservation:
    workspace_id: str
    container_id: str
    fencing_epoch: int
    spec_sha256: str
    running: bool
    container_port: int | None = None
    local_port: int | None = None


class CommandRunner(Protocol):
    async def run(
        self, argv: Sequence[str], *, timeout: float, input_bytes: bytes | None = None
    ) -> CommandResult: ...


class SubprocessCommandRunner:
    def __init__(self, *, maximum_output_bytes: int = 1024 * 1024) -> None:
        if maximum_output_bytes < 1024:
            raise ValueError("maximum_output_bytes is too small")
        self._maximum_output_bytes = maximum_output_bytes

    @staticmethod
    def validate(argv: Sequence[str]) -> tuple[str, ...]:
        normalized = tuple(argv)
        if not normalized or not all(isinstance(item, str) and item for item in normalized):
            raise RuntimeCommandError("runtime command argv is invalid")
        executable = Path(normalized[0])
        if not executable.is_absolute():
            raise RuntimeCommandError("runtime executable must be absolute")
        if executable.name in {"sh", "bash", "zsh", "dash", "fish"}:
            raise RuntimeCommandError("shell execution is forbidden")
        if any("\x00" in item for item in normalized):
            raise RuntimeCommandError("runtime command contains NUL")
        return normalized

    async def run(
        self, argv: Sequence[str], *, timeout: float, input_bytes: bytes | None = None
    ) -> CommandResult:
        normalized = self.validate(argv)
        if timeout <= 0:
            raise RuntimeCommandError("runtime command timeout is invalid")
        if input_bytes is not None and (type(input_bytes) is not bytes or len(input_bytes) > 64 * 1024):
            raise RuntimeCommandError("runtime command input exceeded limit")
        process = await asyncio.create_subprocess_exec(
            *normalized,
            stdin=asyncio.subprocess.PIPE if input_bytes is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        async def read_bounded(stream: asyncio.StreamReader) -> bytes:
            output = bytearray()
            while True:
                chunk = await stream.read(16 * 1024)
                if not chunk:
                    return bytes(output)
                output.extend(chunk)
                if len(output) > self._maximum_output_bytes:
                    raise RuntimeCommandError("runtime command output exceeded limit")

        async def write_input() -> None:
            if input_bytes is None:
                return
            assert process.stdin is not None
            try:
                process.stdin.write(input_bytes)
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                process.stdin.close()

        stdout_task = asyncio.create_task(read_bounded(process.stdout))
        stderr_task = asyncio.create_task(read_bounded(process.stderr))
        stdin_task = asyncio.create_task(write_input())
        try:
            stdout, stderr, returncode = await asyncio.wait_for(
                self._collect(process, stdout_task, stderr_task, stdin_task),
                timeout=timeout,
            )
        except BaseException:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            for task in (stdout_task, stderr_task, stdin_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(stdout_task, stderr_task, stdin_task, return_exceptions=True)

            async def discard(stream: asyncio.StreamReader) -> None:
                while await stream.read(16 * 1024):
                    pass

            try:
                async with asyncio.timeout(2):
                    await asyncio.gather(
                        discard(process.stdout), discard(process.stderr), process.wait(),
                        return_exceptions=True,
                    )
            except TimeoutError:
                pass
            raise
        return CommandResult(
            returncode=returncode,
            stdout=stdout.decode("utf-8", errors="replace"),
            stderr=stderr.decode("utf-8", errors="replace"),
        )

    @staticmethod
    async def _collect(process, stdout_task, stderr_task, stdin_task):
        stdout, stderr, returncode, _ = await asyncio.gather(
            stdout_task,
            stderr_task,
            process.wait(),
            stdin_task,
        )
        return stdout, stderr, returncode


class CgroupV2MemoryHighController:
    def __init__(
        self,
        *,
        proc_root: Path = Path("/proc"),
        cgroup_root: Path = Path("/sys/fs/cgroup"),
    ) -> None:
        if not proc_root.is_absolute() or not cgroup_root.is_absolute():
            raise RuntimePolicyError("cgroup controller roots must be absolute")
        self._proc_root = proc_root
        self._cgroup_root = cgroup_root

    def apply(self, *, container_id: str, pid: int, memory_high_bytes: int) -> None:
        if (
            re.fullmatch(r"[0-9a-f]{64}", container_id) is None
            or isinstance(pid, bool)
            or not 1 <= pid <= 2**31 - 1
            or isinstance(memory_high_bytes, bool)
            or not 1 <= memory_high_bytes <= 8 * 1024**3
        ):
            raise RuntimePolicyError("Runtime memory.high request is invalid")
        cgroup_file = self._proc_root / str(pid) / "cgroup"
        try:
            metadata = cgroup_file.lstat()
            content = cgroup_file.read_text(encoding="ascii")
        except (OSError, UnicodeDecodeError) as error:
            raise RuntimePolicyError("Runtime cgroup identity is unavailable") from error
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
            raise RuntimePolicyError("Runtime cgroup identity is invalid")
        unified = [
            line.removeprefix("0::")
            for line in content.splitlines()
            if line.startswith("0::")
        ]
        if len(unified) != 1:
            raise RuntimePolicyError("Runtime unified cgroup path is invalid")
        relative = Path(unified[0])
        if (
            not relative.is_absolute()
            or any(part in {".", ".."} for part in relative.parts)
            or container_id not in relative.as_posix()
        ):
            raise RuntimePolicyError("Runtime unified cgroup path is invalid")
        try:
            root = self._cgroup_root.resolve(strict=True)
            directory = root.joinpath(*relative.parts[1:]).resolve(strict=True)
            directory.relative_to(root)
        except (OSError, ValueError) as error:
            raise RuntimePolicyError("Runtime cgroup directory is invalid") from error
        maximum_path = directory / "memory.max"
        high_path = directory / "memory.high"
        try:
            maximum = maximum_path.read_text(encoding="ascii").strip()
            high_metadata = high_path.lstat()
        except (OSError, UnicodeDecodeError) as error:
            raise RuntimePolicyError("Runtime memory cgroup files are unavailable") from error
        if (
            not maximum.isascii()
            or not maximum.isdigit()
            or str(int(maximum)) != maximum
            or memory_high_bytes >= int(maximum)
            or stat.S_ISLNK(high_metadata.st_mode)
            or not stat.S_ISREG(high_metadata.st_mode)
        ):
            raise RuntimePolicyError("Runtime memory.high differs from memory.max")
        flags = os.O_WRONLY | os.O_CLOEXEC | os.O_TRUNC
        flags |= _OPEN_NOFOLLOW
        try:
            descriptor = os.open(high_path, flags)
            try:
                value = str(memory_high_bytes).encode("ascii")
                if os.write(descriptor, value) != len(value):
                    raise RuntimePolicyError("Runtime memory.high write was incomplete")
            finally:
                os.close(descriptor)
            applied = high_path.read_text(encoding="ascii").strip()
        except OSError as error:
            raise RuntimePolicyError("Runtime memory.high could not be applied") from error
        if applied != str(memory_high_bytes):
            raise RuntimePolicyError("Runtime memory.high verification failed")


class DockerRuntimeAdapter:
    def __init__(
        self,
        *,
        runtime_executable: str,
        network_prefix: str,
        runner: CommandRunner | None = None,
        command_timeout_seconds: float = 30,
        health_timeout_seconds: float = 60,
        health_poll_seconds: float = 0.25,
        require_egress_proxy: bool = True,
        observe_image_cache: bool = False,
        memory_high_controller: CgroupV2MemoryHighController | None = None,
        image_pull_lines: Callable[[], Awaitable[Iterable[str]]] | None = None,
    ) -> None:
        executable = Path(runtime_executable)
        if not executable.is_absolute() or executable.name not in {"docker", "podman"}:
            raise RuntimePolicyError("container runtime executable is invalid")
        if not _NETWORK_PREFIX.fullmatch(network_prefix):
            raise RuntimePolicyError("container network prefix is invalid")
        if command_timeout_seconds <= 0 or health_timeout_seconds <= 0:
            raise RuntimePolicyError("container runtime timeout is invalid")
        self._executable = str(executable)
        self._network_prefix = network_prefix
        self._runner = runner or SubprocessCommandRunner()
        self._command_timeout = command_timeout_seconds
        self._health_timeout = health_timeout_seconds
        self._health_poll = health_poll_seconds
        self._require_egress_proxy = bool(require_egress_proxy)
        self._observe_image_cache = bool(observe_image_cache)
        self._egress_network = f"{network_prefix}-egress"
        self._memory_high_controller = (
            memory_high_controller or CgroupV2MemoryHighController()
        )
        self._image_pull_lines = image_pull_lines

    async def fence_workspace(self, workspace_id: str, accepted_epoch: int) -> None:
        observations = await self._observations(workspace_id)
        proxies = (
            await self._egress_observations(workspace_id)
            if self._require_egress_proxy
            else ()
        )
        broker_containers = await self._companion_observations(
            workspace_id, "sm.workspace.inference_broker"
        )
        broker_proxies = await self._companion_observations(
            workspace_id, "sm.workspace.inference_egress_proxy"
        )
        for observation in observations:
            if observation.fencing_epoch >= accepted_epoch:
                raise RuntimePolicyError(
                    "refusing to fence a runtime with the same or newer epoch"
                )
        if any(item.fencing_epoch >= accepted_epoch for item in proxies):
            raise RuntimePolicyError(
                "refusing to fence an egress proxy with the same or newer epoch"
            )
        if any(item.fencing_epoch >= accepted_epoch for item in broker_containers + broker_proxies):
            raise RuntimePolicyError("refusing to fence a newer inference companion")
        for observation in observations:
            await self._terminate(observation.container_id, grace_seconds=10)
        for proxy in proxies:
            await self._terminate(proxy.container_id, grace_seconds=2)
        for companion in broker_containers + broker_proxies:
            await self._terminate(companion.container_id, grace_seconds=2)

    async def start(self, plan: RuntimeLaunchPlan) -> RuntimeObservation:
        self._validate_plan(plan)
        image_cache_hit = None
        if self._observe_image_cache:
            image_cache_hit = (
                plan.argv[2:3] == ("--pull=never",)
                or await self._image_cache_hit(plan.image_reference)
            )
        image_downloaded_bytes: int | None = None
        image_total_bytes: int | None = None
        await self._ensure_network(
            plan.workspace_id,
            plan.network_name,
            internal=self._require_egress_proxy,
        )
        container_ref = plan.container_name
        proxy_ref = plan.egress_proxy_name or ""
        broker_ref = plan.broker_name or ""
        broker_proxy_ref = plan.broker_egress_proxy_name or ""
        try:
            proxy_local_port = None
            if self._require_egress_proxy:
                await self._ensure_egress_network()
                proxy_ref, proxy_local_port = await self._start_egress_proxy(plan)
            if plan.broker_name is not None:
                broker_proxy_ref = await self._start_companion(
                    plan.broker_egress_proxy_argv,
                    action="start inference egress proxy",
                    connect_egress=True,
                )
                broker_ref = await self._start_companion(
                    plan.broker_argv,
                    action="start inference broker",
                    connect_egress=False,
                )
            created = await self._checked(plan.argv, action="create runtime")
            candidate = created.stdout.strip()
            if not _CONTAINER_ID.fullmatch(candidate):
                raise RuntimeCommandError("container runtime returned an invalid id")
            container_ref = candidate
            await self._before_runtime_start(plan, container_ref)
            await self._checked(
                (self._executable, "start", container_ref),
                action="start runtime",
            )
            await self._apply_memory_high(plan, container_ref)
            # 镜像未缓存时，`docker create` 已触发拉取；此处复检镜像大小，
            # 把最终字节数作为 miss 下载进度的近似值回传。真实逐层进度需要
            # 订阅 docker events 或 pull JSON 流，本机环境暂以最终大小为准。
            if image_cache_hit is False:
                pull_summary = await self._collect_pull_progress(plan.image_reference)
                if pull_summary is not None and pull_summary.total_bytes > 0:
                    image_total_bytes = pull_summary.total_bytes
                    image_downloaded_bytes = pull_summary.downloaded_bytes
                else:
                    image_total_bytes = await self._image_size_bytes(plan.image_reference)
                    image_downloaded_bytes = image_total_bytes
            observation = await self._wait_started_observation(
                plan,
                container_ref,
            )
            if proxy_local_port is not None:
                observation = replace(observation, local_port=proxy_local_port)
            if (
                observation.runtime_id != plan.runtime_id
                or observation.fencing_epoch != plan.fencing_epoch
                or observation.placement_version != plan.placement_version
                or observation.spec_sha256 != plan.spec_sha256
                or (
                    plan.container_port is not None
                    and (
                        observation.container_port != plan.container_port
                        or observation.local_port is None
                    )
                )
            ):
                raise RuntimePolicyError("started runtime labels do not match launch plan")
            return replace(
                observation,
                image_cache_hit=image_cache_hit,
                image_downloaded_bytes=image_downloaded_bytes,
                image_total_bytes=image_total_bytes,
            )
        except Exception:
            await self._best_effort_remove(container_ref)
            if proxy_ref:
                await self._best_effort_remove(proxy_ref)
            if broker_ref:
                await self._best_effort_remove(broker_ref)
            if broker_proxy_ref:
                await self._best_effort_remove(broker_proxy_ref)
            raise

    async def _before_runtime_start(
        self,
        plan: RuntimeLaunchPlan,
        container_ref: str,
    ) -> None:
        """Allow an environment adapter to finish bounded container wiring.

        Production has no extra wiring.  Keeping the hook between ``create``
        and ``start`` lets a test-only adapter establish a required network
        before an image entrypoint can issue any network request.
        """
        del plan, container_ref

    async def _apply_memory_high(
        self,
        plan: RuntimeLaunchPlan,
        container_ref: str,
    ) -> None:
        if plan.memory_high_bytes is None:
            return
        inspected = await self._checked(
            (
                self._executable,
                "inspect",
                "--format",
                "{{.State.Pid}}",
                container_ref,
            ),
            action="inspect Runtime PID for memory.high",
        )
        value = inspected.stdout.strip()
        if not value.isascii() or not value.isdigit() or str(int(value)) != value:
            raise RuntimePolicyError("Runtime PID for memory.high is invalid")
        if value == "0":
            # 容器在 start 与 inspect 之间已退出（入口脚本秒退、exec EAGAIN 等），
            # 此时没有 PID 可写 cgroup；必须显式报告容器未存活，而不是落到
            # 泛化的参数校验错误，掩盖真正的启动失败。
            raise RuntimePolicyError(
                "Runtime container is not running when applying memory.high; "
                "the container exited during startup (see container logs)"
            )
        self._memory_high_controller.apply(
            container_id=container_ref,
            pid=int(value),
            memory_high_bytes=plan.memory_high_bytes,
        )

    async def _image_cache_hit(self, image_reference: str) -> bool:
        inspected = await self._run(
            (
                self._executable,
                "image",
                "inspect",
                "--format",
                "{{.Id}}",
                image_reference,
            )
        )
        if inspected.returncode == 1:
            return False
        image_id = inspected.stdout.strip()
        if inspected.returncode != 0 or _IMAGE_ID.fullmatch(image_id) is None:
            raise RuntimeCommandError("container image cache inspection failed")
        return True

    async def _collect_pull_progress(
        self, image_reference: str
    ) -> PullStreamSummary | None:
        """订阅 ``docker pull`` 的 JSON-lines 流并聚合逐层进度。

        :param image_reference: 镜像引用。
        :returns: 聚合结果；未配置拉取流钩子或聚合失败时返回 None，
            调用方回退到 ``_image_size_bytes`` 近似值。
        """
        if self._image_pull_lines is None:
            return None
        try:
            lines = await self._image_pull_lines()
        except Exception:
            return None
        return aggregate_pull_stream(lines)

    async def _image_size_bytes(self, image_reference: str) -> int | None:
        """查询镜像拉取完成后的总字节数。

        `docker image inspect` 在 miss 拉取完成后返回 `Size` 字段；解析失败
        或镜像不存在时返回 None，不阻断启动流程。
        """
        inspected = await self._run(
            (
                self._executable,
                "image",
                "inspect",
                "--format",
                "{{.Size}}",
                image_reference,
            )
        )
        if inspected.returncode != 0:
            return None
        size_text = inspected.stdout.strip()
        if not size_text.isascii() or not size_text.isdigit() or str(int(size_text)) != size_text:
            return None
        return int(size_text)

    async def _wait_started_observation(
        self,
        plan: RuntimeLaunchPlan,
        container_ref: str,
    ) -> RuntimeObservation:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._command_timeout
        while True:
            observations = await self._observations(plan.workspace_id)
            matches = [
                item for item in observations if item.container_id == container_ref
            ]
            if len(matches) != 1:
                raise RuntimePolicyError(
                    "started runtime cannot be uniquely inspected"
                )
            observation = matches[0]
            if (
                plan.container_port is None
                or self._require_egress_proxy
                or observation.local_port is not None
            ):
                return observation
            if loop.time() >= deadline:
                raise RuntimePolicyError(
                    "runtime loopback port publication timed out"
                )
            await asyncio.sleep(self._health_poll)

    async def wait_healthy(self, observation: RuntimeObservation) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._health_timeout
        while True:
            current = await self.inspect_workspace(observation.workspace_id)
            if current is None or current.container_id != observation.container_id:
                raise RuntimePolicyError("runtime disappeared before becoming healthy")
            if current.healthy:
                return
            if loop.time() >= deadline:
                raise RuntimePolicyError("runtime health check timed out")
            await asyncio.sleep(self._health_poll)

    async def stop_workspace(
        self, workspace_id: str, fencing_epoch: int, grace_seconds: int
    ) -> None:
        observations = await self._observations(workspace_id)
        proxies = (
            await self._egress_observations(workspace_id)
            if self._require_egress_proxy
            else ()
        )
        broker_containers = await self._companion_observations(
            workspace_id, "sm.workspace.inference_broker"
        )
        broker_proxies = await self._companion_observations(
            workspace_id, "sm.workspace.inference_egress_proxy"
        )
        if any(item.fencing_epoch > fencing_epoch for item in observations):
            raise RuntimePolicyError("refusing to stop a newer runtime")
        if any(item.fencing_epoch > fencing_epoch for item in proxies):
            raise RuntimePolicyError("refusing to stop a newer egress proxy")
        if any(item.fencing_epoch > fencing_epoch for item in broker_containers + broker_proxies):
            raise RuntimePolicyError("refusing to stop a newer inference companion")
        for observation in observations:
            if observation.fencing_epoch > fencing_epoch:
                raise RuntimePolicyError("refusing to stop a newer runtime")
            await self._terminate(observation.container_id, grace_seconds=grace_seconds)
        for proxy in proxies:
            await self._terminate(proxy.container_id, grace_seconds=2)
        for companion in broker_containers + broker_proxies:
            await self._terminate(companion.container_id, grace_seconds=2)
        await self._remove_network(workspace_id)

    async def assert_absent(self, workspace_id: str, maximum_epoch: int) -> None:
        remaining = [
            item
            for item in await self._observations(workspace_id)
            if item.fencing_epoch <= maximum_epoch
        ]
        if remaining:
            raise RuntimePolicyError("fenced runtime still exists")
        if self._require_egress_proxy and any(
            item.fencing_epoch <= maximum_epoch
            for item in await self._egress_observations(workspace_id)
        ):
            raise RuntimePolicyError("fenced egress proxy still exists")
        if any(
            item.fencing_epoch <= maximum_epoch
            for item in (
                await self._companion_observations(workspace_id, "sm.workspace.inference_broker")
                + await self._companion_observations(workspace_id, "sm.workspace.inference_egress_proxy")
            )
        ):
            raise RuntimePolicyError("fenced inference companion still exists")

    async def verify_renderer_server(self, record, peer_pid: int, uid: int, gid: int) -> tuple[int, int] | None:
        observation = await self.inspect_workspace(record.workspace_id)
        if (
            observation is None or not observation.managed or not observation.running
            or observation.storage_recovery or observation.container_id != record.container_id
            or observation.runtime_id != record.runtime_id
            or observation.fencing_epoch != record.highest_fencing_epoch
            or observation.placement_version != record.placement_version
            or observation.spec_sha256 != record.spec_sha256
            or observation.container_port is None
        ):
            return None
        inspected = await self._checked(
            (self._executable, "inspect", "--format", "{{.State.Pid}}", observation.container_id),
            action="inspect renderer authority process",
        )
        value = inspected.stdout.strip()
        if not value.isascii() or not value.isdigit() or str(int(value)) != value or int(value) < 1:
            return None
        init_pid = int(value)
        identity = await asyncio.to_thread(
            verify_listener, container_id=observation.container_id,
            init_pid=init_pid, peer_pid=peer_pid, port=observation.container_port,
        )
        if identity is not None:
            return identity
        # Agent deliberately has no CAP_SYS_PTRACE. Read the exact listener
        # via the immutable runtime interpreter under the same workspace UID.
        if any(type(item) is not int or item < 0 for item in (uid, gid)):
            return None
        namespace = await asyncio.to_thread(
            namespace_identity, container_id=observation.container_id,
            init_pid=init_pid, peer_pid=peer_pid,
        )
        if namespace is None:
            return None
        ns_init, ns_peer, started = namespace
        checked = await self._checked((
            self._executable, "exec", "-i", "--user", f"{uid}:{gid}", "--workdir", "/",
            "--env", "LD_PRELOAD=", "--env", "LD_LIBRARY_PATH=", "--env", "PYTHONPATH=",
            observation.container_id, "/usr/bin/python3", "-I", "-S", "-",
            observation.container_id, str(ns_init), str(ns_peer), str(observation.container_port),
        ), action="verify renderer authority listener", input_bytes=container_listener_source().encode("utf-8"))
        try:
            if json.loads(checked.stdout) != [ns_peer, started]:
                return None
        except (TypeError, ValueError):
            return None
        current = await asyncio.to_thread(
            namespace_identity, container_id=observation.container_id,
            init_pid=init_pid, peer_pid=peer_pid,
        )
        return (peer_pid, started) if current == namespace else None

    async def inspect_workspace(self, workspace_id: str) -> RuntimeObservation | None:
        observations = await self._observations(workspace_id)
        if len(observations) > 1:
            raise RuntimePolicyError("multiple managed runtimes exist for one workspace")
        if not observations:
            return None
        observation = observations[0]
        if not self._require_egress_proxy:
            return observation
        proxies = await self._egress_observations(workspace_id)
        matches = [
            item
            for item in proxies
            if item.fencing_epoch == observation.fencing_epoch
            and item.spec_sha256 == observation.spec_sha256
        ]
        if len(matches) != 1 or matches[0].local_port is None:
            raise RuntimePolicyError("managed Runtime ingress proxy is unavailable")
        observation = replace(observation, local_port=matches[0].local_port)
        if observation.inference_broker_required:
            broker = await self._companion_observations(
                workspace_id, "sm.workspace.inference_broker"
            )
            egress = await self._companion_observations(
                workspace_id, "sm.workspace.inference_egress_proxy"
            )
            if (
                len(broker) != 1
                or len(egress) != 1
                or any(
                    item.fencing_epoch != observation.fencing_epoch
                    or item.spec_sha256 != observation.spec_sha256
                    or not item.running
                    for item in broker + egress
                )
            ):
                raise RuntimePolicyError("managed inference broker is unavailable")
        return observation

    async def reconcile(
        self, valid_bindings: Mapping[str, tuple[int, str]]
    ) -> tuple[str, ...]:
        observations = await self._observations(None)
        proxies = (
            await self._egress_observations(None)
            if self._require_egress_proxy
            else ()
        )
        broker_containers = await self._companion_observations(None, "sm.workspace.inference_broker")
        broker_proxies = await self._companion_observations(None, "sm.workspace.inference_egress_proxy")
        by_workspace: dict[str, list[RuntimeObservation]] = {}
        for observation in observations:
            by_workspace.setdefault(observation.workspace_id, []).append(observation)
        proxies_by_workspace: dict[str, list[_EgressProxyObservation]] = {}
        for proxy in proxies:
            proxies_by_workspace.setdefault(proxy.workspace_id, []).append(proxy)
        brokers_by_workspace: dict[str, list[_EgressProxyObservation]] = {}
        for companion in broker_containers:
            brokers_by_workspace.setdefault(companion.workspace_id, []).append(companion)
        broker_egress_by_workspace: dict[str, list[_EgressProxyObservation]] = {}
        for companion in broker_proxies:
            broker_egress_by_workspace.setdefault(companion.workspace_id, []).append(companion)
        removed: list[str] = []
        for workspace_id in sorted(
            set(by_workspace) | set(proxies_by_workspace)
            | set(brokers_by_workspace) | set(broker_egress_by_workspace)
        ):
            items = by_workspace.get(workspace_id, [])
            proxy_items = proxies_by_workspace.get(workspace_id, [])
            broker_items = brokers_by_workspace.get(workspace_id, [])
            broker_egress_items = broker_egress_by_workspace.get(workspace_id, [])
            companion_items = broker_items + broker_egress_items
            binding = valid_bindings.get(workspace_id)
            invalid = len(items) != 1 or binding is None
            if self._require_egress_proxy:
                invalid = invalid or len(proxy_items) != 1
            required_broker = len(items) == 1 and items[0].inference_broker_required
            if (required_broker and (len(broker_items) != 1 or len(broker_egress_items) != 1)) or (
                not required_broker and companion_items
            ):
                invalid = True
            if binding is not None and len(items) == 1:
                invalid = (
                    items[0].fencing_epoch != binding[0]
                    or items[0].spec_sha256 != binding[1]
                )
                if self._require_egress_proxy and len(proxy_items) == 1:
                    invalid = invalid or (
                        proxy_items[0].fencing_epoch != binding[0]
                        or proxy_items[0].spec_sha256 != binding[1]
                        or not proxy_items[0].running
                    )
                if required_broker and len(broker_items) == 1 and len(broker_egress_items) == 1:
                    invalid = invalid or any(
                        item.fencing_epoch != binding[0]
                        or item.spec_sha256 != binding[1]
                        or not item.running
                        for item in companion_items
                    )
            if invalid:
                for observation in items:
                    await self._terminate(observation.container_id, grace_seconds=0)
                for proxy in proxy_items:
                    await self._terminate(proxy.container_id, grace_seconds=0)
                for companion in companion_items:
                    await self._terminate(companion.container_id, grace_seconds=0)
                await self._remove_network(workspace_id)
                removed.append(workspace_id)
        return tuple(sorted(removed))

    def _validate_plan(self, plan: RuntimeLaunchPlan) -> None:
        UUID(plan.workspace_id)
        expected_network = f"{self._network_prefix}-{plan.workspace_id}"
        required = {
            "sm.workspace.managed=true",
            f"sm.workspace.id={plan.workspace_id}",
            f"sm.runtime.id={plan.runtime_id}",
            f"sm.runtime.epoch={plan.fencing_epoch}",
            f"sm.runtime.placement_version={plan.placement_version}",
            f"sm.runtime.spec_sha256={plan.spec_sha256}",
        }
        labels = {
            plan.argv[index + 1]
            for index, item in enumerate(plan.argv[:-1])
            if item == "--label"
        }
        if (
            len(plan.argv) < 3
            or plan.argv[0] != self._executable
            or plan.argv[1] != "create"
            or (plan.argv[-4:] != (plan.image_reference, "python3", "-I", "/opt/tenon-storage-recovery.py")
                if plan.storage_recovery else plan.argv[-1] != plan.image_reference)
            or ("sm.workspace.storage_recovery=true" in labels) != plan.storage_recovery
            or plan.network_name != expected_network
            or not required.issubset(labels)
        ):
            raise RuntimePolicyError("runtime launch plan is not compiler-bound")
        if plan.memory_high_bytes is not None:
            if (
                isinstance(plan.memory_high_bytes, bool)
                or not 1 <= plan.memory_high_bytes <= 8 * 1024**3
                or "--memory-reservation" not in plan.argv
                or plan.argv[plan.argv.index("--memory-reservation") + 1]
                != str(plan.memory_high_bytes)
                or "--memory" not in plan.argv
                or not plan.argv[plan.argv.index("--memory") + 1].isdigit()
                or plan.memory_high_bytes
                >= int(plan.argv[plan.argv.index("--memory") + 1])
            ):
                raise RuntimePolicyError("runtime memory.high plan is not compiler-bound")
        if plan.container_port is not None:
            publish_value = None
            if "--publish" in plan.argv:
                publish_index = plan.argv.index("--publish")
                if publish_index + 1 < len(plan.argv):
                    publish_value = plan.argv[publish_index + 1]
            invalid_publication = (
                publish_value is not None
                if self._require_egress_proxy
                else publish_value != f"127.0.0.1::{plan.container_port}"
            )
            if (
                f"sm.runtime.container_port={plan.container_port}" not in labels
                or invalid_publication
            ):
                raise RuntimePolicyError(
                    "runtime ingress isolation is not compiler-bound"
                )
        if self._require_egress_proxy:
            expected_proxy_name = f"sm-egress-{plan.workspace_id}-{plan.fencing_epoch}"
            proxy_argv = plan.egress_proxy_argv
            add_hosts = tuple(
                proxy_argv[index + 1]
                for index, item in enumerate(proxy_argv[:-1])
                if item == "--add-host"
            )
            expected_add_hosts = tuple(
                f"{host}:host-gateway"
                for host in (
                    plan.local_git_host_gateway_host,
                    plan.local_storage_host_gateway_host,
                )
                if host is not None
            )
            if expected_add_hosts:
                expected_add_hosts += ("host.docker.internal:host-gateway",)
            proxy_labels = {
                proxy_argv[index + 1]
                for index, item in enumerate(proxy_argv[:-1])
                if item == "--label"
            }
            required_proxy_labels = {
                "sm.workspace.egress_proxy=true",
                f"sm.workspace.id={plan.workspace_id}",
                f"sm.runtime.epoch={plan.fencing_epoch}",
                f"sm.runtime.spec_sha256={plan.spec_sha256}",
                f"sm.runtime.container_port={plan.container_port}",
            }
            forbidden = {
                "--privileged",
                "--cap-add",
                "--device",
                "--pid",
                "--ipc",
                "--uts",
                "--userns",
            }
            if (
                plan.egress_proxy_name != expected_proxy_name
                or len(proxy_argv) < 10
                or proxy_argv[0:2] != (self._executable, "create")
                or "--name" not in proxy_argv
                or proxy_argv[proxy_argv.index("--name") + 1] != expected_proxy_name
                or "--network" not in proxy_argv
                or proxy_argv[proxy_argv.index("--network") + 1] != plan.network_name
                or "--network-alias" not in proxy_argv
                or proxy_argv[proxy_argv.index("--network-alias") + 1]
                != "sm-egress-proxy"
                or "--publish" not in proxy_argv
                or proxy_argv[proxy_argv.index("--publish") + 1]
                != f"127.0.0.1::{plan.container_port}"
                or f"SM_INGRESS_TARGET_HOST={plan.container_name}" not in proxy_argv
                or f"SM_INGRESS_TARGET_PORT={plan.container_port}" not in proxy_argv
                or f"SM_INGRESS_LISTEN_PORT={plan.container_port}" not in proxy_argv
                or plan.image_reference not in proxy_argv
                or not required_proxy_labels.issubset(proxy_labels)
                or add_hosts != expected_add_hosts
                or forbidden.intersection(proxy_argv)
                or forbidden.intersection(plan.argv)
                or "--read-only" not in proxy_argv
                or "--cap-drop" not in proxy_argv
                or proxy_argv[proxy_argv.index("--cap-drop") + 1] != "ALL"
                or "no-new-privileges" not in proxy_argv
                or "--entrypoint" not in proxy_argv
                or proxy_argv[proxy_argv.index("--entrypoint") + 1] != "/usr/bin/env"
                or proxy_argv[proxy_argv.index(plan.image_reference) + 1] != "python3"
            ):
                raise RuntimePolicyError("egress proxy plan is not compiler-bound")
        broker_fields = (
            plan.broker_name, plan.broker_argv,
            plan.broker_egress_proxy_name, plan.broker_egress_proxy_argv,
        )
        if any(item for item in broker_fields) and not all(broker_fields):
            raise RuntimePolicyError("inference companion plan is incomplete")
        if plan.broker_name is not None:
            for argv, name, label, alias in (
                (plan.broker_argv, plan.broker_name, "sm.workspace.inference_broker=true", "sm-inference-broker"),
                (plan.broker_egress_proxy_argv, plan.broker_egress_proxy_name, "sm.workspace.inference_egress_proxy=true", "sm-inference-egress"),
            ):
                labels = {argv[index + 1] for index, item in enumerate(argv[:-1]) if item == "--label"}
                if (
                    argv[0:2] != (self._executable, "create")
                    or "--name" not in argv or argv[argv.index("--name") + 1] != name
                    or "--network" not in argv or argv[argv.index("--network") + 1] != plan.network_name
                    or "--network-alias" not in argv or argv[argv.index("--network-alias") + 1] != alias
                    or label not in labels or f"sm.workspace.id={plan.workspace_id}" not in labels
                    or f"sm.runtime.epoch={plan.fencing_epoch}" not in labels
                    or "--privileged" in argv or "--cap-add" in argv or "--read-only" not in argv
                    or "no-new-privileges" not in argv or "--no-healthcheck" not in argv
                ):
                    raise RuntimePolicyError("inference companion plan is not compiler-bound")

    async def _ensure_network(
        self,
        workspace_id: str,
        network_name: str,
        *,
        internal: bool,
    ) -> None:
        format_value = "{{json .}}" if internal else "{{json .Labels}}"
        inspected = await self._run(
            (
                self._executable,
                "network",
                "inspect",
                "--format",
                format_value,
                network_name,
            )
        )
        if inspected.returncode != 0:
            await self._checked(
                (
                    self._executable,
                    "network",
                    "create",
                    "--driver",
                    "bridge",
                    *(("--internal",) if internal else ()),
                    "--label",
                    "sm.workspace.network=true",
                    "--label",
                    f"sm.workspace.id={workspace_id}",
                    network_name,
                ),
                action="create workspace network",
            )
            return
        try:
            value = json.loads(inspected.stdout)
            if internal:
                labels = value["Labels"]
                if value.get("Internal") is not True:
                    raise RuntimePolicyError("workspace network must be internal")
            else:
                labels = value
        except (KeyError, TypeError, json.JSONDecodeError) as error:
            raise RuntimePolicyError("workspace network labels are invalid") from error
        if not isinstance(labels, dict) or labels.get("sm.workspace.network") != "true" or labels.get("sm.workspace.id") != workspace_id:
            raise RuntimePolicyError("workspace network is not Agent-managed")

    async def _ensure_egress_network(self) -> None:
        inspected = await self._run((
            self._executable,
            "network",
            "inspect",
            "--format",
            "{{json .}}",
            self._egress_network,
        ))
        if inspected.returncode != 0:
            created = await self._run((
                self._executable,
                "network",
                "create",
                "--driver",
                "bridge",
                "--label",
                "sm.workspace.egress_network=true",
                self._egress_network,
            ))
            if created.returncode == 0:
                return
            inspected = await self._run((
                self._executable,
                "network",
                "inspect",
                "--format",
                "{{json .}}",
                self._egress_network,
            ))
            if inspected.returncode != 0:
                raise RuntimeCommandError(
                    "container runtime could not create managed egress network"
                )
        try:
            value = json.loads(inspected.stdout)
            labels = value["Labels"]
        except (KeyError, TypeError, json.JSONDecodeError) as error:
            raise RuntimePolicyError("managed egress network inspection is invalid") from error
        if (
            value.get("Internal") is not False
            or not isinstance(labels, dict)
            or labels.get("sm.workspace.egress_network") != "true"
        ):
            raise RuntimePolicyError("managed egress network is invalid")

    async def _start_egress_proxy(
        self, plan: RuntimeLaunchPlan
    ) -> tuple[str, int]:
        created = await self._checked(
            plan.egress_proxy_argv,
            action="create egress proxy",
        )
        container_id = created.stdout.strip()
        if not _CONTAINER_ID.fullmatch(container_id):
            raise RuntimeCommandError("container runtime returned an invalid egress proxy id")
        await self._checked((
            self._executable,
            "network",
            "connect",
            self._egress_network,
            container_id,
        ), action="connect egress proxy network")
        await self._checked(
            (self._executable, "start", container_id),
            action="start egress proxy",
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._command_timeout
        while True:
            observations = await self._egress_observations(plan.workspace_id)
            matches = [
                item for item in observations if item.container_id == container_id
            ]
            if (
                len(matches) != 1
                or not matches[0].running
                or matches[0].fencing_epoch != plan.fencing_epoch
                or matches[0].spec_sha256 != plan.spec_sha256
                or matches[0].container_port != plan.container_port
            ):
                raise RuntimePolicyError("started egress proxy cannot be verified")
            if matches[0].local_port is not None:
                return container_id, matches[0].local_port
            if loop.time() >= deadline:
                raise RuntimePolicyError(
                    "runtime ingress proxy port publication timed out"
                )
            await asyncio.sleep(self._health_poll)

    async def _start_companion(
        self, argv: tuple[str, ...], *, action: str, connect_egress: bool,
    ) -> str:
        created = await self._checked(argv, action=f"create {action}")
        container_id = created.stdout.strip()
        if not _CONTAINER_ID.fullmatch(container_id):
            raise RuntimeCommandError("container runtime returned an invalid inference companion id")
        try:
            if connect_egress:
                await self._checked(
                    (self._executable, "network", "connect", self._egress_network, container_id),
                    action=f"connect {action} network",
                )
            await self._checked((self._executable, "start", container_id), action=action)
            state = await self._checked(
                (self._executable, "inspect", "--format", "{{json .State}}", container_id),
                action=f"inspect {action}",
            )
            try:
                payload = json.loads(state.stdout)
                running = payload["Running"] is True
                exit_code = int(payload["ExitCode"])
            except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
                raise RuntimePolicyError("inference companion startup state is invalid") from error
            if not running:
                logs = await self._run(
                    (self._executable, "logs", "--tail", "20", container_id)
                )
                detail = " ".join((logs.stdout or logs.stderr).split())[:256]
                suffix = f": {detail}" if detail else ""
                raise RuntimeCommandError(
                    f"inference companion exited during {action}: exit {exit_code}{suffix}"
                )
            return container_id
        except Exception:
            await self._best_effort_remove(container_id)
            raise

    async def _companion_observations(
        self, workspace_id: str | None, label_name: str,
    ) -> tuple[_EgressProxyObservation, ...]:
        if label_name not in {"sm.workspace.inference_broker", "sm.workspace.inference_egress_proxy"}:
            raise RuntimePolicyError("inference companion label is invalid")
        argv = [self._executable, "ps", "-a", "--no-trunc", "--filter", f"label={label_name}=true"]
        if workspace_id is not None:
            UUID(workspace_id)
            argv.extend(("--filter", f"label=sm.workspace.id={workspace_id}"))
        argv.extend(("--format", "{{.ID}}"))
        listed = await self._checked(tuple(argv), action="list inference companions")
        result: list[_EgressProxyObservation] = []
        for container_id in tuple(item for item in listed.stdout.splitlines() if item):
            if not _CONTAINER_ID.fullmatch(container_id):
                raise RuntimePolicyError("container runtime returned an invalid inference companion id")
            inspected = await self._checked((self._executable, "inspect", "--format", "{{json .}}", container_id), action="inspect inference companion")
            try:
                payload = json.loads(inspected.stdout)
                labels = payload["Config"]["Labels"]
                item = _EgressProxyObservation(
                    workspace_id=labels["sm.workspace.id"], container_id=payload["Id"],
                    fencing_epoch=int(labels["sm.runtime.epoch"]), spec_sha256=labels["sm.runtime.spec_sha256"],
                    running=bool(payload["State"]["Running"]),
                )
                UUID(item.workspace_id)
                if item.container_id != container_id or labels.get(label_name) != "true" or not re.fullmatch(r"[0-9a-f]{64}", item.spec_sha256):
                    raise ValueError("inference companion identity differs")
            except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
                raise RuntimePolicyError("managed inference companion inspection is invalid") from error
            result.append(item)
        return tuple(result)

    async def _egress_observations(
        self,
        workspace_id: str | None,
    ) -> tuple[_EgressProxyObservation, ...]:
        argv = [
            self._executable,
            "ps",
            "-a",
            "--no-trunc",
            "--filter",
            "label=sm.workspace.egress_proxy=true",
        ]
        if workspace_id is not None:
            UUID(workspace_id)
            argv.extend(("--filter", f"label=sm.workspace.id={workspace_id}"))
        argv.extend(("--format", "{{.ID}}"))
        listed = await self._checked(tuple(argv), action="list egress proxies")
        ids = tuple(item for item in listed.stdout.splitlines() if item)
        if any(not _CONTAINER_ID.fullmatch(item) for item in ids):
            raise RuntimePolicyError("container runtime returned an invalid egress proxy id")
        result = []
        for container_id in ids:
            inspected = await self._checked(
                (self._executable, "inspect", "--format", "{{json .}}", container_id),
                action="inspect egress proxy",
            )
            try:
                value = json.loads(inspected.stdout)
                labels = value["Config"]["Labels"]
                item = _EgressProxyObservation(
                    workspace_id=labels["sm.workspace.id"],
                    container_id=value["Id"],
                    fencing_epoch=int(labels["sm.runtime.epoch"]),
                    spec_sha256=labels["sm.runtime.spec_sha256"],
                    running=bool(value["State"]["Running"]),
                    container_port=int(labels["sm.runtime.container_port"]),
                )
                ports = value["NetworkSettings"]["Ports"]
                bindings = ports.get(f"{item.container_port}/tcp", [])
                if not isinstance(bindings, list) or len(bindings) > 1:
                    raise ValueError("egress proxy ingress binding is invalid")
                if bindings:
                    binding = bindings[0]
                    if binding.get("HostIp") != "127.0.0.1":
                        raise ValueError("egress proxy ingress is not loopback-bound")
                    local_port = int(binding["HostPort"])
                    if not 1 <= local_port <= 65535:
                        raise ValueError("egress proxy ingress port is invalid")
                    item = replace(item, local_port=local_port)
                UUID(item.workspace_id)
                if (
                    item.container_id != container_id
                    or labels.get("sm.workspace.egress_proxy") != "true"
                    or not re.fullmatch(r"[0-9a-f]{64}", item.spec_sha256)
                ):
                    raise ValueError("egress proxy identity differs")
            except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
                raise RuntimePolicyError("managed egress proxy inspection is invalid") from error
            result.append(item)
        return tuple(result)

    async def _observations(
        self, workspace_id: str | None
    ) -> tuple[RuntimeObservation, ...]:
        argv = [
            self._executable,
            "ps",
            "-a",
            "--no-trunc",
            "--filter",
            "label=sm.workspace.managed=true",
        ]
        if workspace_id is not None:
            UUID(workspace_id)
            argv.extend(("--filter", f"label=sm.workspace.id={workspace_id}"))
        argv.extend(("--format", "{{.ID}}"))
        listed = await self._checked(tuple(argv), action="list runtimes")
        container_ids = tuple(item for item in listed.stdout.splitlines() if item)
        if any(not _CONTAINER_ID.fullmatch(item) for item in container_ids):
            raise RuntimePolicyError("container runtime returned an invalid container id")
        observations = [await self._inspect(container_id) for container_id in container_ids]
        return tuple(observations)

    async def _inspect(self, container_id: str) -> RuntimeObservation:
        result = await self._checked(
            (self._executable, "inspect", "--format", "{{json .}}", container_id),
            action="inspect runtime",
        )
        try:
            payload = json.loads(result.stdout)
            labels = payload["Config"]["Labels"]
            state = payload["State"]
            actual_id = payload["Id"]
            workspace_id = labels["sm.workspace.id"]
            managed = labels["sm.workspace.managed"] == "true"
            runtime_id = labels["sm.runtime.id"]
            epoch = int(labels["sm.runtime.epoch"])
            placement_version = int(labels["sm.runtime.placement_version"])
            spec_sha256 = labels["sm.runtime.spec_sha256"]
            broker_required = labels.get("sm.workspace.inference_broker_required", "false")
            if broker_required not in {"true", "false"}:
                raise ValueError("inference broker label is invalid")
            recovery = labels.get("sm.workspace.storage_recovery", "false")
            if recovery not in {"true", "false"}:
                raise ValueError("storage recovery label is invalid")
            container_port_text = labels.get("sm.runtime.container_port")
            container_port = (
                int(container_port_text)
                if container_port_text is not None
                else None
            )
            running = bool(state["Running"])
            local_port = None
            if container_port is not None:
                if not 1 <= container_port <= 65535:
                    raise ValueError("runtime port is invalid")
                if not self._require_egress_proxy:
                    ports = payload["NetworkSettings"]["Ports"]
                    if not isinstance(ports, dict):
                        raise ValueError("runtime port bindings are invalid")
                    port_key = f"{container_port}/tcp"
                    if running and port_key not in ports:
                        raise ValueError("running runtime port binding is missing")
                    bindings = ports.get(port_key, [])
                    if not isinstance(bindings, list) or len(bindings) > 1:
                        raise ValueError("runtime port binding is invalid")
                    if bindings:
                        binding = bindings[0]
                        if binding.get("HostIp") != "127.0.0.1":
                            raise ValueError("runtime port is not loopback-bound")
                        local_port = int(binding["HostPort"])
                        if not 1 <= local_port <= 65535:
                            raise ValueError("runtime port is invalid")
            health = state.get("Health", {}).get("Status")
            healthy = running and health == "healthy"
            UUID(workspace_id)
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise RuntimePolicyError("managed runtime inspection is invalid") from error
        if actual_id != container_id or not managed:
            raise RuntimePolicyError("managed runtime identity is invalid")
        if not re.fullmatch(r"[0-9a-f]{64}", spec_sha256):
            raise RuntimePolicyError("managed runtime spec hash is invalid")
        return RuntimeObservation(
            workspace_id=workspace_id,
            container_id=container_id,
            runtime_id=runtime_id,
            fencing_epoch=epoch,
            placement_version=placement_version,
            spec_sha256=spec_sha256,
            healthy=healthy,
            managed=True,
            running=running,
            container_port=container_port,
            local_port=local_port,
            inference_broker_required=broker_required == "true",
            storage_recovery=recovery == "true",
        )

    async def _terminate(self, container_id: str, *, grace_seconds: int) -> None:
        grace = max(0, min(grace_seconds, 300))
        stopped = await self._run(
            (self._executable, "stop", "--time", str(grace), container_id)
        )
        if stopped.returncode != 0:
            await self._run((self._executable, "kill", container_id))
        removed = await self._run((self._executable, "rm", "--force", container_id))
        if removed.returncode != 0:
            await self._confirm_container_absent(container_id)

    async def _confirm_container_absent(self, container_id: str) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._command_timeout
        while True:
            result = await self._run(
                (
                    self._executable,
                    "ps",
                    "-aq",
                    "--no-trunc",
                    "--filter",
                    f"id={container_id}",
                    "--format",
                    "{{.ID}}",
                )
            )
            if result.returncode != 0:
                raise RuntimeCommandError(
                    "container runtime could not confirm runtime removal"
                )
            remaining = tuple(item for item in result.stdout.splitlines() if item)
            if not remaining:
                return
            if remaining != (container_id,):
                raise RuntimePolicyError(
                    "container runtime removal check returned an invalid id"
                )
            if loop.time() >= deadline:
                raise RuntimeCommandError("container runtime could not remove runtime")
            await asyncio.sleep(self._health_poll)

    async def _best_effort_remove(self, container_ref: str) -> None:
        try:
            await self._run((self._executable, "rm", "--force", container_ref))
        except Exception:
            return

    async def _remove_network(self, workspace_id: str) -> None:
        network_name = f"{self._network_prefix}-{workspace_id}"
        result = await self._run(
            (self._executable, "network", "rm", network_name)
        )
        if result.returncode != 0 and "not found" not in result.stderr.lower():
            raise RuntimeCommandError("container runtime could not remove network")

    async def _checked(
        self, argv: Sequence[str], *, action: str, input_bytes: bytes | None = None
    ) -> CommandResult:
        result = (await self._run(argv) if input_bytes is None else
                  await self._runner.run(argv, timeout=self._command_timeout, input_bytes=input_bytes))
        if result.returncode != 0:
            detail = " ".join(result.stderr.split())[:256]
            suffix = f": {detail}" if detail else ""
            raise RuntimeCommandError(
                f"container runtime failed to {action}: exit {result.returncode}{suffix}"
            )
        return result

    async def _run(self, argv: Sequence[str]) -> CommandResult:
        return await self._runner.run(argv, timeout=self._command_timeout)
