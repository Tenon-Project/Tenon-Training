#!/usr/bin/env python3
"""在 code-server 对外监听前完成受约束的工作区 Git 基线同步。"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit


_GIT = "/usr/bin/git"
_RETRY_SECONDS = 2.0
_TIMEOUT_SECONDS = 120.0
_COMMAND_TIMEOUT_SECONDS = 20.0
_RESUME_FETCH_TIMEOUT_SECONDS = 3.0
_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")


class GitBootstrapError(RuntimeError):
    """工作区 Git 基线同步失败的统一异常。"""

    pass


class GitBootstrapTimeout(GitBootstrapError):
    """Git 子进程未在既有命令预算内完成。"""


@dataclass(frozen=True)
class GitBootstrapConfig:
    """Git 基线同步的不可变配置：根目录、远端、分支与可选镜像。"""

    root: Path
    remote: str
    branch: str
    checkout_commit: str = ""
    mirror: Path | None = None
    defer_lfs: bool = False


def _is_loopback_host(host: str) -> bool:
    """判断主机名是否为回环地址（localhost / 127.* / ::1）。"""
    normalized = host.strip("[]").lower()
    return (
        normalized in {"localhost", "localhost.localdomain", "::1"}
        or normalized.startswith("127.")
        or normalized.endswith(".localhost")
    )


def _validate_config(environ: dict[str, str]) -> GitBootstrapConfig | None:
    """从环境变量校验并构造 Git 基线配置；未配置远端/分支时返回 None。"""
    root_text = environ.get("SM_WORKSPACE_DIR", "")
    remote = environ.get("SM_WORKSPACE_GIT_REMOTE_URL", "")
    branch = environ.get("SM_WORKSPACE_GIT_DEFAULT_BRANCH", "")
    checkout_commit = environ.get("SM_WORKSPACE_GIT_CHECKOUT_COMMIT", "")
    mirror_text = environ.get("SM_WORKSPACE_GIT_MIRROR_PATH", "")
    if not remote and not branch:
        return None
    if not root_text or not remote or not branch:
        raise GitBootstrapError("Workspace Git bootstrap configuration is incomplete")
    if checkout_commit and re.fullmatch(
        r"[0-9a-f]{40}(?:[0-9a-f]{24})?", checkout_commit, flags=re.IGNORECASE
    ) is None:
        raise GitBootstrapError("Workspace Git checkout commit is invalid")
    root = Path(root_text)
    if not root.is_absolute() or not root.is_dir() or root.is_symlink():
        raise GitBootstrapError("Workspace Git root is invalid")
    if (
        not _BRANCH.fullmatch(branch)
        or ".." in branch.split("/")
        or "//" in branch
        or branch.startswith("/")
        or branch.endswith(("/", ".", ".lock"))
    ):
        raise GitBootstrapError("Workspace Git branch is invalid")
    parsed = urlsplit(remote)
    segments = tuple(item for item in parsed.path.split("/") if item)
    if (
        not parsed.hostname
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or len(segments) < 2
        or not segments[-1].endswith(".git")
        or any(not _SEGMENT.fullmatch(item) for item in segments)
    ):
        raise GitBootstrapError("Workspace Git remote is invalid")
    if parsed.scheme == "ssh":
        permitted = parsed.username == "git"
    elif parsed.scheme == "https":
        permitted = parsed.username is None
    else:
        permitted = (
            parsed.scheme == "http"
            and parsed.username is None
            and _is_loopback_host(parsed.hostname)
        )
    if not permitted:
        raise GitBootstrapError("Workspace Git remote is invalid")
    mirror = None
    if mirror_text:
        mirror = Path(mirror_text)
        objects = mirror / "objects"
        if (
            not mirror.is_absolute()
            or not mirror.is_dir()
            or mirror.is_symlink()
            or not objects.is_dir()
            or objects.is_symlink()
        ):
            raise GitBootstrapError("Workspace Git mirror is invalid")
    return GitBootstrapConfig(
        root=root,
        remote=remote,
        branch=branch,
        checkout_commit=checkout_commit.lower(),
        mirror=mirror,
        defer_lfs=environ.get("SM_WORKSPACE_GIT_SSH_BROKER") == "1",
    )


def _run(config: GitBootstrapConfig, *args: str, check: bool = True,
         timeout_seconds: float = _COMMAND_TIMEOUT_SECONDS) -> subprocess.CompletedProcess[str]:
    """在工作区根目录执行一条受约束的 git 命令并统一包装异常。"""
    try:
        prefix = (_GIT, "-C", str(config.root))
        options = {}
        if config.defer_lfs:
            # Startup has only the bound repository read key and a bounded
            # health deadline. Do not download potentially huge LFS objects
            # or recurse into submodules before the runtime lease is active.
            prefix += ("-c", "submodule.recurse=false", "-c", "fetch.recurseSubmodules=false")
            options["env"] = {**os.environ, "GIT_LFS_SKIP_SMUDGE": "1"}
        return subprocess.run(
            (*prefix, *args),
            check=check,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            **options,
        )
    except subprocess.TimeoutExpired as error:
        raise GitBootstrapTimeout("Workspace Git command did not complete") from error
    except OSError as error:
        raise GitBootstrapError("Workspace Git command could not run") from error
    except subprocess.CalledProcessError as error:
        detail = " ".join((error.stderr or "").split())[:256]
        raise GitBootstrapError(
            f"Workspace Git command failed{': ' + detail if detail else ''}"
        ) from error


def _retry(config: GitBootstrapConfig, args: tuple[str, ...], message: str) -> subprocess.CompletedProcess[str]:
    """在总预算内重试 git 命令；超时仅重试远端探测/拉取，不改启动期限。"""
    deadline = time.monotonic() + _TIMEOUT_SECONDS
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise GitBootstrapError(message)
        try:
            result = _run(config, *args, check=False,
                          timeout_seconds=min(_COMMAND_TIMEOUT_SECONDS, remaining))
        except GitBootstrapTimeout:
            # Remote probe/fetch can temporarily time out during tunnel recovery.
            # Retry within the already-existing total budget; never retry invalid
            # local configuration or alter the runtime/lease startup deadline.
            pass
        else:
            if result.returncode == 0:
                return result
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise GitBootstrapError(message)
        time.sleep(min(_RETRY_SECONDS, remaining))


def _is_ancestor(config: GitBootstrapConfig, older: str, newer: str) -> bool:
    """判断 older 是否为 newer 的祖先提交。

    仅当远端确实在自己的提交之上前进时才允许按分支跟踪；
    远端被强制回滚时 older 不是祖先，调用方会保留严格校验。
    """
    result = _run(
        config,
        "merge-base",
        "--is-ancestor",
        older,
        newer,
        check=False,
    )
    return result.returncode == 0


def _configure_mirror_alternate(config: GitBootstrapConfig) -> None:
    """将受 Agent 校验的 bare mirror 作为只读 Git objects alternate。"""
    alternate = config.root / ".git" / "objects" / "info" / "alternates"
    if config.mirror is None:
        if alternate.exists():
            try:
                content = alternate.read_text(encoding="utf-8")
            except OSError as error:
                raise GitBootstrapError("Workspace Git alternates is invalid") from error
            if content.strip().endswith("/git-mirror/objects") or content.strip().endswith("/git-mirror/repository/objects"):
                alternate.unlink()
        return
    alternate.parent.mkdir(parents=True, exist_ok=True)
    if alternate.exists() and alternate.is_symlink():
        raise GitBootstrapError("Workspace Git alternates is invalid")
    alternate.write_text(
        f"{config.mirror / 'objects'}\n",
        encoding="utf-8",
    )
    alternate.chmod(0o600)


def _refresh_tracking_ref(config: GitBootstrapConfig) -> None:
    """仅刷新绑定远端的跟踪引用，不改动本地工作区。

    持久工作区可能因其他客户端推送而落后。与首次检出不同，恢复
    时绝不合并或重置用户分支、索引、脏文件或 FETCH_HEAD。远端暂
    时不可用时允许启动继续，认证后的 IDE 可稍后再次 fetch。
    """
    refspec = f"+refs/heads/{config.branch}:refs/remotes/origin/{config.branch}"
    try:
        result = _run(
            config, "-c", "core.hooksPath=/dev/null", "fetch",
            "--no-tags", "--no-prune", "--no-prune-tags",
            "--no-recurse-submodules", "--no-write-fetch-head",
            "--no-auto-maintenance", "--refmap=", "origin", refspec,
            check=False, timeout_seconds=_RESUME_FETCH_TIMEOUT_SECONDS,
        )
    except GitBootstrapError:
        print("Workspace Git tracking refresh unavailable; continuing with local work", file=sys.stderr)
        return
    if result.returncode != 0:
        print("Workspace Git tracking refresh unavailable; continuing with local work", file=sys.stderr)


def bootstrap(config: GitBootstrapConfig) -> None:
    """执行完整 Git 基线同步：初始化/校验远端、fetch 并按需检出。"""
    git_directory = config.root / ".git"
    if git_directory.exists() and not git_directory.is_dir():
        raise GitBootstrapError("Workspace Git metadata is invalid")
    if not git_directory.exists():
        if any(config.root.iterdir()):
            raise GitBootstrapError("Workspace Git root is non-empty and cannot be initialized")
        _run(config, "init", "-b", config.branch)
    _configure_mirror_alternate(config)

    remotes = set(_run(config, "remote").stdout.splitlines())
    if "origin" in remotes:
        fetch_urls = _run(config, "remote", "get-url", "--all", "origin").stdout.splitlines()
        push_urls = _run(config, "remote", "get-url", "--push", "--all", "origin").stdout.splitlines()
        if fetch_urls != [config.remote] or push_urls != [config.remote]:
            backup = "origin-previous"
            index = 1
            while backup in remotes:
                index += 1
                backup = f"origin-previous-{index}"
            _run(config, "remote", "rename", "origin", backup)
            remotes.remove("origin")
    if "origin" not in remotes:
        _run(config, "remote", "add", "origin", config.remote)
    _run(config, "config", "--local", "remote.pushDefault", "origin")
    _run(config, "config", "--local", f"branch.{config.branch}.pushRemote", "origin")
    _run(config, "config", "--local", f"branch.{config.branch}.remote", "origin")
    _run(config, "config", "--local", f"branch.{config.branch}.merge", f"refs/heads/{config.branch}")

    has_head = _run(config, "rev-parse", "--verify", "HEAD", check=False).returncode == 0
    if has_head:
        _refresh_tracking_ref(config)
        return
    remote_head = _retry(
        config,
        ("ls-remote", "--heads", "origin", config.branch),
        "Workspace Git remote probe timed out",
    )
    if not remote_head.stdout.strip():
        return
    remote_commit = remote_head.stdout.split()[0].strip().lower()
    if config.checkout_commit and remote_commit != config.checkout_commit:
        # 供给侧的 checkout 记录只在建仓时写入一次。用户在工作区里提交并推送后，
        # 远端分支会前进；此时按分支跟踪最新提交，而不是让容器启动失败。
        # 先取回远端分支才能判断祖先关系（全新工作区本地没有对象）。
        _retry(
            config,
            ("fetch", "--no-tags", "origin", config.branch),
            "Workspace Git fetch timed out",
        )
        if _is_ancestor(config, config.checkout_commit, remote_commit):
            config = replace(config, checkout_commit="")
        else:
            raise GitBootstrapError("Workspace Git remote branch differs from checkout commit")
    fetch_ref = config.checkout_commit or config.branch
    _retry(
        config,
        ("fetch", "--no-tags", "origin", fetch_ref),
        "Workspace Git fetch timed out",
    )
    if config.checkout_commit:
        resolved = _run(config, "rev-parse", "FETCH_HEAD").stdout.strip().lower()
        if resolved != config.checkout_commit:
            raise GitBootstrapError("Workspace Git checkout commit differs from remote")
        _run(config, "checkout", "-B", config.branch, config.checkout_commit)
    else:
        if _run(config, "rev-parse", "--verify", f"origin/{config.branch}", check=False).returncode != 0:
            raise GitBootstrapError("Workspace Git remote branch disappeared during bootstrap")
        _run(config, "checkout", "-B", config.branch, "--track", f"origin/{config.branch}")


def main() -> int:
    """入口：校验环境配置并执行基线同步，失败返回 78。"""
    try:
        config = _validate_config(dict(os.environ))
        if config is not None:
            bootstrap(config)
    except GitBootstrapError as error:
        print(str(error), file=sys.stderr)
        return 78
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
