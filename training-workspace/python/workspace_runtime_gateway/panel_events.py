"""Gateway 向面板上报运行时事件的 HTTP 客户端：请求体与响应体双重限额。

每次调用都用共享密钥对「方法 + 路径 + 时间戳 + nonce + 正文摘要」做 HMAC-SHA256
签名，面板侧据此校验来源与防重放；非 200 响应只允许携带受限错误码，避免把面板的
响应正文或上下文带入 Gateway 的日志与诊断链路。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
from collections.abc import Callable, Mapping
from urllib.parse import urlsplit

import aiohttp


class PanelRuntimeEventError(RuntimeError):
    """面板运行时事件上报失败。"""

    pass


class PanelRuntimeEventRejected(PanelRuntimeEventError):
    """面板以受限错误码显式拒绝了本次事件上报。"""

    def __init__(self, error_code: str) -> None:
        """校验并保存面板返回的拒绝错误码。

        Args:
            error_code: 面板返回的错误码，须匹配小写下划线词形。

        Raises:
            ValueError: 错误码词形不合规。
        """
        if not _ERROR_CODE.fullmatch(error_code):
            raise ValueError("Panel runtime event rejection code is invalid")
        self.error_code = error_code
        super().__init__(f"Panel runtime event endpoint rejected: {error_code}")


# 面板侧事件与宿主心跳入口路径，以及请求/响应的硬上限。
_EVENT_PATH = "/_internal/runtime/events"
_HOST_HEARTBEAT_PATH = "/_internal/runtime/hosts/heartbeat"
_MAX_BODY_BYTES = 256 * 1024
_MAX_RESPONSE_BYTES = 256 * 1024
# nonce 与错误码的词形约束：前者限定字符集与长度，后者限定小写下划线标识。
_NONCE = re.compile(r"^[A-Za-z0-9._:-]{24,128}$")
_ERROR_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class PanelRuntimeEventClient:
    """面向面板固定入口的签名事件客户端，构造时严格校验 URL 与密钥。"""

    def __init__(
        self,
        *,
        url: str,
        secret: bytes,
        timeout_seconds: float = 15.0,
        clock: Callable[[], int] | None = None,
        nonce_factory: Callable[[], str] | None = None,
    ) -> None:
        """校验端点 URL 与共享密钥并缓存请求所需的常量。

        URL 必须是显式带端口的 http 地址、路径恰为事件入口、且不含凭据、查询串
        或片段；密钥必须是长度 32 到 256 的可打印字节串。

        Args:
            url: 面板事件入口的完整 URL。
            secret: HMAC 共享密钥。
            timeout_seconds: 单次请求总超时，取值 0 到 30 秒。
            clock: 返回当前 Unix 秒的时钟函数，缺省用 time.time。
            nonce_factory: 生成 nonce 的函数，缺省用 URL 安全的 32 字节随机串。

        Raises:
            ValueError: URL、密钥或超时不合规。
        """
        parsed = urlsplit(str(url or ""))
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError("Panel runtime event URL is invalid") from exc
        if (
            parsed.scheme != "http"
            or not parsed.hostname
            or port is None
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path != _EVENT_PATH
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Panel runtime event URL is invalid")
        if (
            not isinstance(secret, bytes)
            or not 32 <= len(secret) <= 256
            or any(byte <= 32 or byte == 127 for byte in secret)
        ):
            raise ValueError("Panel runtime event secret is invalid")
        if timeout_seconds <= 0 or timeout_seconds > 30:
            raise ValueError("Panel runtime event timeout is invalid")
        self._url = str(url)
        self._origin = f"{parsed.scheme}://{parsed.hostname}:{port}"
        self._secret = bytes(secret)
        self._timeout = float(timeout_seconds)
        self._clock = clock or (lambda: int(time.time()))
        self._nonce_factory = nonce_factory or (lambda: secrets.token_urlsafe(32))

    async def deliver(self, event: Mapping[str, object]) -> dict[str, object]:
        """向面板事件入口上报一条运行时事件。

        Args:
            event: 事件对象，须可 JSON 序列化。

        Returns:
            面板响应中的 data 字段。

        Raises:
            TypeError: 事件不是映射类型。
            ValueError: 事件不可序列化、超出体积上限或 nonce 不合规。
            PanelRuntimeEventRejected: 面板以受限错误码拒绝。
            PanelRuntimeEventError: 网络、超时或响应结构异常。
        """
        return await self._request(_EVENT_PATH, event)

    async def heartbeat(self, event: Mapping[str, object]) -> dict[str, object]:
        """向面板宿主心跳入口上报一次心跳事件。

        Args:
            event: 心跳事件对象，须可 JSON 序列化。

        Returns:
            面板响应中的 data 字段。

        Raises:
            TypeError: 事件不是映射类型。
            ValueError: 事件不可序列化、超出体积上限或 nonce 不合规。
            PanelRuntimeEventRejected: 面板以受限错误码拒绝。
            PanelRuntimeEventError: 网络、超时或响应结构异常。
        """
        return await self._request(_HOST_HEARTBEAT_PATH, event)

    async def _request(
        self, path: str, event: Mapping[str, object]
    ) -> dict[str, object]:
        """序列化事件、签名并发起一次受限请求，校验响应结构与体积。

        Args:
            path: 面板侧入口路径，参与签名。
            event: 事件对象。

        Returns:
            面板响应中的 data 字段。

        Raises:
            TypeError: 事件不是映射类型。
            ValueError: 事件不可序列化、超出体积上限或 nonce 不合规。
            PanelRuntimeEventRejected: 面板以受限错误码拒绝。
            PanelRuntimeEventError: 网络、超时、响应超限或响应结构异常。
        """
        if not isinstance(event, Mapping):
            raise TypeError("Panel runtime event must be an object")
        try:
            body = json.dumps(
                dict(event),
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise ValueError("Panel runtime event is not JSON serializable") from exc
        if not body or len(body) > _MAX_BODY_BYTES:
            raise ValueError("Panel runtime event exceeds the hard size limit")

        timestamp = int(self._clock())
        nonce = str(self._nonce_factory() or "")
        if not _NONCE.fullmatch(nonce):
            raise ValueError("Panel runtime event nonce is invalid")
        digest = hashlib.sha256(body).hexdigest()
        canonical = (
            f"v1\nPOST\n{path}\n{timestamp}\n{nonce}\n{digest}"
        ).encode("utf-8")
        signature = hmac.new(self._secret, canonical, hashlib.sha256).hexdigest()
        headers = {
            "Content-Type": "application/json",
            "X-SM-Control-Timestamp": str(timestamp),
            "X-SM-Control-Nonce": nonce,
            "X-SM-Control-Signature": signature,
        }

        timeout = aiohttp.ClientTimeout(total=self._timeout)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    self._origin + path,
                    data=body,
                    headers=headers,
                    allow_redirects=False,
                ) as response:
                    response_body = await response.content.read(_MAX_RESPONSE_BYTES + 1)
                    status = response.status
        except (aiohttp.ClientError, TimeoutError, OSError) as exc:
            raise PanelRuntimeEventError(
                "Panel runtime event request failed"
            ) from exc

        if len(response_body) > _MAX_RESPONSE_BYTES:
            raise PanelRuntimeEventError(
                "Panel runtime event response exceeded the hard size limit"
            )
        if status != 200:
            # 控制面只允许返回受限错误码。把它保留在 Gateway 的诊断链路中，
            # 既能区分过期绑定与处理失败，又不会将响应正文或敏感上下文写入日志。
            try:
                rejected = json.loads(response_body)
            except (UnicodeDecodeError, json.JSONDecodeError):
                rejected = None
            if (
                isinstance(rejected, dict)
                and set(rejected) == {"ok", "error_code"}
                and rejected["ok"] is False
                and isinstance(rejected["error_code"], str)
                and _ERROR_CODE.fullmatch(rejected["error_code"])
            ):
                raise PanelRuntimeEventRejected(rejected["error_code"])
            raise PanelRuntimeEventError(
                f"Panel runtime event endpoint returned status {status}"
            )
        try:
            result = json.loads(response_body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PanelRuntimeEventError(
                "Panel runtime event response is invalid"
            ) from exc
        if (
            not isinstance(result, dict)
            or set(result) != {"ok", "data"}
            or result["ok"] is not True
            or not isinstance(result["data"], dict)
        ):
            raise PanelRuntimeEventError(
                "Panel runtime event response fields are invalid"
            )
        return dict(result["data"])


__all__ = [
    "PanelRuntimeEventClient",
    "PanelRuntimeEventError",
    "PanelRuntimeEventRejected",
]
