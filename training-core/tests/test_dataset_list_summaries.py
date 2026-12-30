"""P08 数据集列表摘要的契约、治理聚合和项目归属测试。"""
from __future__ import annotations

import uuid

import pytest
from django.test import Client

import training_core_test_factories as F
from training_core_test_security import bootstrap_super_admin, get_with_token


def test_same_uuid_text_accepts_hyphenated_and_compact_forms_only_for_the_same_id():
    """验证 UUID 文本比较只认可带连字符/紧凑/大小写等价形式，不同 id 与空串不匹配。"""
    from backend.services.dataset import _same_uuid_text

    value = uuid.uuid4()

    assert _same_uuid_text(value, value.hex)
    assert _same_uuid_text(str(value), value.hex.upper())
    assert not _same_uuid_text(value, uuid.uuid4().hex)
    assert not _same_uuid_text('', value.hex)


@pytest.mark.django_db(transaction=True)
def test_dataset_summary_main_branch_queries_are_bounded_batches(monkeypatch):
    """验证 main 分支头查询按 200/25 有界分批，且只按 name=main 过滤。"""
    from backend.repositories.datasets import DatasetRepository
    from backend.services import dataset as dataset_service
    project = F.make_project(owner_user_id=5210)
    Dataset = F.get_model('Dataset')
    Dataset.objects.bulk_create([Dataset(id=uuid.uuid4(), project_id=project.id, name=f'ds-{index:03}') for index in range(225)])
    queries = []
    original = DatasetRepository.all

    def capture(self, model, filters=(), *, ordering=(), maximum=10_000):
        """拦截 DatasetBranch 查询以记录过滤条件批次。"""
        if model == 'DatasetBranch': queries.append(filters)
        return original(self, model, filters, ordering=ordering, maximum=maximum)

    monkeypatch.setattr(DatasetRepository, 'all', capture)
    summaries = dataset_service.list_dataset_summaries(F.actor(5210), str(project.id))
    assert len(summaries) == 225
    assert len(queries) == 2
    assert [len(filters[0].value) for filters in queries] == [200, 25]
    assert all(filters[1].field == 'name' and filters[1].value == 'main' for filters in queries)
    queries.clear()
    Dataset.objects.filter(project_id=project.id, name='ds-020').update(archived=True)
    other = F.make_project(owner_user_id=5211)
    Dataset.objects.create(id=uuid.uuid4(), project_id=other.id, name='ds-020')
    page, total = dataset_service.list_dataset_summary_page(F.actor(5210), str(project.id), page=3, page_size=10)
    assert total == 225
    assert [row.name for row in page] == [f'ds-{index:03}' for index in range(20, 30)]
    assert page[0].archived
    assert len(queries) == 1 and len(queries[0][0].value) == 10


@pytest.fixture(autouse=True)
def _declared_plugin(monkeypatch):
    """绑定已声明的 worker 插件。"""
    return F.bind_declared_worker_plugin(monkeypatch)


@pytest.mark.django_db(transaction=True)
def test_list_dataset_summaries_uses_main_head_and_governance_records():
    """验证列表摘要聚合 main 分支头、文件计数、schema/profile/quality 治理状态。"""
    user_id = 5201
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    Dataset = F.get_model('Dataset')
    DatasetVersion = F.get_model('DatasetVersion')
    DatasetBranch = F.get_model('DatasetBranch')
    DatasetFile = F.get_model('DatasetFile')
    DatasetProfile = F.get_model('DatasetProfile')
    DatasetSchema = F.get_model('DatasetSchema')
    DatasetQualityRule = F.get_model('DatasetQualityRule')
    DatasetQualityResult = F.get_model('DatasetQualityResult')

    dataset = Dataset.objects.create(id=uuid.uuid4(), project_id=project.id, name='p08-summary')
    version = DatasetVersion.objects.create(
        id=uuid.uuid4(), dataset_id=dataset.id, project_id=project.id,
        version='v2', content_hash='a' * 64, total_size_bytes=4096,
        manifest_object_key='datasets/p08-summary/v2', created_by_id=user_id,
    )
    DatasetBranch.objects.create(
        id=uuid.uuid4(), dataset_id=dataset.id, name='main',
        head_version_id=str(version.id), created_by_id=user_id,
    )
    for path in ('images/cat.png', 'images/dog.png', 'labels.jsonl'):
        DatasetFile.objects.create(
            id=uuid.uuid4(), version_id=version.id, path=path,
            blob_hash='b' * 64, size_bytes=128, mime_type='image/png',
        )
    profile = DatasetProfile.objects.create(
        id=uuid.uuid4(), dataset_version_id=version.id, project_id=project.id,
        profile_hash='c' * 64, summary_json={}, schema_summary_json={}, columns_json=[],
        status='completed', created_by_id=user_id,
    )
    DatasetSchema.objects.create(
        id=uuid.uuid4(), dataset_version_id=version.id, project_id=project.id,
        schema_hash='d' * 64, fields_json=[], inferred=True,
        source_profile_id=profile.id, created_by_id=user_id,
    )
    rule = DatasetQualityRule.objects.create(
        id=uuid.uuid4(), dataset_id=dataset.id, project_id=project.id,
        name='has-labels', rule_type='file_exists', scope='all', config_json={},
        severity='error', enabled=True, created_by_id=user_id,
    )
    DatasetQualityResult.objects.create(
        id=uuid.uuid4(), rule_id=rule.id, dataset_version_id=version.id,
        project_id=project.id, passed=True, actual_value='1', expected_value='1',
        message='', check_hash='e' * 64,
    )

    from backend.services import dataset as dataset_service

    summaries = dataset_service.list_dataset_summaries(F.actor(user_id), str(project.id))

    assert len(summaries) == 1
    summary = summaries[0]
    assert summary.latest_version_id == str(version.id)
    assert summary.latest_version == 'v2'
    assert summary.default_branch_name == 'main'
    assert summary.latest_file_count == 3
    assert summary.latest_size_bytes == 4096
    assert summary.schema_status == 'available'
    assert summary.profile_status == 'completed'
    assert summary.quality_status == 'passed'


@pytest.mark.django_db(transaction=True)
def test_list_dataset_summaries_denies_cross_project_actor():
    """验证跨项目列出数据集摘要被 IDORError 拒绝。"""
    owner_id = 5202
    outsider_id = 5203
    project = F.make_project(owner_user_id=owner_id, pool_total='100')
    Dataset = F.get_model('Dataset')
    Dataset.objects.create(id=uuid.uuid4(), project_id=project.id, name='p08-private')

    from backend.exceptions import IDORError
    from backend.services import dataset as dataset_service

    with pytest.raises(IDORError):
        dataset_service.list_dataset_summaries(F.actor(outsider_id), str(project.id))


@pytest.mark.django_db(transaction=True)
def test_list_dataset_summaries_uses_main_head_when_ids_use_different_uuid_text_forms():
    """验证分支头 id 使用紧凑十六进制文本时仍正确解析 main 头版本。"""
    user_id = 5204
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    Dataset = F.get_model('Dataset')
    DatasetVersion = F.get_model('DatasetVersion')
    DatasetBranch = F.get_model('DatasetBranch')
    dataset = Dataset.objects.create(id=uuid.uuid4(), project_id=project.id, name='p08-uuid-forms')
    main_version = DatasetVersion.objects.create(
        id=uuid.uuid4(), dataset_id=dataset.id, project_id=project.id,
        version='main-v1', content_hash='a' * 64, total_size_bytes=128, created_by_id=user_id,
    )
    DatasetVersion.objects.create(
        id=uuid.uuid4(), dataset_id=dataset.id, project_id=project.id,
        version='dev-v2', content_hash='b' * 64, total_size_bytes=256, created_by_id=user_id,
    )
    DatasetBranch.objects.create(
        id=uuid.uuid4(), dataset_id=dataset.id, name='main',
        head_version_id=main_version.id.hex, created_by_id=user_id,
    )

    from backend.services import dataset as dataset_service

    summary = dataset_service.list_dataset_summaries(F.actor(user_id), str(project.id))[0]

    assert summary.latest_version_id == str(main_version.id)
    assert summary.latest_version == 'main-v1'


@pytest.mark.django_db(transaction=True)
def test_dataset_list_http_exposes_summary_contract():
    """验证数据集列表 HTTP 端点透出摘要契约字段与治理状态枚举。"""
    user, token = bootstrap_super_admin(username='sb-p08-list-summary')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')
    version = F.make_dataset_version(project_id=project.id, created_by_id=user.id, version='v1')

    response = get_with_token(
        Client(),
        f'/api/plugins/training-core/projects/{project.id}/datasets',
        token=token,
    )
    if response.status_code == 503 and b'AUTH_BACKEND_UNAVAILABLE' in response.content:
        pytest.skip('环境阻断：沙箱无 Redis，JWT 认证后端不可用（HTTP 503）')
    assert response.status_code == 200, response.content
    row = response.json()['data']['list'][0]
    assert row['id'] == str(version.dataset_id)
    assert row['latest_version_id'] == str(version.id)
    assert row['latest_version'] == 'v1'
    assert row['governance'] == {
        'schema': 'unavailable',
        'profile': 'unavailable',
        'quality': 'unconfigured',
    }
