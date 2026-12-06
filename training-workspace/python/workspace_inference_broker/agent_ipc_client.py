"""Inference Broker 到 Agent 私有 admission socket 的最小客户端。"""
from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Mapping
from pathlib import Path
from uuid import UUID, uuid4


_PROTOCOLS = frozenset({"openai_chat", "openai_responses", "anthropic_messages"})
_SETTLEMENT_OUTCOMES = frozenset({"completed", "timeout", "client_disconnect", "upstream_error", "response_limit", "usage_invalid"})
_MAXIMUM_MESSAGE_BYTES = 16 * 1024


class AgentBrokerControlError(RuntimeError):
    """只向 Broker 暴露稳定错误；绝不带 capability、credential 或请求内容。"""


class AgentBrokerControlClient:
    def __init__(
        self,
        *,
        socket_path: Path,
        workspace_id: str,
        lease_id: str,
        fencing_epoch: int,
        timeout_seconds: int = 15,
    ) -> None:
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
