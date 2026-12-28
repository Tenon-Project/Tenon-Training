"""有界的、宿主本地的不可变 Runtime 镜像缓存准备。

本模块刻意只做缓存。调用方是已通过认证、且 Panel 已完成宿主选择与镜像准入校验
之后的 Agent 控制路由。它从不领取运行时租约、不挂载用户卷、也不启动容器。
"""
from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .adapters import CommandRunner

# 镜像摘要与镜像引用的形态约束。
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_REFERENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?")
# 内部架构名到 Docker --platform 值的映射。
_PLATFORM = {"x86_64": "amd64", "arm64": "arm64", "loongarch64": "loong64"}
# 多种拼写到统一内部架构名的归一化映射。
_ARCH = {"x86_64": "x86_64", "amd64": "x86_64", "arm64": "arm64", "aarch64": "arm64",
         "loongarch64": "loongarch64", "loong64": "loongarch64"}


class RuntimeImagePreparationError(ValueError):
    """固定且不含敏感信息的策略或缓存检查失败错误。"""

    def __init__(self, code: str):
        """以稳定的错误码构造异常，错误码本身即异常消息。"""
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class RuntimeImagePreparationStatus:
    """单个镜像摘要在指定架构上的缓存准备状态。"""

    image_digest: str
    architecture: str
    state: str
    error_code: str | None = None

    def to_dict(self) -> dict[str, object]:
        """转为可上报的状态字典。"""
        return {"image_digest": self.image_digest, "architecture": self.architecture,
                "state": self.state, "error_code": self.error_code}


class RuntimeImagePreparer:
    """单宿主缓存调度器，按摘要对进行中的拉取去重。

    Agent 私有状态随 Agent 进程生命周期存在，因此 Gateway 重连不会丢失它。Agent
    重启后会重新校验真实的 Docker 缓存。这里不持久化「已就绪」标记：每次就绪查询
    都会重新检查缓存。
    """

    def __init__(self, *, runtime_executable: str, architecture: str,
                 reference_for_digest: Callable[[str], str | None], runner: CommandRunner,
                 inspect_timeout_seconds: float = 5, pull_timeout_seconds: float = 600,
                 retry_cooldown_seconds: float = 15, monotonic: Callable[[], float] = time.monotonic) -> None:
        """校验可执行文件、架构与各类超时，并初始化调度状态。

        Args:
            runtime_executable: docker 或 podman 的绝对路径。
            architecture: 宿主架构，须属于 _ARCH 的键集合。
            reference_for_digest: 由摘要反查完整镜像引用的回调。
            runner: 命令执行器。
            inspect_timeout_seconds: 缓存检查超时秒数，上限 10。
            pull_timeout_seconds: 拉取超时秒数，上限 900。
            retry_cooldown_seconds: 失败后的重试冷却秒数，上限 120。
            monotonic: 单调时钟回调。

        Raises:
            RuntimeImagePreparationError: 可执行文件、架构、超时或策略回调不合规。
        """
        if (type(runtime_executable) is not str or not Path(runtime_executable).is_absolute()
                or Path(runtime_executable).name not in {"docker", "podman"} or "\0" in runtime_executable):
            raise RuntimeImagePreparationError("image_prepare_executable_invalid")
        if type(architecture) is not str or architecture not in _ARCH:
            raise RuntimeImagePreparationError("image_prepare_architecture_invalid")
        for timeout, maximum in ((inspect_timeout_seconds, 10), (pull_timeout_seconds, 900), (retry_cooldown_seconds, 120)):
            if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= maximum:
                raise RuntimeImagePreparationError("image_prepare_timeout_invalid")
        if not callable(reference_for_digest) or not callable(monotonic):
            raise RuntimeImagePreparationError("image_prepare_policy_invalid")
        self._executable = runtime_executable
        self._architecture = _ARCH[architecture]
        self._reference_for_digest = reference_for_digest
        self._runner = runner
        self._inspect_timeout = float(inspect_timeout_seconds)
        self._pull_timeout = float(pull_timeout_seconds)
        self._cooldown = float(retry_cooldown_seconds)
        self._clock = monotonic
        self._lock = asyncio.Lock()
        self._checking: dict[str, asyncio.Task[RuntimeImagePreparationStatus]] = {}
        self._pulling: dict[str, asyncio.Task] = {}
        self._failed: OrderedDict[str, tuple[float, str]] = OrderedDict()
        self._closed = False

    @property
    def architecture(self) -> str:
        """返回归一化后的宿主架构名。"""
        return self._architecture

    def _resolve(self, digest: str, architecture: str) -> str:
        """把摘要解析为受信任的完整镜像引用。

        Args:
            digest: 形如 sha256:<64 位十六进制> 的镜像摘要。
            architecture: 请求的架构，必须与宿主架构一致。

        Returns:
            形如 <repository>@<digest> 的完整引用。

        Raises:
            RuntimeImagePreparationError: 摘要形态非法、架构不匹配，或引用被策略拒绝
                （摘要不一致、含 latest、仓库名不合规）。
        """
        if type(digest) is not str or not _DIGEST.fullmatch(digest):
            raise RuntimeImagePreparationError("image_prepare_digest_invalid")
        if architecture != self._architecture:
            raise RuntimeImagePreparationError("image_prepare_architecture_mismatch")
        ref = self._reference_for_digest(digest)
        if not isinstance(ref, str) or len(ref) > 512 or ref.count("@") != 1:
            raise RuntimeImagePreparationError("image_prepare_reference_denied")
        repository, exact_digest = ref.split("@")
        if exact_digest != digest or "latest" in repository.lower() or not _REFERENCE.fullmatch(repository):
            raise RuntimeImagePreparationError("image_prepare_reference_denied")
        return ref

    async def _inspect(self, ref: str, digest: str) -> bool:
        """检查本机缓存中是否已有匹配该摘要与架构的镜像。

        Args:
            ref: 完整镜像引用。
            digest: 期望的镜像摘要。

        Returns:
            缓存命中返回 True；Docker 明确报告镜像不存在时返回 False。

        Raises:
            RuntimeImagePreparationError: 检查命令失败、输出结构非法、摘要不匹配，
                或操作系统/架构与宿主不符。
        """
        try:
            result = await self._runner.run((self._executable, "image", "inspect", "--format",
                "{{json .RepoDigests}}\n{{.Os}}\n{{.Architecture}}", ref), timeout=self._inspect_timeout)
        except asyncio.CancelledError:
            raise
        except Exception:
            raise RuntimeImagePreparationError("image_prepare_inspect_failed") from None
        if result.returncode == 1 and any(marker in result.stderr.lower() for marker in ("no such image", "image not known", "image not found")):
            return False
        if result.returncode != 0:
            raise RuntimeImagePreparationError("image_prepare_inspect_failed")
        try:
            digests_text, os_name, architecture = result.stdout.strip().splitlines()
            digests = json.loads(digests_text)
            if (type(digests) is not list or not 1 <= len(digests) <= 512
                    or any(type(item) is not str or len(item) > 1024 or item.count("@") != 1 for item in digests)):
                raise ValueError
        except (TypeError, ValueError):
            raise RuntimeImagePreparationError("image_prepare_inspect_invalid") from None
        if not any(item.rsplit("@", 1)[1] == digest for item in digests):
            raise RuntimeImagePreparationError("image_prepare_digest_mismatch")
        if os_name != "linux" or _ARCH.get(architecture) != self._architecture:
            raise RuntimeImagePreparationError("image_prepare_architecture_mismatch")
        return True

    async def cached(self, digest: str, architecture: str) -> bool:
        """只读的终态准入检查；不会为缺失的镜像发起拉取。

        Args:
            digest: 镜像摘要。
            architecture: 请求的架构。

        Returns:
            本机缓存已就绪返回 True。

        Raises:
            RuntimeImagePreparationError: 准备器已关闭、摘要或引用非法，或缓存检查失败。
        """
        ref = self._resolve(digest, architecture)
        if self._closed:
            raise RuntimeImagePreparationError("image_prepare_closed")
        return await self._inspect(ref, digest)

    async def prepare(self, digest: str, architecture: str) -> RuntimeImagePreparationStatus:
        """启动或轮询一次有界的后台拉取；绝不等待完整下载结束。

        每台宿主同时只允许一个进行中的拉取，避免大镜像并发带来的资源压力；其它
        摘要会收到 busy 状态，由既有调用方重试。

        Args:
            digest: 镜像摘要。
            architecture: 请求的架构。

        Returns:
            ready、pulling、busy 或 failed 状态对象。

        Raises:
            RuntimeImagePreparationError: 准备器已关闭，或摘要/引用/架构不合规。
        """
        ref = self._resolve(digest, architecture)
        async with self._lock:
            if self._closed:
                raise RuntimeImagePreparationError("image_prepare_closed")
            if digest in self._pulling:
                return RuntimeImagePreparationStatus(digest, architecture, "pulling")
            task = self._checking.get(ref)
            if task is None or task.done():
                if len(self._checking) >= 4 and task is None:
                    return RuntimeImagePreparationStatus(digest, architecture, "busy")
                task = asyncio.create_task(self._check_and_prepare(ref, digest, architecture))
                self._checking[ref] = task
                task.add_done_callback(lambda done: self._forget_check(ref, done))
        return await asyncio.shield(task)

    def _forget_check(self, ref: str, task: asyncio.Task) -> None:
        """检查任务完成后清理登记表，并取出异常避免未取回告警。"""
        if self._checking.get(ref) is task:
            self._checking.pop(ref)
        if not task.cancelled():
            task.exception()

    async def _check_and_prepare(
        self, ref: str, digest: str, architecture: str
    ) -> RuntimeImagePreparationStatus:
        """先查缓存，未命中时按冷却与并发约束决定是否启动拉取。

        Args:
            ref: 完整镜像引用。
            digest: 镜像摘要。
            architecture: 请求的架构。

        Returns:
            ready、pulling、busy 或 failed 状态对象。

        Raises:
            RuntimeImagePreparationError: 准备器在检查期间已关闭。
        """
        try:
            ready = await self._inspect(ref, digest)
        except RuntimeImagePreparationError as error:
            return RuntimeImagePreparationStatus(digest, architecture, "failed", error.code)
        async with self._lock:
            if self._closed:
                raise RuntimeImagePreparationError("image_prepare_closed")
            if digest in self._pulling:
                return RuntimeImagePreparationStatus(digest, architecture, "pulling")
            if ready:
                self._failed.pop(digest, None)
                return RuntimeImagePreparationStatus(digest, architecture, "ready")
            previous = self._failed.get(digest)
            if previous is not None and self._clock() < previous[0]:
                return RuntimeImagePreparationStatus(digest, architecture, "failed", previous[1])
            if self._pulling:
                return RuntimeImagePreparationStatus(digest, architecture, "busy")
            self._failed.pop(digest, None)
            self._pulling[digest] = asyncio.create_task(self._pull(ref, digest))
            return RuntimeImagePreparationStatus(digest, architecture, "pulling")

    async def _pull(self, ref: str, digest: str) -> None:
        """执行一次有超时的镜像拉取，并把失败摘要记入冷却表。

        Args:
            ref: 完整镜像引用。
            digest: 镜像摘要，用作冷却表键。
        """
        error_code: str | None = None
        try:
            result = await self._runner.run((self._executable, "pull", "--quiet", "--platform",
                f"linux/{_PLATFORM[self._architecture]}", ref), timeout=self._pull_timeout)
            if result.returncode != 0:
                error_code = "image_prepare_pull_failed"
            elif not await self._inspect(ref, digest):
                error_code = "image_prepare_cache_missing"
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            error_code = "image_prepare_pull_timeout"
        except RuntimeImagePreparationError as error:
            error_code = error.code
        except Exception:
            error_code = "image_prepare_pull_failed"
        finally:
            async with self._lock:
                self._pulling.pop(digest, None)
                if error_code is not None:
                    self._failed[digest] = (self._clock() + self._cooldown, error_code)
                    self._failed.move_to_end(digest)
                    while len(self._failed) > 64:
                        self._failed.popitem(last=False)

    async def close(self) -> None:
        """关闭准备器：取消全部检查与拉取任务并等待其收敛。"""
        async with self._lock:
            self._closed = True
            tasks = (*self._checking.values(), *self._pulling.values())
            self._checking.clear()
            self._pulling.clear()
            for task in tasks:
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
