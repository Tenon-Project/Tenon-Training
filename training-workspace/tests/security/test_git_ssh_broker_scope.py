"""原生 SSH 流代理的请求、凭据与撤权边界测试。"""

from __future__ import annotations

import asyncio
import struct
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from backend.services import git_ssh_auth
from backend.exceptions import WorkspaceForbidden
from workspace_git_ssh import GitSshRequest
from workspace_runtime_agent.git_ssh_broker import GitBootstrapIdentity, GitSshBroker
from workspace_runtime_agent.ipc import AgentRuntimeIpcManager, RuntimeIpcError


def read_request() -> GitSshRequest:
    """构造一条合法的 git-upload-pack 读请求，供各边界用例复用。"""
    return GitSshRequest.from_argv(["-o", "SendEnv=GIT_PROTOCOL", "-p", "2222", "git@git.example.test",
                                    "git-upload-pack '/team/repo.git'"])


@pytest.mark.parametrize("arguments", [
    ["-o", "ProxyCommand=anything", "git@git.example.test", "git-upload-pack '/team/repo.git'"],
    ["-R", "1234:other:22", "git@git.example.test", "git-upload-pack '/team/repo.git'"],
    ["git@git.example.test", "git-upload-pack '/team/repo.git'; other-command"],
    ["other@git.example.test", "git-upload-pack '/team/repo.git'"],
    ["git@git.example.test", "git-upload-pack '/team/../repo.git'"],
    ["git@git.example.test", "git-upload-pack '/team/repo.git' extra"],
    ["git@git.example.test", "shell"],
])
def test_git_ssh_argv_injection_rejected(arguments):
    """验证 ProxyCommand、端口转发、命令拼接、他户身份、路径穿越、多余参数与交互式 shell 均被拒。"""
    with pytest.raises(ValueError):
        GitSshRequest.from_argv(arguments)


def test_exact_native_ssh_and_direct_issue_action_rejected():
    """验证请求解析出规范远端地址，且签发/撤权/校验动作不能经通用 action 通道直达。"""
    request = read_request()
    assert request.remote_url == "ssh://git@git.example.test:2222/team/repo.git"
    assert request.command == "git-upload-pack '/team/repo.git'"
    AgentRuntimeIpcManager._validate_payload("git_ssh_stream", request.payload())
    for name in ("git_ssh_issue", "git_ssh_revoke", "git_ssh_validate"):
        with pytest.raises(RuntimeIpcError):
            AgentRuntimeIpcManager._validate_payload("action", {"name": name, "input": request.payload()})
    with pytest.raises(RuntimeIpcError):
        AgentRuntimeIpcManager._validate_payload("git_ssh_stream", {**request.payload(), "public_key": "user supplied"})


class FakeWriter:
    """把写入内容累积到内存缓冲的假流写入端。"""

    def __init__(self):
        self.data = bytearray()

    def write(self, payload):
        """追加数据到内存缓冲。"""
        self.data.extend(payload)

    async def drain(self):
        """空实现，保持与 ``asyncio.StreamWriter`` 一致的异步背压接口。"""
        return None

    def close(self):
        """空实现，保持与 ``asyncio.StreamWriter`` 一致的关闭接口。"""
        return None


class FakeProcess:
    """假子进程：预置标准输出内容，可控制是否已结束与被杀状态。"""

    def __init__(self, *, finish: bool):
        self.stdin = FakeWriter()
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.stdout.feed_data(b"pack-data")
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self.returncode = None
        self.finished = asyncio.Event()
        self.killed = False
        if finish:
            self.finished.set()

    async def wait(self):
        """等待进程结束事件，未设返回码时补为 0。"""
        await self.finished.wait()
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def kill(self):
        """标记进程已被杀死，置返回码为 -9 并触发结束事件。"""
        self.killed = True
        self.returncode = -9
        self.finished.set()


def test_agent_owns_identity_native_operation_and_cleans_up(monkeypatch):
    """验证代理自持临时身份执行原生操作，按签发-校验-撤权顺序调用，并在结束后清理私钥。"""
    async def scenario():
        calls, commands, paths = [], [], []

        async def event(action, value, nonce, deadline):
            calls.append((action, value))
            if action == "git_ssh_issue":
                assert value["public_key"].startswith("ssh-ed25519 ")
                return {"key_id": 7, "title": "temporary", "expires_at": int(time.time()) + 120,
                        "ssh_known_hosts": "git.example.test ssh-ed25519 synthetic"}
            return {"authorized": True} if action == "git_ssh_validate" else {"revoked": True}

        async def launch(*args, **kwargs):
            commands.append(args)
            path = Path(args[args.index("-i") + 1])
            assert path.read_bytes().startswith(b"-----BEGIN OPENSSH PRIVATE KEY-----")
            assert path.stat().st_mode & 0o777 == 0o600
            paths.append(path)
            return FakeProcess(finish=True)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
        reader, writer = asyncio.StreamReader(), FakeWriter()
        reader.feed_eof()
        ready = []

        async def mark_ready():
            ready.append(True)

        await GitSshBroker(event=event, now_milliseconds=lambda: int(time.time() * 1000)).run(
            read_request(), reader, writer, ready=mark_ready,
        )
        assert ready == [True]
        assert commands[0][-2:] == ("git@git.example.test", "git-upload-pack '/team/repo.git'")
        assert "IdentityAgent=none" in commands[0]
        assert "StrictHostKeyChecking=yes" in commands[0]
        assert [name for name, _ in calls] == ["git_ssh_issue", "git_ssh_validate", "git_ssh_revoke"]
        assert not paths[0].exists()
        assert b"pack-data" in writer.data
        assert writer.data.endswith(struct.pack("!BII", 3, 4, 0))

    asyncio.run(scenario())


def test_revoked_inflight_operation_is_killed_and_repaired(monkeypatch):
    """验证在途操作被撤权后进程被杀死，并以撤权动作收尾修复状态。"""
    async def scenario():
        calls = []
        process = FakeProcess(finish=False)
        validations = 0

        async def event(action, value, nonce, deadline):
            nonlocal validations
            calls.append(action)
            if action == "git_ssh_issue":
                return {"key_id": 8, "title": "temporary", "expires_at": int(time.time()) + 120,
                        "ssh_known_hosts": "git.example.test ssh-ed25519 synthetic"}
            if action == "git_ssh_validate":
                validations += 1
                return {"authorized": validations == 1}
            return {"revoked": True}

        async def launch(*args, **kwargs):
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
        reader, writer = asyncio.StreamReader(), FakeWriter()
        reader.feed_eof()

        async def ready():
            return None

        with pytest.raises(PermissionError):
            await GitSshBroker(event=event, now_milliseconds=lambda: int(time.time() * 1000),
                               recheck_seconds=0.01).run(read_request(), reader, writer, ready=ready)
        assert process.killed
        assert calls == ["git_ssh_issue", "git_ssh_validate", "git_ssh_validate", "git_ssh_revoke"]

    asyncio.run(scenario())


def test_bootstrap_is_one_bound_read_without_user_key(monkeypatch, tmp_path):
    """验证自举身份只绑定一条读请求，写操作与其他仓库路径均被拒绝。"""
    async def scenario():
        calls = []
        key, hosts = tmp_path / "identity", tmp_path / "known_hosts"
        key.write_text("synthetic bootstrap")
        hosts.write_text("synthetic host")
        bootstrap = GitBootstrapIdentity(read_request(), key, hosts)

        async def event(action, value, nonce, deadline):
            calls.append(action)
            raise PermissionError("runtime lease is not active")

        async def launch(*args, **kwargs):
            assert str(key) in args
            return FakeProcess(finish=True)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)

        async def ready():
            return None

        reader = asyncio.StreamReader()
        reader.feed_eof()
        broker = GitSshBroker(event=event, now_milliseconds=lambda: int(time.time() * 1000))
        await broker.run(read_request(), reader, FakeWriter(), ready=ready, bootstrap=bootstrap)
        with pytest.raises(PermissionError):
            await broker.run(GitSshRequest("git.example.test", 2222, "/team/repo.git", "write"),
                             reader, FakeWriter(), ready=ready, bootstrap=bootstrap)
        with pytest.raises(PermissionError):
            await broker.run(GitSshRequest("git.example.test", 2222, "/team/other.git", "read"),
                             reader, FakeWriter(), ready=ready, bootstrap=bootstrap)
        assert calls == ["git_ssh_issue", "git_ssh_issue"]

    asyncio.run(scenario())


def test_backend_resolves_repository_scope_and_actual_provider_permission(monkeypatch):
    """验证后端按项目与用户解析仓库作用域并调用真实权限提供方，跨仓库与跨项目均被拒。"""
    project, repository, other = str(uuid4()), str(uuid4()), str(uuid4())
    calls = []
    request = read_request()

    def resolve(plugin, project_id, user_id, repository_id):
        """断言解析入参与上下文一致，并返回带 SSH 克隆地址的仓库对象。"""
        assert project_id == project and user_id == 17 and repository_id == repository
        return SimpleNamespace(url=request.remote_url)

    monkeypatch.setattr(git_ssh_auth, "resolve_editor_repository", resolve)

    def provider(name, payload):
        """假 SCM 提供方：列表查询返回目标仓库，其余按仓库 id 校验授权。"""
        calls.append((name, payload))
        if name == "repository.list":
            return [{"project_id": project, "owner_plugin_id": "training-workspace", "state": "active",
                     "ssh_clone_url": request.remote_url, "code_repository_id": repository}]
        assert payload["repository_id"] == repository
        return {"authorized": True}

    plugin = SimpleNamespace(host_call_scm_provider=provider)
    context = {"project_id": project, "actor": {"user_id": 17}}
    event = {"payload": {"name": "git_ssh_validate"}, "nonce": str(uuid4())}
    assert git_ssh_auth.runtime_git_ssh_action(plugin, event, context, request.payload()) == {"authorized": True}
    assert calls[-1][0] == "repository.workspace_user_access"
    with pytest.raises(WorkspaceForbidden):
        git_ssh_auth.runtime_git_ssh_action(plugin, event, context, {**request.payload(), "path": "/other/repo.git"})
    with pytest.raises(WorkspaceForbidden):
        git_ssh_auth.runtime_git_ssh_action(plugin, event, {**context, "project_id": other}, request.payload())
