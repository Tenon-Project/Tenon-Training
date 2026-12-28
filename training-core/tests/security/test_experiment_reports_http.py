"""实验报告 HTTP 接口的校验、幂等、项目隔离与目录投影校验。"""

import uuid
import json

import pytest
from django.test import Client
from src.apps.audit.models import Audit

import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, bootstrap_super_admin, get_with_token, grant_permissions


def post_report(client, path, payload, *, token, headers=None):
    """携带 Bearer 令牌与幂等键发送报告相关 POST 请求。

    Args:
        client: Django 测试客户端。
        path: 请求路径。
        payload: JSON 请求体。
        token: 访问令牌。
        headers: 可选请求头，取其中的 Idempotency-Key。

    Returns:
        HTTP 响应对象。
    """
    return client.post(
        path, data=json.dumps(payload), content_type='application/json',
        HTTP_AUTHORIZATION=f'Bearer {token}',
        HTTP_IDEMPOTENCY_KEY=(headers or {}).get('Idempotency-Key', ''),
    )


@pytest.mark.django_db(transaction=True)
def test_report_http_validation_idempotency_and_project_isolation():
    """报告生成校验严格、幂等键命中同一条目，读写权限与项目边界逐级隔离。"""
    owner, owner_token = bootstrap_plain_user('report-http-owner')
    reader, reader_token = bootstrap_plain_user('report-http-reader')
    outsider, outsider_token = bootstrap_plain_user('report-http-outsider')
    denied, denied_token = bootstrap_plain_user('report-http-denied')
    admin, admin_token = bootstrap_super_admin('report-http-admin')
    for user in (owner, outsider):
        grant_permissions(user, ('plugin.training-core.report.read', 'plugin.training-core.report.write'))
    grant_permissions(reader, ('plugin.training-core.report.read',))
    project = F.make_project(owner_user_id=owner.id)
    other = F.make_project(owner_user_id=outsider.id)
    F.add_member(project.id, reader.id, 'viewer')
    F.add_member(project.id, denied.id, 'viewer')
    base = f'/api/plugins/training-core/projects/{project.id}/reports'
    model = F.get_model('ExperimentReport')
    audit_before = Audit.objects.filter(action='training.report.generated').count()

    for body in (
        {}, {'title': ''}, {'title': 7}, {'title': 'x' * 201},
        {'title': 'Report', 'run_ids': 'bad'}, {'title': 'Report', 'job_ids': {}},
        {'title': 'Report', 'experiment_id': 'not-a-uuid'},
        {'title': 'Report', 'metric_names': [False]},
        {'title': 'Report', 'param_keys': 4}, {'title': 'Report', 'format': 'pdf'},
        {'title': 'Report', 'max_points': False}, {'title': 'Report', 'max_points': 1.5},
        {'title': 'Report', 'max_points': 0}, {'title': 'Report', 'max_points': 201},
        {'title': 'Report', 'object_key': {}}, {'title': 'Report', 'unexpected': True},
    ):
        response = post_report(Client(), f'{base}/generate', body, token=owner_token, headers={'Idempotency-Key': 'invalid-report'})
        assert response.status_code == 400, (body, response.content)
        assert response.json()['status'] == 0
        assert response.json()['code'] in {'training.validation_error', 'training.unknown_fields'}
    assert model.objects.filter(project_id=project.id).count() == 0
    assert Audit.objects.filter(action='training.report.generated').count() == audit_before

    for query in ('unknown=1', 'limit=1&limit=2', 'limit=no', 'limit=0', 'limit=201', 'experiment_id=invalid', 'page=0', 'page=501', 'page=1&page=2', 'view=bad'):
        response = get_with_token(Client(), f'{base}?{query}', token=owner_token)
        assert response.status_code == 400, (query, response.content)
        assert response.json()['status'] == 0

    created = post_report(Client(), f'{base}/generate', {'title': 'Read-only snapshot'}, token=owner_token, headers={'Idempotency-Key': 'report-once'})
    assert created.status_code == 201, created.content
    record = created.json()['data']
    assert record['snapshot']['markdown'].startswith('# Read-only snapshot')
    assert record['created_by_user_id'] == owner.id
    replay = post_report(Client(), f'{base}/generate', {'title': 'Read-only snapshot'}, token=owner_token, headers={'Idempotency-Key': 'report-once'})
    assert replay.status_code == 201, replay.content
    assert replay.json()['data']['id'] == record['id']
    assert model.objects.filter(project_id=project.id).count() == 1
    catalog = get_with_token(Client(), f'{base}?view=catalog&limit=200&page=1', token=reader_token)
    assert catalog.status_code == 200, catalog.content
    assert catalog.json()['data']['total'] == 1
    assert 'snapshot' not in catalog.json()['data']['list'][0]
    assert 'object_key' not in catalog.json()['data']['list'][0]
    missing_project = uuid.uuid4()
    missing = post_report(Client(), f'/api/plugins/training-core/projects/{missing_project}/reports/generate', {'title': 'Orphan'}, token=admin_token, headers={'Idempotency-Key': 'missing-project'})
    assert missing.status_code == 404, missing.content
    assert not model.objects.filter(project_id=missing_project).exists()
    assert Audit.objects.filter(action='training.report.generated', user_id=owner.id, content__contains=record['id']).count() == 1
    conflict = post_report(Client(), f'{base}/generate', {'title': 'Changed'}, token=owner_token, headers={'Idempotency-Key': 'report-once'})
    assert conflict.status_code == 400, conflict.content

    for token in (owner_token, reader_token, admin_token):
        listed = get_with_token(Client(), f'{base}?limit=1', token=token)
        assert listed.status_code == 200, listed.content
        detail = get_with_token(Client(), f'{base}/{record["id"]}', token=token)
        assert detail.status_code == 200, detail.content
    for token in (outsider_token, denied_token):
        assert get_with_token(Client(), base, token=token).status_code == 403
        assert get_with_token(Client(), f'{base}/{record["id"]}', token=token).status_code == 403
    assert get_with_token(Client(), f'{base}/{uuid.uuid4()}', token=owner_token).status_code == 404
    assert get_with_token(Client(), f'/api/plugins/training-core/projects/{other.id}/reports/{record["id"]}', token=outsider_token).status_code == 404
    assert post_report(Client(), f'{base}/{record["id"]}/delete', {}, token=reader_token).status_code == 403
    assert post_report(Client(), f'{base}/generate', {'title': 'Forbidden'}, token=reader_token, headers={'Idempotency-Key': 'reader-write'}).status_code == 403
    assert model.objects.filter(project_id=project.id).count() == 1
    deleted = post_report(Client(), f'{base}/{record["id"]}/delete', {}, token=owner_token)
    assert deleted.status_code == 200, deleted.content
    assert not model.objects.filter(project_id=project.id).exists()
    assert Audit.objects.filter(action='training.report.deleted', user_id=owner.id, content__contains=record['id']).count() == 1


@pytest.mark.django_db(transaction=True)
def test_report_catalog_pages_use_metadata_projection_and_keep_project_scope():
    """目录视图分页只返回元数据投影，不泄漏快照正文与对象键，并保持项目隔离。"""
    owner, token = bootstrap_plain_user('report-catalog-owner')
    outsider, outsider_token = bootstrap_plain_user('report-catalog-outsider')
    grant_permissions(owner, ('plugin.training-core.report.read',))
    grant_permissions(outsider, ('plugin.training-core.report.read',))
    project = F.make_project(owner_user_id=owner.id)
    model = F.get_model('ExperimentReport')
    model.objects.bulk_create([
        model(id=uuid.uuid4(), project_id=project.id, title=f'Report {index:03}', format='markdown',
              snapshot_json={'markdown': 'NOT-CATALOG-' + 'x' * 8192}, object_key='private/object',
              size_bytes=8192, created_by_user_id=owner.id)
        for index in range(201)
    ])
    base = f'/api/plugins/training-core/projects/{project.id}/reports?view=catalog&limit=200'
    first = get_with_token(Client(), f'{base}&page=1', token=token)
    second = get_with_token(Client(), f'{base}&page=2', token=token)
    assert first.status_code == second.status_code == 200, (first.content, second.content)
    assert first.json()['data']['total'] == second.json()['data']['total'] == 201
    assert len(first.json()['data']['list']) == 200
    assert len(second.json()['data']['list']) == 1
    ids = [record['id'] for record in first.json()['data']['list'] + second.json()['data']['list']]
    assert len(set(ids)) == 201
    assert b'NOT-CATALOG' not in first.content and b'private/object' not in first.content
    assert get_with_token(Client(), base, token=outsider_token).status_code == 403
