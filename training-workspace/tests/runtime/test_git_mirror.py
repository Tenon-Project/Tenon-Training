"""Git mirror cache 单元测试。

用真实 ``git`` CLI 在 tmp_path 创建 bare repo 验证
``LocalBareRepoMirrorCache`` 的 hit/miss/fetch 行为，以及
``FakeMirrorCache`` 的可控返回。不依赖远程 Gitea。
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path

import pytest

from workspace_runtime_agent.git_mirror import (
    FakeMirrorCache,
    GitMirrorCacheUnavailable,
    LocalBareRepoMirrorCache,
)


GIT_BINARY = shutil.which("git") or "/usr/bin/git"


def _create_source_repo(path: Path) -> str:
    """在 path 创建一个有 1 个 commit 的源仓库，返回 commit SHA。"""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run([GIT_BINARY, "init"], cwd=path, check=True, capture_output=True)
    subprocess.run(
        [GIT_BINARY, "config", "user.email", "test@example.com"],
        cwd=path, check=True, capture_output=True,
    )
    subprocess.run(
        [GIT_BINARY, "config", "user.name", "Test"],
        cwd=path, check=True, capture_output=True,
    )
    (path / "README.md").write_text("# test\n", encoding="utf-8")
    subprocess.run([GIT_BINARY, "add", "."], cwd=path, check=True, capture_output=True)
    subprocess.run(
        [GIT_BINARY, "commit", "-m", "initial"],
        cwd=path, check=True, capture_output=True,
    )
    result = subprocess.run(
        [GIT_BINARY, "rev-parse", "HEAD"],
        cwd=path, check=True, capture_output=True, text=True,
    )
    return result.stdout.strip()


@pytest.mark.asyncio
async def test_local_mirror_cache_hit_after_clone(tmp_path):
    """clone 后目标 commit 命中 cache。"""
    source = tmp_path / "source"
    commit = _create_source_repo(source)
    data_root = tmp_path / "data"

    cache = LocalBareRepoMirrorCache(
        data_root=data_root,
        git_binary=GIT_BINARY,
        timeout_seconds=30,
    )
    result = await cache.resolve(
        code_repository_id="repo-001",
        commit_sha=commit,
        clone_url=str(source),
    )
    assert result.hit is True
    assert result.local_path == str(data_root / "git-mirror" / "repo-001")
    assert result.downloaded_bytes is None
    assert result.total_bytes is None


@pytest.mark.asyncio
async def test_local_mirror_cache_miss_on_unknown_commit(tmp_path):
    """不存在的 commit 返回 miss。"""
    source = tmp_path / "source"
    _create_source_repo(source)
    data_root = tmp_path / "data"

    cache = LocalBareRepoMirrorCache(
        data_root=data_root,
        git_binary=GIT_BINARY,
        timeout_seconds=30,
    )
    result = await cache.resolve(
        code_repository_id="repo-002",
        commit_sha="0123abcd",  # 不存在的短 SHA
        clone_url=str(source),
    )
    assert result.hit is False
    assert result.downloaded_bytes is None
    assert result.total_bytes is None


@pytest.mark.asyncio
async def test_local_mirror_cache_reuses_existing_mirror_on_second_call(tmp_path):
    """第二次调用复用已存在的 mirror repo，不重新 clone。"""
    source = tmp_path / "source"
    commit = _create_source_repo(source)
    data_root = tmp_path / "data"

    cache = LocalBareRepoMirrorCache(
        data_root=data_root,
        git_binary=GIT_BINARY,
        timeout_seconds=30,
    )
    first = await cache.resolve(
        code_repository_id="repo-003",
        commit_sha=commit,
        clone_url=str(source),
    )
    second = await cache.resolve(
        code_repository_id="repo-003",
        commit_sha=commit,
        clone_url=str(source),
    )
    assert first.hit is True
    assert second.hit is True
    assert first.local_path == second.local_path


@pytest.mark.asyncio
async def test_local_mirror_cache_accepts_branch_and_cleans_write_probe(tmp_path):
    """验证分支名可作为 commit_sha 解析，且写探测留下的临时引用被清理。"""
    source = tmp_path / "source"
    _create_source_repo(source)
    branch = subprocess.run(
        [GIT_BINARY, "branch", "--show-current"],
        cwd=source,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    private_key = tmp_path / "id_ed25519"
    known_hosts = tmp_path / "known_hosts"
    private_key.write_text("test-only-key\n", encoding="ascii")
    known_hosts.write_text("test-only-host\n", encoding="ascii")
    cache = LocalBareRepoMirrorCache(
        data_root=tmp_path / "data",
        git_binary=GIT_BINARY,
        timeout_seconds=30,
    )

    result = await cache.resolve(
        code_repository_id="repo-branch",
        commit_sha=branch,
        clone_url=str(source),
        ssh_private_key_path=str(private_key),
        ssh_known_hosts_path=str(known_hosts),
        verify_write=True,
    )

    assert result.hit is True
    refs = subprocess.run(
        [GIT_BINARY, "for-each-ref", "refs/tenon-key-probes"],
        cwd=source,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert refs == ""


@pytest.mark.asyncio
async def test_local_mirror_cache_rejects_invalid_inputs(tmp_path):
    """非法输入抛 ValueError。"""
    cache = LocalBareRepoMirrorCache(
        data_root=tmp_path,
        git_binary=GIT_BINARY,
    )
    for kwargs in (
        {"code_repository_id": "", "commit_sha": "abcd", "clone_url": "x"},
        {"code_repository_id": "x", "commit_sha": "bad..ref", "clone_url": "y"},
        {"code_repository_id": "x", "commit_sha": "abcd", "clone_url": ""},
        {
            "code_repository_id": "x",
            "commit_sha": "../main",
            "clone_url": "x",
        },
        {
            "code_repository_id": "x",
            "commit_sha": "main",
            "clone_url": "x",
            "ssh_private_key_path": "/tmp/key",
        },
    ):
        with pytest.raises(ValueError):
            await cache.resolve(**kwargs)


def test_local_mirror_cache_rejects_non_absolute_data_root():
    """data_root 必须是绝对路径。"""
    with pytest.raises(ValueError, match="absolute"):
        LocalBareRepoMirrorCache(data_root=Path("relative"), git_binary=GIT_BINARY)


@pytest.mark.asyncio
async def test_fake_mirror_cache_returns_preset_result():
    """FakeMirrorCache 返回预设的 hit/miss 结果。"""
    cache = FakeMirrorCache(
        hit=True,
        local_path="/tmp/fake/repo",
    )
    result = await cache.resolve(
        code_repository_id="repo-004",
        commit_sha="abcdef",
        clone_url="https://git.example.com/repo.git",
    )
    assert result.hit is True
    assert result.local_path == "/tmp/fake/repo"
    assert result.downloaded_bytes is None
    assert len(cache.calls) == 1
    assert cache.calls[0]["code_repository_id"] == "repo-004"

    miss_cache = FakeMirrorCache(
        hit=False,
        local_path="/tmp/fake/repo",
        downloaded_bytes=1024,
        total_bytes=4096,
    )
    miss_result = await miss_cache.resolve(
        code_repository_id="repo-005",
        commit_sha="abcdef",
        clone_url="https://git.example.com/repo.git",
    )
    assert miss_result.hit is False
    assert miss_result.downloaded_bytes == 1024
    assert miss_result.total_bytes == 4096
