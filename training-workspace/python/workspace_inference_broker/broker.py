"""有界、无状态的 Workspace 推理转发器。

Broker 由 Runtime Host 以独立进程运行。它只接受经控制面签发的短期 admission，
在本地再次限流后通过受限 egress 发往上游；调用方通过回调把最终用量写回控制面。
任何异常消息都不包含 credential 或请求正文。
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime, timezone
import re
from collections.abc import AsyncIterator
from typing import Awaitable, Callable, Mapping


class InferenceBrokerError(RuntimeError):
    """推理转发环节失败时抛出；错误消息不得携带凭据或请求正文。"""


# 出口策略标识的命名规则，与 Runtime 出口白名单策略名同源。
_EGRESS_POLICY = re.compile(r"^[a-z][a-z0-9-]{1,62}$")
# 零用量模板，用于各类失败路径的结算上报。
_ZERO_USAGE = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}


@dataclass(frozen=True, slots=True)
class BrokerAdmission:
    """推理中转准入记录：一次放行允许的供应商、协议、限额与有效期。"""
    run_id: str
    provider_id: str
    protocol: str
    base_url: str
    egress_policy: str
    model_id: str
    credential_ref: str
    max_request_bytes: int
    max_response_bytes: int
    max_stream_seconds: int
    expires_at: datetime
    #: True 表示转发到宿主 LLM 中转（credential_ref 位置携带的是宿主签发的
    #: 会话票据，鉴权头与协议路径都按中转契约构造）。False 为直连上游。
    #:
    #: 为什么走中转：上游 API key 明文只在宿主进程内解密，容器只拿到
    #: 绑定 (provider, user, session) 的短期票据——票据不可跨供应商复用，
    #: 泄露影响被限制在单个工作区、单个供应商、有限时长内。
    relay: bool = False

    def __post_init__(self) -> None:
        """校验准入记录的协议、地址、限额与过期时间合法性。

        Raises:
            InferenceBrokerError: 关键字段为空、协议不受支持、base_url 非 HTTPS、
                出口策略名不合规、限额非正整数、过期时间无时区，或 relay 非布尔。
        """
        if (
            not all(isinstance(item, str) and item for item in (self.run_id, self.provider_id, self.model_id, self.credential_ref))
            or self.protocol not in {"openai_chat", "openai_responses", "anthropic_messages"}
            or not self.base_url.startswith("https://")
            or _EGRESS_POLICY.fullmatch(self.egress_policy) is None
            or any(type(item) is not int or item < 1 for item in (self.max_request_bytes, self.max_response_bytes, self.max_stream_seconds))
            or self.expires_at.tzinfo is None
            or not isinstance(self.relay, bool)
        ):
            raise InferenceBrokerError("broker admission is invalid")


@dataclass(frozen=True, slots=True)
class BrokerRequest:
    """一次待转发的推理请求，携带原始请求体与流式标记。"""

    run_id: str
    body: bytes
    stream: bool

    def __post_init__(self) -> None:
        """校验 run_id 非空、请求体为 bytes、流式标记为布尔。

        Raises:
            InferenceBrokerError: 任一字段类型不符或 run_id 为空。
        """
        if not isinstance(self.run_id, str) or not self.run_id or type(self.body) is not bytes or type(self.stream) is not bool:
            raise InferenceBrokerError("broker request is invalid")


class InferenceBroker:
    """一次请求一个短期 admission；并发上限由 DB reservation 与本地 guard 双重约束。"""

    def __init__(
        self,
        *,
        resolve_admission: Callable[[str], Awaitable[BrokerAdmission]],
        resolve_secret: Callable[[str], Awaitable[str]],
        forward: Callable[[BrokerAdmission, str, bytes, bool], Awaitable[tuple[bytes, Mapping[str, int]]]],
        settle: Callable[[str, Mapping[str, int], str], Awaitable[None]],
        forward_stream: Callable[[BrokerAdmission, str, bytes], AsyncIterator[bytes]] | None = None,
        max_local_concurrency: int = 64,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        """保存外部回调并建立本地并发闸门。

        Args:
            resolve_admission: 按 run_id 解析准入记录的回调。
            resolve_secret: 按凭据引用解析明文的回调。
            forward: 非流式转发回调。
            settle: 用量结算回调。
            forward_stream: 流式转发回调，缺省表示不支持流式。
            max_local_concurrency: 本进程并发上限，取值 1 到 1024。
            now: 当前时间回调，缺省返回 UTC 当前时刻。

        Raises:
            ValueError: 本地并发上限不是 1 到 1024 的整数。
        """
        if type(max_local_concurrency) is not int or not 1 <= max_local_concurrency <= 1024:
            raise ValueError("broker local concurrency is invalid")
        self.__resolve_admission = resolve_admission
        self.__resolve_secret = resolve_secret
        self.__forward = forward
        self.__forward_stream = forward_stream
        self.__settle = settle
        self.__semaphore = asyncio.Semaphore(max_local_concurrency)
        self.__now = now or (lambda: datetime.now(timezone.utc))

    async def dispatch(self, request: BrokerRequest) -> bytes:
        """转发一次非流式请求，并在每条终止路径上恰好结算一次。

        Args:
            request: 待转发的请求，stream 必须为 False。

        Returns:
            上游返回的完整响应体。

        Raises:
            InferenceBrokerError: 请求为流式、准入过期、请求体超限、凭据不可用、
                上游超时或失败、响应超限，或用量数据非法。
        """
        if request.stream:
            raise InferenceBrokerError("streaming requires dispatch_stream")
        admission = await self.__resolve_admission(request.run_id)

        async def settle_failure(outcome: str) -> None:
            """以零用量上报一次失败结算。"""
            await self.__settle(request.run_id, dict(_ZERO_USAGE), outcome)

        if admission.run_id != request.run_id or admission.expires_at <= self.__now():
            await settle_failure("timeout")
            raise InferenceBrokerError("broker admission is expired")
        if len(request.body) > admission.max_request_bytes:
            await settle_failure("response_limit")
            raise InferenceBrokerError("broker request exceeds configured limit")
        async with self.__semaphore:
            try:
                secret = await self.__resolve_secret(admission.credential_ref)
            except Exception as error:
                await settle_failure("upstream_error")
                raise InferenceBrokerError("broker credential is unavailable") from error
            if not isinstance(secret, str) or not secret:
                await settle_failure("upstream_error")
                raise InferenceBrokerError("broker credential is unavailable")
            try:
                response, usage = await asyncio.wait_for(
                    self.__forward(admission, secret, request.body, request.stream),
                    timeout=admission.max_stream_seconds,
                )
            except TimeoutError as error:
                await self.__settle(request.run_id, dict(_ZERO_USAGE), "timeout")
                raise InferenceBrokerError("upstream inference timed out") from error
            except Exception as error:
                await self.__settle(request.run_id, dict(_ZERO_USAGE), "upstream_error")
                raise InferenceBrokerError("upstream inference failed") from error
            if type(response) is not bytes or len(response) > admission.max_response_bytes:
                await self.__settle(request.run_id, dict(_ZERO_USAGE), "response_limit")
                raise InferenceBrokerError("upstream response exceeds configured limit")
            if not isinstance(usage, Mapping) or any(type(value) is not int or value < 0 for value in usage.values()):
                await self.__settle(request.run_id, dict(_ZERO_USAGE), "usage_invalid")
                raise InferenceBrokerError("upstream usage is invalid")
            await self.__settle(request.run_id, dict(usage), "completed")
            return response

    async def dispatch_stream(self, request: BrokerRequest) -> AsyncIterator[bytes]:
        """逐块转发 SSE，且在任一终止路径只结算一次 admission。

        对下游客户端而言，这个异步迭代器被提前关闭与连接取消等价；两种情况
        都必须关闭上游 TLS 流并释放控制面 reservation，不能等待 max stream
        timeout 才回收。
        """
        if not request.stream:
            raise InferenceBrokerError("streaming request flag is required")
        if self.__forward_stream is None:
            raise InferenceBrokerError("streaming is unavailable")
        admission = await self.__resolve_admission(request.run_id)
        settled = False

        async def settle_once(usage: Mapping[str, int], outcome: str) -> None:
            """保证同一 run_id 只结算一次；用量为空时按零用量上报。"""
            nonlocal settled
            if settled:
                return
            settled = True
            await self.__settle(request.run_id, dict(usage) if usage else dict(_ZERO_USAGE), outcome)

        if admission.run_id != request.run_id or admission.expires_at <= self.__now():
            await settle_once({}, "timeout")
            raise InferenceBrokerError("broker admission is expired")
        if len(request.body) > admission.max_request_bytes:
            await settle_once({}, "response_limit")
            raise InferenceBrokerError("broker request exceeds configured limit")

        async with self.__semaphore:
            try:
                secret = await self.__resolve_secret(admission.credential_ref)
            except Exception as error:
                await settle_once({}, "upstream_error")
                raise InferenceBrokerError("broker credential is unavailable") from error
            if not isinstance(secret, str) or not secret:
                await settle_once({}, "upstream_error")
                raise InferenceBrokerError("broker credential is unavailable")
            total = 0
            usage: dict[str, int] = {}
            usage_buffer = b""
            try:
                async with asyncio.timeout(admission.max_stream_seconds):
                    async for chunk in self.__forward_stream(admission, secret, request.body):
                        if type(chunk) is not bytes:
                            raise InferenceBrokerError("upstream response is invalid")
                        total += len(chunk)
                        if total > admission.max_response_bytes:
                            raise InferenceBrokerError("upstream response exceeds configured limit")
                        usage_buffer += chunk
                        usage_buffer, observed = _consume_stream_usage(usage_buffer)
                        usage.update(observed)
                        yield chunk
            except TimeoutError as error:
                await settle_once(usage, "timeout")
                raise InferenceBrokerError("upstream inference timed out") from error
            except (asyncio.CancelledError, GeneratorExit):
                await settle_once(usage, "client_disconnect")
                raise
            except InferenceBrokerError:
                await settle_once(usage, "upstream_error")
                raise
            except Exception as error:
                await settle_once(usage, "upstream_error")
                raise InferenceBrokerError("upstream inference failed") from error
            else:
                # 走到这里时最后一个 SSE 事件通常已完整。与其猜测，不如把最后
                # 可能不完整的半行排除在计量之外。
                await settle_once(usage, "completed")


def _consume_stream_usage(buffer: bytes) -> tuple[bytes, dict[str, int]]:
    """从完整的 SSE data 行中提取上游 token 用量。

    OpenAI 兼容供应商把用量编码为 ``data: {"usage": ...}``；Anthropic 使用同样的
    事件框架，在最后的 message 上携带 ``input_tokens`` 与 ``output_tokens``。缓冲
    区跨网络分块保留，避免被切开的 JSON 被静默丢弃。

    Args:
        buffer: 尚未处理的原始字节缓冲。

    Returns:
        剩余未消费缓冲，以及本次解析出的用量字典（键为 input_tokens、
        output_tokens、total_tokens）。
    """
    usage: dict[str, int] = {}
    while b"\n" in buffer:
        line, buffer = buffer.split(b"\n", 1)
        line = line.rstrip(b"\r")
        if not line.startswith(b"data:"):
            continue
        raw = line[5:].strip()
        if not raw or raw == b"[DONE]":
            continue
        try:
            payload = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            # 完整但非 JSON 的 data 行不是用量元数据。保持计量不变，
            # 同时把流原样留给用户。
            continue
        if not isinstance(payload, dict):
            continue
        candidate = payload.get("usage")
        if not isinstance(candidate, dict):
            candidate = payload
        input_tokens = candidate.get("prompt_tokens", candidate.get("input_tokens"))
        output_tokens = candidate.get("completion_tokens", candidate.get("output_tokens"))
        total_tokens = candidate.get("total_tokens")
        for key, value in (("input_tokens", input_tokens), ("output_tokens", output_tokens), ("total_tokens", total_tokens)):
            if type(value) is int and value >= 0:
                usage[key] = value
    if "input_tokens" in usage and "output_tokens" in usage:
        usage["total_tokens"] = usage["input_tokens"] + usage["output_tokens"]
    return buffer, usage
