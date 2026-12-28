"""CVAT 种子客户端轮询逻辑的单元测试。

覆盖上传完成轮询与任务就绪判定（标注状态但无帧时不得视为就绪）。
"""

from __future__ import annotations

from dataclasses import dataclass

from e2e.fixtures import cvat_seed
from e2e.fixtures.cvat_seed import CvatSeedClient


@dataclass
class _Response:
    """HTTP 响应替身，仅暴露 payload 与状态检查接口。"""

    payload: dict[str, object]

    def raise_for_status(self) -> None:
        """始终视为成功，不抛异常。"""
        return None

    def json(self) -> dict[str, object]:
        """返回预设的 payload。"""
        return self.payload


class _Session:
    """记录访问 URL 并按队列返回响应的会话替身。"""

    def __init__(self, responses: list[_Response]):
        """复制响应队列并初始化 URL 记录列表。"""
        self.responses = list(responses)
        self.urls: list[str] = []

    def get(self, url: str, *, timeout: int) -> _Response:
        """记录请求 URL 并弹出队首响应。"""
        self.urls.append(url)
        return self.responses.pop(0)


def _client(responses: list[_Response]) -> CvatSeedClient:
    """绕过构造流程装配一个带替身会话的种子客户端。"""
    client = object.__new__(CvatSeedClient)
    client.base_url = 'http://cvat.test'
    client.session = _Session(responses)
    return client


def test_wait_upload_finished_polls_cvat_request_until_finished(monkeypatch):
    """验证上传等待按请求状态轮询直到 finished。"""
    monkeypatch.setattr(cvat_seed.time, 'sleep', lambda _seconds: None)
    client = _client([
        _Response({'status': 'queued', 'message': ''}),
        _Response({'status': 'started', 'message': ''}),
        _Response({'status': 'finished', 'message': ''}),
    ])

    client._wait_upload_finished('rq-upload', timeout_seconds=1)

    assert client.session.urls == [
        'http://cvat.test/api/requests/rq-upload',
        'http://cvat.test/api/requests/rq-upload',
        'http://cvat.test/api/requests/rq-upload',
    ]


def test_wait_task_ready_rejects_annotation_status_until_frames_exist(monkeypatch):
    """验证标注状态但帧数为零时不算就绪，出现帧后才停止轮询。"""
    monkeypatch.setattr(cvat_seed.time, 'sleep', lambda _seconds: None)
    client = _client([
        _Response({'status': 'annotation', 'size': 0}),
        _Response({'status': 'annotation', 'size': 1}),
    ])

    client._wait_task_ready(42, timeout_seconds=1)

    assert client.session.urls == [
        'http://cvat.test/api/tasks/42',
        'http://cvat.test/api/tasks/42',
    ]
