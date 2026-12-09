"""验收客户端安全契约测试；不代表外部业务链路已执行。"""
from __future__ import annotations

import base64
import json
from collections.abc import Iterator

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.asymmetric.mlkem import MLKEM1024PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .live_http import (
    Account,
    ApiClient,
    Reply,
    pqc_envelope,
)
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


def test_pqc_envelope_round_trip_matches_backend_contract() -> None:
    """pqc1 信封可按服务端派生参数解出原口令，且不包含明文。"""
    private = MLKEM1024PrivateKey.generate()
    key_id = 'contract-kem-key'
    bundle = {
        'algorithm': 'ML-KEM-1024+HKDF-SHA384+AES-256-GCM',
        'envelope_version': 'pqc1',
        'key_id': key_id,
        'public_key': base64.b64encode(private.public_key().public_bytes_raw()).decode('ascii'),
    }
    envelope = pqc_envelope('contract-password', bundle)
    assert 'contract-password' not in envelope
    parts = envelope.split('.')
    assert len(parts) == 5 and parts[0] == 'pqc1' and parts[1] == key_id

    def decode(segment: str) -> bytes:
        """还原无填充 base64url 段。"""
        return base64.urlsafe_b64decode(segment + '=' * ((-len(segment)) % 4))

    shared_secret = private.decapsulate(decode(parts[2]))
    aes_key = HKDF(
        algorithm=hashes.SHA384(), length=32, salt=key_id.encode('ascii'),
        info=b'tenon.pwd.transport.pqc1',
    ).derive(shared_secret)
    plaintext = AESGCM(aes_key).decrypt(
        decode(parts[3]), decode(parts[4]), f'pqc1.{key_id}'.encode('ascii'),
    )
    assert plaintext == b'contract-password'


@pytest.mark.parametrize('override', (
    {'key_id': 'short'},
    {'envelope_version': 'pqc2'},
    {'public_key': '%%%'},
))
def test_pqc_envelope_rejects_invalid_bundle(override: dict[str, object]) -> None:
    """非法 key_id、未知版本与非法公钥必须显式失败。"""
    private = MLKEM1024PrivateKey.generate()
    bundle: dict[str, object] = {
        'envelope_version': 'pqc1',
        'key_id': 'contract-kem-key',
        'public_key': base64.b64encode(private.public_key().public_bytes_raw()).decode('ascii'),
    }
    bundle.update(override)
    with pytest.raises(AssertionError):
        pqc_envelope('contract-password', bundle)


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


def test_login_selects_pqc_branch_for_pqc_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    """登录入口收到 pqc1 bundle 时必须发送五段 ML-KEM 信封而非 RSA 密文。"""
    private = MLKEM1024PrivateKey.generate()
    key_id = 'login-contract-key'
    bundle = {
        'algorithm': 'ML-KEM-1024+HKDF-SHA384+AES-256-GCM',
        'envelope_version': 'pqc1',
        'key_id': key_id,
        'public_key': base64.b64encode(private.public_key().public_bytes_raw()).decode('ascii'),
    }
    calls: list[str] = []

    def request(method: str, url: str, **kwargs: object) -> Response:
        """返回 PQC 公钥并解密登录信封。"""
        calls.append(url)
        if url.endswith('/public-key'):
            data: dict[str, object] = bundle
        elif url.endswith('/login'):
            body = kwargs['json']
            assert type(body) is dict and 'password' not in body
            envelope = body['encrypted_password']
            assert type(envelope) is str and envelope.startswith('pqc1.')
            parts = envelope.split('.')
            assert len(parts) == 5 and parts[1] == key_id

            def decode(segment: str) -> bytes:
                """还原无填充 base64url 段。"""
                return base64.urlsafe_b64decode(segment + '=' * ((-len(segment)) % 4))

            shared_secret = private.decapsulate(decode(parts[2]))
            aes_key = HKDF(
                algorithm=hashes.SHA384(), length=32, salt=key_id.encode('ascii'),
                info=b'tenon.pwd.transport.pqc1',
            ).derive(shared_secret)
            assert AESGCM(aes_key).decrypt(
                decode(parts[3]), decode(parts[4]), f'pqc1.{key_id}'.encode('ascii'),
            ) == b'pqc-login-password'
            data = {'access': 'contract.access.token', 'user': {'id': 7, 'userName': 'member'}}
        else:
            data = {'id': 7, 'userName': 'member'}
        return Response(200, json.dumps({'status': 1, 'data': data}).encode())

    client = ApiClient(default_network().panel_url)
    monkeypatch.setattr(client._session, 'request', request)
    try:
        assert client.login(Account('member', 7, 'pqc-login-password')) == 7
        assert len(calls) == 3
    finally:
        client.close()


def test_login_rejects_unknown_envelope_version_before_posting(monkeypatch: pytest.MonkeyPatch) -> None:
    """未知信封版本必须显式失败，不能降级为 RSA 解析。"""
    calls: list[str] = []

    def request(method: str, url: str, **kwargs: object) -> Response:
        """只应收到公钥请求。"""
        calls.append(url)
        return Response(200, json.dumps({'status': 1, 'data': {
            'envelope_version': 'pqc2', 'key_id': 'unknown-version-key', 'public_key': 'AA==',
        }}).encode())

    client = ApiClient(default_network().panel_url)
    monkeypatch.setattr(client._session, 'request', request)
    try:
        with pytest.raises(AssertionError):
            client.login(Account('member', 7, 'password-for-contract'))
        assert len(calls) == 1
    finally:
        client.close()
