"""运行时 IPC 通道测试：纪元套接字绑定、消息类型、速率限制与失败恢复。"""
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
import pytest_asyncio

from workspace_runtime_contracts import parse_runtime_start_command
from .test_agent_runtime import (
    LEASE_ID,
    PROJECT_ID,
    WORKSPACE_ID,
    start_payload,
)


@pytest.fixture
def ipc_root():
    """提供一个短路径的临时 IPC 根目录，用例结束后自动清理。

    Yields:
        本次用例独占的临时目录路径。
    """
    # 受支持宿主上 AF_UNIX 的路径上限是 104/108 字节，因此这里刻意用短路径，
    # 让用例真正走到 broker 逻辑，而不是被 pytest 的长临时目录前缀挡住。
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
    """构造一条绑定工作区、租约与纪元的 IPC 请求。

    Args:
        message_type: 消息类型。
        payload: 消息载荷。
        nonce: 重放防护 nonce，缺省随机生成。
        deadline: 截止时间戳（毫秒）。
        lease_id: 租约标识。
        fencing_epoch: 围栏纪元。

    Returns:
        请求字典。
    """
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
    """把对象序列化为单行 JSON 写入流。

    Args:
        writer: 目标写流。
        value: 待写入的对象。
    """
    writer.write(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
        + b"\n"
    )
    await writer.drain()


async def read_message(reader: asyncio.StreamReader) -> dict[str, object]:
    """从流中读取一行 JSON 并断言其为对象。

    Args:
        reader: 目标读流。

    Returns:
        解析后的响应字典。
    """
    raw = await asyncio.wait_for(reader.readline(), timeout=2)
    assert raw.endswith(b"\n")
    value = json.loads(raw)
    assert isinstance(value, dict)
    return value


@pytest.mark.asyncio
async def test_runtime_ipc_binds_epoch_socket_and_forwards_bound_activity(ipc_root):
    """验证按纪元建立 0600 套接字、转发绑定活动事件，并在清理后移除目录。"""
    from workspace_runtime_agent.ipc import AgentRuntimeIpcManager

    events = []

    async def handle_event(binding, message_type, payload, nonce, deadline):
        """记录事件参数并返回受理结果。"""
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
    """验证通用 action 正常转发，插件域消息类型被拒绝且不触达处理器。"""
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
    """验证 action 按工作区与纪元限速，超出配额后返回限流错误码。"""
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
async def test_training_reads_have_independent_bounded_workspace_owner_host_windows(ipc_root):
    """验证训练读取按工作区、属主与宿主三层独立限速，且不挤占控制类配额。"""
    from workspace_runtime_agent.ipc import AgentRuntimeIpcManager
    from .test_agent_runtime import runtime_spec_payload

    now = [1_752_355_200_000]
    seen = []

    async def handle_event(binding, message_type, payload, nonce, deadline):
        """记录工作区、消息类型与动作名并返回空列表响应。"""
        seen.append((binding.workspace_id, message_type, payload['name']))
        return {'items': [], 'more': False}

    manager = AgentRuntimeIpcManager(root=ipc_root, event_handler=handle_event,
        clock_milliseconds=lambda: now[0], peer_uid_resolver=lambda _writer:1000,
        apply_owner=lambda _path,_uid,_gid:None)
    workspaces=[]

    async def prepare(owner):
        """为指定属主准备一个新工作区并返回其标识、租约与套接字路径。"""
        wid=str(uuid.uuid4())
        lease=str(uuid.uuid4())
        spec=runtime_spec_payload(resource_id=wid, owner_user_id=owner)
        spec['volume']['volume_ref']=f'resource-volume://{wid}'
        command=start_payload(lease_id=lease,spec=spec)
        command['lease']['resource_id']=wid
        command['lease']['placement_id']=str(uuid.uuid4())
        mount=await manager.prepare(parse_runtime_start_command(command))
        workspaces.append(wid)
        return wid,lease,mount.host_socket

    async def rpc(ctx, name='training_read', kind='environments', page=1, **fields):
        """向目标套接字发起一次读取类调用并回传响应。"""
        wid,lease,path=ctx
        reader,writer=await asyncio.open_unix_connection(path)
        try:
            query={'kind':kind,'page':page,**fields}
            request=ipc_request(message_type='action',payload={'name':name,'input':query},lease_id=lease,deadline=now[0]+5000)
            request['workspace_id']=wid
            await write_message(writer,request)
            return await read_message(reader)
        finally:
            writer.close()
            await writer.wait_closed()

    try:
        first=await prepare(42)
        # 启动会加载四个列表，随后切换环境/数据集与视图会读取版本/修订/任务。
        # 这些都是既有的只读动作。
        tabs=('experiments','environments','datasets','capacity','jobs','project_jobs')
        for index in range(60):
            if index % 8 == 6:
                response=await rpc(first,kind='versions',id=PROJECT_ID)
            elif index % 8 == 7:
                response=await rpc(first,kind='revisions',id=PROJECT_ID)
            else:
                response=await rpc(first,kind=tabs[index % 6],page=1+index%2)
            assert response['ok'] is True
        assert (await rpc(first))['error_code']=='training_read_rate_limited'

        # 只读请求不计入既有的 12/60 控制类预算。
        control_names=['submit_training','prepare_snapshot_upload','complete_snapshot_upload']
        for index in range(12):
            assert (await rpc(first,name=control_names[index%3]))['ok'] is True
        assert (await rpc(first,name='submit_training'))['error_code']=='action_rate_limited'
        # 伪装成读取但带可写字段或多余载荷的请求无法绕过控制类保护。
        assert (await rpc(first,kind='environments',write=True))['error_code']=='action_rate_limited'
        assert (await rpc(first,kind='submit'))['error_code']=='action_rate_limited'

        same_owner=await prepare(42)
        for _ in range(30):
            assert (await rpc(same_owner))['ok'] is True
        assert (await rpc(same_owner))['error_code']=='training_read_rate_limited'

        # 不同属主各有独立的 90/分钟预算，但共享有界的 240/分钟宿主预算；
        # 新建工作区或租约不会重置它。
        for owner,count in [(43,60),(44,60),(45,30)]:
            candidate=await prepare(owner)
            for _ in range(count):
                assert (await rpc(candidate))['ok'] is True
        assert (await rpc(candidate))['error_code']=='training_read_rate_limited'
        new_owner=await prepare(46)
        assert (await rpc(new_owner))['error_code']=='training_read_rate_limited'
        assert (await rpc(new_owner,name='submit_training'))['ok'] is True

        now[0]+=60_001
        assert (await rpc(first,kind='versions',id=PROJECT_ID))['ok'] is True
        assert (await rpc(first,name='submit_training'))['ok'] is True
    finally:
        for wid in workspaces:
            await manager.cleanup(wid,7)


@pytest.mark.asyncio
@pytest.mark.parametrize(('failure','expected'),[
    ('runtime_event_binding_stale','workspace_session_stale'),
    ('runtime_event_payload_invalid','invalid_request'),
    ('runtime_event_handler_failed','runtime_unavailable'),
    ('runtime_event_authentication_failed','runtime_unavailable'),
    ('unavailable','runtime_unavailable'),
])
async def test_training_read_returns_only_safe_bounded_runtime_error(ipc_root, failure, expected):
    """验证参数化的上游失败只映射为安全的错误码，不泄漏内部诊断。"""
    from workspace_runtime_agent.ipc import AgentRuntimeIpcManager, RuntimeEventRejected, RuntimeIpcUnavailable
    async def handle_event(*_args):
        """按用例注入不可用异常或事件拒绝异常。"""
        if failure == 'unavailable':
            raise RuntimeIpcUnavailable('private upstream url and diagnostics')
        raise RuntimeEventRejected(failure)
    manager=AgentRuntimeIpcManager(root=ipc_root,event_handler=handle_event,
        clock_milliseconds=lambda:1_752_355_200_000,peer_uid_resolver=lambda _writer:1000,
        apply_owner=lambda _path,_uid,_gid:None)
    mount=await manager.prepare(parse_runtime_start_command(start_payload()))
    try:
        reader,writer=await asyncio.open_unix_connection(mount.host_socket)
        try:
            await write_message(writer,ipc_request(message_type='action',payload={'name':'training_read','input':{'kind':'environments','page':1}}))
            response=await read_message(reader)
            assert response['ok'] is False and response['error_code']==expected
            assert set(response)=={'workspace_id','lease_id','fencing_epoch','nonce','ok','error_code'}
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        await manager.cleanup(WORKSPACE_ID,7)


@pytest.mark.asyncio
async def test_runtime_ipc_recovers_orphaned_socket_but_rejects_live_agent(ipc_root):
    """验证拒绝重复准备活跃 Agent，但套接字成为孤儿后可被新管理器接管。"""
    from workspace_runtime_agent.ipc import AgentRuntimeIpcManager, RuntimeIpcError

    command = parse_runtime_start_command(start_payload())

    def manager():
        """构造一个使用相同根目录的 IPC 管理器。"""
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
    """验证过期纪元、已过期截止时间与 nonce 重放均被拒绝且不触达处理器。"""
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
    """验证 prepare_stop 经已注册扩展完成 nonce 绑定的结果往返。"""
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
    """验证等待扩展注册期间运行时被清理时，等待方以不可用失败而非挂死。"""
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
    """验证非规范根目录被拒绝，且对端 UID 不符时连接被直接断开。"""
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
        # Linux 可能在读取已缓冲请求之前就拒绝并对 AF_UNIX 连接发 RST；
        # macOS 则报告 EOF。
        rejected = b""
    assert rejected == b""
    writer.close()
    try:
        await writer.wait_closed()
    except ConnectionResetError:
        pass
    await manager.cleanup(WORKSPACE_ID, 7)


def test_runtime_ipc_source_never_listens_on_tcp():
    """验证 IPC 源码只用 Unix 套接字，不含任何 TCP 监听或回环地址。"""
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
    """验证启动对账保留活跃纪元的套接字，只清理无主纪元目录。"""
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
    """验证已注册扩展通道的读取不设空闲超时，长连接不会被误关。"""
    source = (
        plugin_paths_for(__file__).root
        / "python"
        / "workspace_runtime_agent"
        / "ipc.py"
    ).read_text(encoding="utf-8")

    assert "await self._read(extension.reader, timeout_seconds=None)" in source


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["symlink", "file", "epoch_symlink"])
async def test_runtime_reconcile_own_namespace_rejects_unsafe_entries(ipc_root, kind):
    """验证参数化的不安全条目（符号链接、普通文件、纪元子符号链接）被拒且不破坏无关目录。"""
    from workspace_runtime_agent.ipc import AgentRuntimeIpcManager, RuntimeIpcError

    manager = AgentRuntimeIpcManager(
        root=ipc_root,
        event_handler=lambda *_: asyncio.sleep(0),
        clock_milliseconds=lambda: 1_752_355_200_000,
    )
    ipc_root.mkdir()
    protected = ipc_root / "unknown"
    protected.mkdir()
    marker = protected / "marker"
    marker.write_text("preserve")
    entry = ipc_root / WORKSPACE_ID
    if kind == "symlink":
        entry.symlink_to(protected, target_is_directory=True)
    elif kind == "file":
        entry.write_text("preserve")
    else:
        entry.mkdir()
        (entry / "7").symlink_to(protected, target_is_directory=True)
    with pytest.raises(RuntimeIpcError, match="unsafe"):
        await manager.reconcile_orphans({})
    assert marker.read_text() == "preserve"
    assert entry.exists()


@pytest_asyncio.fixture
async def multi_ipc(ipc_root):
    """提供一个已准备好的 IPC 管理器与扩展注册辅助，用于多宿主场景。

    Args:
        ipc_root: 临时 IPC 根目录夹具。

    Yields:
        ``(管理器, 注册函数)`` 二元组。
    """
    from workspace_runtime_agent.ipc import AgentRuntimeIpcManager

    ipc = AgentRuntimeIpcManager(
        root=ipc_root,
        event_handler=lambda *_: asyncio.sleep(0, result={}),
        clock_milliseconds=lambda: 1_752_355_200_000,
        peer_uid_resolver=lambda _: 1000,
        apply_owner=lambda *_: None,
    )
    mount = await ipc.prepare(parse_runtime_start_command(start_payload()))
    writers = []

    async def register(session_id=None, lease_id=LEASE_ID, fencing_epoch=7):
        """建立一条连接并向管理器注册扩展，返回读写流与响应。

        Args:
            session_id: 可选的会话标识。
            lease_id: 注册使用的租约标识。
            fencing_epoch: 注册使用的围栏纪元。

        Returns:
            ``(读流, 写流, 注册响应)`` 三元组。
        """
        reader, writer = await asyncio.open_unix_connection(mount.host_socket)
        writers.append(writer)
        payload = {"protocol_version": 1, "extension_version": "1.2.3"}
        if session_id is not None:
            payload["session_id"] = session_id
        await write_message(writer, ipc_request(
            message_type="register", payload=payload,
            lease_id=lease_id, fencing_epoch=fencing_epoch,
        ))
        return reader, writer, await read_message(reader)

    try:
        yield ipc, register
    finally:
        for writer in writers:
            writer.close()
        await asyncio.gather(*(writer.wait_closed() for writer in writers), return_exceptions=True)
        await ipc.cleanup(WORKSPACE_ID, 7)


def _stop_request(ipc, timeout=2):
    """发起一次 prepare_stop 并返回待完成的任务。"""
    return asyncio.create_task(ipc.prepare_stop(
        workspace_id=WORKSPACE_ID, lease_id=LEASE_ID, fencing_epoch=7,
        reason="user_requested", timeout_seconds=timeout,
    ))


async def _stop_response(writer, request, *, saved=True, documents=(), failed=False, truncated=False):
    """按请求回写一条 prepare_stop_result 响应。

    Args:
        writer: 目标写流。
        request: 收到的 prepare_stop 请求。
        saved: 是否已保存完成。
        documents: 脏文档列表。
        failed: 脏状态收集是否失败。
        truncated: 脏文档列表是否被截断。
    """
    await write_message(writer, {
        **request, "type": "prepare_stop_result",
        "payload": {"saved": saved, "dirty": {
            "dirty_documents": list(documents), "dirty_documents_truncated": truncated,
            "collection_failed": failed, "repositories": [],
        }},
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("old_state", ["clean", "dirty", "unknown", "truncated", "rejected"])
async def test_multiple_extension_hosts_prepare_all_and_preserve_dirty_guard(multi_ipc, old_state):
    """验证参数化的旧宿主状态下所有扩展都收到 prepare_stop，且脏文档不泄漏。"""
    ipc, register = multi_ipc
    old_reader, old_writer, old_ack = await register(str(uuid.uuid4()))
    new_reader, new_writer, new_ack = await register(str(uuid.uuid4()))
    assert old_ack["ok"] and new_ack["ok"]
    task = _stop_request(ipc)
    old_request, new_request = await asyncio.gather(read_message(old_reader), read_message(new_reader))
    assert old_request["nonce"] != new_request["nonce"]
    assert old_request["deadline"] == new_request["deadline"]
    await _stop_response(new_writer, new_request)
    await asyncio.sleep(0)
    assert not task.done()
    await _stop_response(
        old_writer, old_request, saved=old_state != "rejected",
        documents=("private/cannot-leak.py",) if old_state == "dirty" else (),
        failed=old_state == "unknown", truncated=old_state == "truncated",
    )
    result = await task
    assert result["saved"] is (old_state == "clean")
    assert "private/cannot-leak.py" not in str(result)
    assert result["dirty"]["collection_failed"] is (old_state == "unknown")


@pytest.mark.asyncio
async def test_multiple_extension_hosts_timeout_and_recover_same_session(multi_ipc):
    """验证宿主超时后覆盖不全即拒绝，同会话重连补齐后恢复正常。"""
    from workspace_runtime_agent.ipc import RuntimeIpcUnavailable

    ipc, register = multi_ipc
    old_id, new_id = str(uuid.uuid4()), str(uuid.uuid4())
    old_reader, old_writer, old_ack = await register(old_id)
    new_reader, new_writer, new_ack = await register(new_id)
    assert old_ack["ok"] and new_ack["ok"]
    task = _stop_request(ipc, timeout=1)
    await read_message(old_reader)
    new_req = await read_message(new_reader)
    await _stop_response(new_writer, new_req)
    with pytest.raises(RuntimeIpcUnavailable):
        await task
    old_writer.close()
    await old_writer.wait_closed()
    await asyncio.sleep(0.01)
    with pytest.raises(RuntimeIpcUnavailable, match="coverage is incomplete"):
        await _stop_request(ipc)
    old_reader, old_writer, old_ack = await register(old_id)
    assert old_ack["ok"]
    task = _stop_request(ipc)
    old_req, new_req = await asyncio.gather(read_message(old_reader), read_message(new_reader))
    await asyncio.gather(_stop_response(old_writer, old_req), _stop_response(new_writer, new_req))
    assert (await task)["saved"] is True


@pytest.mark.asyncio
async def test_multiple_extension_hosts_reject_cross_socket_nonce_and_duplicate_live_session(multi_ipc):
    """验证跨套接字应答、重复会话注册与租约/纪元不符的注册都被拒绝。"""
    from workspace_runtime_agent.ipc import RuntimeIpcUnavailable

    ipc, register = multi_ipc
    old_id = str(uuid.uuid4())
    old_reader, old_writer, ack = await register(old_id)
    assert ack["ok"]
    new_reader, new_writer, ack = await register(str(uuid.uuid4()))
    assert ack["ok"]
    _, _, duplicate = await register(old_id)
    assert not duplicate["ok"]
    assert duplicate["error_code"] == "extension_already_registered"
    _, _, other_lease = await register(str(uuid.uuid4()), lease_id=str(uuid.uuid4()))
    assert not other_lease["ok"]
    _, _, other_epoch = await register(str(uuid.uuid4()), fencing_epoch=8)
    assert not other_epoch["ok"]
    task = _stop_request(ipc)
    old_req, new_req = await asyncio.gather(read_message(old_reader), read_message(new_reader))
    await _stop_response(new_writer, old_req)
    assert (await read_message(new_reader))["error_code"] == "prepare_stop_not_pending"
    await _stop_response(old_writer, old_req)
    with pytest.raises(RuntimeIpcUnavailable):
        await task


@pytest.mark.asyncio
async def test_extension_join_during_prepare_blocks_incomplete_snapshot(multi_ipc):
    """验证 prepare 期间新扩展加入时阻止产出不完整的快照。"""
    from workspace_runtime_agent.ipc import RuntimeIpcUnavailable

    ipc, register = multi_ipc
    old_reader, old_writer, ack = await register(str(uuid.uuid4()))
    assert ack["ok"]
    task = _stop_request(ipc)
    old_req = await read_message(old_reader)
    new_reader, new_writer, ack = await register(str(uuid.uuid4()))
    assert ack["ok"]
    await _stop_response(old_writer, old_req)
    with pytest.raises(RuntimeIpcUnavailable, match="sessions changed"):
        await task
    task = _stop_request(ipc)
    old_req, new_req = await asyncio.gather(read_message(old_reader), read_message(new_reader))
    await asyncio.gather(_stop_response(old_writer, old_req), _stop_response(new_writer, new_req))
    assert (await task)["saved"] is True


@pytest.mark.asyncio
async def test_extension_session_cap_does_not_certify_incomplete_coverage(multi_ipc):
    """验证扩展会话数打满上限时，停止请求仍因覆盖不全被拒绝。"""
    from workspace_runtime_agent.ipc import RuntimeIpcUnavailable

    ipc, register = multi_ipc
    for _ in range(8):
        _, _, ack = await register(str(uuid.uuid4()))
        assert ack["ok"]
    _, _, overflow = await register(str(uuid.uuid4()))
    assert overflow["error_code"] == "extension_session_limit"
    with pytest.raises(RuntimeIpcUnavailable, match="coverage is incomplete"):
        await _stop_request(ipc)


@pytest.mark.asyncio
async def test_stop_notice_broadcasts_to_all_registered_extension_hosts(multi_ipc):
    """验证停止通知广播到所有已注册扩展宿主，各自使用独立 nonce。"""
    ipc, register = multi_ipc
    registered = [await register(str(uuid.uuid4())) for _ in range(2)]
    assert all(ack["ok"] for _, _, ack in registered)
    task = asyncio.create_task(ipc.send_stop_notice(
        workspace_id=WORKSPACE_ID, lease_id=LEASE_ID, fencing_epoch=7,
        reason="idle_timeout", countdown_seconds=120, cancellable=True, timeout_seconds=2,
    ))
    requests = await asyncio.gather(*(read_message(reader) for reader, _, _ in registered))
    assert requests[0]["nonce"] != requests[1]["nonce"]
    for (_, writer, _), request in zip(registered, requests):
        await write_message(writer, {**request, "type": "stop_notice_ack", "payload": {"received": True}})
    assert await task == {"received": True}


@pytest.mark.asyncio
async def test_stop_save_audit_visible_at_warning_and_redacted(multi_ipc, caplog):
    """验证停止保存审计在 WARNING 级可见，且只记录计数不泄漏路径与原因原文。"""
    import logging

    ipc, register = multi_ipc
    old_reader, old_writer, old_ack = await register(str(uuid.uuid4()))
    new_reader, new_writer, new_ack = await register(str(uuid.uuid4()))
    assert old_ack["ok"] and new_ack["ok"]
    with caplog.at_level(logging.WARNING):
        task = _stop_request(ipc)
        old_req, new_req = await asyncio.gather(read_message(old_reader), read_message(new_reader))
        await _stop_response(new_writer, new_req)
        await write_message(old_writer, {
            **old_req, "type": "prepare_stop_result",
            "payload": {"saved": False, "dirty": {
                "dirty_documents": [], "collection_failed": True,
                "save_check_reason": "save_timeout",
            }},
        })
        assert not (await task)["saved"]
        assert "reason=unsafe_documents" in caplog.text
        assert "save_timeout:1" in caplog.text
        caplog.clear()
        task = _stop_request(ipc)
        old_req, new_req = await asyncio.gather(read_message(old_reader), read_message(new_reader))
        await _stop_response(new_writer, new_req)
        await write_message(old_writer, {
            **old_req, "type": "prepare_stop_result",
            "payload": {"saved": False, "dirty": {
                "dirty_documents": ["private/secret-path"], "collection_failed": True,
                "save_check_reason": "secret/reason",
            }},
        })
        assert not (await task)["saved"]
        assert "dirty_documents:1" in caplog.text
        assert "secret-path" not in caplog.text
        assert "secret/reason" not in caplog.text
        caplog.clear()
        old_writer.close()
        await old_writer.wait_closed()
        await asyncio.sleep(.01)
        from workspace_runtime_agent.ipc import RuntimeIpcUnavailable
        with pytest.raises(RuntimeIpcUnavailable):
            await _stop_request(ipc)
        assert "reason=session_coverage_incomplete" in caplog.text
        assert "disconnected_sessions=1" in caplog.text
        assert "session unavailable reason=peer_eof" in caplog.text
        assert "active_sessions=1" in caplog.text


@pytest.mark.asyncio
async def test_renderer_server_terminal_proof_retires_only_exact_clean_disconnected_host(ipc_root):
    """验证只有服务端权威终局证明能让渲染器世代退役，伪造或降级元数据均被拒。"""
    from workspace_runtime_agent.ipc import AgentRuntimeIpcManager, RuntimeIpcUnavailable

    permitted = True
    permitted_extension = True
    authority_identity = (100, 200)

    async def verify_extension(binding, writer, server_identity, expected):
        """校验扩展权威身份并返回是否允许该进程标识。"""
        assert binding.lease_id == LEASE_ID and server_identity == (100, 200)
        return permitted_extension and expected in {(12, 300), (13, 400)}

    async def verify(binding, writer):
        """校验服务端权威身份，不允许时返回 None。"""
        assert binding.lease_id == LEASE_ID and binding.fencing_epoch == 7
        return authority_identity if permitted else None

    ipc = AgentRuntimeIpcManager(
        root=ipc_root, event_handler=lambda *_: asyncio.sleep(0, result={}),
        clock_milliseconds=lambda: 1_752_355_200_000, peer_uid_resolver=lambda _: 1000,
        apply_owner=lambda *_: None, server_authority_verifier=verify,
        extension_authority_verifier=verify_extension,
    )
    mount = await ipc.prepare(parse_runtime_start_command(start_payload()))
    writers = []

    async def server_event(event, metadata, **additional):
        """发送一条渲染器生命周期事件并回传响应。"""
        reader, writer = await asyncio.open_unix_connection(mount.host_socket)
        await write_message(writer, ipc_request(message_type="renderer_lifecycle", payload={
            "event":event, **metadata, **additional,
        }))
        ack = await read_message(reader)
        writer.close()
        await writer.wait_closed()
        return ack

    def generation():
        """生成一对渲染器标识与世代元数据。"""
        renderer = {"renderer_id":str(uuid.uuid4()), "management_id":str(uuid.uuid4())}
        return renderer, {**renderer, "generation":1, "extension_id":str(uuid.uuid4()), "session_id":str(uuid.uuid4())}

    async def register(metadata, legacy=False):
        """按给定元数据注册扩展会话，legacy 为 True 时降级为仅带 session_id。"""
        reader, writer = await asyncio.open_unix_connection(mount.host_socket)
        writers.append(writer)
        await write_message(writer, ipc_request(message_type="register", payload={
            "protocol_version":1, "extension_version":"1.2.3",
            **({"session_id":metadata["session_id"]} if legacy else metadata),
        }))
        return reader, writer, await read_message(reader)

    async def final(reader, writer, metadata):
        """回报会话最终干净状态并回传响应。"""
        await write_message(writer, ipc_request(message_type="session_final_clean", payload={
            "session_id":metadata["session_id"], "unsaved_file_count":0, "collection_complete":True,
        }))
        return await read_message(reader)

    old_renderer, old = generation()
    new_renderer, new = generation()
    try:
        permitted = False
        assert not (await server_event("renderer_open", old_renderer))["ok"]
        permitted = True
        assert (await server_event("renderer_open", old_renderer))["ok"]
        assert (await server_event("generation_open", old))["ok"]
        _, _, no_process = await register(old)
        assert not no_process["ok"]
        assert (await server_event("generation_process",old,process_id=12,process_started=300))["ok"]
        permitted_extension = False
        _, _, false_process = await register(old)
        assert not false_process["ok"]
        permitted_extension = True
        _, _, downgraded = await register(old, legacy=True)
        assert not downgraded["ok"]
        old_reader, old_writer, ack = await register(old)
        assert ack["ok"]
        assert (await server_event("renderer_open", new_renderer))["ok"]
        assert (await server_event("generation_open", new))["ok"]
        assert (await server_event("generation_process",new,process_id=13,process_started=400))["ok"]
        new_reader, new_writer, ack = await register(new)
        assert ack["ok"]
        # 其他已注册的套接字不能替旧宿主确认。
        fake_reader, fake_writer = await asyncio.open_unix_connection(mount.host_socket)
        await write_message(fake_writer, ipc_request(message_type="session_final_clean", payload={
            "session_id":old["session_id"],"unsaved_file_count":0,"collection_complete":True,
        }))
        assert not (await read_message(fake_reader))["ok"]
        fake_writer.close()
        await fake_writer.wait_closed()
        assert (await final(old_reader, old_writer, old))["ok"]
        old_writer.close()
        await old_writer.wait_closed()
        await asyncio.sleep(.01)
        assert (await server_event("generation_fenced",old))["ok"]
        # 扩展侧干净的 EOF 加上服务端 EH 围栏，并不足以证明页面已终局。
        with pytest.raises(RuntimeIpcUnavailable):
            await _stop_request(ipc)
        authority_identity = (101, 201)
        forged = await server_event("renderer_terminal",old_renderer,modified_count=0,working_copies_complete=True,terminal=True)
        assert not forged["ok"]
        authority_identity = (100, 200)
        with pytest.raises(RuntimeIpcUnavailable):
            await _stop_request(ipc)
        assert not (await server_event("renderer_terminal",old_renderer,modified_count=1,working_copies_complete=True,terminal=True))["ok"]
        assert (await server_event("renderer_terminal",old_renderer,modified_count=0,working_copies_complete=True,terminal=True))["ok"]
        task = _stop_request(ipc)
        request = await read_message(new_reader)
        await _stop_response(new_writer,request)
        assert (await task)["saved"] is True
        # 已退役的世代不能以旧元数据或降级元数据重新接入。
        _, _, retired = await register(old)
        assert not retired["ok"]
        _, _, downgraded = await register(old,legacy=True)
        assert not downgraded["ok"]
        # 所有渲染器世代都确实干净终局后，管理器停止才可在没有活跃编辑器的
        # 情况下继续，而不是从空的 IPC 状态去猜。
        assert (await final(new_reader,new_writer,new))["ok"]
        new_writer.close()
        await new_writer.wait_closed()
        await asyncio.sleep(.01)
        assert (await server_event("generation_fenced",new))["ok"]
        assert (await server_event("renderer_terminal",new_renderer,modified_count=0,working_copies_complete=True,terminal=True))["ok"]
        assert (await _stop_request(ipc))["saved"] is True
    finally:
        for writer in writers: writer.close()
        await asyncio.gather(*(writer.wait_closed() for writer in writers),return_exceptions=True)
        await ipc.cleanup(WORKSPACE_ID,7)


@pytest.mark.asyncio
async def test_pending_renderer_authority_verification_cannot_race_prepare_stop(ipc_root):
    """验证权威校验挂起期间发起停止请求会失败，不会与校验竞态。"""
    from workspace_runtime_agent.ipc import AgentRuntimeIpcManager, RuntimeIpcUnavailable

    entered, release = asyncio.Event(), asyncio.Event()

    async def verify(_binding, _writer):
        """阻塞在校验中直到被显式放行。"""
        entered.set()
        await release.wait()
        return (100, 200)

    ipc = AgentRuntimeIpcManager(
        root=ipc_root, event_handler=lambda *_: asyncio.sleep(0, result={}),
        clock_milliseconds=lambda: 1_752_355_200_000, peer_uid_resolver=lambda _: 1000,
        apply_owner=lambda *_: None, server_authority_verifier=verify,
    )
    mount = await ipc.prepare(parse_runtime_start_command(start_payload()))
    reader, writer = await asyncio.open_unix_connection(mount.host_socket)
    authority_reader, authority_writer = await asyncio.open_unix_connection(mount.host_socket)
    try:
        await write_message(writer, ipc_request(message_type="register",payload={
            "protocol_version":1,"extension_version":"1.2.3","session_id":str(uuid.uuid4()),
        }))
        assert (await read_message(reader))["ok"]
        await write_message(authority_writer,ipc_request(message_type="renderer_lifecycle",payload={
            "event":"renderer_open","renderer_id":str(uuid.uuid4()),"management_id":str(uuid.uuid4()),
        }))
        await asyncio.wait_for(entered.wait(),2)
        with pytest.raises(RuntimeIpcUnavailable):
            await _stop_request(ipc)
        release.set()
        assert (await read_message(authority_reader))["ok"]
        # 服务端已知有新渲染器，但其 EH 尚未注册。
        with pytest.raises(RuntimeIpcUnavailable):
            await _stop_request(ipc)
    finally:
        release.set()
        for item in (writer,authority_writer): item.close()
        await asyncio.gather(writer.wait_closed(),authority_writer.wait_closed(),return_exceptions=True)
        await ipc.cleanup(WORKSPACE_ID,7)


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery", ["startup_record", "orphan_socket"])
async def test_recovered_same_epoch_cannot_certify_only_newest_editor(ipc_root, recovery):
    """验证参数化的同纪元恢复路径下，只有最新编辑器在线时以历史不可用拒绝。"""
    from workspace_runtime_agent.ipc import AgentRuntimeIpcManager, RuntimeIpcUnavailable

    ipc = AgentRuntimeIpcManager(
        root=ipc_root, event_handler=lambda *_: asyncio.sleep(0, result={}),
        clock_milliseconds=lambda: 1_752_355_200_000, peer_uid_resolver=lambda _: 1000,
        apply_owner=lambda *_: None,
    )
    if recovery == "startup_record":
        ipc.mark_recovered_epoch(WORKSPACE_ID,7)
    else:
        stale = ipc_root / WORKSPACE_ID / "7"
        stale.mkdir(parents=True)
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as old:
            old.bind(str(stale/"control.sock"))
    command = parse_runtime_start_command(start_payload())
    mount = await ipc.prepare(command)
    # 同一活跃 Agent 内重复准备不会清除恢复状态。
    assert await ipc.prepare(command) == mount
    reader, writer = await asyncio.open_unix_connection(mount.host_socket)
    try:
        await write_message(writer,ipc_request(message_type="register",payload={
            "protocol_version":1,"extension_version":"1.2.3","session_id":str(uuid.uuid4()),
        }))
        assert (await read_message(reader))["ok"]
        with pytest.raises(RuntimeIpcUnavailable,match="history unavailable"):
            await _stop_request(ipc)
    finally:
        writer.close()
        await writer.wait_closed()
        await ipc.cleanup(WORKSPACE_ID,7)
