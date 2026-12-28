"""数据集版本列表 HTTP 分页契约、项目作用域与页内摘要查询数校验。"""

import uuid
import pytest
from django.test import Client
from django.db import connection
from django.test.utils import CaptureQueriesContext
import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user,get_with_token,grant_permissions

@pytest.mark.django_db(transaction=True)
def test_version_pages_scope_validation_and_page_local_summaries(monkeypatch):
    """版本分页不越界、文件摘要查询受页内约束，非法分页与跨项目 ID 一律 400。"""
    F.bind_declared_worker_plugin(monkeypatch)
    owner,token=bootstrap_plain_user('version-pages-owner')
    outsider,outsider_token=bootstrap_plain_user('version-pages-outsider')
    _,no_permission=bootstrap_plain_user('version-pages-no-permission')
    grant_permissions(owner,('plugin.training-core.dataset.read',))
    grant_permissions(outsider,('plugin.training-core.dataset.read',))
    project=F.make_project(owner_user_id=owner.id)
    other=F.make_project(owner_user_id=owner.id)
    Dataset=F.get_model('Dataset');Version=F.get_model('DatasetVersion')
    dataset=Dataset.objects.create(id=uuid.uuid4(),project_id=project.id,name='version-pages')
    Version.objects.bulk_create([Version(id=uuid.uuid4(),dataset_id=dataset.id,project_id=project.id,version=f'v{i:03}',content_hash=f'{i:064x}',created_by_id=owner.id) for i in range(225)])
    url=f'/api/plugins/training-core/projects/{project.id}/datasets/{dataset.id}/versions'
    client=Client()
    with CaptureQueriesContext(connection) as first_queries:
        first=get_with_token(client,url+'?pageSize=200&page=1',token=token)
    assert first.status_code==200,first.content
    assert len(first.json()['data']['list'])==200
    first_file_queries=[q['sql'] for q in first_queries if 'plugin_training_core_dataset_file' in q['sql']]
    assert len(first_file_queries)<=2
    with CaptureQueriesContext(connection) as second_queries:
        second=get_with_token(client,url+'?pageSize=200&page=2',token=token)
    assert second.status_code==200,second.content
    assert len(second.json()['data']['list'])==25
    second_file_queries=[q['sql'] for q in second_queries if 'plugin_training_core_dataset_file' in q['sql']]
    assert len(second_file_queries)<=2
    assert second.json()['data']['maxPage']==2
    assert {item['id'] for item in first.json()['data']['list']}.isdisjoint({item['id'] for item in second.json()['data']['list']})
    for query in ('unknown=1','page=1&page=2','pageSize=2&pageSize=3','page=0','pageSize=201','pageSize=wrong'):
        result=get_with_token(client,url+'?'+query,token=token)
        assert result.status_code==400,(query,result.content)
        assert result.json()['status']==0
    assert get_with_token(client,url,token=outsider_token).status_code==403
    assert get_with_token(client,url,token=no_permission).status_code==403
    wrong=f'/api/plugins/training-core/projects/{other.id}/datasets/{dataset.id}/versions'
    assert get_with_token(client,wrong,token=token).status_code==400
    missing=f'/api/plugins/training-core/projects/{project.id}/datasets/{uuid.uuid4()}/versions'
    assert get_with_token(client,missing,token=token).status_code==404
    assert Version.objects.filter(dataset_id=dataset.id).count()==225
    detail=get_with_token(client,f'/api/plugins/training-core/datasets/{dataset.id}',token=token)
    assert detail.status_code==200,detail.content
    assert detail.json()['data']['counts']['versions']==225
    assert len(detail.json()['data']['recent_versions'])==5
