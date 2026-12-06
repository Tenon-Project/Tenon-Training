"""数据集数据卡、配置与切分的写入、隔离与限额测试。"""
from __future__ import annotations

import pytest

import training_core_test_factories as F
from backend.dtos import ActorContext
from backend.exceptions import NotFound, ValidationError
from backend.services import dataset as dataset_service
from backend.services import dataset_catalog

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
def dataset():
    """创建含一个版本的数据集。

    Returns:
        数据集版本记录。
    """
    created = F.make_project(owner_user_id=7)
    return F.make_dataset_version(project_id=created.id, content_hash='a' * 64)


def _actor(user_id: int = 7) -> ActorContext:
    """构造普通成员身份。

    Args:
        user_id: 用户 ID。

    Returns:
        非超管用户身份。
    """
    return ActorContext(user_id=user_id, username='tester', is_superuser=False)


def test_card_defaults_to_empty(dataset):
    """未设置数据卡时返回空正文而不是报错。"""
    card = dataset_catalog.get_card(_actor(), str(dataset.dataset_id))

    assert card['content'] == ''
    assert card['metadata'] == {}


def test_card_round_trip(dataset):
    """写入后必须能读回同样的正文与元数据。"""
    saved = dataset_catalog.set_card(
        _actor(), str(dataset.dataset_id),
        content='# 数据集说明\n\n这是描述。',
        metadata={'license': 'cc-by-4.0'},
    )

    assert saved['content'].startswith('# 数据集说明')
    assert saved['metadata'] == {'license': 'cc-by-4.0'}
    reloaded = dataset_catalog.get_card(_actor(), str(dataset.dataset_id))
    assert reloaded['content'] == saved['content']


def test_card_update_replaces_content(dataset):
    """重复写入必须覆盖而不是新增行。"""
    dataset_catalog.set_card(_actor(), str(dataset.dataset_id), content='first')
    dataset_catalog.set_card(_actor(), str(dataset.dataset_id), content='second')

    from src.apps.plugin.core.database import PluginModelRegistry

    rows = PluginModelRegistry.get('training-core', 'DatasetCard').objects.all()
    assert len(rows) == 1
    assert rows[0].content == 'second'


def test_card_rejects_non_member(dataset):
    """非成员不得读取或写入数据卡。"""
    with pytest.raises(Exception):
        dataset_catalog.get_card(_actor(user_id=99), str(dataset.dataset_id))
    with pytest.raises(Exception):
        dataset_catalog.set_card(
            _actor(user_id=99), str(dataset.dataset_id), content='x',
        )


def test_card_rejects_oversized_content(dataset):
    """超长正文必须拒绝。"""
    with pytest.raises(ValidationError):
        dataset_catalog.set_card(
            _actor(), str(dataset.dataset_id), content='x' * 200_001,
        )


def test_config_and_split_round_trip(dataset):
    """配置与切分必须能创建并读回。"""
    config = dataset_catalog.upsert_config(
        _actor(), str(dataset.dataset_id), name='default', default_split='train',
    )
    dataset_catalog.upsert_split(
        _actor(), str(dataset.dataset_id), config['id'],
        name='train', version_ref='a' * 64, file_patterns=['train/'],
    )

    listed = dataset_catalog.list_configs(_actor(), str(dataset.dataset_id))

    assert len(listed['list']) == 1
    entry = listed['list'][0]
    assert entry['name'] == 'default'
    assert entry['default_split'] == 'train'
    assert [item['name'] for item in entry['splits']] == ['train']
    assert entry['splits'][0]['file_patterns'] == ['train/']


def test_config_upsert_is_idempotent(dataset):
    """同名配置重复创建不得产生重复行。"""
    first = dataset_catalog.upsert_config(
        _actor(), str(dataset.dataset_id), name='default',
    )
    second = dataset_catalog.upsert_config(
        _actor(), str(dataset.dataset_id), name='default', default_split='train',
    )

    assert first['id'] == second['id']
    from src.apps.plugin.core.database import PluginModelRegistry

    assert PluginModelRegistry.get('training-core', 'DatasetConfig').objects.count() == 1


def test_split_requires_existing_config(dataset):
    """不存在的配置不得创建切分。"""
    with pytest.raises(NotFound):
        dataset_catalog.upsert_split(
            _actor(), str(dataset.dataset_id),
            'ffffffff-ffff-ffff-ffff-ffffffffffff', name='train',
        )


def test_delete_config_removes_splits(dataset):
    """删除配置必须连带删除其切分。"""
    config = dataset_catalog.upsert_config(
        _actor(), str(dataset.dataset_id), name='default',
    )
    dataset_catalog.upsert_split(
        _actor(), str(dataset.dataset_id), config['id'], name='train',
    )

    dataset_catalog.delete_config(_actor(), str(dataset.dataset_id), config['id'])

    from src.apps.plugin.core.database import PluginModelRegistry

    assert PluginModelRegistry.get('training-core', 'DatasetConfig').objects.count() == 0
    assert PluginModelRegistry.get('training-core', 'DatasetSplit').objects.count() == 0


def test_config_rejects_non_member(dataset):
    """非成员不得创建配置。"""
    with pytest.raises(Exception):
        dataset_catalog.upsert_config(
            _actor(user_id=99), str(dataset.dataset_id), name='default',
        )


def test_file_preview_hint_classifies_tabular_files():
    """表格类文件必须给出 table 提示与格式。"""
    hint = dataset_service._file_preview_hint(path='data/train.csv', size_bytes=1024)

    assert hint['kind'] == 'table'
    assert hint['format'] == 'csv'
    assert hint['rows_inline'] is True


def test_file_preview_hint_rejects_oversized_tables_inline():
    """超大表格不得要求前端内联读取整份文件。"""
    hint = dataset_service._file_preview_hint(
        path='big.parquet', size_bytes=64 * 1024 * 1024,
    )

    assert hint['kind'] == 'binary'
    assert hint['format'] == ''


def test_file_preview_hint_marks_small_text_files():
    """小文本文件按 text 预览。"""
    hint = dataset_service._file_preview_hint(path='README.md', size_bytes=512)

    assert hint['kind'] == 'text'
    assert hint['format'] == 'raw'


def test_card_response_includes_updated_at(dataset):
    """写入数据卡后响应必须带 updated_at，不能为 null。"""
    saved = dataset_catalog.set_card(
        _actor(), str(dataset.dataset_id), content='# 卡片',
    )

    assert saved['updated_at'] is not None, 'updated_at 不得为 null'
