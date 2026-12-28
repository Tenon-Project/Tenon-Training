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

# 单次读写的数据块大小。
_CHUNK = 64 * 1024
# 单次 SSH 会话允许的最长生命周期（秒），启动读路径另行收紧。
_MAX_LIFETIME = 7200


class GitSshRateLimit:
    """按工作区共享 Git SSH 字节预算，而不是让并发流分别消耗完整配额。"""

    def __init__(self, bytes_per_second: int) -> None:
        """保存工作区级字节速率上限。

        Args:
            bytes_per_second: 每秒允许的字节数，必须为正整数。

        Raises:
            ValueError: 速率不是正整数。
        """
        if type(bytes_per_second) is not int or bytes_per_second < 1:
            raise ValueError("workspace SSH bandwidth is invalid")
        self._bytes_per_second = bytes_per_second
        self._lock = asyncio.Lock()

    async def transfer(self, size: int) -> None:
        """按字节数消耗共享预算，必要时睡眠以贴合速率上限。

        Args:
            size: 本次传输的字节数。
        """
        async with self._lock:
            await asyncio.sleep(size / self._bytes_per_second)


@dataclass(frozen=True, slots=True)
class GitBootstrapIdentity:
    """仅启动阶段 bound repository 读取所需的 Agent 侧密钥。"""

    request: GitSshRequest
    key_file: Path
    hosts_file: Path


async def _frame(writer: asyncio.StreamWriter, lock: asyncio.Lock, channel: int, data: bytes) -> None:
    """按「通道号 + 长度 + 数据」的帧格式串行写出一条 SSH 通道消息。

    Args:
        writer: 下游 SSH 连接写入流。
        lock: 帧写入互斥锁，保证同一连接上的帧不交错。
        channel: SSH 通道号。
        data: 帧载荷。
    """
    async with lock:
        writer.write(struct.pack("!BI", channel, len(data)) + data)
        await writer.drain()


async def _copy_input(reader: asyncio.StreamReader, stdin: asyncio.StreamWriter,
                      limit: GitSshRateLimit | None) -> None:
    """把客户端输入按块转发给 ssh 子进程，可选地施加带宽限制。

    Args:
        reader: 客户端输入读取流。
        stdin: ssh 子进程的标准输入。
        limit: 带宽限制器；为 None 时不限速。
    """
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
    """把 ssh 子进程输出按块加帧回传给客户端，可选地施加带宽限制。

    Args:
        reader: ssh 子进程输出读取流。
        writer: 下游 SSH 连接写入流。
        lock: 帧写入互斥锁。
        channel: 承载该输出的 SSH 通道号。
        limit: 带宽限制器；为 None 时不限速。
    """
    while data := await reader.read(_CHUNK):
        if limit is not None:
            await limit.transfer(len(data))
        await _frame(writer, lock, channel, data)


class GitSshBroker:
    """对一个固定远端和 Git 命令执行 SSH，拒绝通用端口转发和 shell。"""

    def __init__(self, *, event: Callable[[str, Mapping[str, object], str, int], Awaitable[object]],
                 now_milliseconds: Callable[[], int], recheck_seconds: float = 10.0,
                 bandwidth: GitSshRateLimit | None = None) -> None:
        """保存授权事件回调、时间回调、复检间隔与带宽限制器。

        Args:
            event: 向控制面发起授权事件的回调。
            now_milliseconds: 毫秒时间回调。
            recheck_seconds: 运行期授权复检间隔，取值 0 到 10 秒。
            bandwidth: 工作区级带宽限制器；为 None 时不限速。

        Raises:
            ValueError: 复检间隔不在 0 到 10 秒开区间内。
        """
        if not 0 < recheck_seconds <= 10:
            raise ValueError("workspace SSH recheck interval is invalid")
        self._event = event
        self._now = now_milliseconds
        self._recheck_seconds = recheck_seconds
        self._bandwidth = bandwidth

    async def _authorize(self, action: str, value: Mapping[str, object]) -> object:
        """发起一次带 25 秒超时的授权事件调用。

        Args:
            action: 授权动作名。
            value: 授权事件载荷。

        Returns:
            控制面返回的授权结果。

        Raises:
            asyncio.TimeoutError: 授权事件在 25 秒内未返回。
        """
        return await asyncio.wait_for(
            self._event(action, value, str(uuid.uuid4()), self._now() + 25_000), timeout=25)

    async def _check_while_running(self, request: GitSshRequest, process: asyncio.subprocess.Process) -> None:
        """在子进程运行期间周期性复检授权，失效即抛错终止会话。

        Args:
            request: 本次 Git SSH 请求。
            process: 正在运行的 ssh 子进程。

        Raises:
            PermissionError: 复检结果不再是已授权。
        """
        while process.returncode is None:
            await asyncio.sleep(self._recheck_seconds)
            if process.returncode is not None:
                return
            if await self._authorize("git_ssh_validate", request.payload()) != {"authorized": True}:
                raise PermissionError("workspace SSH session is no longer authorized")

    async def run(self, request: GitSshRequest, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                  *, ready: Callable[[], Awaitable[None]],
                  bootstrap: GitBootstrapIdentity | None = None) -> None:
        """以 Gitea 实际用户执行一个受权 Git 请求并回收公钥；启动读路径单独限定。

        Args:
            request: 已严格定位到仓库的 Git SSH 请求。
            reader: 客户端输入读取流。
            writer: 客户端输出写入流。
            ready: 会话就绪回调，在子进程启动后调用。
            bootstrap: 启动阶段的预置密钥身份；仅在请求匹配且为读操作时生效。

        Raises:
            PermissionError: 公钥签发结果非法，或会话授权失效。
            asyncio.TimeoutError: 会话超过允许的生命周期。
            OSError: 创建 ssh 子进程失败。
        """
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
                    """等待全部 IO 与监控任务收敛后返回子进程退出码。"""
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
