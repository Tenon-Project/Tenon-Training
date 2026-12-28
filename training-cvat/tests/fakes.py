"""CVAT 认证 HTTP 端口的测试替身。"""

from __future__ import annotations

import json

from src.apps.plugin.ports.network import HttpResponse


class FakeAuthenticatedHttpPort:
    """按队列返回响应或抛出异常的认证 HTTP 端口替身。"""

    def __init__(self):
        """初始化请求、响应与异常三个队列。"""
        self.requests = []
        self.responses = []
        self.failures = []

    @property
    def last_request(self):
        """返回最近一次记录的请求对象。"""
        return self.requests[-1]

    def queue_json(self, status_code: int, payload: object, *, headers: dict | None = None) -> None:
        """排队一个 JSON 响应，可按需覆盖响应头。"""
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
        """记录请求并按队列依次抛出异常或返回响应；无排队响应时报错。"""
        self.requests.append(request)
        if self.failures:
            raise self.failures.pop(0)
        if not self.responses:
            raise AssertionError('FakeAuthenticatedHttpPort 没有排队响应')
        return self.responses.pop(0)
