#!/usr/bin/env python3
"""Git SSH 客户端的工作区代理，不读取或持有任何 SSH 私钥。"""

from __future__ import annotations

import json
import base64
import os
import socket
import struct
import sys
import threading
import time
import uuid
from pathlib import Path

from workspace_git_ssh import GitSshRequest
from git_http_protocol import USERNAME, GitTarget, clone_target, issue_token

# 单次读写的帧长度上限，同时也是入站帧允许的最大载荷。
_CHUNK = 64 * 1024


def _copy_input(connection: socket.socket) -> None:
    """在后台线程中把标准输入持续写入 IPC 连接，输入结束即半关闭。"""
    try:
        while data := os.read(sys.stdin.fileno(), _CHUNK):
            connection.sendall(data)
        connection.shutdown(socket.SHUT_WR)
    except (OSError, ConnectionError):
        pass


def _read_exact(reader, size: int) -> bytes:
    """从流中精确读取指定字节数。

    Args:
        reader: 提供 read 的字节流。
        size: 需要读取的字节数。

    Returns:
        长度为 size 的字节串。

    Raises:
        ConnectionError: 流在凑满指定长度前提前结束时抛出。
    """
    result = bytearray()
    while len(result) < size:
        value = reader.read(size - len(result))
        if not value:
            raise ConnectionError("Workspace Git SSH broker disconnected")
        result.extend(value)
    return bytes(result)


def run() -> int:
    """按真实 Git argv 申请单次 SSH 数据流并传回 Git 进程状态。

    Git LFS 子命令走另一条路径：不申请 SSH 隧道，而是签发一次性的 HTTPS
    Basic 凭据并把 LFS 批量端点以 JSON 打印给 Git。其余子命令经工作区 IPC
    socket 申请授权，随后按帧回放 stdout、stderr 与退出状态。

    Returns:
        Git 进程退出码；LFS 分支返回 0。

    Raises:
        PermissionError: LFS 目标与主远端不一致，或 IPC 授权回执不符时抛出。
        ConnectionError: broker 提前断开或帧格式非法时抛出。
        KeyError: 必需的工作区环境变量缺失时抛出。
    """
    lfs_request = GitSshRequest.from_lfs_argv(sys.argv[1:])
    if lfs_request is not None:
        # Namespace 只是客户端防泄漏边界；实际权限由每次 HTTPS 请求实时验证。
        primary = GitSshRequest.from_remote(os.environ["SM_WORKSPACE_GIT_REMOTE_URL"], "read")
        https = clone_target(os.environ["SM_WORKSPACE_GIT_HTTPS_REMOTE_URL"])
        if (lfs_request.host != primary.host or lfs_request.port != primary.port
                or lfs_request.path.rsplit("/", 1)[0] != primary.path.rsplit("/", 1)[0]):
            raise PermissionError("Workspace Git LFS target differs")
        target = GitTarget(https.authority, https.path.rsplit("/", 1)[0] + "/" + lfs_request.path.rsplit("/", 1)[1])
        capability = Path("/run/secrets/workspace-capability").read_text(encoding="utf-8").strip()
        proof = issue_token(capability, target, int(time.time()))
        header = "Basic " + base64.b64encode(f"{USERNAME}:{proof}".encode("ascii")).decode("ascii")
        print(json.dumps({"href": f"https://{target.authority}{target.path}/info/lfs",
                          "header": {"Authorization": header}, "expires_in": 90}))
        return 0
    request = GitSshRequest.from_argv(sys.argv[1:])
    workspace = os.environ["SM_WORKSPACE_ID"]
    lease = os.environ["SM_WORKSPACE_LEASE_ID"]
    epoch = int(os.environ["SM_WORKSPACE_FENCING_EPOCH"])
    nonce = str(uuid.uuid4())
    message = {"workspace_id": workspace, "lease_id": lease, "fencing_epoch": epoch,
               "nonce": nonce, "deadline": int(time.time() * 1000) + 25_000,
               "type": "git_ssh_stream", "payload": request.payload()}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(30)
        connection.connect(os.environ["SM_WORKSPACE_IPC_SOCKET"])
        connection.sendall(json.dumps(message, separators=(",", ":")).encode("utf-8") + b"\n")
        with connection.makefile("rb", buffering=0) as reader:
            reply = json.loads(reader.readline(8192))
            if reply != {"workspace_id": workspace, "lease_id": lease, "fencing_epoch": epoch,
                         "nonce": nonce, "ok": True, "data": {"ready": True}}:
                raise PermissionError("Workspace Git SSH authorization failed")
            connection.settimeout(None)
            sender = threading.Thread(target=_copy_input, args=(connection,), daemon=True)
            sender.start()
            while True:
                channel, size = struct.unpack("!BI", _read_exact(reader, 5))
                if size > _CHUNK or channel not in {1, 2, 3} or channel == 3 and size != 4:
                    raise ConnectionError("Workspace Git SSH frame is invalid")
                payload = _read_exact(reader, size)
                if channel == 3:
                    status = struct.unpack("!I", payload)[0]
                    return status if status <= 255 else 1
                target = sys.stdout.buffer if channel == 1 else sys.stderr.buffer
                target.write(payload)
                target.flush()


if __name__ == "__main__":
    try:
        raise SystemExit(run())
    except (OSError, ValueError, KeyError, ConnectionError, PermissionError):
        print("Workspace Git SSH operation failed or is not authorized.", file=sys.stderr)
        raise SystemExit(1)
