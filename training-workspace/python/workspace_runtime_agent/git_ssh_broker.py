"""Runtime Agent 的原生 Git SSH 数据面：私钥只在 Agent 私有目录中存在。"""

from __future__ import annotations

import asyncio
import os
import struct
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from workspace_git_ssh import GitSshRequest

_CHUNK = 64 * 1024
_MAX_LIFETIME = 7200


class GitSshRateLimit:
    """按工作区共享 Git SSH 字节预算，而不是让并发流分别消耗完整配额。"""

    def __init__(self, bytes_per_second: int) -> None:
        if type(bytes_per_second) is not int or bytes_per_second < 1:
            raise ValueError("workspace SSH bandwidth is invalid")
        self._bytes_per_second = bytes_per_second
        self._lock = asyncio.Lock()

    async def transfer(self, size: int) -> None:
        async with self._lock:
            await asyncio.sleep(size / self._bytes_per_second)


@dataclass(frozen=True, slots=True)
class GitBootstrapIdentity:
    """仅启动阶段 bound repository 读取所需的 Agent 侧密钥。"""
    request: GitSshRequest
    key_file: Path
    hosts_file: Path


async def _frame(writer: asyncio.StreamWriter, lock: asyncio.Lock, channel: int, data: bytes) -> None:
    async with lock:
        writer.write(struct.pack("!BI", channel, len(data)) + data)
        await writer.drain()


async def _copy_input(reader: asyncio.StreamReader, stdin: asyncio.StreamWriter,
                      limit: GitSshRateLimit | None) -> None:
    try:
        while data := await reader.read(_CHUNK):
            if limit is not None:
                await limit.transfer(len(data))
            stdin.write(data)
            await stdin.drain()
    except (ConnectionError, BrokenPipeError):
        pass
    finally:
        stdin.close()


async def _copy_output(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                       lock: asyncio.Lock, channel: int, limit: GitSshRateLimit | None) -> None:
    while data := await reader.read(_CHUNK):
        if limit is not None:
            await limit.transfer(len(data))
        await _frame(writer, lock, channel, data)


class GitSshBroker:
    """对一个固定远端和 Git 命令执行 SSH，拒绝通用端口转发和 shell。"""

    def __init__(self, *, event: Callable[[str, Mapping[str, object], str, int], Awaitable[object]],
                 now_milliseconds: Callable[[], int], recheck_seconds: float = 10.0,
                 bandwidth: GitSshRateLimit | None = None) -> None:
        if not 0 < recheck_seconds <= 10:
            raise ValueError("workspace SSH recheck interval is invalid")
        self._event = event
        self._now = now_milliseconds
        self._recheck_seconds = recheck_seconds
        self._bandwidth = bandwidth

    async def _authorize(self, action: str, value: Mapping[str, object]) -> object:
        return await asyncio.wait_for(
            self._event(action, value, str(uuid.uuid4()), self._now() + 25_000), timeout=25)

    async def _check_while_running(self, request: GitSshRequest, process: asyncio.subprocess.Process) -> None:
        while process.returncode is None:
            await asyncio.sleep(self._recheck_seconds)
            if process.returncode is not None:
                return
            if await self._authorize("git_ssh_validate", request.payload()) != {"authorized": True}:
                raise PermissionError("workspace SSH session is no longer authorized")

    async def run(self, request: GitSshRequest, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                  *, ready: Callable[[], Awaitable[None]],
                  bootstrap: GitBootstrapIdentity | None = None) -> None:
        """以 Gitea 实际用户执行一个受权 Git 请求并回收公钥；启动读路径单独限定。"""
        grant: dict[str, object] | None = None
        process: asyncio.subprocess.Process | None = None
        tasks: list[asyncio.Task] = []
        startup = bootstrap is not None and bootstrap.request == request and request.operation == "read"
        with tempfile.TemporaryDirectory(prefix="tenon-git-ssh-") as directory:
            root = Path(directory)
            try:
                if startup:
                    key_path, hosts_path = bootstrap.key_file, bootstrap.hosts_file
                else:
                    key = Ed25519PrivateKey.generate()
                    public = key.public_key().public_bytes(serialization.Encoding.OpenSSH,
                                                                serialization.PublicFormat.OpenSSH).decode("ascii")
                    value = await self._authorize("git_ssh_issue", {**request.payload(), "public_key": public})
                    if (type(value) is not dict or set(value) != {"key_id", "title", "expires_at", "ssh_known_hosts"}
                            or type(value["key_id"]) is not int or value["key_id"] <= 0
                            or type(value["title"]) is not str or type(value["expires_at"]) is not int
                            or not int(time.time()) < value["expires_at"] <= int(time.time()) + 120
                            or type(value["ssh_known_hosts"]) is not str or not 1 <= len(value["ssh_known_hosts"]) <= 8192):
                        raise PermissionError("workspace SSH session grant is invalid")
                    grant = value
                    key_path = root / "identity"
                    hosts_path = root / "known_hosts"
                    descriptor = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(descriptor, "wb") as file:
                        file.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                                     serialization.NoEncryption()))
                    hosts_path.write_text(value["ssh_known_hosts"] + "\n", encoding="utf-8")
                    hosts_path.chmod(0o600)
                    if await self._authorize("git_ssh_validate", request.payload()) != {"authorized": True}:
                        raise PermissionError("workspace SSH session is no longer authorized")
                # 固定二进制、配置、目标、认证方式和远程 Git 命令。
                process = await asyncio.create_subprocess_exec(
                    "/usr/bin/ssh", "-F", "/dev/null", "-i", str(key_path),
                    "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none",
                    "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={hosts_path}",
                    "-o", "GlobalKnownHostsFile=/dev/null", "-o", "ClearAllForwardings=yes",
                    "-o", "PermitLocalCommand=no", "-o", "RequestTTY=no", "-o", "ProxyCommand=none",
                    "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
                    "-p", str(request.port), f"git@{request.host}", request.command,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                await ready()
                lock = asyncio.Lock()
                incoming = asyncio.create_task(_copy_input(reader, process.stdin, self._bandwidth))
                stdout = asyncio.create_task(_copy_output(process.stdout, writer, lock, 1, self._bandwidth))
                stderr = asyncio.create_task(_copy_output(process.stderr, writer, lock, 2, self._bandwidth))
                wait = asyncio.create_task(process.wait())
                tasks = [incoming, stdout, stderr, wait]
                watcher = None if startup else asyncio.create_task(self._check_while_running(request, process))
                if watcher is not None:
                    tasks.append(watcher)

                async def wait_for_operation() -> int:
                    pending = set(tasks)
                    while wait in pending:
                        completed, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                        for task in completed:
                            task.result()
                    await asyncio.gather(stdout, stderr)
                    return wait.result()

                status = await asyncio.wait_for(wait_for_operation(), timeout=120 if startup else _MAX_LIFETIME)
                await _frame(writer, lock, 3, struct.pack("!I", status if 0 <= status <= 255 else 1))
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                if process is not None and process.returncode is None:
                    process.kill()
                    await process.wait()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                if grant is not None:
                    try:
                        await asyncio.wait_for(self._authorize("git_ssh_revoke", {
                            "key_id": grant["key_id"], "title": grant["title"],
                        }), timeout=3)
                    except Exception:
                        # Provider 的签名标题到期回收覆盖断线、租约撤销和 Agent 异常退出。
                        pass
