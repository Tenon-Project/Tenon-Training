"""平台自有 Git 凭据的自助管理、脱敏与隔离测试。"""
from __future__ import annotations

import base64
import hashlib
import struct

import pytest

import training_core_test_factories as F
from backend.dtos import ActorContext
from backend.exceptions import Forbidden, NotFound, ValidationError
from backend.services import git_credentials

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _declared_plugin(monkeypatch):
    """绑定声明式插件运行时。

    Args:
        monkeypatch: pytest 补丁助手。

    Returns:
        已绑定的测试插件。
    """
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    monkeypatch.setattr(git_credentials.delivery, '_get_plugin', lambda: plugin)
    native = {}
    def call(operation, payload):
        """按操作后缀模拟原生 SCM 通路的 ensure/status/revoke 行为。"""
        identity = (payload["actor"]["user_id"], payload["key_id"])
        if operation.endswith(".ensure"):
            native[identity] = {"native_key_id": len(native) + 1, "managed": True}
            return native[identity]
        if operation.endswith(".status"):
            return native.get(identity, {"absent": True})
        if operation.endswith(".revoke"):
            native.pop(identity, None)
            return {"revoked": True}
        raise AssertionError(operation)
    monkeypatch.setattr(plugin, "host_call_scm_provider", call, raising=False)
    return plugin


@pytest.fixture
def project():
    """创建含成员的真实项目。

    Returns:
        项目记录。
    """
    return F.make_project(owner_user_id=7)


def _actor(user_id: int = 7) -> ActorContext:
    """构造普通用户身份。

    Args:
        user_id: 用户 ID。

    Returns:
        非超管用户身份。
    """
    return ActorContext(user_id=user_id, username='tester', is_superuser=False)


def _ed25519_key(seed: bytes = b'k' * 32) -> str:
    """构造合法的 Ed25519 OpenSSH 公钥文本。

    Args:
        seed: 用作密钥内容的字节。

    Returns:
        OpenSSH 公钥文本。
    """
    key_type = b'ssh-ed25519'
    blob = (
        struct.pack('>I', len(key_type)) + key_type
        + struct.pack('>I', len(seed)) + seed
    )
    return f'ssh-ed25519 {base64.b64encode(blob).decode()} tester@example.test'


def test_create_token_returns_plaintext_once(project):
    """创建令牌时返回明文，列表不再回显。"""
    created = git_credentials.create_token(
        _actor(), project_id=str(project.id), name='laptop', scope='read',
    )

    assert created['token'].startswith('smpgit_')
    assert created['token_prefix'] == created['token'][:12]
    listed = git_credentials.list_tokens(_actor())
    assert len(listed['list']) == 1
    assert 'token' not in listed['list'][0], '列表不得回显明文'


def test_token_hash_is_stored_not_plaintext(project):
    """数据库只保存哈希，不得保存明文。"""
    created = git_credentials.create_token(
        _actor(), project_id=str(project.id), name='laptop',
    )
    rows = F.get_model('GitAccessToken').objects.all()

    assert len(rows) == 1
    assert rows[0].token_hash == hashlib.sha256(created['token'].encode()).hexdigest()
    assert created['token'] != rows[0].token_hash


def test_verify_token_accepts_active_token(project):
    """有效令牌必须能解析出调用身份。"""
    created = git_credentials.create_token(
        _actor(), project_id=str(project.id), name='laptop', scope='write',
    )

    resolved = git_credentials.verify_token(created['token'])

    assert resolved == {
        'user_id': 7,
        'project_id': str(project.id),
        'scope': 'write',
    }


def test_verify_token_rejects_revoked_token(project):
    """已吊销令牌必须拒绝。"""
    created = git_credentials.create_token(
        _actor(), project_id=str(project.id), name='laptop',
    )
    git_credentials.revoke_token(_actor(), token_id=created['id'])

    assert git_credentials.verify_token(created['token']) is None


def test_verify_token_rejects_unknown_and_malformed():
    """未知与畸形令牌一律拒绝。"""
    for value in ('', 'nope', 'smpgit_short', 'x' * 80):
        assert git_credentials.verify_token(value) is None


def test_revoke_token_rejects_other_user(project):
    """不得吊销他人的令牌。"""
    created = git_credentials.create_token(
        _actor(), project_id=str(project.id), name='laptop',
    )

    with pytest.raises(NotFound):
        git_credentials.revoke_token(_actor(user_id=99), token_id=created['id'])


def test_create_token_rejects_non_member(project):
    """非项目成员不得创建令牌。"""
    with pytest.raises(Exception):
        git_credentials.create_token(
            _actor(user_id=99), project_id=str(project.id), name='laptop',
        )


def test_create_token_rejects_invalid_scope(project):
    """非法作用域必须拒绝。"""
    with pytest.raises(ValidationError):
        git_credentials.create_token(
            _actor(), project_id=str(project.id), name='laptop', scope='admin',
        )


def test_create_token_rejects_anonymous():
    """匿名身份不得创建令牌。"""
    with pytest.raises(Forbidden):
        git_credentials.create_token(
            ActorContext(user_id=0), project_id='00000000-0000-0000-0000-000000000000',
            name='x',
        )


def test_ssh_fingerprint_matches_sha256_of_blob():
    """指纹必须是对密钥 blob 的 SHA256。"""
    key = _ed25519_key()
    blob_b64 = key.split()[1]

    fingerprint = git_credentials.ssh_fingerprint(key)

    expected = 'SHA256:' + base64.b64encode(
        hashlib.sha256(base64.b64decode(blob_b64)).digest()
    ).decode().rstrip('=')
    assert fingerprint == expected


def test_ssh_fingerprint_rejects_mismatched_type():
    """声明类型与内容不一致必须拒绝。"""
    key = _ed25519_key()
    tampered = 'ssh-rsa ' + key.split()[1]
    with pytest.raises(ValidationError):
        git_credentials.ssh_fingerprint(tampered)


def test_add_and_delete_ssh_key():
    """登记后可见，删除后消失。"""
    created = git_credentials.add_ssh_key(
        _actor(), title='workstation', public_key=_ed25519_key(),
    )

    assert created['sync_state'] == 'active'
    listed = git_credentials.list_ssh_keys(_actor())
    assert [item['fingerprint'] for item in listed['list']] == [created['fingerprint']]

    git_credentials.delete_ssh_key(_actor(), key_id=created['id'])
    assert git_credentials.list_ssh_keys(_actor())['list'] == []


def test_add_ssh_key_rejects_duplicate():
    """同一公钥不得重复登记。"""
    key = _ed25519_key()
    git_credentials.add_ssh_key(_actor(), title='workstation', public_key=key)

    with pytest.raises(ValidationError):
        git_credentials.add_ssh_key(_actor(), title='again', public_key=key)


def test_delete_ssh_key_rejects_other_user():
    """不得删除他人的公钥。"""
    created = git_credentials.add_ssh_key(
        _actor(), title='workstation', public_key=_ed25519_key(),
    )

    with pytest.raises(NotFound):
        git_credentials.delete_ssh_key(_actor(user_id=99), key_id=created['id'])


def test_create_token_response_includes_timestamps(project):
    """创建响应必须回填过期与创建时间，不能返回 null。"""
    created = git_credentials.create_token(
        _actor(), project_id=str(project.id), name='timestamped', ttl_days=30,
    )

    assert created['expires_at'] is not None, '过期时间不得为 null'
    assert created['created_at'] is not None, '创建时间不得为 null'


def test_add_ssh_key_response_includes_created_at():
    """公钥创建响应必须回填创建时间。"""
    created = git_credentials.add_ssh_key(
        _actor(), title='ts-key', public_key=_ed25519_key(b't' * 32),
    )

    assert created['created_at'] is not None, '创建时间不得为 null'


def test_probe_repository_access_reports_unmanaged_repository(monkeypatch, project):
    """非托管仓库无法探测，必须如实返回原因而不是抛错。"""
    from backend.services import git_credentials as service

    repository = F.get_model('CodeRepository').objects.create(
        project_id=project.id, created_by_id=7,
        url='https://example.test/external.git', default_branch='main', status='active',
    )

    result = service.probe_repository_access(
        F.actor(7), project_id=str(project.id), repository_id=str(repository.id),
    )

    assert result['ok'] is False
    assert '托管' in str(result['detail'])


def test_probe_repository_access_requires_project_membership(monkeypatch, project):
    """跨项目探测必须拒绝。"""
    from backend.exceptions import Forbidden, IDORError
    from backend.services import git_credentials as service

    repository = F.get_model('CodeRepository').objects.create(
        project_id=project.id, created_by_id=7,
        url='ssh://git@panel.test:443/p/x.git', external_id='11111111-2222-4333-8444-555555555555',
        default_branch='main', status='active',
    )

    with pytest.raises((Forbidden, IDORError)):
        service.probe_repository_access(
            F.actor(9999), project_id=str(project.id), repository_id=str(repository.id),
        )


def test_platform_git_token_checks_live_repository_binding(monkeypatch, project, _declared_plugin):
    """Git HTTP 鉴权按令牌作用域映射读写操作，并拒绝跨仓库与已吊销令牌。"""
    import uuid
    from backend.services import git_access_http

    external_id = str(uuid.uuid4())
    url = 'https://git.example.test/team/repo.git'
    ssh = 'ssh://git@git.example.test/team/repo.git'
    row = F.get_model('CodeRepository').objects.create(
        project_id=project.id, created_by_id=7, external_id=external_id, url=ssh,
        web_url='', default_branch='main', status='active',
    )
    assert str(row.id) != external_id
    calls = []

    def provider(operation, payload):
        """模拟 SCM 插件的仓库查询与 Git 访问授权响应。"""
        calls.append((operation, payload))
        if operation == 'training.repository.get':
            assert payload['code_repository_id'] == external_id
            return {
                'owner_plugin_id': 'training-workspace', 'project_id': str(project.id),
                'code_repository_id': external_id, 'https_clone_url': url, 'ssh_clone_url': ssh,
                'state': 'active',
            }
        assert operation == 'training.repository.git_access'
        assert payload['repository_id'] == external_id
        return {'authorized': True}

    monkeypatch.setattr(_declared_plugin, 'host_call_scm_provider', provider)
    token = git_credentials.create_token(_actor(), project_id=str(project.id), name='cli', scope='write')
    def authorize(secret, uri='/team/repo.git/info/refs?service=git-upload-pack', method='GET'):
        """用给定令牌走一次 Git HTTP 授权并返回归属用户。"""
        return git_access_http.authorize(secret, authority='git.example.test', uri=uri, method=method)
    assert authorize(token['token']) == 7
    assert calls[-1][1]['operation'] == 'read'
    assert authorize(token['token'], '/team/repo.git/git-receive-pack', 'POST') == 7
    assert calls[-1][1]['operation'] == 'write'
    with pytest.raises(PermissionError):
        authorize(token['token'], '/team/other.git/git-receive-pack', 'POST')
    git_credentials.revoke_token(_actor(), token_id=token['id'])
    with pytest.raises(PermissionError):
        authorize(token['token'])


def test_ssh_uncertain_create_never_claims_success_or_deletes(monkeypatch, _declared_plugin):
    """原生通道不可用时公钥停留在 syncing，不谎报成功也不允许删除。"""
    def unavailable(operation, payload):
        """模拟原生通道不可用，任何操作都抛出运行时错误。"""
        raise RuntimeError('native transport unavailable')
    monkeypatch.setattr(_declared_plugin, 'host_call_scm_provider', unavailable)
    created = git_credentials.add_ssh_key(_actor(), title='pending', public_key=_ed25519_key())
    assert created['sync_state'] == 'syncing'
    with pytest.raises(Forbidden):
        git_credentials.delete_ssh_key(_actor(), key_id=created['id'])
    assert git_credentials.sync_ssh_key(_actor(), key_id=created['id'])['sync_state'] == 'syncing'
    assert len(git_credentials.list_ssh_keys(_actor())['list']) == 1


def test_list_tokens_includes_only_verified_own_git_config(monkeypatch, _declared_plugin):
    """Git 身份仅在归属校验通过且字段完整时回显，否则整项省略。"""
    calls = []
    def provider(operation, payload):
        """返回 SCM 侧的 Git 身份字段供归属校验。"""
        calls.append((operation, payload))
        return {'name': 'sm-u-7', 'email': 'actual@example.test'}
    monkeypatch.setattr(_declared_plugin, 'host_call_scm_provider', provider)
    assert git_credentials.list_tokens(_actor())['git_identity'] == {'name': 'sm-u-7', 'email': 'actual@example.test'}
    assert calls == [('training.credential.git_identity', {'actor': {'user_id': 7}})]
    monkeypatch.setattr(_declared_plugin, 'host_call_scm_provider', lambda *a: {'name': 'sm-u-8', 'email': 'foreign@example.test'})
    assert 'git_identity' not in git_credentials.list_tokens(_actor())
    monkeypatch.setattr(_declared_plugin, 'host_call_scm_provider', lambda *a: {'name': 'sm-u-7', 'email': ''})
    assert 'git_identity' not in git_credentials.list_tokens(_actor())
