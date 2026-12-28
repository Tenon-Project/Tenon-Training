"""项目 Webhook 订阅的 HTTP 幂等、审计 Outbox 回滚与权限边界。"""
from __future__ import annotations

import json
import pytest
from src.apps.plugin.core.data_repository import PluginDataRepository
from django.test import Client
import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, bootstrap_super_admin, grant_permissions, get_with_token
from backend.services.webhook_audit_event import ProjectWebhookAuditEvent
from src.plugin_sdk.errors import PluginConflictError

pytestmark = [pytest.mark.security, pytest.mark.django_db(transaction=True)]


@pytest.fixture(autouse=True)
def declared_plugin(monkeypatch):
    """绑定已声明的 worker 插件。"""
    F.bind_declared_worker_plugin(monkeypatch)


def post(client, path, token, body, key='uiux-webhook-operation'):
    """以 Bearer token 与幂等键发起 JSON POST。"""
    return client.post(path, data=json.dumps(body), content_type='application/json', HTTP_AUTHORIZATION='Bearer ' + token, HTTP_IDEMPOTENCY_KEY=key)


def test_webhook_create_idempotency_conflict_and_project_namespace():
    """验证创建 Webhook 的幂等重放返回同一资源、变更意图冲突 409、命名空间按项目隔离。"""
    owner, token = bootstrap_super_admin('webhook-idempotency-owner')
    first = F.make_project(owner_user_id=owner.id, pool_total='100')
    second = F.make_project(owner_user_id=owner.id, pool_total='100')
    client = Client()
    body = {'name': 'Readonly delivery fixture', 'url': 'https://8.8.8.8/uiux-webhook', 'events': ['job.failed'], 'enabled': False}
    base = f'/api/plugins/training-core/projects/{first.id}/notifications/webhooks'
    created = post(client, base + '/create', token, body)
    assert created.status_code == 201, created.content
    repeated = post(client, base + '/create', token, body)
    assert repeated.status_code == 201 and repeated.json()['data']['id'] == created.json()['data']['id']
    conflict = post(client, base + '/create', token, {**body, 'name': 'Changed intent'})
    assert conflict.status_code == 409 and conflict.json()['status'] == 0
    assert F.get_model('TrainingWebhookSubscription').objects.filter(project_id=first.id).count() == 1
    other = post(client, f'/api/plugins/training-core/projects/{second.id}/notifications/webhooks/create', token, body)
    assert other.status_code == 201 and other.json()['data']['id'] != created.json()['data']['id']
    assert get_with_token(client, base, token=token).json()['data']['list'][0]['enabled'] is False
    audits = F.get_model('JobOutboxEvent').objects.filter(
        project_id=first.id, event_type='training.webhook.created',
    )
    assert audits.count() == 1
    audit_payload = audits.get().payload_json
    assert audit_payload['webhook_id'] == created.json()['data']['id']
    assert audit_payload['actor_user_id'] == owner.id
    assert audit_payload['changed_fields'] == ['name', 'url', 'events', 'enabled']
    assert body['url'] not in json.dumps(audit_payload)


def test_webhook_mutations_emit_retryable_audit_and_ignore_noop_and_missing_delete():
    """验证 Webhook 变更产生可重试审计事件，空操作不重复发事件，重复删除返回未删除。"""
    owner, token = bootstrap_super_admin('webhook-mutation-audit-owner')
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    client = Client()
    base = f'/api/plugins/training-core/projects/{project.id}/notifications/webhooks'
    created = post(client, base + '/create', token, {
        'name': 'Audit fixture', 'url': 'https://8.8.8.8/audit', 'events': ['job.failed'], 'enabled': False,
    }).json()['data']

    updated = post(client, base + '/' + created['id'] + '/update', token, {'enabled': True})
    assert updated.status_code == 200 and updated.json()['data']['enabled'] is True
    assert post(client, base + '/' + created['id'] + '/update', token, {'enabled': True}).status_code == 200
    events = F.get_model('JobOutboxEvent').objects.filter(project_id=project.id)
    assert events.filter(event_type='training.webhook.updated').count() == 1
    update_payload = events.get(event_type='training.webhook.updated').payload_json
    assert update_payload['changed_fields'] == ['enabled'] and update_payload['enabled'] is True
    assert post(client, base + '/' + created['id'] + '/delete', token, {}).status_code == 200
    assert post(client, base + '/' + created['id'] + '/delete', token, {}).json()['data']['deleted'] is False
    assert events.filter(event_type='training.webhook.deleted').count() == 1
    assert set(events.values_list('event_type', flat=True)) == {
        'training.webhook.created', 'training.webhook.updated', 'training.webhook.deleted',
    }


def test_webhook_update_and_audit_outbox_rollback_together():
    """验证更新与审计 Outbox 写入同事务：审计键冲突时更新整体回滚。"""
    owner, token = bootstrap_super_admin('webhook-audit-rollback-owner')
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    client = Client()
    base = f'/api/plugins/training-core/projects/{project.id}/notifications/webhooks'
    created = post(client, base + '/create', token, {
        'name': 'Rollback fixture', 'url': 'https://8.8.8.8/rollback', 'enabled': False,
    }).json()['data']
    row = F.get_model('TrainingWebhookSubscription').objects.get(id=created['id'])
    audit_key = ProjectWebhookAuditEvent.from_change(
        owner.id, 'updated', str(project.id), created['id'], row.version + 1, ('enabled',), True,
    ).idempotency_key
    F.get_model('JobOutboxEvent').objects.create(
        aggregate_id=created['id'], project_id=project.id,
        event_type='training.webhook.updated', payload_json={}, idempotency_key=audit_key,
    )

    response = post(client, base + '/' + created['id'] + '/update', token, {'enabled': True})
    assert response.status_code == 409 and response.json()['status'] == 0
    row = F.get_model('TrainingWebhookSubscription').objects.get(id=created['id'])
    assert row.enabled is False
    assert F.get_model('JobOutboxEvent').objects.filter(
        project_id=project.id, event_type='training.webhook.updated',
    ).count() == 1


def test_webhook_create_rolls_back_if_audit_outbox_write_conflicts(monkeypatch):
    """验证审计 Outbox 写入冲突时 Webhook 创建整体回滚，不留订阅行。"""
    owner, token = bootstrap_super_admin('webhook-create-audit-rollback-owner')
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    original_create = PluginDataRepository._create

    def reject_audit_outbox(repository, grant, request):
        """注入审计 Outbox 写入冲突，模拟审计与订阅写入的幂等键撞车。"""
        if grant.name == 'JobOutboxEvent' and request.payload.values.get('event_type') == 'training.webhook.created':
            raise PluginConflictError('injected audit outbox conflict')
        return original_create(repository, grant, request)

    monkeypatch.setattr(PluginDataRepository, '_create', reject_audit_outbox)
    client = Client(); base = f'/api/plugins/training-core/projects/{project.id}/notifications/webhooks'
    response = post(client, base + '/create', token, {
        'name': 'Rolled back fixture', 'url': 'https://8.8.8.8/rollback', 'enabled': False,
    })
    assert response.status_code == 409 and response.json()['status'] == 0
    assert F.get_model('TrainingWebhookSubscription').objects.filter(
        project_id=project.id, name='Rolled back fixture',
    ).count() == 0
    assert F.get_model('JobOutboxEvent').objects.filter(
        project_id=project.id, event_type='training.webhook.created',
    ).count() == 0


def test_webhook_delete_rolls_back_if_audit_outbox_write_conflicts(monkeypatch):
    """验证审计 Outbox 写入冲突时 Webhook 删除回滚，订阅行保留。"""
    owner, token = bootstrap_super_admin('webhook-delete-audit-rollback-owner')
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    client = Client(); base = f'/api/plugins/training-core/projects/{project.id}/notifications/webhooks'
    created = post(client, base + '/create', token, {
        'name': 'Retained fixture', 'url': 'https://8.8.8.8/retained', 'enabled': False,
    }).json()['data']
    row = F.get_model('TrainingWebhookSubscription').objects.get(id=created['id'])
    audit_key = ProjectWebhookAuditEvent.from_change(
        owner.id, 'deleted', str(project.id), created['id'], row.version, ('deleted',), False,
    ).idempotency_key
    F.get_model('JobOutboxEvent').objects.create(
        aggregate_id=created['id'], project_id=project.id,
        event_type='training.webhook.deleted', payload_json={}, idempotency_key=audit_key,
    )
    response = post(client, base + '/' + created['id'] + '/delete', token, {})
    assert response.status_code == 409 and response.json()['status'] == 0
    assert F.get_model('TrainingWebhookSubscription').objects.filter(id=created['id']).exists()
    assert F.get_model('JobOutboxEvent').objects.filter(
        project_id=project.id, event_type='training.webhook.deleted',
    ).count() == 1


def test_webhook_invalid_keys_unknown_fields_and_unsafe_url_do_not_write():
    """验证非法幂等键、未知字段、非法枚举与内网 URL 均被拒绝且不落库。"""
    owner, token = bootstrap_super_admin('webhook-invalid-owner')
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    client = Client(); base = f'/api/plugins/training-core/projects/{project.id}/notifications/webhooks/create'
    body = {'name': 'Fixture', 'url': 'https://8.8.8.8/uiux', 'enabled': False}
    for key in ['', 'a' * 65, 'bad/key', '空格']:
        response = post(client, base, token, body, key=key)
        assert response.status_code == 400 and response.json()['status'] == 0, response.content
    for invalid in [{**body, 'unexpected': True}, {**body, 'enabled': 'yes'}, {**body, 'events': ['unknown']}, {**body, 'url': 'https://127.0.0.1/uiux'}]:
        response = post(client, base, token, invalid)
        assert response.status_code == 400 and response.json()['status'] == 0, response.content
    assert F.get_model('TrainingWebhookSubscription').objects.filter(project_id=project.id).count() == 0


def test_webhook_member_and_foreign_admin_cannot_create_or_delete():
    """验证普通成员与无权限外部用户不能创建或删除 Webhook，仅属主可操作。"""
    owner, root = bootstrap_super_admin('webhook-scope-owner')
    member, member_token = bootstrap_plain_user('webhook-scope-member')
    outsider, foreign = bootstrap_plain_user('webhook-scope-foreign')
    _, denied = bootstrap_plain_user('webhook-scope-denied')
    grant_permissions(member, ('plugin.training-core.project.read',))
    grant_permissions(outsider, ('plugin.training-core.project.read', 'plugin.training-core.project.admin'))
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    F.get_model('ProjectMember').objects.create(project_id=project.id, user_id=member.id, role='viewer')
    client = Client(); base = f'/api/plugins/training-core/projects/{project.id}/notifications/webhooks'
    body = {'name': 'Fixture', 'url': 'https://8.8.8.8/uiux', 'enabled': False}
    for token in (member_token, foreign, denied):
        assert get_with_token(client, base, token=token).status_code == 403
        assert post(client, base + '/create', token, body).status_code == 403
    created = post(client, base + '/create', root, body).json()['data']['id']
    for token in (member_token, foreign, denied):
        assert post(client, base + '/' + created + '/delete', token, {}).status_code == 403
    assert F.get_model('TrainingWebhookSubscription').objects.filter(project_id=project.id).count() == 1
