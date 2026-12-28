"""Project resource settings and user pool resets write their registered host audit records."""
from __future__ import annotations

import importlib

import pytest
from django.test import Client

from src.apps.audit.models import Audit
from src.apps.plugin.core.manager import plugin_manager
import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, bootstrap_super_admin, post_json


def _stub_available_resource_pools(monkeypatch):
    # Only scheduler discovery is stubbed; requests, authorization, persistence,
    # PluginService.write_audit and the host Audit repository below are real.
    plugin = plugin_manager.registry.get_plugin('training-core')
    package = type(plugin.sdk_service).__module__
    operations = importlib.import_module(f'{package}.services.project_operations')
    contract = importlib.import_module(f'{package}.services.scheduler_contract')
    options = (
        contract.ResourcePoolAssignmentOption('audit-p4', 'Tesla P4', True, 'cuda', 'nvidia'),
        contract.ResourcePoolAssignmentOption('audit-v100', 'Tesla V100', True, 'cuda', 'nvidia'),
    )
    monkeypatch.setattr(operations, 'list_resource_pool_assignment_options', lambda _actor: options)


@pytest.mark.django_db(transaction=True)
def test_resource_settings_http_audits_real_change_once_with_correct_module(monkeypatch):
    actor, token = bootstrap_super_admin('resource-pool-audit-admin')
    outsider, outsider_token = bootstrap_plain_user('resource-pool-audit-outsider')
    project = F.make_project(owner_user_id=actor.id, pool_total='100')
    _stub_available_resource_pools(monkeypatch)
    client = Client()
    path = f'/api/plugins/training-core/projects/{project.id}/resource-settings'
    audit = Audit.objects.filter(user_id=actor.id, content__contains=str(project.id),
        action__in=('training.project.resource_pool.update', 'training.project.pool.update'))
    body = {
        'resource_pool_slugs': ['audit-p4', 'audit-v100'],
        'expected_resource_pool_slugs': [],
        'pool_total_gpu_hours': '120',
        'expected_pool_total_gpu_hours': '100',
    }

    denied = post_json(client, path, body, token=outsider_token)
    assert denied.status_code == 403, denied.content
    assert not audit.exists()
    assert not Audit.objects.filter(user_id=outsider.id,
        action='training.project.resource_pool.update').exists()

    response = post_json(client, path, body, token=token)
    assert response.status_code == 200, response.content
    project.refresh_from_db()
    assert project.default_resource_pool_slug == 'audit-p4'
    assert [item['slug'] for item in project.default_resource_pools_json] == ['audit-p4', 'audit-v100']
    assert project.pool_total_gpu_hours == 120
    rows = {row.action: row for row in audit}
    assert audit.count() == 2
    assert set(rows) == {'training.project.resource_pool.update', 'training.project.pool.update'}
    assert {row.module for row in rows.values()} == {'插件:training-core/TrainingProjects'}
    assert 'previous_slugs=[]' in rows['training.project.resource_pool.update'].content
    assert "slugs=['audit-p4', 'audit-v100']" in rows['training.project.resource_pool.update'].content
    assert 'previous_total=100' in rows['training.project.pool.update'].content
    assert 'total=120' in rows['training.project.pool.update'].content

    replay = post_json(client, path, body, token=token)
    assert replay.status_code == 200, replay.content
    assert audit.count() == 2


@pytest.mark.django_db(transaction=True)
def test_user_pool_cycle_reset_http_keeps_training_pools_audit_module():
    actor, token = bootstrap_super_admin('user-pool-audit-admin')
    target, _ = bootstrap_plain_user('user-pool-audit-target')
    pool = F.make_user_pool(user_id=target.id, total='40', used='5', reserved='2')
    response = post_json(Client(), f'/api/plugins/training-core/pools/users/{target.id}/reset',
                         {}, token=token)
    assert response.status_code == 200, response.content
    pool.refresh_from_db()
    assert pool.used_this_cycle == 0
    assert pool.reserved_this_cycle == 2
    rows = Audit.objects.filter(user_id=actor.id, action='training.user_pool.cycle_reset')
    assert rows.count() == 1
    row = rows.get()
    assert row.module == '插件:training-core/TrainingPools'
    assert f'用户 {target.id}' in row.content
