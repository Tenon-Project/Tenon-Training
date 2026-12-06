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
    pass


class PanelRuntimeEventRejected(PanelRuntimeEventError):
    def __init__(self, error_code: str) -> None:
        if not _ERROR_CODE.fullmatch(error_code):
            raise ValueError("Panel runtime event rejection code is invalid")
        self.error_code = error_code
        super().__init__(f"Panel runtime event endpoint rejected: {error_code}")


_EVENT_PATH = "/_internal/runtime/events"
_HOST_HEARTBEAT_PATH = "/_internal/runtime/hosts/heartbeat"
_MAX_BODY_BYTES = 256 * 1024
_MAX_RESPONSE_BYTES = 256 * 1024
_NONCE = re.compile(r"^[A-Za-z0-9._:-]{24,128}$")
_ERROR_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class PanelRuntimeEventClient:
    def __init__(
        self,
        *,
        url: str,
        secret: bytes,
        timeout_seconds: float = 15.0,
        clock: Callable[[], int] | None = None,
        nonce_factory: Callable[[], str] | None = None,
    ) -> None:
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
        return await self._request(_EVENT_PATH, event)

    async def heartbeat(self, event: Mapping[str, object]) -> dict[str, object]:
        return await self._request(_HOST_HEARTBEAT_PATH, event)

    async def _request(
        self, path: str, event: Mapping[str, object]
    ) -> dict[str, object]:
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
