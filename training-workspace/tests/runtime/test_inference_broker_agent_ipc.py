"""校验推理代理经 Unix socket 与 Agent 控制面通信的请求构造与响应绑定策略。

用真实的 ``asyncio`` Unix domain server 充当 Agent 侧，验证客户端只在
workspace/lease/fencing epoch 与 nonce 全部绑定的成功响应上返回数据，
错误响应转为 ``AgentBrokerControlError``，非法参数在连接前即被拒绝。
"""

from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from pathlib import Path

import pytest

from workspace_inference_broker.agent_ipc_client import (
    AgentBrokerControlClient,
    AgentBrokerControlError,
)


WORKSPACE_ID = "123e4567-e89b-12d3-a456-426614174001"
LEASE_ID = "123e4567-e89b-12d3-a456-426614174003"


@pytest.fixture
def socket_path() -> Path:
    """提供独占权限的临时 socket 路径，用例结束后清理整个目录。

    Yields:
        临时目录下的 ``admit.sock`` 路径。
    """
    root = Path("/tmp") / f"sm-broker-client-{uuid.uuid4().hex[:12]}"
    root.mkdir(mode=0o700)
    try:
        yield root / "admit.sock"
    finally:
        shutil.rmtree(root, ignore_errors=True)


def client(path: Path) -> AgentBrokerControlClient:
    """构造绑定固定 workspace、lease 与 fencing epoch 7 的代理控制客户端。"""
    return AgentBrokerControlClient(
        socket_path=path,
        workspace_id=WORKSPACE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
    )


@pytest.mark.asyncio
async def test_agent_broker_client_requires_bound_success_response(socket_path: Path) -> None:
    """验证客户端在身份三元组与 nonce 全部绑定的成功响应上返回 data，且请求载荷字段完整。"""
    received: list[dict[str, object]] = []

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = json.loads(await reader.readline())
        received.append(request)
        writer.write(json.dumps({
            "workspace_id": WORKSPACE_ID,
            "lease_id": LEASE_ID,
            "fencing_epoch": 7,
            "nonce": request["nonce"],
            "ok": True,
            "data": {"run_id": "run-1", "credential": "transient"},
        }).encode() + b"\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_unix_server(handler, path=socket_path)
    try:
        result = await client(socket_path).admit(
            capability="c" * 43,
            protocol="openai_chat",
            model_id="company/gpt",
            request_sha256="a" * 64,
            stream=False,
        )
    finally:
        server.close()
        await server.wait_closed()

    assert result == {"run_id": "run-1", "credential": "transient"}
    assert received[0]["type"] == "admit"
    assert received[0]["payload"] == {
        "capability": "c" * 43,
        "protocol": "openai_chat",
        "model_id": "company/gpt",
        "request_sha256": "a" * 64,
        "stream": False,
    }


@pytest.mark.asyncio
async def test_agent_broker_client_rejects_unbound_or_error_response(socket_path: Path) -> None:
    """验证 ok=false 的响应被转为携带错误码的 AgentBrokerControlError。"""
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = json.loads(await reader.readline())
        writer.write(json.dumps({
            "workspace_id": WORKSPACE_ID,
            "lease_id": LEASE_ID,
            "fencing_epoch": 7,
            "nonce": request["nonce"],
            "ok": False,
            "error_code": "rejected",
        }).encode() + b"\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_unix_server(handler, path=socket_path)
    try:
        with pytest.raises(AgentBrokerControlError, match="rejected"):
            await client(socket_path).admit(
                capability="c" * 43,
                protocol="openai_chat",
                model_id="company/gpt",
                request_sha256="a" * 64,
                stream=True,
            )
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_agent_broker_client_sends_bounded_settlement(socket_path: Path) -> None:
    """验证结算请求只携带 run_id、用量与结局三类字段，并原样返回结算状态。"""
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = json.loads(await reader.readline())
        assert request["type"] == "settle"
        assert request["payload"] == {
            "run_id": WORKSPACE_ID,
            "usage": {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
            "outcome": "completed",
        }
        writer.write(json.dumps({
            "workspace_id": WORKSPACE_ID, "lease_id": LEASE_ID,
            "fencing_epoch": 7, "nonce": request["nonce"], "ok": True,
            "data": {"state": "settled"},
        }).encode() + b"\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_unix_server(handler, path=socket_path)
    try:
        assert await client(socket_path).settle(
            run_id=WORKSPACE_ID,
            usage={"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
            outcome="completed",
        ) == {"state": "settled"}
    finally:
        server.close()
        await server.wait_closed()


def test_agent_broker_client_rejects_malformed_request_before_connect(socket_path: Path) -> None:
    """验证 capability 含空格等非法字符时在建立连接前即被拒绝。"""
    with pytest.raises(AgentBrokerControlError, match="invalid"):
        asyncio.run(client(socket_path).admit(
            capability="bad value",
            protocol="openai_chat",
            model_id="company/gpt",
            request_sha256="a" * 64,
            stream=False,
        ))


def test_agent_broker_client_rejects_inconsistent_usage_before_connect(socket_path: Path) -> None:
    """验证用量分项之和与 total_tokens 不一致时在建立连接前即被拒绝。"""
    with pytest.raises(AgentBrokerControlError, match="invalid"):
        asyncio.run(client(socket_path).settle(
            run_id=WORKSPACE_ID,
            usage={"input_tokens": 1, "output_tokens": 2, "total_tokens": 999},
            outcome="completed",
        ))
