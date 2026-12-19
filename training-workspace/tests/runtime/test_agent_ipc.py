from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

import asyncio
import json
import os
import shutil
import socket
import stat
import uuid
from pathlib import Path

import pytest

from workspace_runtime_contracts import parse_runtime_start_command
from .test_agent_runtime import (
    LEASE_ID,
    WORKSPACE_ID,
    start_payload,
)


@pytest.fixture
def ipc_root():
    # AF_UNIX has a 104/108-byte path ceiling on the supported hosts.  Keep the
    # fixture short so the test exercises the broker rather than pytest's long
    # temporary-directory prefix.
    path = Path("/tmp") / f"smipc-{uuid.uuid4().hex[:12]}"
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def ipc_request(
    *,
    message_type: str,
    payload: object,
    nonce: str | None = None,
    deadline: int = 1_752_355_205_000,
    lease_id: str = LEASE_ID,
    fencing_epoch: int = 7,
) -> dict[str, object]:
    return {
        "workspace_id": WORKSPACE_ID,
        "lease_id": lease_id,
        "fencing_epoch": fencing_epoch,
        "nonce": nonce or str(uuid.uuid4()),
        "deadline": deadline,
        "type": message_type,
        "payload": payload,
    }


async def write_message(writer: asyncio.StreamWriter, value: object) -> None:
    writer.write(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
        + b"\n"
    )
    await writer.drain()


async def read_message(reader: asyncio.StreamReader) -> dict[str, object]:
    raw = await asyncio.wait_for(reader.readline(), timeout=2)
    assert raw.endswith(b"\n")
    value = json.loads(raw)
    assert isinstance(value, dict)
    return value


@pytest.mark.asyncio
async def test_runtime_ipc_binds_epoch_socket_and_forwards_bound_activity(ipc_root):
    from workspace_runtime_agent.ipc import AgentRuntimeIpcManager

    events = []

    async def handle_event(binding, message_type, payload, nonce, deadline):
        events.append((binding, message_type, payload, nonce, deadline))
        return {"accepted": True}

    manager = AgentRuntimeIpcManager(
        root=ipc_root,
        event_handler=handle_event,
        clock_milliseconds=lambda: 1_752_355_200_000,
        peer_uid_resolver=lambda _writer: 1000,
        apply_owner=lambda _path, _uid, _gid: None,
    )
    command = parse_runtime_start_command(start_payload())

    mount = await manager.prepare(command)

    assert mount.host_directory == ipc_root / WORKSPACE_ID / "7"
    assert mount.container_directory == "/run/tenon"
    assert mount.container_socket == "/run/tenon/control.sock"
    assert mount.host_socket.exists()
    assert stat.S_ISSOCK(mount.host_socket.lstat().st_mode)
    assert stat.S_IMODE(mount.host_socket.lstat().st_mode) == 0o600

    reader, writer = await asyncio.open_unix_connection(mount.host_socket)
    request = ipc_request(
        message_type="activity",
        payload={
            "kind": "document",
            "occurred_at": "2025-07-13T00:00:00Z",
            "status": {
                "dirty_state": "dirty",
                "unsaved_file_count": 1,
                "git_change_count": 4,
                "active_terminal_count": 2,
                "active_task_count": 0,
                "debug_active": False,
            },
        },
    )
    await write_message(writer, request)
    response = await read_message(reader)

    assert response == {
        "workspace_id": WORKSPACE_ID,
        "lease_id": LEASE_ID,
        "fencing_epoch": 7,
        "nonce": request["nonce"],
        "ok": True,
        "data": {"accepted": True},
    }
    assert events[0][0].workspace_id == WORKSPACE_ID
    assert events[0][0].uid == 1000
    assert events[0][1:3] == (
        "activity",
        {
            "kind": "document",
            "occurred_at": "2025-07-13T00:00:00Z",
            "status": {
                "dirty_state": "dirty",
                "unsaved_file_count": 1,
                "git_change_count": 4,
                "active_terminal_count": 2,
                "active_task_count": 0,
                "debug_active": False,
            },
        },
    )
    writer.close()
    await writer.wait_closed()

    await manager.cleanup(WORKSPACE_ID, 7)
    assert not mount.host_directory.exists()


@pytest.mark.asyncio
async def test_runtime_ipc_forwards_generic_action_and_rejects_domain_message_type(
    ipc_root,
):
    from workspace_runtime_agent.ipc import AgentRuntimeIpcManager

    events = []

    async def handle_event(binding, message_type, payload, nonce, deadline):
        events.append((binding, message_type, payload, nonce, deadline))
        return {"accepted": True}

    manager = AgentRuntimeIpcManager(
        root=ipc_root,
        event_handler=handle_event,
        clock_milliseconds=lambda: 1_752_355_200_000,
        peer_uid_resolver=lambda _writer: 1000,
        apply_owner=lambda _path, _uid, _gid: None,
    )
    mount = await manager.prepare(
        parse_runtime_start_command(start_payload())
    )

    reader, writer = await asyncio.open_unix_connection(mount.host_socket)
    action = ipc_request(
        message_type="action",
        payload={"name": "sample_action", "input": {"value": "bounded"}},
    )
    await write_message(writer, action)
    assert (await read_message(reader))["ok"] is True
    writer.close()
    await writer.wait_closed()

    reader, writer = await asyncio.open_unix_connection(mount.host_socket)
    domain_message = ipc_request(
        message_type="plugin_domain_action",
        payload={"input": {}},
    )
    await write_message(writer, domain_message)
    rejected = await read_message(reader)
    assert rejected["ok"] is False
    assert rejected["error_code"] == "message_type_unsupported"
    writer.close()
    await writer.wait_closed()

    assert len(events) == 1
    assert events[0][1:3] == (
        "action",
        {"name": "sample_action", "input": {"value": "bounded"}},
    )
    await manager.cleanup(WORKSPACE_ID, 7)


@pytest.mark.asyncio
async def test_runtime_ipc_rate_limits_actions_per_workspace_epoch(ipc_root):
    from workspace_runtime_agent.ipc import AgentRuntimeIpcManager

    events = []

    async def handle_event(*args):
        events.append(args)
        return {"accepted": True}

    manager = AgentRuntimeIpcManager(
        root=ipc_root,
        event_handler=handle_event,
        clock_milliseconds=lambda: 1_752_355_200_000,
        peer_uid_resolver=lambda _writer: 1000,
        apply_owner=lambda _path, _uid, _gid: None,
    )
    mount = await manager.prepare(
        parse_runtime_start_command(start_payload())
    )

    for index in range(13):
        reader, writer = await asyncio.open_unix_connection(mount.host_socket)
        await write_message(
            writer,
            ipc_request(
                message_type="action",
                payload={"name": "sample_action", "input": {"index": index}},
            ),
        )
        response = await read_message(reader)
        if index < 12:
            assert response["ok"] is True
        else:
            assert response["ok"] is False
            assert response["error_code"] == "action_rate_limited"
        writer.close()
        await writer.wait_closed()

    assert len(events) == 12
    await manager.cleanup(WORKSPACE_ID, 7)


@pytest.mark.asyncio
async def test_runtime_ipc_recovers_orphaned_socket_but_rejects_live_agent(ipc_root):
    from workspace_runtime_agent.ipc import AgentRuntimeIpcManager, RuntimeIpcError

    command = parse_runtime_start_command(start_payload())

    def manager():
        return AgentRuntimeIpcManager(
            root=ipc_root,
            event_handler=lambda *_args: asyncio.sleep(0, result={}),
            clock_milliseconds=lambda: 1_752_355_200_000,
            peer_uid_resolver=lambda _writer: 1000,
            apply_owner=lambda _path, _uid, _gid: None,
        )

    first = manager()
    mount = await first.prepare(command)
    second = manager()
    with pytest.raises(RuntimeIpcError, match="active Agent"):
        await second.prepare(command)

    crashed = first._runtimes[WORKSPACE_ID]
    crashed.server.close()
    await crashed.server.wait_closed()

    recovered = await second.prepare(command)
    assert recovered.host_socket == mount.host_socket
    await second.cleanup(WORKSPACE_ID, 7)


@pytest.mark.asyncio
async def test_runtime_ipc_rejects_stale_identity_expired_deadline_and_replay(ipc_root):
    from workspace_runtime_agent.ipc import AgentRuntimeIpcManager

    calls = []

    async def handle_event(*args):
        calls.append(args)
        return {}

    manager = AgentRuntimeIpcManager(
        root=ipc_root,
        event_handler=handle_event,
        clock_milliseconds=lambda: 1_752_355_200_000,
        peer_uid_resolver=lambda _writer: 1000,
        apply_owner=lambda _path, _uid, _gid: None,
    )
    mount = await manager.prepare(
        parse_runtime_start_command(start_payload())
    )

    requests = (
        ipc_request(message_type="activity", payload={}, fencing_epoch=6),
        ipc_request(
            message_type="activity",
            payload={},
            deadline=1_752_355_199_999,
        ),
    )
    for request in requests:
        reader, writer = await asyncio.open_unix_connection(mount.host_socket)
        await write_message(writer, request)
        response = await read_message(reader)
        assert response["ok"] is False
        assert response["error_code"] in {"stale_runtime", "deadline_invalid"}
        writer.close()
        await writer.wait_closed()

    replay = ipc_request(
        message_type="activity",
        payload={"kind": "focus", "occurred_at": "2025-07-13T00:00:00Z"},
    )
    first_reader, first_writer = await asyncio.open_unix_connection(mount.host_socket)
    await write_message(first_writer, replay)
    assert (await read_message(first_reader))["ok"] is True
    first_writer.close()
    await first_writer.wait_closed()

    second_reader, second_writer = await asyncio.open_unix_connection(mount.host_socket)
    await write_message(second_writer, replay)
    second = await read_message(second_reader)
    assert second["ok"] is False
    assert second["error_code"] == "nonce_replayed"
    second_writer.close()
    await second_writer.wait_closed()
    assert len(calls) == 1

    await manager.cleanup(WORKSPACE_ID, 7)


@pytest.mark.asyncio
async def test_runtime_ipc_prepare_stop_round_trip_uses_registered_extension(ipc_root):
    from workspace_runtime_agent.ipc import AgentRuntimeIpcManager

    manager = AgentRuntimeIpcManager(
        root=ipc_root,
        event_handler=lambda *_args: asyncio.sleep(0, result={}),
        clock_milliseconds=lambda: 1_752_355_200_000,
        peer_uid_resolver=lambda _writer: 1000,
        apply_owner=lambda _path, _uid, _gid: None,
    )
    mount = await manager.prepare(
        parse_runtime_start_command(start_payload())
    )
    reader, writer = await asyncio.open_unix_connection(mount.host_socket)
    registration = ipc_request(
        message_type="register",
        payload={"protocol_version": 1, "extension_version": "0.1.0"},
    )
    await write_message(writer, registration)
    assert (await read_message(reader))["ok"] is True
    assert await manager.wait_registered(
        workspace_id=WORKSPACE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
        timeout_seconds=2,
    ) == "0.1.0"

    pending = asyncio.create_task(
        manager.prepare_stop(
            workspace_id=WORKSPACE_ID,
            lease_id=LEASE_ID,
            fencing_epoch=7,
            reason="idle_timeout",
            timeout_seconds=15,
        )
    )
    request = await read_message(reader)
    assert request["type"] == "prepare_stop"
    assert request["payload"] == {"reason": "idle_timeout"}
    assert request["workspace_id"] == WORKSPACE_ID
    assert request["lease_id"] == LEASE_ID
    assert request["fencing_epoch"] == 7
    assert request["deadline"] == 1_752_355_215_000

    summary = {
        "saved": True,
        "dirty": {"dirty_documents": [], "repositories": []},
    }
    await write_message(
        writer,
        {
            "workspace_id": WORKSPACE_ID,
            "lease_id": LEASE_ID,
            "fencing_epoch": 7,
            "nonce": request["nonce"],
            "deadline": request["deadline"],
            "type": "prepare_stop_result",
            "payload": summary,
        },
    )
    assert await asyncio.wait_for(pending, timeout=2) == summary

    writer.close()
    await writer.wait_closed()
    await manager.cleanup(WORKSPACE_ID, 7)


@pytest.mark.asyncio
async def test_runtime_ipc_stop_notice_round_trip_uses_registered_extension(ipc_root):
    """stop_notice 通过注册扩展完成 nonce 绑定的 ack 往返。"""
    from workspace_runtime_agent.ipc import AgentRuntimeIpcManager

    manager = AgentRuntimeIpcManager(
        root=ipc_root,
        event_handler=lambda *_args: asyncio.sleep(0, result={}),
        clock_milliseconds=lambda: 1_752_355_200_000,
        peer_uid_resolver=lambda _writer: 1000,
        apply_owner=lambda _path, _uid, _gid: None,
    )
    mount = await manager.prepare(
        parse_runtime_start_command(start_payload())
    )
    reader, writer = await asyncio.open_unix_connection(mount.host_socket)
    registration = ipc_request(
        message_type="register",
        payload={"protocol_version": 1, "extension_version": "0.1.0"},
    )
    await write_message(writer, registration)
    assert (await read_message(reader))["ok"] is True
    await manager.wait_registered(
        workspace_id=WORKSPACE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
        timeout_seconds=2,
    )

    pending = asyncio.create_task(
        manager.send_stop_notice(
            workspace_id=WORKSPACE_ID,
            lease_id=LEASE_ID,
            fencing_epoch=7,
            reason="idle_timeout",
            countdown_seconds=120,
            cancellable=True,
        )
    )
    request = await read_message(reader)
    assert request["type"] == "stop_notice"
    assert request["payload"]["reason"] == "idle_timeout"
    assert request["payload"]["countdown_seconds"] == 120
    assert request["payload"]["cancellable"] is True
    assert request["payload"]["effective_at"] == 1_752_355_200_000

    await write_message(
        writer,
        {
            "workspace_id": WORKSPACE_ID,
            "lease_id": LEASE_ID,
            "fencing_epoch": 7,
            "nonce": request["nonce"],
            "deadline": request["deadline"],
            "type": "stop_notice_ack",
            "payload": {"received": True},
        },
    )
    assert await asyncio.wait_for(pending, timeout=2) == {"received": True}
    writer.close()
    await writer.wait_closed()
    await manager.cleanup(WORKSPACE_ID, 7)


@pytest.mark.asyncio
async def test_runtime_ipc_stop_notice_rejects_short_countdown_and_unreachable_extension(
    ipc_root,
):
    """不足 120 秒被拒绝，未注册扩展时静默返回空结果。"""
    from workspace_runtime_agent.ipc import AgentRuntimeIpcManager, RuntimeIpcError

    manager = AgentRuntimeIpcManager(
        root=ipc_root,
        event_handler=lambda *_args: asyncio.sleep(0, result={}),
        clock_milliseconds=lambda: 1_752_355_200_000,
        peer_uid_resolver=lambda _writer: 1000,
        apply_owner=lambda _path, _uid, _gid: None,
    )
    await manager.prepare(parse_runtime_start_command(start_payload()))
    with pytest.raises(RuntimeIpcError, match="invalid"):
        await manager.send_stop_notice(
            workspace_id=WORKSPACE_ID,
            lease_id=LEASE_ID,
            fencing_epoch=7,
            reason="max_runtime",
            countdown_seconds=119,
            cancellable=False,
        )
    assert await manager.send_stop_notice(
        workspace_id=WORKSPACE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
        reason="max_runtime",
        countdown_seconds=120,
        cancellable=False,
    ) == {}
    await manager.cleanup(WORKSPACE_ID, 7)


@pytest.mark.asyncio
async def test_runtime_ipc_stop_notice_rejects_unknown_ack_nonce(ipc_root):
    """未知 ack nonce 不得完成其他 stop_notice 请求。"""
    from workspace_runtime_agent.ipc import AgentRuntimeIpcManager

    manager = AgentRuntimeIpcManager(
        root=ipc_root,
        event_handler=lambda *_args: asyncio.sleep(0, result={}),
        clock_milliseconds=lambda: 1_752_355_200_000,
        peer_uid_resolver=lambda _writer: 1000,
        apply_owner=lambda _path, _uid, _gid: None,
    )
    mount = await manager.prepare(parse_runtime_start_command(start_payload()))
    reader, writer = await asyncio.open_unix_connection(mount.host_socket)
    registration = ipc_request(
        message_type="register",
        payload={"protocol_version": 1, "extension_version": "0.1.0"},
    )
    await write_message(writer, registration)
    assert (await read_message(reader))["ok"] is True
    pending = asyncio.create_task(
        manager.send_stop_notice(
            workspace_id=WORKSPACE_ID,
            lease_id=LEASE_ID,
            fencing_epoch=7,
            reason="max_runtime",
            countdown_seconds=120,
            cancellable=False,
            timeout_seconds=1,
        )
    )
    request = await read_message(reader)
    await write_message(
        writer,
        {**request, "nonce": str(uuid.uuid4()), "type": "stop_notice_ack", "payload": {"received": True}},
    )
    rejected = await read_message(reader)
    assert rejected["ok"] is False
    assert rejected["error_code"] == "stop_notice_not_pending"
    assert await asyncio.wait_for(pending, timeout=2) == {}
    writer.close()
    await writer.wait_closed()
    await manager.cleanup(WORKSPACE_ID, 7)


@pytest.mark.asyncio
async def test_runtime_ipc_extension_readiness_fails_when_runtime_is_cleaned_up(ipc_root):
    from workspace_runtime_agent.ipc import (
        AgentRuntimeIpcManager,
        RuntimeIpcUnavailable,
    )

    manager = AgentRuntimeIpcManager(
        root=ipc_root,
        event_handler=lambda *_args: asyncio.sleep(0, result={}),
        clock_milliseconds=lambda: 1_752_355_200_000,
        peer_uid_resolver=lambda _writer: 1000,
        apply_owner=lambda _path, _uid, _gid: None,
    )
    await manager.prepare(parse_runtime_start_command(start_payload()))
    waiting = asyncio.create_task(
        manager.wait_registered(
            workspace_id=WORKSPACE_ID,
            lease_id=LEASE_ID,
            fencing_epoch=7,
            timeout_seconds=2,
        )
    )
    await asyncio.sleep(0)
    await manager.cleanup(WORKSPACE_ID, 7)

    with pytest.raises(RuntimeIpcUnavailable, match="unavailable"):
        await waiting


@pytest.mark.asyncio
async def test_runtime_ipc_rejects_wrong_peer_uid_and_unsafe_root(ipc_root):
    from workspace_runtime_agent.ipc import AgentRuntimeIpcManager, RuntimeIpcError

    with pytest.raises(RuntimeIpcError, match="root"):
        AgentRuntimeIpcManager(
            root=ipc_root / "relative" / "..",
            event_handler=lambda *_args: None,
            clock_milliseconds=lambda: 1,
        )

    manager = AgentRuntimeIpcManager(
        root=ipc_root,
        event_handler=lambda *_args: asyncio.sleep(0, result={}),
        clock_milliseconds=lambda: 1_752_355_200_000,
        peer_uid_resolver=lambda _writer: 1001,
        apply_owner=lambda _path, _uid, _gid: None,
    )
    mount = await manager.prepare(
        parse_runtime_start_command(start_payload())
    )
    reader, writer = await asyncio.open_unix_connection(mount.host_socket)
    await write_message(
        writer,
        ipc_request(
            message_type="activity",
            payload={"kind": "focus", "occurred_at": "2025-07-13T00:00:00Z"},
        ),
    )
    try:
        rejected = await asyncio.wait_for(reader.read(), timeout=2)
    except ConnectionResetError:
        # Linux may reset an AF_UNIX connection when the peer is rejected
        # before the already-buffered request is read; macOS reports EOF.
        rejected = b""
    assert rejected == b""
    writer.close()
    try:
        await writer.wait_closed()
    except ConnectionResetError:
        pass
    await manager.cleanup(WORKSPACE_ID, 7)


def test_runtime_ipc_source_never_listens_on_tcp():
    source = (
        plugin_paths_for(__file__).root
        / "python"
        / "workspace_runtime_agent"
        / "ipc.py"
    ).read_text(encoding="utf-8")

    assert "start_unix_server" in source
    assert "start_server(" not in source
    assert "0.0.0.0" not in source
    assert "127.0.0.1" not in source


@pytest.mark.asyncio
async def test_runtime_ipc_startup_reconcile_removes_stale_socket_epoch(ipc_root):
    from workspace_runtime_agent.ipc import AgentRuntimeIpcManager

    epoch = ipc_root / WORKSPACE_ID / "7"
    epoch.mkdir(parents=True)
    control_socket = epoch / "control.sock"
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(control_socket))
    stale.close()
    manager = AgentRuntimeIpcManager(
        root=ipc_root,
        event_handler=lambda *_args: asyncio.sleep(0, result={}),
        clock_milliseconds=lambda: 1_752_355_200_000,
    )

    assert await manager.reconcile_orphans({WORKSPACE_ID: 7}) == 0
    assert control_socket.exists()
    assert await manager.reconcile_orphans({}) == 1
    assert not epoch.exists()


def test_registered_extension_channel_has_no_idle_read_timeout():
    source = (
        plugin_paths_for(__file__).root
        / "python"
        / "workspace_runtime_agent"
        / "ipc.py"
    ).read_text(encoding="utf-8")

    assert "await self._read(extension.reader, timeout_seconds=None)" in source
