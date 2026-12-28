"""数据集 Schema 治理接口的权限门与字段契约校验。"""

import uuid
import pytest
from django.test import Client
import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, grant_permissions, get_with_token, post_json


def setup_schema_http(monkeypatch):
    """准备不同权限层级的用户、项目、两个数据集版本与对应请求地址。

    Returns:
        (Client, 治理读写令牌, 只读令牌, 无权限令牌, 目标 URL, 错误版本 URL) 六元组。
    """
    F.bind_declared_worker_plugin(monkeypatch)
    owner, token = bootstrap_plain_user('schema-http-owner')
    reader, reader_token = bootstrap_plain_user('schema-http-reader')
    denied, denied_token = bootstrap_plain_user('schema-http-denied')
    grant_permissions(owner, ('plugin.training-core.dataset.governance.read', 'plugin.training-core.dataset.governance.write'))
    grant_permissions(reader, ('plugin.training-core.dataset.governance.read',))
    project = F.make_project(owner_user_id=owner.id)
    F.add_member(project.id, reader.id, role='viewer')
    F.add_member(project.id, denied.id, role='viewer')
    version = F.make_dataset_version(project_id=project.id, created_by_id=owner.id, version='v1')
    other = F.make_dataset_version(project_id=project.id, created_by_id=owner.id, version='v1')
    url = f'/api/plugins/training-core/datasets/{version.dataset_id}/versions/{version.id}/schema'
    wrong = f'/api/plugins/training-core/datasets/{version.dataset_id}/versions/{other.id}/schema'
    return Client(), token, reader_token, denied_token, url, wrong


@pytest.mark.django_db(transaction=True)
def test_schema_http_scope_permissions_and_saved_contract(monkeypatch):
    """读写权限分层生效、重复写入幂等并落审计，跨版本 ID 一律 404。"""
    client, token, reader, denied, url, wrong = setup_schema_http(monkeypatch)
    assert get_with_token(client,url,token=token).json()['data'] is None
    payload = {'fields_json':[{'name':'image_path','type':'string','nullable':False}]}
    response = post_json(client,url+'/set',payload,token=token)
    assert response.status_code == 201, response.content
    assert response.json()['data']['fields_json'] == payload['fields_json']
    repeated = post_json(client,url+'/set',payload,token=token)
    assert repeated.status_code == 201, repeated.content
    assert repeated.json()['data']['id'] == response.json()['data']['id']
    from src.apps.audit.models import Audit
    assert Audit.objects.filter(user_id=response.json()['data']['created_by_id'], action__contains='training.dataset.schema.set').exists()
    for path, user_token, body, expected in (
        (url,reader,None,200), (url+'/set',reader,payload,403),
        (url,denied,None,403), (wrong,token,None,404), (wrong+'/set',token,payload,404),
        (wrong+'/infer',token,{},404),
    ):
        result = get_with_token(client,path,token=user_token) if body is None else post_json(client,path,body,token=user_token)
        assert result.status_code == expected, result.content
    assert F.get_model('DatasetSchema').objects.filter(dataset_version_id__in=[url.split('/')[-2],wrong.split('/')[-2]]).count() == 1


@pytest.mark.django_db(transaction=True)
def test_schema_http_rejects_bad_field_types_and_unknown_fields(monkeypatch):
    """字段名、类型、可空性与未知字段的非法取值全部 400 且不落库。"""
    client, token, _, _, url, _ = setup_schema_http(monkeypatch)
    for fields in (
        [{'name':3,'type':'string','nullable':False}],
        [{'name':'image','type':3,'nullable':False}],
        [{'name':'image','type':'string','nullable':'false'}],
        [{'name':'image','type':'string','nullable':False,'unexpected':True}],
        [{'name':'image','type':'string'},{'name':'image','type':'int'}],
    ):
        response=post_json(client,url+'/set',{'fields_json':fields},token=token)
        assert response.status_code == 400,(fields,response.status_code,response.content)
        assert response.json()['status'] == 0
    assert F.get_model('DatasetSchema').objects.filter(dataset_version_id=url.split('/')[-2]).count() == 0
