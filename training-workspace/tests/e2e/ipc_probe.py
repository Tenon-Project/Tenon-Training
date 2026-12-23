#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import select
import socket
import time
import uuid
from pathlib import Path


RUNTIME_DIR = Path("/workspace/runtime")
SOCKET_PATH = RUNTIME_DIR / "agent.sock"
READY_PATH = RUNTIME_DIR / "ipc-ready"
REGISTERED_PATH = RUNTIME_DIR / "ipc-registered.json"
TRIGGER_PATH = RUNTIME_DIR / "ipc-trigger"
PROOF_PATH = RUNTIME_DIR / "ipc-proof.json"
MAX_MESSAGE_BYTES = 256 * 1024


def identity() -> dict[str, object]:
    workspace_id = os.environ["SM_WORKSPACE_ID"]
    lease_id = os.environ["SM_WORKSPACE_LEASE_ID"]
    fencing_epoch = int(os.environ["SM_WORKSPACE_FENCING_EPOCH"])
    uuid.UUID(workspace_id)
    uuid.UUID(lease_id)
    if fencing_epoch < 1:
        raise ValueError("fencing epoch must be positive")
    return {
        "workspace_id": workspace_id,
        "lease_id": lease_id,
        "fencing_epoch": fencing_epoch,
    }


def read_line(connection: socket.socket, timeout: float) -> dict[str, object]:
    connection.settimeout(timeout)
    chunks = bytearray()
    while b"\n" not in chunks:
        chunk = connection.recv(4096)
        if not chunk:
            raise RuntimeError("IPC connection closed before a complete message")
        chunks.extend(chunk)
        if len(chunks) > MAX_MESSAGE_BYTES:
            raise RuntimeError("IPC message exceeds the bounded test limit")
    line, remainder = bytes(chunks).split(b"\n", 1)
    if remainder:
        raise RuntimeError("IPC probe received more than one message at a time")
    value = json.loads(line.decode("utf-8"))
    if not isinstance(value, dict):
        raise RuntimeError("IPC message must be an object")
    return value


def write_json(path: Path, value: object) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    temporary.replace(path)


def register_extension(
    connection: socket.socket,
    request: dict[str, object],
    expected: dict[str, object],
) -> None:
    if any(request.get(key) != value for key, value in expected.items()):
        raise RuntimeError("extension registration identity differs")
    if request.get("type") != "register":
        raise RuntimeError("extension message must register")
    nonce = str(request.get("nonce") or "")
    uuid.UUID(nonce)
    payload = request.get("payload")
    if payload != {"protocol_version": 1, "extension_version": "0.2.0"}:
        raise RuntimeError("extension registration contract differs")
    connection.sendall((json.dumps({
        **expected,
        "nonce": nonce,
        "ok": True,
    }, separators=(",", ":")) + "\n").encode("utf-8"))
    write_json(REGISTERED_PATH, {"registered": True, **expected})


def reject_duplicate_registration(
    connection: socket.socket,
    request: dict[str, object],
    expected: dict[str, object],
) -> None:
    nonce = str(request.get("nonce") or "")
    uuid.UUID(nonce)
    connection.sendall((json.dumps({
        **expected,
        "nonce": nonce,
        "ok": False,
        "error_code": "extension_already_registered",
    }, separators=(",", ":")) + "\n").encode("utf-8"))


def wait_for_trigger(
    server: socket.socket,
    connection: socket.socket,
    expected: dict[str, object],
    timeout: float,
) -> socket.socket:
    deadline = time.monotonic() + timeout
    active: socket.socket | None = connection
    while time.monotonic() < deadline:
        if TRIGGER_PATH.is_file() and active is not None:
            return active
        wait_seconds = min(0.25, max(0.01, deadline - time.monotonic()))
        monitored = [server] + ([active] if active is not None else [])
        readable, _, _ = select.select(monitored, [], [], wait_seconds)
        if active is not None and active in readable:
            if active.recv(1, socket.MSG_PEEK):
                raise RuntimeError("registered extension sent an unsolicited message")
            active.close()
            active = None
        if server not in readable:
            continue
        incoming, _ = server.accept()
        keep_open = False
        try:
            request = read_line(incoming, 5)
            if any(request.get(key) != value for key, value in expected.items()):
                raise RuntimeError("secondary IPC identity differs")
            if request.get("type") == "activity":
                nonce = str(request.get("nonce") or "")
                uuid.UUID(nonce)
                incoming.sendall((json.dumps({
                    **expected,
                    "nonce": nonce,
                    "ok": True,
                    "data": {},
                }, separators=(",", ":")) + "\n").encode("utf-8"))
            elif request.get("type") == "register":
                if active is None:
                    register_extension(incoming, request, expected)
                    active = incoming
                    keep_open = True
                else:
                    reject_duplicate_registration(incoming, request, expected)
            else:
                raise RuntimeError("unexpected secondary IPC request")
        finally:
            if not keep_open:
                incoming.close()
    raise TimeoutError("prepare-stop trigger was not created")


def main() -> None:
    expected = identity()
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    for path in (SOCKET_PATH, READY_PATH, REGISTERED_PATH, TRIGGER_PATH, PROOF_PATH):
        path.unlink(missing_ok=True)

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(SOCKET_PATH))
        os.chmod(SOCKET_PATH, 0o600)
        server.listen(4)
        server.settimeout(300)
        READY_PATH.touch(mode=0o600)
        connection, _ = server.accept()
        try:
            register = read_line(connection, 30)
            register_extension(connection, register, expected)

            connection = wait_for_trigger(server, connection, expected, 300)
            request_nonce = str(uuid.uuid4())
            request_deadline = int(time.time() * 1000) + 30_000
            connection.sendall((json.dumps({
                **expected,
                "nonce": request_nonce,
                "deadline": request_deadline,
                "type": "prepare_stop",
                "payload": {"reason": "e2e"},
            }, separators=(",", ":")) + "\n").encode("utf-8"))
            result = read_line(connection, 30)
            if any(result.get(key) != value for key, value in expected.items()):
                raise RuntimeError("prepare-stop result identity differs")
            if result.get("nonce") != request_nonce or result.get("type") != "prepare_stop_result":
                raise RuntimeError("prepare-stop result contract differs")
            if result.get("deadline") != request_deadline:
                raise RuntimeError("prepare-stop result deadline differs")
            result_payload = result.get("payload")
            if not isinstance(result_payload, dict) or not isinstance(result_payload.get("saved"), bool):
                raise RuntimeError("prepare-stop result payload is invalid")
            if not isinstance(result_payload.get("dirty"), dict):
                raise RuntimeError("prepare-stop dirty summary is invalid")
            write_json(PROOF_PATH, {
                "registered": True,
                "prepare_stop": result_payload,
                **expected,
            })
        finally:
            connection.close()


if __name__ == "__main__":
    main()
