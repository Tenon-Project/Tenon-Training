"""数据集浏览路由的项目-数据集-版本三级绑定校验。"""

import uuid
import pytest
from django.test import Client
import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, get_with_token, grant_permissions


@pytest.mark.django_db(transaction=True)
def test_dataset_viewer_routes_bind_project_dataset_and_version(monkeypatch):
    """三级 ID 任一不匹配即拒绝，权限门与查询参数校验同时生效。"""
    F.bind_declared_worker_plugin(monkeypatch)
    owner, token=bootstrap_plain_user('dataset-viewer-owner')
    outsider, outsider_token=bootstrap_plain_user('dataset-viewer-outsider')
    _, no_permission_token=bootstrap_plain_user('dataset-viewer-no-permission')
    grant_permissions(owner, ('plugin.training-core.dataset.read',))
    grant_permissions(outsider, ('plugin.training-core.dataset.read',))
    project=F.make_project(owner_user_id=owner.id)
    other=F.make_project(owner_user_id=owner.id)
    Dataset=F.get_model('Dataset')
    Version=F.get_model('DatasetVersion')
    File=F.get_model('DatasetFile')
    dataset=Dataset.objects.create(id=uuid.uuid4(),project_id=project.id,name='viewer-own')
    wrong=Dataset.objects.create(id=uuid.uuid4(),project_id=project.id,name='viewer-wrong')
    version=Version.objects.create(id=uuid.uuid4(),project_id=project.id,dataset_id=dataset.id,version='v1',content_hash='a'*64,created_by_id=owner.id)
    File.objects.create(id=uuid.uuid4(),version_id=version.id,path='labels.txt',size_bytes=10,blob_hash='',mime_type='text/plain')
    base=f'/api/plugins/training-core/projects/{project.id}/datasets/{dataset.id}/versions/{version.id}'
    tree=get_with_token(Client(),f'{base}/tree?recursive=true',token=token)
    assert tree.status_code==200,tree.content
    assert tree.json()['data']['list'][0]['path']=='labels.txt'
    metadata=get_with_token(Client(),f'{base}/files/labels.txt',token=token)
    assert metadata.status_code==404,metadata.content
    assert metadata.json()['data']['mode']=='unavailable'
    assert get_with_token(Client(),f'{base}/files/labels.txt?unknown=1',token=token).status_code==400
    assert get_with_token(Client(),f'{base}/tree',token=no_permission_token).status_code==403
    assert get_with_token(Client(),f'{base}/tree',token=outsider_token).status_code==403
    missing=f'/api/plugins/training-core/projects/{project.id}/datasets/{dataset.id}/versions/{uuid.uuid4()}/tree'
    assert get_with_token(Client(),missing,token=token).status_code==404
    for project_id,dataset_id in ((project.id,wrong.id),(other.id,dataset.id)):
        route=f'/api/plugins/training-core/projects/{project_id}/datasets/{dataset_id}/versions/{version.id}'
        for suffix in ('tree','files/labels.txt'):
            response=get_with_token(Client(),f'{route}/{suffix}',token=token)
            assert response.status_code==400,response.content
            assert response.json()['code']=='training.validation_error'
    for query in ('unknown=1','recursive=maybe','recursive=true&recursive=false','prefix=a&prefix=b'):
        response=get_with_token(Client(),f'{base}/tree?{query}',token=token)
        assert response.status_code==400,(query,response.content)
