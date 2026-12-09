"""真实 HTTP 验收客户端，不修饰错误回执或跨域转发凭据。"""
from __future__ import annotations

import base64
import json
import os
import re
from dataclasses import dataclass, field
from time import monotonic
from urllib.parse import urlsplit

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import mlkem, padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

PQC_ENVELOPE_VERSION = 'pqc1'
PQC_KEM_PUBLIC_KEY_BYTES = 1568
PQC_HKDF_INFO = b'tenon.pwd.transport.pqc1'
PQC_KEY_ID_RE = re.compile(r'^[A-Za-z0-9_-]{8,64}$')


def _base64url(value: bytes) -> str:
    """输出无填充的 base64url 文本。"""
    return base64.urlsafe_b64encode(value).decode('ascii').rstrip('=')


def pqc_envelope(password: str, bundle: dict[str, object]) -> str:
    """按前端 ML-KEM-1024 + AES-256-GCM 契约封装登录口令。"""
    key_id, version = bundle.get('key_id'), bundle.get('envelope_version')
    encoded = bundle.get('public_key')
    if version != PQC_ENVELOPE_VERSION or type(key_id) is not str or not PQC_KEY_ID_RE.fullmatch(key_id) \
            or type(encoded) is not str:
        raise AssertionError('PQC login key bundle is invalid')
    try:
        raw_public_key = base64.b64decode(encoded, validate=True)
        if len(raw_public_key) != PQC_KEM_PUBLIC_KEY_BYTES:
            raise ValueError('unexpected public key length')
        public_key = mlkem.MLKEM1024PublicKey.from_public_bytes(raw_public_key)
    except (ValueError, TypeError) as error:
        raise AssertionError('PQC login public key is invalid') from error
    shared_secret, ciphertext = public_key.encapsulate()
    aes_key = HKDF(
        algorithm=hashes.SHA384(), length=32, salt=key_id.encode('ascii'), info=PQC_HKDF_INFO,
    ).derive(shared_secret)
    nonce = os.urandom(12)
    aad = f'{PQC_ENVELOPE_VERSION}.{key_id}'.encode('ascii')
    encrypted = AESGCM(aes_key).encrypt(nonce, password.encode('utf-8'), aad)
    return '.'.join((
        PQC_ENVELOPE_VERSION, key_id, _base64url(ciphertext), _base64url(nonce), _base64url(encrypted),
    ))


def record(value: object) -> dict[str, object]:
    """要求公开响应中的对象具有精确字典类型。"""
    if type(value) is not dict:
        raise AssertionError('HTTP response object is invalid')
    return value


@dataclass(frozen=True)
class Account:
    """保存验收身份，口令不参与日志和对象表示。"""
    username: str
    user_id: int | None
    password: str = field(repr=False)

    @classmethod
    def parse(cls, value: object) -> Account:
        """拒绝缺失身份、布尔ID及空口令。"""
        source = record(value)
        username, user_id, password = source.get('username'), source.get('id'), source.get('password')
        if type(username) is not str or not username or ('id' in source and (type(user_id) is not int or user_id < 1)):
            raise ValueError('E2E account identity is invalid')
        if type(password) is not str or not password:
            raise ValueError('E2E account password is unavailable')
        return cls(username, user_id, password)


@dataclass(frozen=True)
class Reply:
    """保留实际 HTTP 状态和原始统一响应。"""
    http: int
    envelope: dict[str, object] = field(repr=False)

    def success(self, expected_http: int = 200) -> object:
        """严格核对统一成功回执，不接纳裸数据或字符串状态。"""
        if self.http != expected_http or type(self.envelope.get('status')) is not int or self.envelope['status'] != 1 or 'data' not in self.envelope:
            raise AssertionError(f'Expected HTTP {expected_http} success; got HTTP {self.http}, code={self.envelope.get("code", "")}')
        return self.envelope['data']

    def denied(self, expected_http: int, code: str) -> None:
        """核对错误状态、稳定错误码和非空消息。"""
        message = self.envelope.get('message')
        valid_message = type(message) is str and bool(message.strip())
        if type(message) is dict:
            valid_message = (set(message) <= {'key', 'fallback', 'params'}
                and type(message.get('key')) is str and bool(message['key'].strip())
                and ('fallback' not in message or type(message['fallback']) is str)
                and ('params' not in message or type(message['params']) is dict))
        if (self.http != expected_http or type(self.envelope.get('status')) is not int
            or self.envelope['status'] != 0 or self.envelope.get('code') != code
            or not valid_message):
            raise AssertionError(f'Expected HTTP {expected_http}/{code}; got HTTP {self.http}, code={self.envelope.get("code", "")}')


class ApiClient:
    """只向显式配置的固定源发送请求，响应和等待均有界。"""

    def __init__(self, base_url: str) -> None:
        """验证目标源并禁用隐式代理与跨域重定向。"""
        parsed = urlsplit(base_url)
        if (parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password
            or parsed.path not in {'', '/'} or parsed.query or parsed.fragment):
            raise ValueError('E2E_BASE_URL must be an HTTP(S) origin')
        if parsed.scheme == 'http' and parsed.hostname not in {'127.0.0.1', 'localhost', '::1'}:
            raise ValueError('Plain HTTP E2E target must be loopback')
        self.base_url = base_url.rstrip('/')
        self._token = ''
        self._session = requests.Session()
        self._session.trust_env = False

    def request(self, method: str, path: str, *, body: object = None,
                headers: dict[str, str] | None = None) -> Reply:
        """请求固定源下的API，禁止调用方覆盖认证或指定完整URL。"""
        parsed = urlsplit(path)
        if not path.startswith('/api/') or parsed.scheme or parsed.netloc or parsed.fragment or any(ord(char) < 32 for char in path):
            raise ValueError('E2E API path must remain within its configured origin')
        supplied = dict(headers or {})
        if any(key.lower() in {'authorization', 'cookie', 'host'} for key in supplied):
            raise ValueError('E2E request credentials cannot be overridden')
        if self._token:
            supplied['Authorization'] = 'Bearer ' + self._token
        deadline = monotonic() + 30
        try:
            response = self._session.request(method, self.base_url + path, json=body,
                headers=supplied, timeout=(5, 30), allow_redirects=False, stream=True)
            with response:
                content = bytearray()
                for chunk in response.iter_content(64 * 1024):
                    if monotonic() > deadline:
                        raise AssertionError('E2E response exceeded its total read deadline')
                    content.extend(chunk)
                    if len(content) > 2 * 1024**2:
                        raise AssertionError('E2E response exceeds size limit')
                try:
                    envelope = record(json.loads(content))
                except (ValueError, UnicodeError):
                    raise AssertionError(f'HTTP {response.status_code} response is not JSON') from None
                return Reply(response.status_code, envelope)
        except requests.RequestException:
            raise AssertionError('E2E HTTP transport failed') from None

    def login(self, account: Account) -> int:
        """发送 PQC（或兼容 RSA）密文并核对真实用户身份，不修改设备安全策略。"""
        key = record(self.request('GET', '/api/auth/public-key').success())
        if key.get('envelope_version') == PQC_ENVELOPE_VERSION:
            encrypted_password = pqc_envelope(account.password, key)
        elif key.get('envelope_version') is None:
            pem = key.get('public_key')
            if type(pem) is not str:
                raise AssertionError('Login public key is unavailable')
            public = serialization.load_pem_public_key(pem.encode('ascii'))
            if not isinstance(public, rsa.RSAPublicKey) or public.key_size < 2048:
                raise AssertionError('Login public key is invalid')
            encrypted = public.encrypt(account.password.encode(), padding.OAEP(
                mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
            encrypted_password = base64.b64encode(encrypted).decode('ascii')
        else:
            raise AssertionError('Login public key envelope version is unsupported')
        result = record(self.request('POST', '/api/auth/login', body={
            'username': account.username, 'encrypted_password': encrypted_password,
            'device_name': 'Training Core functional acceptance'}).success())
        profile = record(result.get('user'))
        user_id = profile.get('id')
        if (type(user_id) is not int or user_id < 1 or profile.get('userName') != account.username
            or (account.user_id is not None and user_id != account.user_id)):
            raise AssertionError('Authenticated E2E identity differs')
        token = result.get('access')
        if type(token) is not str or len(token.split('.')) != 3:
            raise AssertionError('Login access token is unavailable')
        self._token = token
        current = record(self.request('GET', '/api/users/me').success())
        if (current.get('id'), current.get('userName')) != (user_id, account.username):
            raise AssertionError('Authenticated E2E profile differs from login')
        return user_id

    def close(self) -> None:
        """关闭验收客户端连接。"""
        self._session.close()

    def authenticated_peer(self) -> ApiClient:
        """为并发请求创建独立连接池，保持已核对的同源身份。"""
        if not self._token:
            raise ValueError('Authenticated E2E identity is required')
        peer = ApiClient(self.base_url)
        peer._token = self._token
        return peer
