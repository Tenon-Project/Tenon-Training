"""真实功能编排按票据交换后的规范导航入口访问IDE。"""

from __future__ import annotations

from dataclasses import dataclass
import json

import pytest

from . import test_workspace_runtime_data_plane as runtime_e2e


PROJECT = '123e4567-e89b-12d3-a456-426614174002'
WORKSPACE = '123e4567-e89b-12d3-a456-426614174001'
PREFIX = f'/panel/plugins/training/{PROJECT}/workspaces/{WORKSPACE}/code-server'


@dataclass
class Response:
    """模拟公开HTTP响应，不包含实际凭据。"""

    status: int
    headers: dict[str, str]
    body: bytes = b''

    def getheader(self, name: str, default: str | None = None) -> str | None:
        """读取当前响应的单个头字段。"""
        return self.headers.get(name, default)

    def read(self, limit: int) -> bytes:
        """返回有界响应体。"""
        return self.body[:limit]


@dataclass
class Requests:
    """保存导航序列及材料放置位置，用于检查凭据隔离。"""
    paths: list[tuple[str, str]]
    headers: list[dict[str, str]]
    bodies: list[bytes | None]


@pytest.mark.parametrize('redirect', (PREFIX + '/', 'http://localhost' + PREFIX + '/'))
def test_session_redirect_retains_code_server_directory(
    redirect: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """跟随303规范入口后，相对folder重定向必须仍在同一会话目录。"""

    calls = _install_connections(monkeypatch, redirect)
    result = _fetch()
    assert '<!DOCTYPE html>' in result
    assert calls.paths == [
        ('POST', PREFIX + '/_session'),
        ('GET', PREFIX + '/'),
        ('GET', PREFIX + '/?folder=%2Fworkspace%2Fproject'),
    ]
    assert calls.bodies == [json.dumps({'ticket': 'opaque-test-ticket'}).encode(), None, None]
    assert 'Cookie' not in calls.headers[0]
    for headers in calls.headers[1:]:
        assert headers['Cookie'] == 'sm_workspace_session=test-session'
        assert 'Authorization' not in headers
    assert all('opaque-test-ticket' not in path for _, path in calls.paths)
    assert all('opaque-test-ticket' not in str(headers) for headers in calls.headers)


@pytest.mark.parametrize('redirect', (
    'https://foreign.example.test/ide/',
    PREFIX.replace(WORKSPACE, '123e4567-e89b-12d3-a456-426614174099') + '/',
    PREFIX + '/?ticket=unexpected',
    PREFIX + '/#unexpected',
    PREFIX,
    '',
))
def test_session_redirect_rejects_wrong_origin_scope_or_noncanonical_entry(
    redirect: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """越域、越会话、额外参数及非规范入口均不得携带会话继续访问。"""

    calls = _install_connections(monkeypatch, redirect)
    with pytest.raises(RuntimeError, match='session redirect differs'):
        _fetch()
    assert calls.paths == [('POST', PREFIX + '/_session')]


@pytest.mark.parametrize('followup', (
    'http://foreign.example.test/', '/outside-session/',
    PREFIX + '/%2e%2e/%2e%2e/outside-session/',
    PREFIX + '/%252e%252e/%252e%252e/outside-session/',
    PREFIX + '/%25252e%25252e/outside-session/',
    PREFIX + '/x%2f..%2f..%2foutside-session/',
    PREFIX + '/x%5c..%5coutside-session/',
    PREFIX + '/%0d%0ainvalid/',
))
def test_ide_redirect_does_not_forward_session_outside_its_scope(
    followup: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """IDE后续重定向也不能将手动会话Cookie带到其他域或目录。"""
    calls = _install_connections(monkeypatch, PREFIX + '/', followup=followup)
    with pytest.raises(RuntimeError, match='redirect escaped'):
        _fetch()
    assert calls.paths == [('POST', PREFIX + '/_session'), ('GET', PREFIX + '/')]
    assert len(calls.headers) == 2


def test_session_exchange_failure_does_not_echo_response_body(monkeypatch: pytest.MonkeyPatch) -> None:
    """交换失败时，异常和日志不得回显上游响应中的凭据材料。"""

    class FailedConnection:
        """模拟带敏感响应体的失败连接。"""

        def request(self, method: str, path: str, **options: object) -> None:
            """接受交换请求。"""
            assert method == 'POST' and path == PREFIX + '/_session'

        def getresponse(self) -> Response:
            """返回不得进入错误信息的响应体。"""
            return Response(400, {}, b'private-test-marker')

        def close(self) -> None:
            """关闭无外部资源的测试连接。"""
            return None

    monkeypatch.setattr(runtime_e2e, '_public_connection', lambda *args, **kwargs: FailedConnection())
    with pytest.raises(RuntimeError) as captured:
        _fetch()
    assert str(captured.value) == 'Workspace ticket exchange returned HTTP 400'
    assert 'private-test-marker' not in str(captured.value)


def _fetch() -> str:
    """调用实际HTTP导航编排函数。"""
    return runtime_e2e._exchange_ticket_and_fetch_ide(
        public_port=80, public_scheme='http', panel_origin='http://localhost',
        workspace_origin='http://localhost', workspace_id=WORKSPACE, project_id=PROJECT,
        workspace_url_style='base_path', workspace_base_path='/panel/plugins/training',
        ticket='opaque-test-ticket', exchange_path='http://localhost' + PREFIX + '/_session',
        ide_path='http://localhost' + PREFIX,
    )


def _install_connections(
    monkeypatch: pytest.MonkeyPatch, redirect: str, *, followup: str = './?folder=%2Fworkspace%2Fproject',
) -> Requests:
    """记录公开导航序列并提供code-server的相对重定向。"""
    calls = Requests([], [], [])
    responses = iter((
        Response(303, {'Location': redirect, 'Set-Cookie': 'sm_workspace_session=test-session'}),
        Response(302, {'Location': followup}),
        Response(200, {}, b'<!DOCTYPE html><html>IDE</html>'),
    ))

    class Connection:
        """只记录请求，不向实际网络发送测试材料。"""

        def request(self, method: str, path: str, **options: object) -> None:
            """保存用于断言的请求方法和路径。"""
            headers = options.get('headers')
            body = options.get('body')
            assert isinstance(headers, dict)
            assert all(isinstance(key, str) and isinstance(value, str) for key, value in headers.items())
            assert body is None or isinstance(body, bytes)
            calls.paths.append((method, path))
            calls.headers.append(dict(headers))
            calls.bodies.append(body)

        def getresponse(self) -> Response:
            """按实际调用次序读取响应。"""
            return next(responses)

        def close(self) -> None:
            """关闭无外部资源的测试连接。"""
            return None

    monkeypatch.setattr(runtime_e2e, '_public_connection', lambda *args, **kwargs: Connection())
    return calls
