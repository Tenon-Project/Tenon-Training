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

_CHUNK = 64 * 1024


def _copy_input(connection: socket.socket) -> None:
    try:
        while data := os.read(sys.stdin.fileno(), _CHUNK):
            connection.sendall(data)
        connection.shutdown(socket.SHUT_WR)
    except (OSError, ConnectionError):
        pass


def _read_exact(reader, size: int) -> bytes:
    result = bytearray()
    while len(result) < size:
        value = reader.read(size - len(result))
        if not value:
            raise ConnectionError("Workspace Git SSH broker disconnected")
        result.extend(value)
    return bytes(result)


def run() -> int:
    """按真实 Git argv 申请单次 SSH 数据流并传回 Git 进程状态。"""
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
