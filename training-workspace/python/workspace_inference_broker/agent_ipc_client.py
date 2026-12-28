"""Inference Broker 到 Agent 私有 admission socket 的最小客户端。"""
from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Mapping
from pathlib import Path
from uuid import UUID, uuid4


# 允许向 Agent 申请准入的推理协议族。
_PROTOCOLS = frozenset({"openai_chat", "openai_responses", "anthropic_messages"})
# 结算允许的结果枚举，覆盖正常完成与各类中止场景。
_SETTLEMENT_OUTCOMES = frozenset({"completed", "timeout", "client_disconnect", "upstream_error", "response_limit", "usage_invalid"})
# 单条 IPC 消息的字节上限，请求与响应同口径限制。
_MAXIMUM_MESSAGE_BYTES = 16 * 1024


class AgentBrokerControlError(RuntimeError):
    """只向 Broker 暴露稳定错误；绝不带 capability、credential 或请求内容。"""


class AgentBrokerControlClient:
    """Broker 侧调用 Agent admission socket 的客户端，负责绑定校验与响应复核。"""

    def __init__(
        self,
        *,
        socket_path: Path,
        workspace_id: str,
        lease_id: str,
        fencing_epoch: int,
        timeout_seconds: int = 15,
    ) -> None:
        """保存工作区绑定参数并校验其合法性。

        Args:
            socket_path: Agent admission socket 的绝对路径。
            workspace_id: 工作区 UUID 字符串。
            lease_id: 租约 UUID 字符串。
            fencing_epoch:  fencing 纪元，必须为正整数。
            timeout_seconds: 单次交互超时秒数，取值 1 到 30。

        Raises:
            AgentBrokerControlError: socket 路径、绑定标识、纪元或超时不合法。
        """
        if not isinstance(socket_path, Path) or not socket_path.is_absolute():
            raise AgentBrokerControlError("Broker control socket is invalid")
        self._socket = socket_path
        self._workspace_id = _uuid(workspace_id, "workspace_id")
        self._lease_id = _uuid(lease_id, "lease_id")
        if type(fencing_epoch) is not int or fencing_epoch < 1:
            raise AgentBrokerControlError("Broker control binding is invalid")
        if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 30:
            raise AgentBrokerControlError("Broker control timeout is invalid")
        self._epoch = fencing_epoch
        self._timeout = timeout_seconds

    async def admit(
        self,
        *,
        capability: str,
        protocol: str,
        model_id: str,
        request_sha256: str,
        stream: bool,
    ) -> dict[str, object]:
        """向 Agent 申请一次推理准入，换取短期凭据与 run_id。

        Args:
            capability: Agent 下发的不透明 capability 令牌。
            protocol: 推理协议族，须属于 _PROTOCOLS。
            model_id: 目标模型标识。
            request_sha256: 请求体的 SHA-256 十六进制摘要。
            stream: 是否流式请求。

        Returns:
            Agent 返回的准入数据字典。

        Raises:
            AgentBrokerControlError: 请求字段非法、控制通道不可用，或准入被拒。
        """
        if (
            not isinstance(capability, str)
            or not 43 <= len(capability) <= 256
            or not capability.isascii()
            or any(character.isspace() for character in capability)
            or protocol not in _PROTOCOLS
            or not isinstance(model_id, str)
            or not model_id or len(model_id) > 255
            or not isinstance(request_sha256, str)
            or len(request_sha256) != 64
            or any(character not in "0123456789abcdef" for character in request_sha256)
            or type(stream) is not bool
        ):
            raise AgentBrokerControlError("Broker admission request is invalid")
        deadline = int(time.time() * 1000) + self._timeout * 1000
        request = self._request("admit", {
            "capability": capability,
            "protocol": protocol,
            "model_id": model_id,
            "request_sha256": request_sha256,
            "stream": stream,
        })
        return await self._exchange(request)

    async def settle(
        self,
        *,
        run_id: str,
        usage: Mapping[str, int],
        outcome: str,
    ) -> dict[str, object]:
        """向 Agent 上报一次运行的用量结算结果。

        Args:
            run_id: 准入返回的运行 ID。
            usage: 输入/输出/总 token 数，总和必须等于输入加输出。
            outcome: 结算结果枚举，须属于 _SETTLEMENT_OUTCOMES。

        Returns:
            Agent 返回的结算数据字典。

        Raises:
            AgentBrokerControlError: 结算字段非法、控制通道不可用，或结算被拒。
        """
        if (
            outcome not in _SETTLEMENT_OUTCOMES
            or not isinstance(usage, Mapping)
            or set(usage) != {"input_tokens", "output_tokens", "total_tokens"}
            or any(type(value) is not int or value < 0 for value in usage.values())
            or usage["total_tokens"] != usage["input_tokens"] + usage["output_tokens"]
        ):
            raise AgentBrokerControlError("Broker settlement request is invalid")
        return await self._exchange(self._request("settle", {
            "run_id": _uuid(run_id, "run_id"),
            "usage": dict(usage),
            "outcome": outcome,
        }))

    def _request(self, message_type: str, payload: Mapping[str, object]) -> dict[str, object]:
        """组装带绑定标识、nonce 与截止时间的 IPC 请求信封。

        Args:
            message_type: 消息类型，admit 或 settle。
            payload: 业务载荷。

        Returns:
            可直接序列化的请求字典。
        """
        deadline = int(time.time() * 1000) + self._timeout * 1000
        return {
            "workspace_id": self._workspace_id,
            "lease_id": self._lease_id,
            "fencing_epoch": self._epoch,
            "nonce": str(uuid4()),
            "deadline": deadline,
            "type": message_type,
            "payload": dict(payload),
        }

    async def _exchange(self, request: Mapping[str, object]) -> dict[str, object]:
        """完成一次请求/响应交换，并逐项复核响应与请求的绑定一致性。

        Args:
            request: 已组装好的请求信封。

        Returns:
            响应中的 data 字段内容。

        Raises:
            AgentBrokerControlError: 请求超限或不可序列化、socket 不可用、响应超限或
                非 JSON、字段集合不符、绑定标识/nonce/ok 不一致，或 ok 非 True。
        """
        try:
            encoded = json.dumps(request, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError, UnicodeError):
            raise AgentBrokerControlError("Broker admission request is invalid") from None
        if len(encoded) > _MAXIMUM_MESSAGE_BYTES:
            raise AgentBrokerControlError("Broker admission request is invalid")
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(self._socket), timeout=self._timeout
            )
        except (OSError, asyncio.TimeoutError):
            raise AgentBrokerControlError("Broker control is unavailable") from None
        try:
            writer.write(encoded + b"\n")
            await asyncio.wait_for(writer.drain(), timeout=self._timeout)
            raw = await asyncio.wait_for(reader.readline(), timeout=self._timeout)
        except (OSError, asyncio.TimeoutError):
            raise AgentBrokerControlError("Broker control is unavailable") from None
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
        if not raw or len(raw) > _MAXIMUM_MESSAGE_BYTES:
            raise AgentBrokerControlError("Broker admission was rejected")
        try:
            response = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise AgentBrokerControlError("Broker admission was rejected") from None
        fields = set(response) if isinstance(response, Mapping) else set()
        if fields not in (
            {"workspace_id", "lease_id", "fencing_epoch", "nonce", "ok", "data"},
            {"workspace_id", "lease_id", "fencing_epoch", "nonce", "ok", "error_code"},
        ):
            raise AgentBrokerControlError("Broker admission was rejected")
        if (
            response.get("workspace_id") != self._workspace_id
            or response.get("lease_id") != self._lease_id
            or response.get("fencing_epoch") != self._epoch
            or response.get("nonce") != request["nonce"]
            or type(response.get("ok")) is not bool
        ):
            raise AgentBrokerControlError("Broker admission was rejected")
        if response["ok"] is not True or not isinstance(response.get("data"), Mapping):
            raise AgentBrokerControlError("Broker admission was rejected")
        return dict(response["data"])


def _uuid(value: object, field: str) -> str:
    """校验取值是规范书写的 UUID 字符串并原样返回。

    Args:
        value: 待校验取值。
        field: 字段名，仅用于错误信息定位。

    Returns:
        规范形式的小写 UUID 字符串。

    Raises:
        AgentBrokerControlError: 取值非字符串、无法解析或不是规范写法。
    """
    if type(value) is not str:
        raise AgentBrokerControlError(f"Broker control {field} is invalid")
    try:
        normalized = str(UUID(value))
    except (AttributeError, TypeError, ValueError) as error:
        raise AgentBrokerControlError(f"Broker control {field} is invalid") from error
    if normalized != value:
        raise AgentBrokerControlError(f"Broker control {field} is invalid")
    return normalized


__all__ = ("AgentBrokerControlClient", "AgentBrokerControlError")
