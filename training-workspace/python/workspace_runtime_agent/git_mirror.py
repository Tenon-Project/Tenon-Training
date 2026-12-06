"""Git mirror cache：Agent 本地 bare repo 缓存。

维护受控 Git object/mirror cache，按 ``(repository_id, commit)``
校验。Agent 在 volume mount 后、container create 前调用 ``resolve``，hit
时返回本地 bare repo 路径，扩展端用 ``--reference`` 或 ``file://`` 从
mirror 拉取，减少大仓库重复远程传输。

实现使用 ``git clone --mirror`` 创建 bare repo，``git fetch`` 更新到目标
commit。``hit`` = bare repo 已包含目标 commit；``miss`` = 需要 fetch。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shlex
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


_GIT_REFERENCE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,254}$")
_MIRROR_DIR_NAME = "git-mirror"


@dataclass(frozen=True)
class GitMirrorResult:
    """Git mirror cache 解析结果。

    :param hit: 是否命中缓存（bare repo 已包含目标 commit）。
    :param local_path: 本地 bare repo 路径（hit/miss 均返回，miss 时为
        将被 fetch 的 mirror 路径）。
    :param downloaded_bytes: miss 时 fetch 下载字节数（hit 时为 None）。
    :param total_bytes: miss 时 fetch 总字节数（hit 时为 None）。
    """

    hit: bool
    local_path: str
    downloaded_bytes: int | None = None
    total_bytes: int | None = None


class GitMirrorCache(Protocol):
    """Git mirror cache 协议。"""

    async def resolve(
        self,
        *,
        code_repository_id: str,
        commit_sha: str,
        clone_url: str,
        ssh_private_key_path: str | None = None,
        ssh_known_hosts_path: str | None = None,
        verify_write: bool = False,
    ) -> GitMirrorResult:
        """解析 mirror cache，必要时 fetch 目标 commit。

        :param code_repository_id: 代码仓库 UUID。
        :param commit_sha: 目标 commit SHA。
        :param clone_url: 远程 clone URL。
        :returns: 解析结果。
        """
        ...


class GitMirrorCacheUnavailable(RuntimeError):
    """Git mirror cache 不可用。"""


def _validate_inputs(
    *,
    code_repository_id: str,
    commit_sha: str,
    clone_url: str,
    ssh_private_key_path: str | None,
    ssh_known_hosts_path: str | None,
    verify_write: bool,
) -> None:
    """校验输入参数。"""
    if not isinstance(code_repository_id, str) or not code_repository_id:
        raise ValueError("code_repository_id is invalid")
    if (
        not isinstance(commit_sha, str)
        or not _GIT_REFERENCE.fullmatch(commit_sha)
        or ".." in commit_sha
        or "@{" in commit_sha
        or commit_sha.endswith(("/", "."))
        or commit_sha.startswith(("/", "."))
    ):
        raise ValueError("git reference is invalid")
    if not isinstance(clone_url, str) or not clone_url:
        raise ValueError("clone_url is invalid")
    if type(verify_write) is not bool:
        raise ValueError("verify_write must be a bool")
    if (ssh_private_key_path is None) is not (ssh_known_hosts_path is None):
        raise ValueError("SSH credential paths must be provided together")
    for path in (ssh_private_key_path, ssh_known_hosts_path):
        if path is not None and (not isinstance(path, str) or not path.startswith("/")):
            raise ValueError("SSH credential paths must be absolute")


class LocalBareRepoMirrorCache:
    """基于本地 bare repo 的 Git mirror cache。

    在 ``<data_root>/git-mirror/<repo_id>/`` 维护 bare repo。``resolve``
    时先检查 bare repo 是否已包含目标 commit（hit），否则 fetch（miss）。
    """

    def __init__(
        self,
        *,
        data_root: Path,
        git_binary: str = "/usr/bin/git",
        timeout_seconds: float = 120,
    ) -> None:
        if not isinstance(data_root, Path) or not data_root.is_absolute():
            raise ValueError("data_root must be an absolute path")
        self._data_root = data_root
        self._git_binary = str(git_binary)
        if not self._git_binary.startswith("/") or not self._git_binary:
            raise ValueError("git binary must be absolute")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be positive")
        self._timeout_seconds = float(timeout_seconds)

    async def resolve(
        self,
        *,
        code_repository_id: str,
        commit_sha: str,
        clone_url: str,
        ssh_private_key_path: str | None = None,
        ssh_known_hosts_path: str | None = None,
        verify_write: bool = False,
    ) -> GitMirrorResult:
        """解析 mirror cache。

        :param code_repository_id: 代码仓库 UUID。
        :param commit_sha: 目标 commit SHA。
        :param clone_url: 远程 clone URL。
        :returns: 解析结果。
        """
        _validate_inputs(
            code_repository_id=code_repository_id,
            commit_sha=commit_sha,
            clone_url=clone_url,
            ssh_private_key_path=ssh_private_key_path,
            ssh_known_hosts_path=ssh_known_hosts_path,
            verify_write=verify_write,
        )
        git_environment = self._git_environment(
            ssh_private_key_path=ssh_private_key_path,
            ssh_known_hosts_path=ssh_known_hosts_path,
        )
        mirror_dir = self._data_root / _MIRROR_DIR_NAME
        mirror_dir.mkdir(parents=True, exist_ok=True)
        repo_dir = mirror_dir / code_repository_id
        if not repo_dir.exists():
            await self._clone_mirror(clone_url, repo_dir, environment=git_environment)
        else:
            await self._fetch_mirror(repo_dir, environment=git_environment)
        hit = await self._has_commit(repo_dir, commit_sha)
        if verify_write:
            await self._verify_write_access(
                repo_dir,
                clone_url=clone_url,
                environment=git_environment,
                ssh_private_key_path=ssh_private_key_path,
            )
        if hit:
            return GitMirrorResult(
                hit=True,
                local_path=str(repo_dir),
            )
        # fetch 后仍未包含目标 commit：返回 miss，字节数未知。
        return GitMirrorResult(
            hit=False,
            local_path=str(repo_dir),
            downloaded_bytes=None,
            total_bytes=None,
        )

    async def _clone_mirror(
        self,
        clone_url: str,
        repo_dir: Path,
        *,
        environment: dict[str, str],
    ) -> None:
        """克隆 bare repo。"""
        result = await asyncio.create_subprocess_exec(
            self._git_binary,
            "clone",
            "--mirror",
            clone_url,
            str(repo_dir),
            env=environment,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(
                result.communicate(), timeout=self._timeout_seconds
            )
        except asyncio.TimeoutError:
            result.kill()
            await result.wait()
            raise GitMirrorCacheUnavailable("git clone timed out")
        if result.returncode != 0:
            raise GitMirrorCacheUnavailable(
                f"git clone failed: {stderr.decode('utf-8', errors='replace').strip()}"
            )

    async def _fetch_mirror(
        self,
        repo_dir: Path,
        *,
        environment: dict[str, str],
    ) -> None:
        """更新 bare repo。"""
        result = await asyncio.create_subprocess_exec(
            self._git_binary,
            "-C",
            str(repo_dir),
            "fetch",
            "--all",
            "--prune",
            env=environment,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(
                result.communicate(), timeout=self._timeout_seconds
            )
        except asyncio.TimeoutError:
            result.kill()
            await result.wait()
            raise GitMirrorCacheUnavailable("git fetch timed out")
        if result.returncode != 0:
            raise GitMirrorCacheUnavailable(
                f"git fetch failed: {stderr.decode('utf-8', errors='replace').strip()}"
            )

    async def _has_commit(self, repo_dir: Path, commit_sha: str) -> bool:
        """检查 bare repo 是否包含目标 commit。"""
        result = await asyncio.create_subprocess_exec(
            self._git_binary,
            "-C",
            str(repo_dir),
            "cat-file",
            "-e",
            commit_sha,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(result.communicate(), timeout=30)
        return result.returncode == 0

    @staticmethod
    def _git_environment(
        *,
        ssh_private_key_path: str | None,
        ssh_known_hosts_path: str | None,
    ) -> dict[str, str]:
        environment = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
        }
        if ssh_private_key_path is not None and ssh_known_hosts_path is not None:
            environment["GIT_SSH_COMMAND"] = " ".join((
                "/usr/bin/ssh",
                "-i",
                shlex.quote(ssh_private_key_path),
                "-o",
                "IdentitiesOnly=yes",
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                f"UserKnownHostsFile={shlex.quote(ssh_known_hosts_path)}",
            ))
        return environment

    async def _verify_write_access(
        self,
        repo_dir: Path,
        *,
        clone_url: str,
        environment: dict[str, str],
        ssh_private_key_path: str | None,
    ) -> None:
        if ssh_private_key_path is None:
            raise GitMirrorCacheUnavailable(
                "write verification requires an SSH deploy key"
            )
        key_digest = await asyncio.to_thread(
            lambda: hashlib.sha256(Path(ssh_private_key_path).read_bytes()).hexdigest()
        )
        marker = repo_dir / ".sm-write-verified"
        marker_value = hashlib.sha256(
            f"{clone_url}\0{key_digest}".encode("utf-8")
        ).hexdigest()
        try:
            if marker.read_text(encoding="ascii").strip() == marker_value:
                return
        except (FileNotFoundError, OSError, UnicodeError):
            pass
        head = await self._git_output(
            repo_dir,
            ("rev-parse", "HEAD"),
            environment=environment,
            error_message="git write verification has no source commit",
        )
        probe_ref = f"refs/tenon-key-probes/{uuid.uuid4().hex}"
        pushed = False
        try:
            await self._git_run(
                repo_dir,
                (
                    "-c",
                    "remote.origin.mirror=false",
                    "push",
                    "origin",
                    f"{head}:{probe_ref}",
                ),
                environment=environment,
                error_message="git deploy key write verification failed",
            )
            pushed = True
            await self._git_run(
                repo_dir,
                (
                    "-c",
                    "remote.origin.mirror=false",
                    "push",
                    "origin",
                    f":{probe_ref}",
                ),
                environment=environment,
                error_message="git deploy key probe cleanup failed",
            )
            pushed = False
            marker.write_text(marker_value + "\n", encoding="ascii")
            marker.chmod(0o600)
        finally:
            if pushed:
                try:
                    await self._git_run(
                        repo_dir,
                        (
                            "-c",
                            "remote.origin.mirror=false",
                            "push",
                            "origin",
                            f":{probe_ref}",
                        ),
                        environment=environment,
                        error_message="git deploy key probe cleanup failed",
                    )
                except Exception:
                    pass

    async def _git_output(
        self,
        repo_dir: Path,
        arguments: tuple[str, ...],
        *,
        environment: dict[str, str],
        error_message: str,
    ) -> str:
        process = await asyncio.create_subprocess_exec(
            self._git_binary,
            "-C",
            str(repo_dir),
            *arguments,
            env=environment,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, _stderr = await asyncio.wait_for(
                process.communicate(), timeout=self._timeout_seconds
            )
        except asyncio.TimeoutError as error:
            process.kill()
            await process.wait()
            raise GitMirrorCacheUnavailable(error_message) from error
        if process.returncode != 0:
            raise GitMirrorCacheUnavailable(error_message)
        result = stdout.decode("ascii", errors="strict").strip()
        if not result or len(result) > 128:
            raise GitMirrorCacheUnavailable(error_message)
        return result

    async def _git_run(
        self,
        repo_dir: Path,
        arguments: tuple[str, ...],
        *,
        environment: dict[str, str],
        error_message: str,
    ) -> None:
        process = await asyncio.create_subprocess_exec(
            self._git_binary,
            "-C",
            str(repo_dir),
            *arguments,
            env=environment,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            await asyncio.wait_for(
                process.communicate(), timeout=self._timeout_seconds
            )
        except asyncio.TimeoutError as error:
            process.kill()
            await process.wait()
            raise GitMirrorCacheUnavailable(error_message) from error
        if process.returncode != 0:
            raise GitMirrorCacheUnavailable(error_message)


class FakeMirrorCache:
    """测试用 fake mirror cache，可控 hit/miss。"""

    def __init__(
        self,
        *,
        hit: bool = True,
        local_path: str = "/tmp/fake-mirror/repo",
        downloaded_bytes: int | None = None,
        total_bytes: int | None = None,
    ) -> None:
        self._hit = bool(hit)
        self._local_path = str(local_path)
        self._downloaded_bytes = downloaded_bytes
        self._total_bytes = total_bytes
        self.calls: list[dict[str, str]] = []

    async def resolve(
        self,
        *,
        code_repository_id: str,
        commit_sha: str,
        clone_url: str,
        ssh_private_key_path: str | None = None,
        ssh_known_hosts_path: str | None = None,
        verify_write: bool = False,
    ) -> GitMirrorResult:
        """返回预设结果。"""
        self.calls.append({
            "code_repository_id": code_repository_id,
            "commit_sha": commit_sha,
            "clone_url": clone_url,
            "ssh_private_key_path": ssh_private_key_path or "",
            "ssh_known_hosts_path": ssh_known_hosts_path or "",
            "verify_write": str(verify_write),
        })
        return GitMirrorResult(
            hit=self._hit,
            local_path=self._local_path,
            downloaded_bytes=self._downloaded_bytes if not self._hit else None,
            total_bytes=self._total_bytes if not self._hit else None,
        )


__all__ = [
    "FakeMirrorCache",
    "GitMirrorCache",
    "GitMirrorCacheUnavailable",
    "GitMirrorResult",
    "LocalBareRepoMirrorCache",
]
