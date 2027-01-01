"""Real HTTP read-model access boundaries and avoidable SDK round-trip regressions."""
from __future__ import annotations

from collections import Counter
from uuid import uuid4

import pytest
from django.test import Client

from src.apps.core.plugin_services.dispatcher import SystemServiceDispatcher
from src.apps.group.manager.models import NodeGroupMembership, Node_Group
from src.apps.node_manager.models import Node, Node_BaseInfo
from src.apps.plugin.core.data_repository import PluginDataRepository
from src.apps.permission_manager.models import ResourceGrant
from src.apps.core.authz.resource.cache import invalidate_resource_authz_cache

import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, get_with_token, grant_permissions


@pytest.mark.django_db(transaction=True)
def test_gpu_inventory_uses_one_visible_node_page_without_redundant_audited_details(monkeypatch):
    """The actual host ACL is preserved; count real system calls and declared data reads."""
    viewer, token = bootstrap_plain_user('inventory-cost-visible')
    outsider, outsider_token = bootstrap_plain_user('inventory-cost-hidden')
    for actor in (viewer, outsider):
        grant_permissions(actor, ('plugin.training-core.training.scheduler.read', 'node.view'))
    visible_group = Node_Group.objects.create(name='inventory-cost-visible')
    hidden_group = Node_Group.objects.create(name='inventory-cost-hidden')
    pool = F.get_model('GpuResourcePool').objects.create(slug='inventory-cost', name='Inventory Pool')
    visible_ids, hidden_ids = set(), set()
    for n in range(6):
        node = Node.objects.create(name=f'inventory-cost-{n}', token_hash=f'inventory-token-{n}',
                                   token_salt=f'inventory-salt-{n}')
        Node_BaseInfo.objects.create(node=node, online=True)
        is_visible = n < 4
        NodeGroupMembership.objects.create(
            node=node, group=visible_group if is_visible else hidden_group, primary=True,
        )
        (visible_ids if is_visible else hidden_ids).add(str(node.uuid))
        if is_visible:
            ResourceGrant.objects.create(
                principal_type='user', principal_id=viewer.id, scope_type='node',
                scope_id=str(node.uuid), effect='allow', permission_codes=['node.view'],
            )
        F.get_model('GpuDevice').objects.create(
            node_uuid=str(node.uuid), accelerator_id=f'inventory-gpu-{n}', state='online',
            vendor='NVIDIA', model='Tesla P4', total_memory_bytes=8 * 1024**3,
        )
        F.get_model('GpuResourcePoolNode').objects.create(pool=pool, node_uuid=str(node.uuid))

    # Use actual current ResourceGrant rows (legacy group-policy migration
    # requires role-seeding unrelated to this endpoint).
    invalidate_resource_authz_cache(immediate=True)
    from src.apps.group.manager.repositories.group_access_repository import GroupAccessRepository
    assert {str(node_id) for node_id in GroupAccessRepository.filter_visible_nodes(viewer).values_list('uuid', flat=True)} == visible_ids

    system_reads, data_reads = Counter(), Counter()
    original_system = SystemServiceDispatcher.dispatch
    original_data = PluginDataRepository.dispatch

    def system_dispatch(self, identity, grants, service, operation, request):
        if identity.caller_plugin_id == 'training-core' and service == 'nodes':
            system_reads[operation] += 1
        return original_system(self, identity, grants, service, operation, request)

    def data_dispatch(self, repository, operation, request):
        if self.plugin_id == 'training-core' and operation == 'list':
            data_reads[repository] += 1
        return original_data(self, repository, operation, request)

    monkeypatch.setattr(SystemServiceDispatcher, 'dispatch', system_dispatch)
    monkeypatch.setattr(PluginDataRepository, 'dispatch', data_dispatch)

    from src.apps.audit.models import Audit, AuditDelivery
    before = (Audit.objects.count(), AuditDelivery.objects.count())
    url = '/api/plugins/training-core/gpu-inventory'
    response = get_with_token(Client(), url, token=token)
    assert (Audit.objects.count(), AuditDelivery.objects.count()) == before
    assert response.status_code == 200, response.content
    result = response.json()['data']
    assert {node['node_id'] for node in result['nodes']} == visible_ids
    assert result['summary']['gpu_total'] == 4
    for node in result['nodes']:
        assert node['resource_pools'] == ['Inventory Pool']
        assert node['last_heartbeat'] is None
    assert all(hidden_id not in response.content.decode() for hidden_id in hidden_ids)
    print('GPU inventory authorized calls', dict(system_reads), dict(data_reads))
    # One ordinary ACL-scoped visible.list call, without operation audit.
    # Current detail.read cannot supply a heartbeat.
    assert system_reads == Counter({'visible.list': 1})
    assert data_reads['GpuDevice'] == 1
    assert data_reads['GpuAllocation'] == 1
    assert data_reads['GpuResourcePool'] == 1

    system_reads.clear(); data_reads.clear()
    denied_scope = get_with_token(Client(), url, token=outsider_token)
    assert denied_scope.status_code == 200, denied_scope.content
    empty = denied_scope.json()['data']
    assert empty['nodes'] == []
    assert empty['summary']['node_count'] == empty['summary']['gpu_total'] == 0
    assert system_reads == Counter({'visible.list': 1})
    assert not data_reads
    assert (Audit.objects.count(), AuditDelivery.objects.count()) == before

    system_reads.clear(); data_reads.clear()
    catalog = get_with_token(Client(), '/api/plugins/training-core/gpu-catalog', token=token)
    assert catalog.status_code == 200, catalog.content
    assert (Audit.objects.count(), AuditDelivery.objects.count()) == before


@pytest.mark.django_db(transaction=True)
def test_dataset_summary_file_aggregation_reads_only_selected_heads_and_keeps_acl(monkeypatch):
    """Avoid counting historical file indexes that are never used in the list response."""
    owner, token = bootstrap_plain_user('dataset-head-cost-owner')
    outsider, outsider_token = bootstrap_plain_user('dataset-head-cost-outsider')
    for actor in (owner, outsider):
        grant_permissions(actor, ('plugin.training-core.dataset.read',))
    project = F.make_project(owner_user_id=owner.id)
    Dataset, Version, Branch, File = (F.get_model(name) for name in (
        'Dataset', 'DatasetVersion', 'DatasetBranch', 'DatasetFile',
    ))
    dataset = Dataset.objects.create(id=uuid4(), project_id=project.id, name='many-history')
    versions = [
        Version(id=uuid4(), dataset_id=dataset.id, project_id=project.id, version=f'v{i:03}',
                content_hash=f'{i:064x}', total_size_bytes=1024, created_by_id=owner.id)
        for i in range(201)
    ]
    Version.objects.bulk_create(versions, batch_size=200)
    # Main head can be an older version; do not infer it from newest timestamps.
    head = versions[3]
    Branch.objects.create(id=uuid4(), dataset_id=dataset.id, name='main',
                          head_version_id=head.id.hex, created_by_id=owner.id)
    other = F.make_dataset_version(project_id=project.id, created_by_id=owner.id)
    File.objects.bulk_create([
        File(id=uuid4(), version_id=version.id, path=f'images/{n}.png', blob_hash='f'*64,
             size_bytes=3, mime_type='image/png')
        for version in versions for n in range(5 if version.id != head.id else 2)
    ] + [File(id=uuid4(), version_id=other.id, path='fallback.png', blob_hash='e'*64, size_bytes=3)],
        batch_size=500)

    batches = []
    original = PluginDataRepository.dispatch

    def capture(self, repository, operation, request):
        if self.plugin_id == 'training-core' and repository == 'DatasetFile' and operation == 'query_named' and request.name == 'version_file_counts':
            matches = [item for item in request.filters.children if item.field == 'version_id']
            assert len(matches) == 1 and matches[0].operator == 'in'
            batches.append(tuple(matches[0].value))
        return original(self, repository, operation, request)

    monkeypatch.setattr(PluginDataRepository, 'dispatch', capture)
    url = f'/api/plugins/training-core/projects/{project.id}/datasets'
    denied = get_with_token(Client(), url, token=outsider_token)
    assert denied.status_code in (403, 404), denied.content
    assert not batches
    response = get_with_token(Client(), url, token=token)
    assert response.status_code == 200, response.content
    rows = {item['id']: item for item in response.json()['data']['list']}
    assert rows[str(dataset.id)]['version_count'] == 201
    assert rows[str(dataset.id)]['latest_version_id'] == str(head.id)
    assert rows[str(dataset.id)]['latest_file_count'] == 2
    assert rows[str(other.dataset_id)]['latest_version_id'] == str(other.id)
    assert rows[str(other.dataset_id)]['latest_file_count'] == 1
    print('Dataset file aggregate batches', len(batches), 'version IDs', sum(map(len, batches)))
    assert len(batches) == 1
    assert set(batches[0]) == {str(head.id), str(other.id)}
