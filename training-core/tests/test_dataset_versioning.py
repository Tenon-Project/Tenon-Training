"""数据集版本管理：新版本保留历史、重复约束与跨项目拒绝。"""
from __future__ import annotations

import pytest

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def declared_dataset_plugin(monkeypatch):
    """绑定已声明的 worker 插件数据网关。"""
    return F.bind_declared_worker_plugin(monkeypatch)


@pytest.mark.django_db(transaction=True)
def test_new_dataset_version_keeps_prior_intact():
    """验证新版本创建后历史版本完整保留且按时间倒序可查。"""
    F.make_user_pool(user_id=400, total=None)
    project = F.make_project(owner_user_id=400, pool_total='100')

    from backend.services.dataset import create_dataset, create_dataset_version

    v1 = create_dataset(
        F.actor(400),
        project_id=str(project.id),
        name='ds-a',
        version='v1',
        content_hash='a' * 64,
        total_size_bytes=10,
    )
    v2 = create_dataset_version(
        F.actor(400),
        dataset_id=v1.dataset_id,
        version='v2',
        content_hash='b' * 64,
        total_size_bytes=20,
    )

    DatasetVersion = F.get_model('DatasetVersion')
    rows = list(DatasetVersion.objects.filter(dataset_id=v1.dataset_id).order_by('-created_at'))
    assert len(rows) == 2
    assert rows[0].content_hash == 'b' * 64
    assert rows[1].content_hash == 'a' * 64


@pytest.mark.django_db(transaction=True)
def test_duplicate_version_string_per_dataset_rejected():
    """验证同一数据集内版本号重复时创建被 Conflict 拒绝。"""
    F.make_user_pool(user_id=401, total=None)
    project = F.make_project(owner_user_id=401, pool_total='100')

    from backend.exceptions import Conflict
    from backend.services.dataset import create_dataset, create_dataset_version

    v1 = create_dataset(
        F.actor(401),
        project_id=str(project.id),
        name='ds-b',
        version='v1',
        content_hash='c' * 64,
    )
    with pytest.raises(Conflict):
        create_dataset_version(
            F.actor(401),
            dataset_id=v1.dataset_id,
            version='v1',
            content_hash='d' * 64,
        )


@pytest.mark.django_db(transaction=True)
def test_duplicate_content_hash_per_dataset_rejected():
    """验证同一数据集内内容哈希重复时创建被 Conflict 拒绝。"""
    F.make_user_pool(user_id=402, total=None)
    project = F.make_project(owner_user_id=402, pool_total='100')

    from backend.exceptions import Conflict
    from backend.services.dataset import create_dataset, create_dataset_version

    v1 = create_dataset(
        F.actor(402),
        project_id=str(project.id),
        name='ds-c',
        version='v1',
        content_hash='e' * 64,
    )
    with pytest.raises(Conflict):
        create_dataset_version(
            F.actor(402),
            dataset_id=v1.dataset_id,
            version='v2',
            content_hash='e' * 64,
        )


@pytest.mark.django_db(transaction=True)
def test_invalid_content_hash_format_rejected():
    """验证非 SHA-256 格式的 content_hash 在创建时被拒绝。"""
    F.make_user_pool(user_id=403, total=None)
    project = F.make_project(owner_user_id=403, pool_total='100')

    from backend.exceptions import ValidationError
    from backend.services.dataset import create_dataset

    with pytest.raises(ValidationError):
        create_dataset(
            F.actor(403),
            project_id=str(project.id),
            name='ds-d',
            version='v1',
            content_hash='not-a-hash',
        )


@pytest.mark.django_db(transaction=True)
def test_resolve_dataset_version_denies_cross_project():
    """验证跨项目解析数据集版本被 IDORError 拒绝。"""
    F.make_user_pool(user_id=404, total=None)
    F.make_user_pool(user_id=405, total=None)
    project = F.make_project(owner_user_id=404, pool_total='100')

    from backend.exceptions import IDORError
    from backend.services.dataset import create_dataset, resolve_version

    v1 = create_dataset(
        F.actor(404),
        project_id=str(project.id),
        name='ds-e',
        version='v1',
        content_hash='f' * 64,
    )
    with pytest.raises(IDORError):
        resolve_version(F.actor(405), v1.id)


@pytest.mark.django_db(transaction=True)
def test_duplicate_dataset_name_per_project_rejected():
    """验证同一项目内数据集重名时创建被 Conflict 拒绝。"""
    F.make_user_pool(user_id=406, total=None)
    project = F.make_project(owner_user_id=406, pool_total='100')

    from backend.exceptions import Conflict
    from backend.services.dataset import create_dataset

    create_dataset(
        F.actor(406),
        project_id=str(project.id),
        name='dup',
        version='v1',
        content_hash='1' * 64,
    )
    with pytest.raises(Conflict):
        create_dataset(
            F.actor(406),
            project_id=str(project.id),
            name='dup',
            version='v2',
            content_hash='2' * 64,
        )
