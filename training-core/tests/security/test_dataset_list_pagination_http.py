"""数据集列表 HTTP 分页契约与项目可见性校验。"""

import uuid
import pytest
from django.test import Client
import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, get_with_token, grant_permissions


@pytest.mark.django_db(transaction=True)
def test_dataset_list_pages_validate_query_and_project_visibility(monkeypatch):
    """分页页数与排序稳定，非成员与无权限用户 403，非法分页查询 400。"""
    F.bind_declared_worker_plugin(monkeypatch)
    owner, token = bootstrap_plain_user('dataset-list-page-owner')
    outsider, outsider_token = bootstrap_plain_user('dataset-list-page-outsider')
    denied, denied_token = bootstrap_plain_user('dataset-list-page-denied')
    grant_permissions(owner, ('plugin.training-core.dataset.read',))
    grant_permissions(outsider, ('plugin.training-core.dataset.read',))
    project = F.make_project(owner_user_id=owner.id)
    F.add_member(project.id, denied.id, 'viewer')
    Dataset = F.get_model('Dataset')
    datasets = Dataset.objects.bulk_create([Dataset(id=uuid.uuid4(), project_id=project.id, name=f'Dataset {index:03}') for index in range(225)])
    Version = F.get_model('DatasetVersion')
    Version.objects.bulk_create([Version(id=uuid.uuid4(), project_id=project.id, dataset_id=dataset.id, version='v1', content_hash=f'{index + 1:064x}', created_by_id=owner.id) for index, dataset in enumerate(datasets)])
    base = f'/api/plugins/training-core/projects/{project.id}/datasets'
    first = get_with_token(Client(), f'{base}?pageSize=200&page=1', token=token)
    second = get_with_token(Client(), f'{base}?pageSize=200&page=2', token=token)
    assert first.status_code == second.status_code == 200, (first.content, second.content)
    assert len(first.json()['data']['list']) == 200
    assert len(second.json()['data']['list']) == 25
    assert first.json()['data']['maxPage'] == second.json()['data']['maxPage'] == 2
    assert second.json()['data']['list'][-1]['name'] == 'Dataset 224'
    assert all(item['version_count'] == 1 for item in first.json()['data']['list'] + second.json()['data']['list'])
    assert get_with_token(Client(), base, token=outsider_token).status_code == 403
    assert get_with_token(Client(), base, token=denied_token).status_code == 403
    for query in ('unknown=1', 'page=1&page=2', 'pageSize=10&pageSize=20', 'page=-1', 'pageSize=bad'):
        response = get_with_token(Client(), f'{base}?{query}', token=token)
        assert response.status_code == 400, (query, response.content)
        assert response.json()['status'] == 0
