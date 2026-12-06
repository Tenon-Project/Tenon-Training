from __future__ import annotations

from dataclasses import dataclass

from e2e.fixtures import cvat_seed
from e2e.fixtures.cvat_seed import CvatSeedClient


@dataclass
class _Response:
    payload: dict[str, object]

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, object]:
        return self.payload


class _Session:
    def __init__(self, responses: list[_Response]):
        self.responses = list(responses)
        self.urls: list[str] = []

    def get(self, url: str, *, timeout: int) -> _Response:
        self.urls.append(url)
        return self.responses.pop(0)


def _client(responses: list[_Response]) -> CvatSeedClient:
    client = object.__new__(CvatSeedClient)
    client.base_url = 'http://cvat.test'
    client.session = _Session(responses)
    return client


def test_wait_upload_finished_polls_cvat_request_until_finished(monkeypatch):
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
