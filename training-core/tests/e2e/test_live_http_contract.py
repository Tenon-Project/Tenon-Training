"""验收客户端安全契约测试；不代表外部业务链路已执行。"""
from __future__ import annotations

import base64
import json
from collections.abc import Iterator

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from .live_http import Account, ApiClient, Reply
from .acceptance_network import default_network


class Response:
    """提供不联网的HTTP传输边界替身。"""
    def __init__(self, status: int, content: bytes) -> None:
        """保存原始状态和字节。"""
        self.status_code = status
        self.content = content

    def __enter__(self) -> Response:
        """进入可关闭的响应上下文。"""
        return self

    def __exit__(self, *args: object) -> None:
        """结束无外部资源的响应上下文。"""
        return None

    def iter_content(self, chunk_size: int) -> Iterator[bytes]:
        """按实际字节块交付内容。"""
        yield self.content


@pytest.mark.parametrize('origin', ('http://remote.example', 'https://user:pass@example.test',
    'https://example.test/path', 'https://example.test?token=x', 'https://example.test#fragment'))
def test_client_rejects_unsafe_origins(origin: str) -> None:
    """非本地明文和携带凭据或路径的目标不得进入请求阶段。"""
    with pytest.raises(ValueError):
        ApiClient(origin)


@pytest.mark.parametrize('path', ('https://other.example/api/projects', '//other.example/api/projects',
    '/api/projects\r\nX-Test: value', '/api/projects#fragment'))
def test_client_rejects_unsafe_paths(path: str) -> None:
    """绝对目标和控制字符不能改变凭据发送范围。"""
    client = ApiClient(default_network().panel_url)
    try:
        with pytest.raises(ValueError):
            client.request('GET', path)
    finally:
        client.close()


@pytest.mark.parametrize('header', ('Authorization', 'authorization', 'COOKIE', 'Host'))
def test_client_rejects_credential_overrides(header: str) -> None:
    """调用者不能覆盖认证或目标主机。"""
    client = ApiClient(default_network().panel_url)
    try:
        with pytest.raises(ValueError):
            client.request('GET', '/api/projects', headers={header: 'override'})
    finally:
        client.close()


@pytest.mark.parametrize('envelope', ({'status': True, 'data': {}}, {'status': 'success', 'data': {}},
    {'status': 1}, {'name': 'bare'}, {'status': 0, 'data': {}}))
def test_success_contract_cannot_be_synthesized(envelope: dict[str, object]) -> None:
    """布尔或字符串状态、裸数据和缺data均不能被包装成成功。"""
    with pytest.raises(AssertionError):
        Reply(200, envelope).success()


@pytest.mark.parametrize('content', (b'not-json', b'[]', b'null', b'x' * (2 * 1024**2 + 1)))
def test_client_rejects_invalid_or_unbounded_content(content: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
    """响应解码和大小限制必须在业务断言前生效。"""
    client = ApiClient(default_network().panel_url)

    def request(*args: object, **kwargs: object) -> Response:
        """返回指定原始字节。"""
        return Response(200, content)

    monkeypatch.setattr(client._session, 'request', request)
    try:
        with pytest.raises(AssertionError):
            client.request('GET', '/api/projects')
    finally:
        client.close()


def test_login_encrypts_password_and_checks_identity_without_redirects(monkeypatch: pytest.MonkeyPatch) -> None:
    """真实RSA加解密核对口令仅以密文发送及身份回读一致。"""
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    calls: list[tuple[str, dict[str, object]]] = []

    def request(method: str, url: str, **kwargs: object) -> Response:
        """校验各阶段请求并返回明确的认证契约。"""
        assert kwargs['allow_redirects'] is False and kwargs['timeout'] == (5, 30)
        calls.append((url, kwargs))
        if url.endswith('/public-key'):
            data: dict[str, object] = {'public_key': pem}
        elif url.endswith('/login'):
            body = kwargs['json']
            assert type(body) is dict and 'password' not in body
            ciphertext = body['encrypted_password']
            assert type(ciphertext) is str
            assert private.decrypt(base64.b64decode(ciphertext), padding.OAEP(
                mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)) == b'password-for-contract'
            data = {'access': 'contract.access.token', 'user': {'id': 7, 'userName': 'member'}}
        else:
            headers = kwargs['headers']
            assert type(headers) is dict and headers['Authorization'] == 'Bearer contract.access.token'
            data = {'id': 7, 'userName': 'member'}
        return Response(200, json.dumps({'status': 1, 'data': data}).encode())

    client = ApiClient(default_network().panel_url)
    monkeypatch.setattr(client._session, 'request', request)
    try:
        assert client.login(Account('member', 7, 'password-for-contract')) == 7
        assert len(calls) == 3
        assert all(url.startswith(client.base_url + '/api/') for url, _ in calls)
    finally:
        client.close()
