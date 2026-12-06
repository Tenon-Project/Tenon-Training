"""数据集 revision 解析：内容哈希优先、可读别名与旧版本号兼容。"""
from __future__ import annotations

import uuid

import pytest

import training_core_test_factories as F
from backend.dtos import ActorContext
from backend.exceptions import NotFound, ValidationError
from backend.services import dataset as dataset_service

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
    monkeypatch.setattr(dataset_service, '_get_plugin', lambda: plugin, raising=False)
    return plugin


@pytest.fixture
def project():
    """创建含成员的真实项目。

    Returns:
        项目记录。
    """
    return F.make_project(owner_user_id=7)


def _actor(user_id: int = 7) -> ActorContext:
    """构造普通成员身份。

    Args:
        user_id: 用户 ID。

    Returns:
        非超管用户身份。
    """
    return ActorContext(user_id=user_id, username='tester', is_superuser=False)


def _version(project, *, digest: str, version: str = 'v1'):
    """在指定项目内创建数据集版本。

    Args:
        project: 项目记录。
        digest: 内容哈希。
        version: 版本显示标签。

    Returns:
        版本记录。
    """
    return F.make_dataset_version(
        project_id=project.id, content_hash=digest, version=version,
    )


def test_derive_revision_label_uses_short_hash():
    """默认标签必须由内容哈希派生，而不是与内容无关的序号。"""
    digest = 'a' * 64
    assert dataset_service.derive_revision_label(digest) == 'a' * 12
    assert dataset_service.derive_revision_label('not-a-hash') == ''


def test_resolve_revision_accepts_full_hash(project):
    """完整内容哈希必须直接命中。"""
    digest = 'b' * 64
    version = _version(project, digest=digest)

    resolved = dataset_service.resolve_revision(
        _actor(), str(version.dataset_id), digest,
    )

    assert resolved.id == str(version.id)


def test_resolve_revision_accepts_unique_prefix(project):
    """唯一哈希前缀必须解析到对应版本。"""
    digest = 'c' * 64
    version = _version(project, digest=digest)

    resolved = dataset_service.resolve_revision(
        _actor(), str(version.dataset_id), digest[:10],
    )

    assert resolved.id == str(version.id)


def test_resolve_revision_rejects_ambiguous_prefix(project):
    """歧义前缀必须拒绝，不得任选其一。"""
    first_digest = 'd' * 60 + '1111'
    second_digest = 'd' * 60 + '2222'
    version = _version(project, digest=first_digest)
    F.make_dataset_version(
        project_id=project.id, content_hash=second_digest, version='v2',
    )
    # 同一数据集内需两条同前缀版本，这里直接向该数据集补充第二条。
    from src.apps.plugin.core.database import PluginModelRegistry

    model = PluginModelRegistry.get('training-core', 'DatasetVersion')
    model.objects.create(
        id=uuid.uuid4(), dataset_id=version.dataset_id, project_id=project.id,
        version='v3', content_hash=second_digest,
        manifest_object_key=f'plugin/training-core/dataset/{version.dataset_id}/v3',
        total_size_bytes=1024, created_by_id=7,
    )

    with pytest.raises(ValidationError):
        dataset_service.resolve_revision(
            _actor(), str(version.dataset_id), 'd' * 20,
        )


def test_resolve_revision_accepts_tag_name(project):
    """标签名必须解析到标签指向的版本。"""
    digest = 'e' * 64
    version = _version(project, digest=digest)
    from src.apps.plugin.core.database import PluginModelRegistry

    tag_model = PluginModelRegistry.get('training-core', 'DatasetTag')
    tag_model.objects.create(
        id=uuid.uuid4(), dataset_id=version.dataset_id,
        version_id=str(version.id), name='release-1', message='', created_by_id=7,
    )

    resolved = dataset_service.resolve_revision(
        _actor(), str(version.dataset_id), 'release-1',
    )

    assert resolved.id == str(version.id)


def test_resolve_revision_accepts_branch_name(project):
    """分支名必须解析到分支头版本。"""
    digest = 'f' * 64
    version = _version(project, digest=digest)
    from src.apps.plugin.core.database import PluginModelRegistry

    branch_model = PluginModelRegistry.get('training-core', 'DatasetBranch')
    branch_model.objects.create(
        id=uuid.uuid4(), dataset_id=version.dataset_id, name='main',
        head_version_id=str(version.id), created_by_id=7,
    )

    resolved = dataset_service.resolve_revision(
        _actor(), str(version.dataset_id), 'main',
    )

    assert resolved.id == str(version.id)


def test_resolve_revision_falls_back_to_legacy_version_label(project):
    """历史手填版本号必须继续可用，避免既有数据失效。"""
    version = _version(project, digest='1' * 64, version='v42')

    resolved = dataset_service.resolve_revision(
        _actor(), str(version.dataset_id), 'v42',
    )

    assert resolved.id == str(version.id)


def test_resolve_revision_rejects_empty(project):
    """空 revision 必须拒绝。"""
    version = _version(project, digest='2' * 64)
    with pytest.raises(ValidationError):
        dataset_service.resolve_revision(_actor(), str(version.dataset_id), '  ')


def test_resolve_revision_rejects_unknown(project):
    """无法解析的 revision 必须返回 NotFound。"""
    version = _version(project, digest='3' * 64)
    with pytest.raises(NotFound):
        dataset_service.resolve_revision(
            _actor(), str(version.dataset_id), 'no-such-revision',
        )


def test_resolve_revision_rejects_non_member(project):
    """非项目成员不得解析 revision。"""
    version = _version(project, digest='4' * 64)
    with pytest.raises(Exception):
        dataset_service.resolve_revision(
            _actor(user_id=99), str(version.dataset_id), '4' * 64,
        )
