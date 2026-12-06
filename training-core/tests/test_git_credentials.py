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
