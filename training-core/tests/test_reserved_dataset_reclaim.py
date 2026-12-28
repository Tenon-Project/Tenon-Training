"""预留数据集回收测试。

浏览器上传先 reserve 零版本 Dataset 再写版本；上传失败会留下占用唯一名称的
空壳。这里验证回收任务只清理“超时且零版本”的记录，任何产生过版本或仍在
保留窗口内的数据集都必须保留。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone as dt_timezone

import pytest

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def declared_dataset_plugin(monkeypatch):
    """绑定声明式 Worker 插件到当前测试的调用上下文。

    Args:
        monkeypatch: pytest 猴子补丁夹具，测试结束后自动还原绑定。
    """
    return F.bind_declared_worker_plugin(monkeypatch)


def _reserve(user_id: int, project_id: str, name: str) -> str:
    """在项目中预留一个零版本数据集空壳。

    Args:
        user_id: 发起预留的用户 ID。
        project_id: 目标项目 ID。
        name: 数据集名称。

    Returns:
        预留数据集的 ID 字符串。
    """
    from backend.services.dataset import reserve_dataset

    reserved = reserve_dataset(F.actor(user_id), project_id=str(project_id), name=name)
    return str(reserved['id'])


@pytest.mark.django_db(transaction=True)
def test_reclaim_removes_only_expired_versionless_reserved_dataset():
    """超时零版本空壳被回收，有版本的数据集与未超时的保留记录必须保留。"""
    F.make_user_pool(user_id=520, total=None)
    project = F.make_project(owner_user_id=520, pool_total='100')
    project_id = str(project.id)

    from backend.services.dataset import (
        create_dataset_version,
        reclaim_reserved_datasets,
        reserve_dataset,
    )

    abandoned_id = _reserve(520, project_id, 'abandoned-ds')
    kept_id = _reserve(520, project_id, 'kept-with-version')
    pending_id = _reserve(520, project_id, 'still-in-flight')

    create_dataset_version(
        F.actor(520),
        dataset_id=kept_id,
        version='v1',
        content_hash='a' * 64,
        total_size_bytes=4,
    )

    Dataset = F.get_model('Dataset')
    # reserve 使用 auto_now_add，测试直接回填创建时间以模拟时间流逝。
    now = datetime.now(dt_timezone.utc)
    Dataset.objects.filter(pk=abandoned_id).update(created_at=now - timedelta(hours=12))
    Dataset.objects.filter(pk=kept_id).update(created_at=now - timedelta(hours=12))
    Dataset.objects.filter(pk=pending_id).update(created_at=now - timedelta(minutes=5))

    result = reclaim_reserved_datasets(now=now, older_than_seconds=6 * 3600)

    assert result['reclaimed'] == 1
    assert Dataset.objects.filter(pk=abandoned_id).exists() is False
    assert Dataset.objects.filter(pk=kept_id).exists() is True
    assert Dataset.objects.filter(pk=pending_id).exists() is True


@pytest.mark.django_db(transaction=True)
def test_reclaim_is_idempotent_and_reports_zero_on_second_run():
    """重复执行回收不产生副作用，统计归零。"""
    F.make_user_pool(user_id=521, total=None)
    project = F.make_project(owner_user_id=521, pool_total='100')
    project_id = str(project.id)

    from backend.services.dataset import reclaim_reserved_datasets

    abandoned_id = _reserve(521, project_id, 'repeat-ds')
    Dataset = F.get_model('Dataset')
    now = datetime.now(dt_timezone.utc)
    Dataset.objects.filter(pk=abandoned_id).update(created_at=now - timedelta(hours=12))

    first = reclaim_reserved_datasets(now=now, older_than_seconds=6 * 3600)
    second = reclaim_reserved_datasets(now=now, older_than_seconds=6 * 3600)

    assert first['reclaimed'] == 1
    assert second['reclaimed'] == 0
    assert second['failed'] == 0


@pytest.mark.django_db(transaction=True)
def test_reserve_after_reclaim_allows_same_name_upload_again():
    """回收后同名 reserve 必须重新成功，解除名称唯一约束造成的死角。"""
    F.make_user_pool(user_id=522, total=None)
    project = F.make_project(owner_user_id=522, pool_total='100')
    project_id = str(project.id)

    from backend.services.dataset import reclaim_reserved_datasets, reserve_dataset

    first_id = _reserve(522, project_id, 'retry-ds')
    Dataset = F.get_model('Dataset')
    now = datetime.now(dt_timezone.utc)
    Dataset.objects.filter(pk=first_id).update(created_at=now - timedelta(hours=12))
    reclaim_reserved_datasets(now=now, older_than_seconds=6 * 3600)

    second_id = _reserve(522, project_id, 'retry-ds')
    assert second_id != first_id
    assert Dataset.objects.filter(pk=second_id).exists() is True


@pytest.mark.django_db(transaction=True)
def test_reserve_before_reclaim_still_conflicts_on_same_name():
    """未超时的空壳仍占用名称，说明回收任务不会误放行并发的重复上传。"""
    F.make_user_pool(user_id=523, total=None)
    project = F.make_project(owner_user_id=523, pool_total='100')
    project_id = str(project.id)

    from backend.exceptions import Conflict
    from backend.services.dataset import reclaim_reserved_datasets, reserve_dataset

    _reserve(523, project_id, 'busy-ds')
    now = datetime.now(dt_timezone.utc)
    reclaim_reserved_datasets(now=now, older_than_seconds=6 * 3600)

    with pytest.raises(Conflict):
        reserve_dataset(F.actor(523), project_id=project_id, name='busy-ds')


def test_reclaim_rejects_invalid_window():
    """非法保留时长或上限必须被拒绝，避免误删近期数据。"""
    from backend.exceptions import ValidationError
    from backend.services.dataset import reclaim_reserved_datasets

    with pytest.raises(ValidationError):
        reclaim_reserved_datasets(older_than_seconds=0)
    with pytest.raises(ValidationError):
        reclaim_reserved_datasets(limit=0)
    with pytest.raises(ValidationError):
        reclaim_reserved_datasets(limit=5000)


@pytest.mark.django_db(transaction=True)
def test_abandon_removes_zero_version_reservation_and_unlocks_name():
    """放弃通道即时回收零版本空壳，同名 reserve 立即可重试。"""
    F.make_user_pool(user_id=530, total=None)
    project = F.make_project(owner_user_id=530, pool_total='100')
    project_id = str(project.id)

    from backend.services.dataset import abandon_reserved_dataset, reserve_dataset

    reserved_id = _reserve(530, project_id, 'failed-upload')
    result = abandon_reserved_dataset(F.actor(530), project_id=project_id, dataset_id=reserved_id)

    Dataset = F.get_model('Dataset')
    assert result == {'abandoned': True, 'dataset_id': reserved_id}
    assert Dataset.objects.filter(pk=reserved_id).exists() is False
    retry = reserve_dataset(F.actor(530), project_id=project_id, name='failed-upload')
    assert str(retry['id']) != reserved_id


@pytest.mark.django_db(transaction=True)
def test_abandon_refuses_dataset_with_committed_version():
    """产生过版本的数据集承载真实数据，必须走审批删除而非放弃通道。"""
    F.make_user_pool(user_id=531, total=None)
    project = F.make_project(owner_user_id=531, pool_total='100')
    project_id = str(project.id)

    from backend.exceptions import Conflict
    from backend.services.dataset import (
        abandon_reserved_dataset,
        create_dataset_version,
        reserve_dataset,
    )

    reserved_id = _reserve(531, project_id, 'committed-ds')
    create_dataset_version(
        F.actor(531),
        dataset_id=reserved_id,
        version='v1',
        content_hash='a' * 64,
        total_size_bytes=8,
    )

    with pytest.raises(Conflict, match='审批删除'):
        abandon_reserved_dataset(F.actor(531), project_id=project_id, dataset_id=reserved_id)
    assert F.get_model('Dataset').objects.filter(pk=reserved_id).exists() is True


@pytest.mark.django_db(transaction=True)
def test_abandon_refuses_archived_dataset():
    """已归档数据集走归档生命周期，不属于上传空壳回收范围。"""
    F.make_user_pool(user_id=532, total=None)
    project = F.make_project(owner_user_id=532, pool_total='100')
    project_id = str(project.id)

    from backend.exceptions import Conflict
    from backend.services.dataset import abandon_reserved_dataset, reserve_dataset

    reserved_id = _reserve(532, project_id, 'archived-ds')
    F.get_model('Dataset').objects.filter(pk=reserved_id).update(archived=True)

    with pytest.raises(Conflict, match='已归档'):
        abandon_reserved_dataset(F.actor(532), project_id=project_id, dataset_id=reserved_id)


@pytest.mark.django_db(transaction=True)
def test_abandon_cross_project_dataset_responds_not_found():
    """跨项目 dataset_id 与不存在同响应，不泄露存在性（IDOR 边界）。"""
    F.make_user_pool(user_id=533, total=None)
    F.make_user_pool(user_id=534, total=None)
    own = F.make_project(owner_user_id=533, pool_total='100')
    other = F.make_project(owner_user_id=534, pool_total='100')

    from backend.exceptions import NotFound
    from backend.services.dataset import abandon_reserved_dataset, reserve_dataset

    foreign_id = _reserve(534, project_id=str(other.id), name='foreign-ds')

    with pytest.raises(NotFound):
        abandon_reserved_dataset(F.actor(533), project_id=str(own.id), dataset_id=foreign_id)
    assert F.get_model('Dataset').objects.filter(pk=foreign_id).exists() is True
