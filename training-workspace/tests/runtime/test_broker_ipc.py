"""Broker IPC 通道测试：工作区/租约/纪元隔离、载荷校验、结算路由与孤儿清理。"""
from __future__ import annotations

import asyncio
import json
import shutil
import socket
import stat
import uuid
from pathlib import Path

import pytest

from workspace_runtime_agent.broker_ipc import AgentBrokerIpcManager, BrokerIpcError


WORKSPACE_A = "123e4567-e89b-12d3-a456-426614174001"
WORKSPACE_B = "123e4567-e89b-12d3-a456-426614174002"
LEASE_A = "123e4567-e89b-12d3-a456-426614174003"
LEASE_B = "123e4567-e89b-12d3-a456-426614174004"
NOW = 1_786_000_000_000


@pytest.fixture
def ipc_root():
    """提供一个用例结束后自动清理的临时 IPC 根目录。

    Yields:
        本次用例独占的临时目录路径。
    """
    path = Path("/tmp") / f"smbroker-{uuid.uuid4().hex[:12]}"
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def request(
    *,
    workspace_id: str = WORKSPACE_A,
    lease_id: str = LEASE_A,
    fencing_epoch: int = 7,
    nonce: str | None = None,
    deadline: int = NOW + 1_000,
    message_type: str = "admit",
    payload: object | None = None,
) -> dict[str, object]:
    """构造一条 admit 请求，缺省载荷为合法的推理准入参数。

    Args:
        workspace_id: 工作区标识。
        lease_id: 租约标识。
        fencing_epoch: 围栏纪元。
        nonce: 重放防护 nonce，缺省随机生成。
        deadline: 截止时间戳（毫秒）。
        message_type: 消息类型，admit 或 settle。
        payload: 自定义载荷，缺省使用标准准入载荷。

    Returns:
        请求字典。
    """
    return {
        "workspace_id": workspace_id,
        "lease_id": lease_id,
        "fencing_epoch": fencing_epoch,
        "nonce": nonce or str(uuid.uuid4()),
        "deadline": deadline,
        "type": message_type,
        "payload": payload
        if payload is not None
        else {
            "capability": "c" * 43,
            "protocol": "openai_chat",
            "model_id": "example/model-1",
            "request_sha256": "a" * 64,
            "stream": False,
        },
    }


async def exchange(socket_path: Path, value: object) -> tuple[dict[str, object], bytes]:
    """向 Unix 套接字发送一行 JSON 并回读响应。

    Args:
        socket_path: 套接字路径。
        value: 待发送的对象。

    Returns:
        ``(解析后的响应字典, 原始字节)`` 二元组。
    """
    reader, writer = await asyncio.open_unix_connection(socket_path)
    writer.write(json.dumps(value, separators=(",", ":")).encode() + b"\n")
    await writer.drain()
    raw = await asyncio.wait_for(reader.readline(), timeout=2)
    writer.close()
    await writer.wait_closed()
    return json.loads(raw), raw


def manager(*, root: Path, handler, peer_uid=2200, owners=None):
    """构造固定时钟与对端 UID 的 Broker IPC 管理器。

    Args:
        root: IPC 根目录。
        handler: 准入请求处理器。
        peer_uid: 模拟的对端进程 UID。
        owners: 给出时记录 apply_owner 的调用参数。

    Returns:
        AgentBrokerIpcManager 实例。
    """
    return AgentBrokerIpcManager(
        root=root,
        handler=handler,
        clock_milliseconds=lambda: NOW,
        peer_uid_resolver=lambda _writer: peer_uid,
        apply_owner=(
            (lambda path, uid, gid: owners.append((path, uid, gid)))
            if owners is not None
            else lambda _path, _uid, _gid: None
        ),
    )


@pytest.mark.asyncio
async def test_broker_ipc_isolates_workspace_lease_epoch_and_enforces_broker_ownership(
    ipc_root,
):
    """验证不同工作区套接字彼此隔离、目录与套接字权限收紧，且跨绑定请求被拒绝。"""
    owners = []
    calls = []

    async def handler(binding, payload, nonce, deadline):
        calls.append((binding, dict(payload), nonce, deadline))
        return {"admitted": binding.workspace_id}

    ipc = manager(root=ipc_root, handler=handler, owners=owners)
    first = await ipc.prepare(
        workspace_id=WORKSPACE_A,
        lease_id=LEASE_A,
        fencing_epoch=7,
        workspace_uid=1000,
        workspace_gid=1000,
        broker_uid=2200,
        broker_gid=2200,
    )
    second = await ipc.prepare(
        workspace_id=WORKSPACE_B,
        lease_id=LEASE_B,
        fencing_epoch=8,
        workspace_uid=1001,
        workspace_gid=1001,
        broker_uid=2200,
        broker_gid=2200,
    )

    assert first.host_socket != second.host_socket
    assert first.host_socket.parent == first.host_directory
    assert first.host_socket.name == "admit.sock"
    assert stat.S_IMODE(first.host_directory.stat().st_mode) == 0o710
    assert stat.S_IMODE(first.host_socket.lstat().st_mode) == 0o600
    assert (first.host_directory, 2200, 2200) in owners
    assert (first.host_socket, 2200, 2200) in owners

    response, _raw = await exchange(first.host_socket, request())
    assert response == {
        "workspace_id": WORKSPACE_A,
        "lease_id": LEASE_A,
        "fencing_epoch": 7,
        "nonce": calls[0][2],
        "ok": True,
        "data": {"admitted": WORKSPACE_A},
    }
    assert calls[0][0].broker_uid == 2200
    assert calls[0][0].workspace_uid == 1000
    assert calls[0][1]["capability"] == "c" * 43

    mismatch, _raw = await exchange(
        second.host_socket,
        request(workspace_id=WORKSPACE_A, lease_id=LEASE_A, fencing_epoch=7),
    )
    assert mismatch["ok"] is False
    assert mismatch["error_code"] == "binding_mismatch"
    assert len(calls) == 1
    await ipc.close()


@pytest.mark.asyncio
async def test_broker_ipc_rejects_workspace_peer_and_equal_identities(ipc_root):
    """验证工作区 UID 与 broker UID 相同时在准备阶段即拒绝，且不进入处理器。"""
    async def handler(*_args):
        pytest.fail("handler must not run")

    with pytest.raises(BrokerIpcError, match="must differ"):
        await manager(root=ipc_root, handler=handler).prepare(
            workspace_id=WORKSPACE_A,
            lease_id=LEASE_A,
            fencing_epoch=7,
            workspace_uid=2200,
            workspace_gid=1000,
            broker_uid=2200,
            broker_gid=2200,
        )

    ipc = manager(root=ipc_root, handler=handler, peer_uid=1000)
    mount = await ipc.prepare(
        workspace_id=WORKSPACE_A,
        lease_id=LEASE_A,
        fencing_epoch=7,
        workspace_uid=1000,
        workspace_gid=1000,
        broker_uid=2200,
        broker_gid=2200,
    )
    reader, writer = await asyncio.open_unix_connection(mount.host_socket)
    writer.write(json.dumps(request()).encode() + b"\n")
    await writer.drain()
    # 立即拒绝时可能在未读字节的情况下关闭连接（Linux 上是 ECONNRESET）。
    try:
        assert await asyncio.wait_for(reader.read(), timeout=2) == b""
    except ConnectionResetError:
        pass
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except ConnectionResetError:
            pass
        await ipc.close()


@pytest.mark.asyncio
async def test_broker_ipc_rejects_binding_payload_deadline_and_nonce_replay(ipc_root):
    """验证非法截止时间、未知消息类型、残缺载荷与 nonce 重放均被拒绝。"""
    calls = []

    async def handler(*args):
        calls.append(args)
        return {"ok": True}

    ipc = manager(root=ipc_root, handler=handler)
    mount = await ipc.prepare(
        workspace_id=WORKSPACE_A,
        lease_id=LEASE_A,
        fencing_epoch=7,
        workspace_uid=1000,
        workspace_gid=1000,
        broker_uid=2200,
        broker_gid=2200,
    )
    invalids = (
        request(deadline=NOW),
        request(deadline=NOW + 30_001),
        request(message_type="forward"),
        request(payload={"capability": "c" * 43}),
        request(payload={**request()["payload"], "request_sha256": "A" * 64}),
    )
    for value in invalids:
        response, _raw = await exchange(mount.host_socket, value)
        assert response["ok"] is False
    assert len(calls) == 0

    nonce = str(uuid.uuid4())
    accepted, _raw = await exchange(mount.host_socket, request(nonce=nonce))
    replay, _raw = await exchange(mount.host_socket, request(nonce=nonce))
    assert accepted["ok"] is True
    assert replay["error_code"] == "nonce_replayed"
    assert len(calls) == 1
    await ipc.close()


@pytest.mark.asyncio
async def test_broker_ipc_routes_bounded_settlement_only_to_settlement_handler(ipc_root):
    """验证 settle 消息只走结算处理器，不会误入准入处理器。"""
    admissions = []
    settlements = []

    async def admit(*args):
        admissions.append(args)
        return {"admitted": True}

    async def settle(*args):
        settlements.append(args)
        return {"state": "settled"}

    ipc = AgentBrokerIpcManager(
        root=ipc_root,
        handler=admit,
        settlement_handler=settle,
        clock_milliseconds=lambda: NOW,
        peer_uid_resolver=lambda _writer: 2200,
        apply_owner=lambda _path, _uid, _gid: None,
    )
    mount = await ipc.prepare(
        workspace_id=WORKSPACE_A, lease_id=LEASE_A, fencing_epoch=7,
        workspace_uid=1000, workspace_gid=1000, broker_uid=2200, broker_gid=2200,
    )
    response, _raw = await exchange(mount.host_socket, request(
        message_type="settle",
        payload={
            "run_id": WORKSPACE_B,
            "usage": {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
            "outcome": "completed",
        },
    ))
    assert response["ok"] is True
    assert response["data"] == {"state": "settled"}
    assert admissions == []
    assert settlements[0][1]["run_id"] == WORKSPACE_B
    await ipc.close()


@pytest.mark.asyncio
async def test_broker_ipc_rejects_legacy_settlement_capability_field(ipc_root):
    """验证结算载荷中残留的旧 capability 字段被判为非法且不触达处理器。"""
    async def handler(*_args):
        pytest.fail("legacy settlement payload must not reach handler")

    ipc = AgentBrokerIpcManager(
        root=ipc_root,
        handler=handler,
        settlement_handler=handler,
        clock_milliseconds=lambda: NOW,
        peer_uid_resolver=lambda _writer: 2200,
        apply_owner=lambda _path, _uid, _gid: None,
    )
    mount = await ipc.prepare(
        workspace_id=WORKSPACE_A, lease_id=LEASE_A, fencing_epoch=7,
        workspace_uid=1000, workspace_gid=1000, broker_uid=2200, broker_gid=2200,
    )
    response, _raw = await exchange(mount.host_socket, request(
        message_type="settle",
        payload={
            "capability": "c" * 43,
            "run_id": WORKSPACE_B,
            "usage": {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
            "outcome": "completed",
        },
    ))
    assert response["ok"] is False
    assert response["error_code"] == "payload_invalid"
    await ipc.close()


@pytest.mark.asyncio
async def test_broker_ipc_deadline_cleanup_and_handler_failure_do_not_leak_payload(ipc_root):
    """验证超时与处理器异常返回统一错误码，且异常文本不泄漏到响应中。"""
    secret = "credential=not-for-client"

    async def slow_handler(*_args):
        await asyncio.sleep(0.1)
        return {"secret": secret}

    ipc = manager(root=ipc_root, handler=slow_handler)
    mount = await ipc.prepare(
        workspace_id=WORKSPACE_A,
        lease_id=LEASE_A,
        fencing_epoch=7,
        workspace_uid=1000,
        workspace_gid=1000,
        broker_uid=2200,
        broker_gid=2200,
    )
    deadline, _raw = await exchange(mount.host_socket, request(deadline=NOW + 1))
    assert deadline["ok"] is False
    assert deadline["error_code"] == "deadline_exceeded"

    async def failing_handler(*_args):
        raise RuntimeError(secret)

    failing = manager(root=ipc_root / "failure", handler=failing_handler)
    failed_mount = await failing.prepare(
        workspace_id=WORKSPACE_A,
        lease_id=LEASE_A,
        fencing_epoch=7,
        workspace_uid=1000,
        workspace_gid=1000,
        broker_uid=2200,
        broker_gid=2200,
    )
    response, raw = await exchange(failed_mount.host_socket, request())
    assert response["ok"] is False
    assert response["error_code"] == "handler_failed"
    assert secret.encode() not in raw

    await ipc.cleanup(
        workspace_id=WORKSPACE_A, lease_id=LEASE_A, fencing_epoch=7
    )
    assert not mount.host_directory.exists()
    await failing.close()


@pytest.mark.asyncio
async def test_broker_ipc_reconcile_removes_only_safe_crash_leftovers(ipc_root):
    """验证对账只清理本命名空间的合法残留，放过不认识的目录。"""
    async def admit(*_args):
        return {"admitted": True}

    ipc = manager(root=ipc_root, handler=admit)
    stale = ipc_root / "b-0123456789abcdef0123456789abcdef"
    stale.mkdir(parents=True)
    stale_socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale_socket.bind(str(stale / "admit.sock"))
    stale_socket.close()
    await ipc.reconcile_orphans()
    assert not stale.exists()

    unknown = ipc_root / "unexpected"
    unknown.mkdir()
    assert await ipc.reconcile_orphans() == 0
    assert unknown.is_dir()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["symlink", "file", "retry_pending", "retry_symlink", "retry_empty"])
async def test_broker_reconcile_own_namespace_validates_before_cleanup(ipc_root, kind):
    """验证参数化的不安全残留（符号链接、普通文件、待重试队列）在对账前被拒绝且不被破坏。"""
    ipc = manager(root=ipc_root, handler=lambda *_: asyncio.sleep(0))
    ipc_root.mkdir()
    protected = ipc_root / "unknown"
    protected.mkdir()
    marker = protected / "protected"
    marker.write_text("preserve")
    stale = ipc_root / "b-0123456789abcdef0123456789abcdef"
    if kind == "symlink":
        stale.symlink_to(protected, target_is_directory=True)
    elif kind == "file":
        stale.write_text("preserve")
    else:
        stale.mkdir()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.bind(str(stale / "admit.sock"))
        retry = stale / "settlement-retry.jsonl"
        if kind == "retry_symlink":
            retry.symlink_to(protected / "missing")
        else:
            retry.write_text("pending" if kind == "retry_pending" else "")
    if kind == "retry_empty":
        assert await ipc.reconcile_orphans() == 1
        assert not stale.exists()
    else:
        for _ in range(2):
            with pytest.raises(BrokerIpcError, match="unsafe|queue is not empty"):
                await ipc.reconcile_orphans()
            assert stale.exists()
            if kind.startswith("retry"):
                assert stat.S_ISSOCK((stale / "admit.sock").lstat().st_mode)
                assert retry.is_symlink() if kind == "retry_symlink" else retry.read_text() == "pending"
    assert marker.read_text() == "preserve"
