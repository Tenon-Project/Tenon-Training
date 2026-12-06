from __future__ import annotations

import json

from src.apps.plugin.ports.network import HttpResponse


class FakeAuthenticatedHttpPort:
    def __init__(self):
        self.requests = []
        self.responses = []
        self.failures = []

    @property
    def last_request(self):
        return self.requests[-1]

    def queue_json(self, status_code: int, payload: object, *, headers: dict | None = None) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.responses.append(HttpResponse(
            status_code=status_code,
            headers=headers or {'content-type': 'application/json'},
            text=encoded.decode('utf-8'),
            content=encoded,
        ))

    def queue_failure(self, error: BaseException) -> None:
        """排一个传输层异常，用于验证客户端的错误映射与脱敏。"""
        self.failures.append(error)

    def request(self, request):
        self.requests.append(request)
        if self.failures:
            raise self.failures.pop(0)
        if not self.responses:
            raise AssertionError('FakeAuthenticatedHttpPort 没有排队响应')
        return self.responses.pop(0)
