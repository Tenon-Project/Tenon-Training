"""大型数据集列表、详情和版本统计不得读取全部文件或突破声明上限。"""
import uuid

import pytest
from django.test import Client

import training_core_test_factories as F
from training_core_test_security import bootstrap_super_admin, get_with_token


@pytest.fixture(autouse=True)
def _declared_plugin(monkeypatch):
    return F.bind_declared_worker_plugin(monkeypatch)


@pytest.mark.django_db(transaction=True)
def test_large_dataset_list_detail_and_version_page_use_exact_counts(monkeypatch):
    from backend.repositories.datasets import DatasetRepository
    from backend.services import dataset as svc

    user, token = bootstrap_super_admin(username='large-dataset-summary')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')
    version = F.make_dataset_version(project_id=project.id, created_by_id=user.id, version='v1')
    DatasetFile = F.get_model('DatasetFile')
    DatasetFile.objects.bulk_create([
        DatasetFile(id=uuid.uuid4(), version_id=version.id, path=f'images/{i:05}.png',
                    blob_hash='f' * 64, size_bytes=10, mime_type='image/png', is_symlink=False)
        for i in range(12001)
    ], batch_size=500)

    original = DatasetRepository.all
    def no_file_scan(self, model, *args, **kwargs):
        assert model != 'DatasetFile', 'summary must never materialize all file rows'
        return original(self, model, *args, **kwargs)
    monkeypatch.setattr(DatasetRepository, 'all', no_file_scan)

    client = Client()
    response = get_with_token(client, f'/api/plugins/training-core/projects/{project.id}/datasets', token=token)
    assert response.status_code == 200, response.content
    assert response.json()['data']['list'][0]['latest_file_count'] == 12001
    actor = F.actor(user.id)
    detail = svc.get_dataset_detail(actor, str(version.dataset_id))
    assert detail['latest_file_count'] == detail['latest_sample_count'] == 12001
    page = svc.list_dataset_version_page(actor, str(version.dataset_id),
        expected_project_id=str(project.id), page=1, page_size=10)
    assert page.records[0].file_count == 12001
    assert page.records[0].sample_count == 12001

    # A preview/image mixed with a structured payload does not prove sample count.
    DatasetFile.objects.create(id=uuid.uuid4(), version_id=version.id, path='data.npz',
        blob_hash='a' * 64, size_bytes=10, mime_type='application/octet-stream', is_symlink=False)
    mixed = svc.get_dataset_detail(actor, str(version.dataset_id))
    assert mixed['latest_file_count'] == 12002
    assert mixed['latest_sample_count'] is None
