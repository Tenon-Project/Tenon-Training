"""Bounded, host-local immutable Runtime image cache preparation.

This module is intentionally cache-only. The caller is the authenticated Agent
control router *after* Panel has selected a host and verified image admission.
It never takes a runtime lease, mounts a user volume or starts a container.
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

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_REFERENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?")
_PLATFORM = {"x86_64": "amd64", "arm64": "arm64", "loongarch64": "loong64"}
_ARCH = {"x86_64": "x86_64", "amd64": "x86_64", "arm64": "arm64", "aarch64": "arm64",
         "loongarch64": "loongarch64", "loong64": "loongarch64"}


class RuntimeImagePreparationError(ValueError):
    """A fixed, non-secret policy or cache-check failure."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class RuntimeImagePreparationStatus:
    image_digest: str
    architecture: str
    state: str
    error_code: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {"image_digest": self.image_digest, "architecture": self.architecture,
                "state": self.state, "error_code": self.error_code}


class RuntimeImagePreparer:
    """Single host cache scheduler, de-duplicates in-flight pull by digest.

    Agent-private state survives Gateway reconnect because it lives for the Agent
    process lifetime. A restarted Agent verifies the real Docker cache anew.
    There is no persisted 'ready' bit: every readiness query rechecks the cache.
    """

    def __init__(self, *, runtime_executable: str, architecture: str,
                 reference_for_digest: Callable[[str], str | None], runner: CommandRunner,
                 inspect_timeout_seconds: float = 5, pull_timeout_seconds: float = 600,
                 retry_cooldown_seconds: float = 15, monotonic: Callable[[], float] = time.monotonic) -> None:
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
        return self._architecture

    def _resolve(self, digest: str, architecture: str) -> str:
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
        """Read-only final admission check; does not pull a missing image."""
        ref = self._resolve(digest, architecture)
        if self._closed:
            raise RuntimeImagePreparationError("image_prepare_closed")
        return await self._inspect(ref, digest)

    async def prepare(self, digest: str, architecture: str) -> RuntimeImagePreparationStatus:
        """Start/poll a bounded background pull; never await the full download.

        A single active pull per host prevents concurrent large-image resource
        pressure; another digest reports busy and the existing consumer retries.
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
        if self._checking.get(ref) is task:
            self._checking.pop(ref)
        if not task.cancelled():
            task.exception()

    async def _check_and_prepare(
        self, ref: str, digest: str, architecture: str
    ) -> RuntimeImagePreparationStatus:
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
        async with self._lock:
            self._closed = True
            tasks = (*self._checking.values(), *self._pulling.values())
            self._checking.clear()
            self._pulling.clear()
            for task in tasks:
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
