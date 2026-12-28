"""数据集引用投影与仓储全量读取的完整性契约校验。"""

from types import SimpleNamespace
import uuid

import pytest
from django.test import Client

import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, get_with_token, grant_permissions


@pytest.mark.django_db(transaction=True)
def test_job_dataset_refs_scope_and_bounded_catalog_real_database(monkeypatch):
    """任务数据集引用只投影本项目可见信息，跨项目引用降级为空且标签数量有界。"""
    F.bind_declared_worker_plugin(monkeypatch)
    from backend.repositories.datasets import DatasetRepository
    from backend.services.job_query import _data
    from src.plugin_sdk.data import DataFilter, DataSort

    owner, token = bootstrap_plain_user('dataset-ref-owner')
    viewer, viewer_token = bootstrap_plain_user('dataset-ref-viewer')
    outsider, outsider_token = bootstrap_plain_user('dataset-ref-outsider')
    for user in (owner, outsider):
        grant_permissions(user, ('plugin.training-core.job.read', 'plugin.training-core.dataset.read'))
    grant_permissions(viewer, ('plugin.training-core.job.read',))
    project = F.make_project(owner_user_id=owner.id)
    foreign = F.make_project(owner_user_id=outsider.id)
    F.add_member(project.id, viewer.id, 'viewer')
    experiment = F.make_experiment(project_id=project.id, created_by_id=owner.id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=owner.id)
    version = F.make_dataset_version(project_id=project.id, created_by_id=owner.id, version='abcdef012345')
    foreign_version = F.make_dataset_version(project_id=foreign.id, created_by_id=outsider.id, version='PRIVATE-VERSION')
    Dataset = F.get_model('Dataset')
    Dataset.objects.filter(id=version.dataset_id).update(name='local-synthetic-dataset')
    Dataset.objects.filter(id=foreign_version.dataset_id).update(name='OTHER-PRIVATE-PROJECT')
    Branch = F.get_model('DatasetBranch')
    branch = Branch.objects.create(id=uuid.uuid4(), dataset_id=version.dataset_id,
                                   name='main', head_version_id=str(version.id), created_by_id=owner.id)
    version.branch_id = branch.id
    version.save(update_fields=['branch_id'])
    Tag = F.get_model('DatasetTag')
    Tag.objects.bulk_create([Tag(id=uuid.uuid4(), dataset_id=version.dataset_id, version_id=version.id,
                                 name=f'tag-{i:03}', created_by_id=owner.id) for i in range(525)])
    Tag.objects.create(id=uuid.uuid4(), dataset_id=foreign_version.dataset_id, version_id=foreign_version.id,
                       name='OTHER-PRIVATE-TAG', created_by_id=outsider.id)
    repository = DatasetRepository(_data())
    filters = (DataFilter('dataset_id', 'eq', str(version.dataset_id)),
               DataFilter('version_id', 'eq', str(version.id)))
    all_rows = repository.all('DatasetTag', filters, ordering=(DataSort('name'),), maximum=525)
    assert [r.name for r in all_rows] == [f'tag-{i:03}' for i in range(525)]
    assert [r.name for r in repository.top('DatasetTag', filters, ordering=(DataSort('name'),), limit=10)] == [f'tag-{i:03}' for i in range(10)]
    with pytest.raises(ValueError, match='525|524'):
        repository.all('DatasetTag', filters, maximum=524)

    class DelayedCatalog:
        """跨页复用真实第一页、并在第二页注入异常的包装仓储。"""

        def __init__(self, second):
            """保存第二页构造函数，第一页延迟到首次查询时填充。"""
            self.second = second
            self.first = None

        def list(self, query):
            """第一页走真实仓储，第二页交给注入的异常构造函数。"""
            if query.page == 1:
                self.first = repository.data.repository('DatasetTag').list(query)
                return self.first
            return self.second(self.first)

    for second, message in (
        (lambda first: SimpleNamespace(total=first.total, records=()), '结果不完整'),
        (lambda first: SimpleNamespace(total=first.total, records=first.records[:25]), '重复记录'),
        (lambda first: SimpleNamespace(total=first.total - 1, records=first.records[:24]), '结果不完整'),
    ):
        # 包装仓储必须跨页复用；真实第一页来自 PostgreSQL，第二页异常为显式模拟。
        catalog = DelayedCatalog(second)
        unstable = DatasetRepository(SimpleNamespace(repository=lambda _: catalog))
        with pytest.raises(ValueError, match=message):
            unstable.all('DatasetTag', filters, maximum=525)

    job = F.get_model('TrainingJob').objects.create(
        id=uuid.uuid4(), project_id=project.id, experiment_id=experiment.id,
        submitted_by_user_id=owner.id, env_preset_version_id=env.id,
        dataset_version_ids_json=[str(version.id), str(foreign_version.id)],
        entrypoint='train.py', idempotency_key=str(uuid.uuid4()),
    )
    url = f'/api/plugins/training-core/jobs/{job.id}'
    response = get_with_token(Client(), url, token=token)
    assert response.status_code == 200, response.content
    data = response.json()['data']
    refs = data['dataset_version_refs']
    assert len(refs) == 2
    ref = refs[0]
    assert ref['version_id'] == str(version.id) and ref['dataset_id'] == str(version.dataset_id)
    assert ref['dataset_name'] == 'local-synthetic-dataset'
    assert ref['version'] == 'abcdef012345' and ref['branch_name'] == 'main'
    assert ref['is_content_hash'] and len(ref['tags']) == 10 and all(x.startswith('tag-') for x in ref['tags'])
    assert ref['label'] == f"local-synthetic-dataset:{ref['tags'][0]}"
    assert refs[1]['dataset_id'] is None and refs[1]['dataset_name'] is None and not refs[1]['tags']
    assert 'OTHER-PRIVATE' not in str(data)
    assert 'manifest_object_key' not in str(refs) and 'object_key' not in str(refs)
    viewer_response = get_with_token(Client(), url, token=viewer_token)
    assert viewer_response.status_code == 200, viewer_response.content
    viewer_data = viewer_response.json()['data']
    assert 'dataset_version_refs' not in viewer_data
    assert 'OTHER-PRIVATE' not in str(viewer_data)
    assert 'tag-' not in str(viewer_data['dataset_version_labels'])
    assert get_with_token(Client(), url, token=outsider_token).status_code == 403


def test_repository_does_not_report_incomplete_page_as_complete():
    """仓储不得把不完整分页当作完整结果返回。"""
    from backend.repositories.datasets import DatasetRepository
    class Incomplete:
        """总数非零但记录为空的畸形分页桩。"""

        def list(self, query):
            """返回 total=1 且 records 为空的自相矛盾分页。"""
            return SimpleNamespace(total=1, records=())
    repository = DatasetRepository(SimpleNamespace(repository=lambda _: Incomplete()))
    with pytest.raises(ValueError, match='结果不完整'):
        repository.all('DatasetTag')
    with pytest.raises(ValueError, match='结果不完整'):
        repository.top('DatasetTag')
