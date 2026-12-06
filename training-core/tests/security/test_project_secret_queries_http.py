from __future__ import annotations

import json
import re
import pytest
from django.test import Client
import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, bootstrap_super_admin, grant_permissions, get_with_token

pytestmark = [pytest.mark.security, pytest.mark.django_db(transaction=True)]


@pytest.fixture(autouse=True)
def declared_plugin(monkeypatch):
    F.bind_declared_worker_plugin(monkeypatch)


def test_secret_list_typed_query_rejects_unknown_repeated_invalid_values():
    owner, token = bootstrap_super_admin('secret-query-owner')
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    base = f'/api/plugins/training-core/projects/{project.id}/secrets'
    client = Client()
    for query in ['', '?include_revoked=1', '?include_revoked=true', '?include_revoked=yes', '?include_revoked=0', '?include_revoked=false', '?include_revoked=no']:
        response = get_with_token(client, base + query, token=token)
        assert response.status_code == 200 and response.json()['data']['list'] == [], response.content
    for query in ['?unknown=x', '?include_revoked=maybe', '?include_revoked=', '?include_revoked=true&include_revoked=false']:
        response = get_with_token(client, base + query, token=token)
        assert response.status_code == 400 and response.json()['status'] == 0, response.content
    assert F.get_model('TrainingProjectSecret').objects.filter(project_id=project.id).count() == 0


def test_secret_list_scope_is_checked_for_admin_member_foreign_and_denied():
    owner, root = bootstrap_super_admin('secret-query-scope-owner')
    member, reader = bootstrap_plain_user('secret-query-scope-reader')
    outsider, foreign = bootstrap_plain_user('secret-query-scope-foreign')
    _, denied = bootstrap_plain_user('secret-query-scope-denied')
    for user in (member, outsider):
        grant_permissions(user, ('plugin.training-core.secret.read',))
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    F.get_model('ProjectMember').objects.create(project_id=project.id, user_id=member.id, role='viewer')
    base = f'/api/plugins/training-core/projects/{project.id}/secrets'
    client = Client()
    for token in (root, reader):
        response = get_with_token(client, base, token=token)
        assert response.status_code == 200 and response.json()['data']['list'] == []
    for token in (foreign, denied):
        response = get_with_token(client, base, token=token)
        assert response.status_code == 403 and response.json()['status'] == 0


def test_secret_create_claim_token_and_idempotency_do_not_expose_value():
    owner, token = bootstrap_super_admin('secret-real-claim-owner')
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    client = Client(); base = f'/api/plugins/training-core/projects/{project.id}/secrets'
    payload = {'name': 'ARTIFACT_TOKEN', 'value': 'non-production-secret-test-value', 'description': 'Artifact credential'}
    def post(suffix, body):
        return client.post(base + suffix, data=json.dumps(body), content_type='application/json', HTTP_AUTHORIZATION='Bearer ' + token)
    created = post('/create', payload)
    assert created.status_code == 201, created.content
    record = created.json()['data']; assert 'value' not in record and 'host_claim_token' not in record
    assert payload['value'] not in created.content.decode()
    stored = F.get_model('TrainingProjectSecret').objects.get(id=record['id'])
    assert re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', stored.host_claim_token)
    repeated = post('/create', payload)
    assert repeated.status_code == 201 and repeated.json()['data']['id'] == record['id']
    assert F.get_model('TrainingProjectSecret').objects.filter(project_id=project.id).count() == 1
    rotated = post('/' + record['id'] + '/rotate', {'value': 'another-non-production-test-value'})
    assert rotated.status_code == 200, rotated.content
    assert '/rotation-' in rotated.json()['data']['host_secret_ref']
    assert 'another-non-production-test-value' not in rotated.content.decode()
    deleted = post('/' + record['id'] + '/delete', {})
    assert deleted.status_code == 200 and deleted.json()['data']['deleted'] is True
    assert post('/' + record['id'] + '/delete', {}).json()['data']['deleted'] is False
    assert get_with_token(client, base, token=token).json()['data']['list'] == []


def test_secret_invalid_utf8_and_byte_limit_fail_before_claim():
    owner, token = bootstrap_super_admin('secret-invalid-byte-owner')
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    client = Client(); base = f'/api/plugins/training-core/projects/{project.id}/secrets/create'
    for value in ['中' * 22000, '\ud800']:
        response = client.post(base, data=json.dumps({'name': 'TOKEN', 'value': value}), content_type='application/json', HTTP_AUTHORIZATION='Bearer ' + token)
        assert response.status_code == 400 and response.json()['status'] == 0, response.content
    assert F.get_model('TrainingProjectSecret').objects.filter(project_id=project.id).count() == 0
