"""Real HTTP pipeline tests for the training-core scheduler API routes.

原 training-scheduler 的动态路由测试（2026-12 并入 training-core）。路由权限
沿用宿主规范化后的 ``plugin.training-core.training.scheduler.*`` 权限码。
"""
from __future__ import annotations

import json
import secrets
import uuid
from importlib import import_module
from types import ModuleType, SimpleNamespace

import pytest
from django.core.cache import cache
from django.test import Client
from src.plugin_sdk.system.nodes import NodeSummary

from src.apps.permission_manager.models import (
    GroupPermissionNode,
    PermissionCode,
    PermissionGroup,
    UserGroupMembership,
)
from src.apps.plugin.models import Plugin as PluginModel
from src.apps.plugin.core.manager import plugin_manager
from src.apps.user_manager.models import User
from src.apps.auth.service import invalidate as invalidate_user_permissions
from src.util.jwtUtils import generate_access_token

# 本文件全部用例都读写数据库；显式声明与同目录其它测试一致，避免只靠
# conftest 的 autouse 动态取 transactional_db 而在跨插件顺序执行时触发
# SQLite "database table is locked"。
pytestmark = pytest.mark.django_db(transaction=True)


def _model(name: str):
    from src.apps.plugin.core.database import PluginModelRegistry

    model = PluginModelRegistry.get('training-core', name)
    if model is None:
        raise LookupError(f'training_core model not registered: {name}')
    return model


def _runtime_plugin_apis() -> ModuleType:
    """返回实际承接 HTTP 路由的宿主调度器服务模块实例。"""
    adapter = plugin_manager.registry.get_plugin('training-core')
    assert adapter is not None
    return import_module(
        f'{type(adapter.sdk_service).__module__}.scheduler.services.plugin_apis_v3'
    )


def _user(username: str) -> User:
    user, _ = User.objects.get_or_create(
        userName=username,
        defaults={'password': 'x', 'passwordSalt': secrets.token_hex(16)},
    )
    return user


def _token_with_permissions(username: str, permissions: tuple[str, ...]) -> str:
    role, _ = PermissionGroup.objects.get_or_create(
        key=f'test-role-{username}',
        defaults={'name': f'test-role-{username}', 'builtin': False, 'disable': False},
    )
    if role.disable:
        role.disable = False
        role.save(update_fields=['disable'])
    for code in permissions:
        PermissionCode.objects.get_or_create(
            code=code,
            defaults={'module_id': 'training-core', 'risk_level': 'medium'},
        )
        GroupPermissionNode.objects.get_or_create(group=role, node=code)
    user = _user(username)
    UserGroupMembership.objects.get_or_create(user=user, group=role)
    invalidate_user_permissions(user.id)
    cache.delete(f'user_permissions:{user.id}')
    return generate_access_token(user.id, user.userName)


def _seed_enabled_plugin() -> None:
    """Seed the training-core plugin row and ensure its runtime is loaded.

    调度器路由由 core 的 scheduler facade 承接（2026-12 并入），这里只需保证
    core 插件行可用且宿主运行时已加载。
    """
    from src.apps.plugin.core.definitions import (
        invalidate_manifest_sync_cache,
        is_registered_audit_action,
        sync_manifest_definitions,
    )
    from src.apps.plugin.core.manager import _json_safe_manifest
    from src.apps.plugin.permissions import get_manifest_approval_ids
    from training_core_manifest_utils import effective_manifest

    manifest = effective_manifest()
    PluginModel.objects.update_or_create(
        name='training-core',
        defaults={
            'version': manifest.get('version', '0.1.0'),
            'status': 'enabled',
            # @model/@event 等 Hook 声明的 handler 是函数对象；行内 JSON 列
            # 必须落宿主同款 JSON 安全投影，否则 save 直接 TypeError。
            'manifest': _json_safe_manifest(manifest),
            'approved_permissions': get_manifest_approval_ids(manifest),
            'sandbox_disabled': False,
            'sandbox_confirmed': False,
        },
    )
    if not is_registered_audit_action(
        'training-core', 'core.outbox.replayed', 'TrainingCore',
    ):
        invalidate_manifest_sync_cache('training-core')
        sync_manifest_definitions('training-core', manifest)
    if (
        plugin_manager.registry.get_plugin('training-core') is None
        or plugin_manager._loader.get_loaded_plugin('training-core') is None
    ):
        plugin_manager.load_plugin('training-core')
    if plugin_manager.registry.get_plugin('training-core') is None:
        raise RuntimeError('training-core runtime failed to load for HTTP tests')


@pytest.fixture(autouse=True)
def _http_api_setup(transactional_db):
    _seed_enabled_plugin()
    for name in ('GpuAllocation', 'GpuResourcePoolDevice', 'GpuResourcePoolNode', 'GpuResourcePool', 'QueueEntry', 'GpuDevice'):
        _model(name).objects.all().delete()


def _post(client: Client, path: str, payload: dict, token: str):
    return client.post(
        path,
        data=json.dumps(payload),
        content_type='application/json',
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )


def _get(client: Client, path: str, token: str):
    return client.get(path, HTTP_AUTHORIZATION=f'Bearer {token}')


def _create_with_sqlite_lock_retry(create):
    """在 SQLite 共享缓存测试库上重试表级锁冲突的写入。

    transaction=True 用例与其他测试共享同一进程内 SQLite 共享缓存连接，
    偶发的跨连接表锁会抛出 "database table is locked"；这里只针对该错误
    做有限重试，不吞其它数据库异常。
    """
    import time as _time
    from django.db.utils import OperationalError

    last_error: BaseException | None = None
    for attempt in range(5):
        try:
            return create()
        except OperationalError as exc:
            if 'locked' not in str(exc).lower():
                raise
            last_error = exc
            _time.sleep(0.05 * (attempt + 1))
    raise last_error if last_error is not None else RuntimeError('unreachable')


@pytest.mark.security
def test_project_capacity_and_pinned_submission_respect_node_and_project_visibility():
    from hashlib import sha256
    from src.apps.group.manager.models import GroupAccessPolicy, NodeGroupMembership, Node_Group
    from src.apps.node_manager.models import Node, Node_BaseInfo, NodeInventorySnapshot
    from src.apps.plugin.core.database import PluginModelRegistry

    required = ('plugin.training-core.training.scheduler.capacity.read', 'plugin.training-core.job.submit',
                'plugin.training-core.job.read', 'node.view')
    member_token = _token_with_permissions('placement-member', required)
    outsider_token = _token_with_permissions('placement-outsider', required)
    denied_token = _token_with_permissions('placement-denied', ())
    admin = _user('placement-admin')
    super_admin, _ = PermissionGroup.objects.get_or_create(
        key='super_admin', defaults={'name': 'super_admin', 'builtin': True, 'disable': False},
    )
    UserGroupMembership.objects.get_or_create(user=admin, group=super_admin)
    invalidate_user_permissions(admin.id)
    admin_token = generate_access_token(admin.id, admin.userName)
    member = _user('placement-member')
    group = Node_Group.objects.create(name='placement-node-group')
    nodes = []
    for name in ('placement-visible', 'placement-hidden'):
        node = _create_with_sqlite_lock_retry(
            lambda: Node.objects.create(name=name, token_hash=uuid.uuid4().hex, token_salt=uuid.uuid4().hex)
        )
        _create_with_sqlite_lock_retry(
            lambda: Node_BaseInfo.objects.create(
                node=node, online=True, architecture="x86_64", processor_count=16, memory_total=64 * 1024**3,
            )
        )
        _create_with_sqlite_lock_retry(
            lambda: NodeInventorySnapshot.objects.create(
                node=node, request_id=uuid.uuid4(), content_sha256='a' * 64,
                inventory={'cpu': {'model': 'Example CPU'}},
            )
        )
        nodes.append(node)
    visible, hidden = nodes
    NodeGroupMembership.objects.create(node=visible, group=group)
    GroupAccessPolicy.objects.create(user=member, group=group)
    from src.apps.permission_manager.models import ResourceGrant

    ResourceGrant.objects.create(
        principal_type='user',
        principal_id=member.id,
        scope_type='node_group',
        scope_id=str(group.id),
        effect='allow',
        permission_codes=['node.view'],
    )

    def core_model(name):
        return PluginModelRegistry.get('training-core', name)

    project = core_model('Project').objects.create(
        name='placement project', slug='placement-project', owner_user_id=member.id,
        budget_source_user_id=member.id, created_by_id=member.id,
    )
    core_model('ProjectMember').objects.create(project_id=project.id, user_id=member.id, role='owner')
    experiment = core_model('Experiment').objects.create(project_id=project.id, name='placement', created_by_id=member.id)
    preset = core_model('EnvPreset').objects.create(project_id=project.id, name='CPU environment')
    version = core_model('EnvPresetVersion').objects.create(
        preset_id=preset.id, project_id=project.id, version=1, kind='docker',
        spec_json={'kind': 'docker', 'docker_image': 'python:3.13'}, created_by_id=member.id,
    )
    core_model('UserResourcePool').objects.create(user_id=member.id)
    client = Client()
    capacity = f'/api/plugins/training-core/cluster-capacity?project_id={project.id}'
    response = _get(client, capacity, member_token)
    assert response.status_code == 200, response.content
    assert response.json()['data']['by_node'] == [{
        'node_uuid': str(visible.uuid), 'node_name': visible.name,
        'total_by_vendor': {}, 'free_by_vendor': {}, 'total_gpus': 0, 'free_gpus': 0, 'devices': [],
        'cpu_model': 'Example CPU', 'cpu_architecture': 'x86_64', 'cpu_count': 16, 'memory_bytes': 64 * 1024**3,
        'free_cpu_count': 16, 'free_memory_bytes': 64 * 1024**3,
    }]
    response = _get(client, capacity, admin_token)
    assert response.status_code == 200, response.content
    assert {row['node_uuid'] for row in response.json()['data']['by_node']} == {str(visible.uuid), str(hidden.uuid)}
    assert _get(client, capacity, outsider_token).status_code == 403
    assert _get(client, capacity, denied_token).status_code == 403
    assert _get(client, capacity + '&extra=1', member_token).status_code == 400

    path = f'/api/plugins/training-core/experiments/{experiment.id}/jobs/submit'
    payload = {
        'env_preset_version_id': str(version.id), 'entrypoint': 'train.py',
        'gpu_request': {'kind': 'cpu', 'count': 1, 'vendor': 'cpu'},
        'max_runtime_seconds': 60, 'repro_bundle': {},
        'node_constraint': {'node_uuids': [str(hidden.uuid)], 'compute': {'cpu_cores': 4, 'memory_gib': 8}},
    }
    assert _post(client, path, payload, member_token).status_code == 403
    distributed = _post(client, path, {
        **payload,
        'gpu_request': {'kind': 'gpu', 'count': 1, 'vendor': 'nvidia'},
        'node_constraint': {
            'node_uuids': [str(visible.uuid), str(hidden.uuid)],
            'gpu_counts': {str(visible.uuid): 1, str(hidden.uuid): 2},
        },
    }, member_token)
    assert distributed.status_code == 403, distributed.content
    for invalid in (
        {'node_uuids': [str(visible.uuid)] * 2},
        {'compute': {'cpu_cores': True, 'memory_gib': 8}},
        {'compute': {'cpu_cores': 4, 'memory_gib': 8, 'extra': 1}},
    ):
        response = _post(client, path, {**payload, 'node_constraint': invalid}, member_token)
        assert response.status_code == 400, response.content
    assert not core_model('TrainingJob').objects.filter(project_id=project.id).exists()
    payload['node_constraint']['node_uuids'] = [str(visible.uuid)]
    payload['idempotency_key'] = 'placement-compute-idempotent'
    submitted = _post(client, path, payload, member_token)
    assert submitted.status_code == 201, submitted.content
    job_id = submitted.json()['data']['job_id']
    replayed = _post(client, path, payload, member_token)
    assert replayed.status_code == 200, replayed.content
    assert replayed.json()['data']['job_id'] == job_id
    assert core_model('TrainingJob').objects.get(id=job_id).node_constraint_json == payload['node_constraint']

    NodeGroupMembership.objects.create(node=hidden, group=group)
    core_model('Project').objects.filter(id=project.id).update(pool_total_gpu_hours=100)
    core_model('UserResourcePool').objects.filter(user_id=member.id).update(total_gpu_hours_per_month=100)
    distributed_payload = {
        **payload,
        'idempotency_key': 'placement-gang-idempotent',
        'gpu_request': {'kind': 'gpu', 'count': 1, 'vendor': 'nvidia'},
        'node_constraint': {
            'node_uuids': sorted((str(visible.uuid), str(hidden.uuid))),
            'gpu_counts': {str(visible.uuid): 1, str(hidden.uuid): 2},
        },
    }
    created = _post(client, path, distributed_payload, member_token)
    assert created.status_code == 201, created.content
    job = core_model('TrainingJob').objects.get(id=created.json()['data']['job_id'])
    assert job.node_constraint_json == distributed_payload['node_constraint']
    assert str(job.reserved_gpu_hours) == '0.050000'
    job_path = f'/api/plugins/training-core/jobs/{job.id}'
    assert _get(client, job_path, outsider_token).status_code == 403
    gang_id = str(uuid.uuid4())
    root_handle = 'dispatch-' + sha256(f'training-scheduler:gang:{gang_id}'.encode('ascii')).hexdigest()
    core_model('TrainingJob').objects.filter(id=job.id).update(
        state='allocating', runner_kind='docker', runner_exec_handle=root_handle,
    )
    report = {
        'ready': True, 'port': 29500, 'checked_at_ms': 1000,
        'links': [
            {'source': str(source.uuid), 'target': str(target.uuid), 'connect_us': 1250, 'throughput_kbps': 4_000_000}
            for source, target in ((visible, hidden), (hidden, visible))
        ],
    }
    for index, target in enumerate((visible, hidden)):
        core_model('TrainingGangExecution').objects.create(
            job_id=job.id, gang_id=gang_id, root_handle=root_handle, node_uuid=target.uuid,
            handle='dispatch-' + ('ab'[index] * 64), idempotency_key=f'{gang_id}:{target.uuid}',
            network_report_json={**report, 'ever_ready': True, 'cleanup_owner': str(visible.uuid)} if index == 0 else {},
        )
    detail = _get(client, job_path, member_token)
    assert detail.status_code == 200, detail.content
    assert detail.json()['data']['distributed_network'] == report


def test_queue_http_snapshot_requires_scheduler_read_permission():
    token = _token_with_permissions('scheduler-http-reader', ('plugin.training-core.training.scheduler.read',))
    QueueEntry = _model('QueueEntry')
    job_id = uuid.uuid4()
    QueueEntry.objects.create(job_id=job_id, state=QueueEntry.STATE_WAITING, priority=7)

    _runtime_plugin_apis().configure_plugin_apis(
        filter_visible_job_ids=lambda actor, ids: list(ids),
    )

    resp = _get(Client(), '/api/plugins/training-core/queue', token)

    assert resp.status_code == 200, resp.content
    body = resp.json()
    assert body['status'] == 1
    assert body['data']['list'][0]['job_id'] == str(job_id)
    assert body['data']['list'][0]['queue_position'] == 1
    assert body['data']['list'][0]['unscheduled_reason']
    url = "/api/plugins/training-core/queue"
    page = _get(Client(), url + "?page=2&page_size=1&state=waiting", token)
    assert page.status_code == 200 and page.json()["data"]["list"] == []
    assert page.json()["data"]["total"] == 1
    for query in ("page=0", "page_size=101", "state=missing", "page=1&page=2"):
        assert _get(Client(), url + "?" + query, token).status_code == 400


def test_queue_http_snapshot_includes_ready_state_count():
    token = _token_with_permissions('scheduler-http-ready-reader', ('plugin.training-core.training.scheduler.read',))
    QueueEntry = _model('QueueEntry')
    job_id = uuid.uuid4()
    QueueEntry.objects.create(job_id=job_id, state=QueueEntry.STATE_READY, priority=3)

    _runtime_plugin_apis().configure_plugin_apis(
        filter_visible_job_ids=lambda actor, ids: list(ids),
    )

    resp = _get(Client(), '/api/plugins/training-core/queue', token)

    assert resp.status_code == 200, resp.content
    data = resp.json()['data']
    assert data['counts_by_state']['ready'] == 1
    assert data['list'][0]['state'] == QueueEntry.STATE_READY


def test_queue_http_snapshot_rejects_user_without_scheduler_permission():
    token = _token_with_permissions('scheduler-http-denied', ())

    resp = _get(Client(), '/api/plugins/training-core/queue', token)

    assert resp.status_code == 403
    assert resp.json()['status'] == 0


def test_scheduler_route_recovers_after_background_runtime_reconciliation():
    token = _token_with_permissions('scheduler-http-cold-runtime', ('plugin.training-core.training.scheduler.read',))
    plugin_manager._loader.unload_plugin('training-core', sandbox_disabled=False)
    PluginModel.objects.filter(name='training-core').update(status='enabled', error_message='')

    cold = _get(Client(), '/api/plugins/training-core/queue', token)
    assert cold.status_code == 503
    assert cold.json()['code'] == 'PLUGIN_RUNTIME_UNAVAILABLE'
    assert cold['Retry-After'] == '5'
    assert plugin_manager.registry.get_plugin('training-core') is None
    plugin_manager.reconcile_runtime_state()
    resp = _get(Client(), '/api/plugins/training-core/queue', token)

    assert resp.status_code == 200, resp.content
    body = resp.json()
    assert body['status'] == 1
    assert 'list' in body['data']


def _make_scheduler_http_job(job_id: uuid.UUID, *, state: str):
    owner = _user('scheduler-http-job-owner')
    project = _model('Project').objects.create(
        id=uuid.uuid4(), name='Training', owner_user_id=owner.id,
        budget_source_user_id=owner.id, created_by_id=owner.id, version=1,
    )
    return _model('TrainingJob').objects.create(
        id=job_id, experiment_id=uuid.uuid4(), project_id=project.id,
        env_preset_version_id=uuid.uuid4(), name='Training', submitted_by_user_id=owner.id,
        state=state, version=1, priority=1, entrypoint='train.py',
        idempotency_key=uuid.uuid4().hex, runner_kind='docker', runner_exec_handle='active-run',
    )


def test_admin_requeue_releases_allocations_for_allocating_entry_via_real_pipeline():
    """重新入队 allocating 状态条目时释放活跃 GPU 分配并回退到 waiting。

    P0 安全收口后，dispatched 且仍有活跃 GPU 分配的条目禁止直接 requeue，
    避免后台进程泄漏；此处覆盖 allocating 条目可安全重排并释放分配。
    """
    token = _token_with_permissions('scheduler-http-admin', ('plugin.training-core.training.scheduler.admin', 'plugin.training-core.training.scheduler.read'))
    GpuDevice = _model('GpuDevice')
    GpuAllocation = _model('GpuAllocation')
    QueueEntry = _model('QueueEntry')
    job_id = uuid.uuid4()
    job = _make_scheduler_http_job(job_id, state='allocating')
    dev = GpuDevice.objects.create(
        node_uuid='node-a',
        accelerator_id='gpu-0',
        vendor='NVIDIA',
        model='A100',
        total_memory_bytes=80 * 1024**3,
    )
    alloc = GpuAllocation.objects.create(gpu_device=dev, job_id=job_id, state=GpuAllocation.STATE_ACTIVE)
    QueueEntry.objects.create(job_id=job_id, state=QueueEntry.STATE_ALLOCATING, priority=1, attempts=2, last_error='stuck')

    resp = _post(Client(), f'/api/plugins/training-core/queue/{job_id}/requeue', {}, token)

    assert resp.status_code == 200, resp.content
    data = resp.json()['data']
    assert data['previous_state'] == QueueEntry.STATE_ALLOCATING
    assert data['new_state'] == QueueEntry.STATE_WAITING
    assert data['released_allocations'] == 1
    alloc.refresh_from_db()
    assert alloc.state == GpuAllocation.STATE_RELEASED
    entry = QueueEntry.objects.get(job_id=job_id)
    assert entry.state == QueueEntry.STATE_WAITING
    assert entry.attempts == 0
    assert entry.last_error == ''
    job.refresh_from_db()
    assert (job.state, job.runner_exec_handle, job.runner_kind) == ('queued', '', '')
    event = _model('JobOutboxEvent').objects.get(aggregate_id=job_id, event_type='training.job.state_changed')
    assert event.payload_json['new_state'] == 'queued'
    assert event.payload_json['caller_plugin_id'] == 'training-scheduler'


def test_admin_requeue_rejects_dispatched_entry_with_active_allocations_via_real_pipeline():
    """已派发且仍有活跃 GPU 分配的条目禁止直接 requeue，避免后台进程泄漏。"""
    token = _token_with_permissions('scheduler-http-admin', ('plugin.training-core.training.scheduler.admin', 'plugin.training-core.training.scheduler.read'))
    GpuDevice = _model('GpuDevice')
    GpuAllocation = _model('GpuAllocation')
    QueueEntry = _model('QueueEntry')
    job_id = uuid.uuid4()
    dev = GpuDevice.objects.create(
        node_uuid='node-b',
        accelerator_id='gpu-0',
        vendor='NVIDIA',
        model='A100',
        total_memory_bytes=80 * 1024**3,
    )
    alloc = GpuAllocation.objects.create(gpu_device=dev, job_id=job_id, state=GpuAllocation.STATE_ACTIVE)
    QueueEntry.objects.create(job_id=job_id, state=QueueEntry.STATE_DISPATCHED, priority=1, attempts=2, last_error='stuck')

    resp = _post(Client(), f'/api/plugins/training-core/queue/{job_id}/requeue', {}, token)

    # 状态机拒绝（已派发且仍有活跃分配）是调用方与资源状态的冲突，保持 409 语义。
    assert resp.status_code == 409, resp.content
    assert resp.json()['code'] == 'training.scheduler.conflict'
    alloc.refresh_from_db()
    assert alloc.state == GpuAllocation.STATE_ACTIVE
    entry = QueueEntry.objects.get(job_id=job_id)
    assert entry.state == QueueEntry.STATE_DISPATCHED


def test_admin_cancel_dispatched_entry_requests_core_cancel_as_scheduler_service_actor_via_real_pipeline():
    """真实 HTTP 队列取消路径必须用 scheduler service actor 请求业务取消。"""
    token = _token_with_permissions(
        'scheduler-http-cancel-admin',
        ('plugin.training-core.training.scheduler.admin', 'plugin.training-core.training.scheduler.read'),
    )
    GpuDevice = _model('GpuDevice')
    GpuAllocation = _model('GpuAllocation')
    QueueEntry = _model('QueueEntry')
    job_id = uuid.uuid4()
    job = _make_scheduler_http_job(job_id, state='running')
    dev = GpuDevice.objects.create(
        node_uuid='node-cancel-active',
        accelerator_id='gpu-0',
        vendor='NVIDIA',
        model='A100',
        total_memory_bytes=80 * 1024**3,
    )
    alloc = GpuAllocation.objects.create(
        gpu_device=dev,
        job_id=job_id,
        state=GpuAllocation.STATE_ACTIVE,
    )
    QueueEntry.objects.create(
        job_id=job_id,
        state=QueueEntry.STATE_DISPATCHED,
        priority=1,
        last_error='runner-stuck',
    )
    resp = _post(Client(), f'/api/plugins/training-core/queue/{job_id}/cancel', {}, token)

    assert resp.status_code == 200, resp.content
    data = resp.json()['data']
    assert data['new_state'] == QueueEntry.STATE_DISPATCHED
    assert data['training_core_action'] == 'cancel_requested'
    alloc.refresh_from_db()
    assert alloc.state == GpuAllocation.STATE_ACTIVE
    job.refresh_from_db()
    assert job.state == 'running'
    event = _model('JobOutboxEvent').objects.get(aggregate_id=job_id, event_type='training.job.cancel_requested')
    assert event.payload_json['cancelled_by_user_id'] == _user('scheduler-http-cancel-admin').id
    assert event.payload_json['runner_exec_handle'] == job.runner_exec_handle


def test_gpu_pool_upsert_rejects_unknown_fields_and_persists_valid_pool():
    token = _token_with_permissions('scheduler-pool-admin', ('plugin.training-core.training.scheduler.admin', 'plugin.training-core.training.scheduler.read'))
    GpuDevice = _model('GpuDevice')
    GpuDevice.objects.create(
        node_uuid='node-a',
        accelerator_id='gpu-0',
        vendor='NVIDIA',
        model='A100',
        total_memory_bytes=80 * 1024**3,
        accelerator_backend='cuda',
        architecture='ampere',
        sdk_family='cuda',
        sdk_version='12.2',
    )
    plugin_apis = _runtime_plugin_apis()
    plugin_apis.configure_plugin_apis(
        list_visible_nodes=lambda: (
            NodeSummary(node_id='node-a', name='GPU Node A', status='online'),
        ),
    )

    try:
        bad = _post(
            Client(),
            '/api/plugins/training-core/gpu-pools/upsert',
            {'slug': 'main', 'name': 'Main', 'node_uuids': ['node-a'], 'surprise': True},
            token,
        )
        assert bad.status_code == 400
        assert bad.json()['code'] == 'training.scheduler.unknown_field'

        invalid_enabled = _post(
            Client(),
            '/api/plugins/training-core/gpu-pools/upsert',
            {'slug': 'main', 'name': 'Main', 'node_uuids': ['node-a'], 'enabled': 'false'},
            token,
        )
        assert invalid_enabled.status_code == 400
        assert invalid_enabled.json()['code'] == 'training.scheduler.validation_error'

        for field, value in (
            ('slug', 7),
            ('name', {'unexpected': 'object'}),
            ('description', ['not', 'text']),
        ):
            malformed_payload = {
                'slug': 'main',
                'name': 'Main',
                'node_uuids': ['node-a'],
            }
            malformed_payload[field] = value
            malformed = _post(
                Client(),
                '/api/plugins/training-core/gpu-pools/upsert',
                malformed_payload,
                token,
            )
            assert malformed.status_code == 400
            assert malformed.json()['code'] == 'training.scheduler.validation_error'

        ok = _post(
            Client(),
            '/api/plugins/training-core/gpu-pools/upsert',
            {'slug': 'main', 'name': 'Main', 'node_uuids': ['node-a'], 'enabled': True},
            token,
        )
        assert ok.status_code == 200, ok.content
        data = ok.json()['data']
        assert data['slug'] == 'main'
        assert data['vendor'] == 'NVIDIA'
        assert data['node_uuids'] == ['node-a']

        list_resp = _get(Client(), '/api/plugins/training-core/gpu-pools', token)
        assert list_resp.status_code == 200, list_resp.content
        assert list_resp.json()['data']['list'][0]['slug'] == 'main'

        unknown_list_query = _get(
            Client(),
            '/api/plugins/training-core/gpu-pools?unexpected=1',
            token,
        )
        assert unknown_list_query.status_code == 400
        assert unknown_list_query.json()['code'] == 'training.scheduler.unknown_field'

        malformed_bool_query = _get(
            Client(),
            '/api/plugins/training-core/gpu-pools?include_disabled=wat',
            token,
        )
        assert malformed_bool_query.status_code == 400
        assert malformed_bool_query.json()['code'] == 'training.scheduler.invalid_param'

        unknown_allocations_query = _get(
            Client(),
            '/api/plugins/training-core/gpu-pools/main/allocations?unexpected=1',
            token,
        )
        assert unknown_allocations_query.status_code == 400
        assert unknown_allocations_query.json()['code'] == 'training.scheduler.unknown_field'

        duplicate_allocations_query = _get(
            Client(),
            '/api/plugins/training-core/gpu-pools/main/allocations?limit=1&limit=2',
            token,
        )
        assert duplicate_allocations_query.status_code == 400
        assert duplicate_allocations_query.json()['code'] == 'training.scheduler.invalid_param'
    finally:
        plugin_apis.reset_plugin_apis()


def test_gpu_catalog_uses_read_permission_and_returns_display_metadata_only_for_visible_nodes(monkeypatch):
    reader_token = _token_with_permissions(
        'scheduler-gpu-catalog-reader',
        ('plugin.training-core.training.scheduler.read',),
    )
    denied_token = _token_with_permissions('scheduler-gpu-catalog-denied', ())
    GpuDevice = _model('GpuDevice')
    GpuDevice.objects.create(
        node_uuid='visible-node',
        accelerator_id='gpu-0',
        vendor='NVIDIA',
        model='A100',
        total_memory_bytes=80 * 1024**3,
    )
    GpuDevice.objects.create(
        node_uuid='hidden-node',
        accelerator_id='gpu-0',
        vendor='AMD',
        model='MI300',
        total_memory_bytes=192 * 1024**3,
    )

    plugin_apis = _runtime_plugin_apis()
    adapter = plugin_manager.registry.get_plugin('training-core')
    assert adapter is not None
    backend_module = import_module(type(adapter.sdk_service).__module__)
    audit_calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        backend_module,
        '_require_plugin',
        lambda: SimpleNamespace(write_audit=lambda *args: audit_calls.append(args)),
    )
    plugin_apis.configure_plugin_apis(
        list_visible_nodes=lambda: (
            NodeSummary(node_id='visible-node', name='GPU Node 01', status='online'),
        ),
    )
    try:
        response = _get(Client(), '/api/plugins/training-core/gpu-catalog', reader_token)
    finally:
        plugin_apis.reset_plugin_apis()

    assert response.status_code == 200, response.content
    data = response.json()['data']
    assert data['nodes'] == [{
        'node_id': 'visible-node',
        'name': 'GPU Node 01',
        'status': 'online',
    }]
    assert data['devices'] == [{
        'node_id': 'visible-node',
        'accelerator_id': 'gpu-0',
        'vendor': 'NVIDIA',
        'model': 'A100',
        'total_memory_bytes': 80 * 1024**3,
        'state': 'online',
    }]
    assert len(audit_calls) == 1
    assert audit_calls[0][1:3] == (
        'scheduler.gpu_catalog.read',
        'TrainingScheduler',
    )
    assert json.loads(audit_calls[0][3])['resource'] == 'TrainingSchedulerGpuCatalog'

    unknown_query = _get(Client(), '/api/plugins/training-core/gpu-catalog?unexpected=1', reader_token)
    assert unknown_query.status_code == 400
    assert unknown_query.json()['code'] == 'training.scheduler.unknown_field'

    denied = _get(Client(), '/api/plugins/training-core/gpu-catalog', denied_token)
    assert denied.status_code == 403
    assert denied.json()['status'] == 0


def test_gpu_pool_writes_reject_hidden_nodes_and_unknown_or_mismatched_devices():
    token = _token_with_permissions(
        'scheduler-gpu-pool-restricted-admin',
        ('plugin.training-core.training.scheduler.admin', 'plugin.training-core.training.scheduler.read'),
    )
    GpuDevice = _model('GpuDevice')
    GpuDevice.objects.create(
        node_uuid='visible-node', accelerator_id='gpu-visible', vendor='NVIDIA',
        model='A100', total_memory_bytes=80 * 1024**3,
    )
    GpuDevice.objects.create(
        node_uuid='hidden-node', accelerator_id='gpu-hidden', vendor='AMD',
        model='MI300', total_memory_bytes=192 * 1024**3,
    )
    plugin_apis = _runtime_plugin_apis()
    plugin_apis.configure_plugin_apis(
        list_visible_nodes=lambda: (
            NodeSummary(node_id='visible-node', name='GPU Node 01', status='online'),
            NodeSummary(node_id='hidden-node', name='GPU Node 02', status='online'),
        ),
    )
    try:
        existing_hidden = _post(
            Client(),
            '/api/plugins/training-core/gpu-pools/upsert',
            {'slug': 'existing-hidden', 'name': 'Existing hidden', 'node_uuids': ['hidden-node']},
            token,
        )
        assert existing_hidden.status_code == 200, existing_hidden.content

        plugin_apis.configure_plugin_apis(
            list_visible_nodes=lambda: (
                NodeSummary(node_id='visible-node', name='GPU Node 01', status='online'),
            ),
        )
        hidden = _post(
            Client(),
            '/api/plugins/training-core/gpu-pools/upsert',
            {'slug': 'hidden', 'name': 'Hidden', 'node_uuids': ['hidden-node']},
            token,
        )
        assert hidden.status_code == 403
        assert hidden.json()['code'] == 'training.scheduler.permission_denied'

        unknown_device = _post(
            Client(),
            '/api/plugins/training-core/gpu-pools/upsert',
            {
                'slug': 'unknown-device', 'name': 'Unknown device',
                'devices': [{'node_uuid': 'visible-node', 'accelerator_id': 'does-not-exist'}],
            },
            token,
        )
        assert unknown_device.status_code == 400
        assert unknown_device.json()['code'] == 'training.scheduler.validation_error'

        mismatched_device = _post(
            Client(),
            '/api/plugins/training-core/gpu-pools/upsert',
            {
                'slug': 'mismatched-device', 'name': 'Mismatched device',
                'devices': [{'node_uuid': 'visible-node', 'accelerator_id': 'gpu-hidden'}],
            },
            token,
        )
        assert mismatched_device.status_code == 400
        assert mismatched_device.json()['code'] == 'training.scheduler.validation_error'

        hidden_state = _post(
            Client(),
            '/api/plugins/training-core/gpu-devices/state',
            {'node_uuid': 'hidden-node', 'accelerator_id': 'gpu-hidden', 'state': 'drain'},
            token,
        )
        assert hidden_state.status_code == 403
        assert hidden_state.json()['code'] == 'training.scheduler.permission_denied'

        update_existing_hidden = _post(
            Client(),
            '/api/plugins/training-core/gpu-pools/upsert',
            {'slug': 'existing-hidden', 'name': 'Try replace', 'node_uuids': ['visible-node']},
            token,
        )
        assert update_existing_hidden.status_code == 403
        assert update_existing_hidden.json()['code'] == 'training.scheduler.permission_denied'

        delete_existing_hidden = _post(
            Client(),
            '/api/plugins/training-core/gpu-pools/existing-hidden/delete',
            {},
            token,
        )
        assert delete_existing_hidden.status_code == 403
        assert delete_existing_hidden.json()['code'] == 'training.scheduler.permission_denied'

        hidden_list = _get(Client(), '/api/plugins/training-core/gpu-pools?include_disabled=1', token)
        assert hidden_list.status_code == 200
        assert hidden_list.json()['data']['list'] == []
    finally:
        plugin_apis.reset_plugin_apis()


def test_gpu_pool_write_routes_audit_successful_mutations(monkeypatch):
    token = _token_with_permissions(
        'scheduler-gpu-pool-audit-admin',
        ('plugin.training-core.training.scheduler.admin', 'plugin.training-core.training.scheduler.read'),
    )
    GpuDevice = _model('GpuDevice')
    GpuDevice.objects.create(
        node_uuid='audit-node', accelerator_id='gpu-audit', vendor='NVIDIA',
        model='A100', total_memory_bytes=80 * 1024**3,
    )
    plugin_apis = _runtime_plugin_apis()
    adapter = plugin_manager.registry.get_plugin('training-core')
    assert adapter is not None
    backend_module = import_module(type(adapter.sdk_service).__module__)
    audit_calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        backend_module,
        '_require_plugin',
        lambda: SimpleNamespace(write_audit=lambda *args: audit_calls.append(args)),
    )
    plugin_apis.configure_plugin_apis(
        list_visible_nodes=lambda: (
            NodeSummary(node_id='audit-node', name='Audit GPU Node', status='online'),
        ),
    )
    try:
        created = _post(
            Client(),
            '/api/plugins/training-core/gpu-pools/upsert',
            {'slug': 'audit-pool', 'name': 'Audit pool', 'node_uuids': ['audit-node']},
            token,
        )
        assert created.status_code == 200, created.content

        state_changed = _post(
            Client(),
            '/api/plugins/training-core/gpu-devices/state',
            {'node_uuid': 'audit-node', 'accelerator_id': 'gpu-audit', 'state': 'drain'},
            token,
        )
        assert state_changed.status_code == 200, state_changed.content

        deleted = _post(
            Client(),
            '/api/plugins/training-core/gpu-pools/audit-pool/delete',
            {},
            token,
        )
        assert deleted.status_code == 200, deleted.content
    finally:
        plugin_apis.reset_plugin_apis()

    assert [call[1] for call in audit_calls] == [
        'scheduler.resource_pool.upsert',
        'scheduler.gpu_device.state_change',
        'scheduler.resource_pool.delete',
    ]


def test_gpu_pool_upsert_accepts_catalog_uuid_and_rejects_hidden_uuid():
    token = _token_with_permissions(
        'scheduler-gpu-pool-uuid-admin',
        ('plugin.training-core.training.scheduler.admin', 'plugin.training-core.training.scheduler.read'),
    )
    visible_node_id = str(uuid.uuid4())
    hidden_node_id = str(uuid.uuid4())
    GpuDevice = _model('GpuDevice')
    GpuDevice.objects.create(
        node_uuid=visible_node_id, accelerator_id='gpu-uuid', vendor='NVIDIA',
        model='A100', total_memory_bytes=80 * 1024**3,
    )
    GpuDevice.objects.create(
        node_uuid=hidden_node_id, accelerator_id='gpu-hidden-uuid', vendor='AMD',
        model='MI300', total_memory_bytes=192 * 1024**3,
    )
    plugin_apis = _runtime_plugin_apis()
    plugin_apis.configure_plugin_apis(
        list_visible_nodes=lambda: (
            NodeSummary(node_id=visible_node_id, name='UUID GPU Node', status='online'),
        ),
    )
    try:
        created = _post(
            Client(),
            '/api/plugins/training-core/gpu-pools/upsert',
            {
                'slug': 'uuid-pool', 'name': 'UUID pool',
                'node_uuids': [visible_node_id],
                'devices': [{'node_uuid': visible_node_id, 'accelerator_id': 'gpu-uuid'}],
            },
            token,
        )
        assert created.status_code == 200, created.content
        data = created.json()['data']
        assert data['node_uuids'] == [visible_node_id]
        assert data['devices'] == [
            {'node_uuid': visible_node_id, 'accelerator_id': 'gpu-uuid'},
        ]

        hidden = _post(
            Client(),
            '/api/plugins/training-core/gpu-pools/upsert',
            {'slug': 'hidden-uuid', 'name': 'Hidden UUID', 'node_uuids': [hidden_node_id]},
            token,
        )
        assert hidden.status_code == 403
        assert hidden.json()['code'] == 'training.scheduler.permission_denied'
    finally:
        plugin_apis.reset_plugin_apis()


def test_gpu_pool_capacity_counts_device_only_pool_members():
    token = _token_with_permissions('scheduler-device-pool-admin', ('plugin.training-core.training.scheduler.admin', 'plugin.training-core.training.scheduler.read'))
    GpuDevice = _model('GpuDevice')
    GpuDevice.objects.create(
        node_uuid='node-a',
        accelerator_id='gpu-0',
        vendor='NVIDIA',
        model='A100',
        total_memory_bytes=80 * 1024**3,
        accelerator_backend='cuda',
        architecture='ampere',
        sdk_family='cuda',
        sdk_version='12.2',
    )
    GpuDevice.objects.create(
        node_uuid='node-b',
        accelerator_id='gpu-0',
        vendor='NVIDIA',
        model='A100',
        total_memory_bytes=80 * 1024**3,
        accelerator_backend='cuda',
        architecture='ampere',
        sdk_family='cuda',
        sdk_version='12.2',
    )

    plugin_apis = _runtime_plugin_apis()
    plugin_apis.configure_plugin_apis(
        list_visible_nodes=lambda: (
            NodeSummary(node_id='node-a', name='GPU Node A', status='online'),
            NodeSummary(node_id='node-b', name='GPU Node B', status='online'),
        ),
    )
    try:
        ok = _post(
            Client(),
            '/api/plugins/training-core/gpu-pools/upsert',
            {
                'slug': 'single-card',
                'name': 'Single Card',
                'devices': [{'node_uuid': 'node-a', 'accelerator_id': 'gpu-0'}],
                'enabled': True,
            },
            token,
        )
        assert ok.status_code == 200, ok.content

        resp = _get(Client(), '/api/plugins/training-core/gpu-pools/single-card/capacity', token)
    finally:
        plugin_apis.reset_plugin_apis()

    assert resp.status_code == 200, resp.content
    data = resp.json()['data']
    assert data['total_capacity'] == 1
    assert data['idle_capacity'] == 1
    assert data['active_allocations'] == 0

    unknown_capacity_query = _get(
        Client(),
        '/api/plugins/training-core/gpu-pools/single-card/capacity?unexpected=1',
        token,
    )
    assert unknown_capacity_query.status_code == 400
    assert unknown_capacity_query.json()['code'] == 'training.scheduler.unknown_field'


def test_gpu_device_state_admin_route_drains_single_card():
    token = _token_with_permissions('scheduler-device-admin', ('plugin.training-core.training.scheduler.admin', 'plugin.training-core.training.scheduler.read'))
    GpuDevice = _model('GpuDevice')
    dev = GpuDevice.objects.create(
        node_uuid='node-a',
        accelerator_id='gpu-0',
        vendor='NVIDIA',
        model='A100',
        total_memory_bytes=80 * 1024**3,
    )

    plugin_apis = _runtime_plugin_apis()
    plugin_apis.configure_plugin_apis(
        list_visible_nodes=lambda: (
            NodeSummary(node_id='node-a', name='GPU Node A', status='online'),
        ),
    )
    try:
        resp = _post(
            Client(),
            '/api/plugins/training-core/gpu-devices/state',
            {'node_uuid': 'node-a', 'accelerator_id': 'gpu-0', 'state': 'drain'},
            token,
        )
    finally:
        plugin_apis.reset_plugin_apis()

    assert resp.status_code == 200, resp.content
    assert resp.json()['data']['affected'] == 1
    dev.refresh_from_db()
    assert dev.state == GpuDevice.STATE_DRAIN


@pytest.mark.parametrize(
    'payload',
    (
        {'node_uuid': {'id': 'node-a'}, 'state': 'drain'},
        {'node_uuid': 'node-a', 'state': ['drain']},
        {'node_uuid': 'node-a', 'accelerator_id': ['gpu-0'], 'state': 'drain'},
    ),
)
def test_gpu_device_state_rejects_non_string_members_before_service(payload):
    token = _token_with_permissions(
        'scheduler-device-type-admin',
        ('plugin.training-core.training.scheduler.admin', 'plugin.training-core.training.scheduler.read'),
    )

    response = _post(
        Client(),
        '/api/plugins/training-core/gpu-devices/state',
        payload,
        token,
    )

    assert response.status_code == 400
    assert response.json()['code'] == 'training.scheduler.validation_error'


def test_gpu_inventory_rejects_request_body_before_reading_inventory() -> None:
    """库存读取不接受隐藏请求体参数。"""
    token = _token_with_permissions('scheduler-inventory-body-reader', ('plugin.training-core.training.scheduler.read',))
    response = Client().generic(
        'GET', '/api/plugins/training-core/gpu-inventory', data='{"node_id":"other-node"}',
        content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {token}',
    )
    assert response.status_code == 400
    assert response.json()['status'] == 0
    assert response.json()['code'] == 'training.scheduler.unknown_field'


def test_gpu_inventory_keeps_sdk_scope_denial_as_forbidden(monkeypatch: pytest.MonkeyPatch) -> None:
    """宿主节点范围拒绝保持403且不泄露内部错误。"""
    from src.plugin_sdk import PluginPermissionError

    def deny(_actor: object) -> None:
        raise PluginPermissionError('private-node-detail')

    monkeypatch.setattr(_runtime_plugin_apis(), 'api_gpu_inventory', deny)
    token = _token_with_permissions('scheduler-inventory-scope-reader', ('plugin.training-core.training.scheduler.read',))
    response = Client().get('/api/plugins/training-core/gpu-inventory', HTTP_AUTHORIZATION=f'Bearer {token}')
    assert response.status_code == 403
    assert response.json()['code'] == 'training.scheduler.permission_denied'
    assert 'private-node-detail' not in response.content.decode()


def test_gpu_inventory_returns_numeric_memory_gb():
    """GPU 库存响应必须把 memory_gb 作为 JSON 数字返回。

    前端 P24 解析器要求 memory_gb 为非负数；此前 _coerce 会把 float 兜底成
    字符串（如 "80.0"），导致库存非空时整页报"无法加载 GPU 节点库存"。
    """
    token = _token_with_permissions(
        'scheduler-inventory-reader',
        ('plugin.training-core.training.scheduler.read',),
    )
    GpuDevice = _model('GpuDevice')
    GpuDevice.objects.create(
        node_uuid='node-a',
        accelerator_id='GPU-numeric-check',
        vendor='NVIDIA',
        model='Tesla V100-SXM2-16GB',
        total_memory_bytes=16 * 1024**3,
        accelerator_backend='cuda',
        architecture='volta',
        sdk_family='cuda',
        sdk_version='12.2',
    )
    _runtime_plugin_apis().configure_plugin_apis(
        list_visible_nodes=lambda: (
            NodeSummary(node_id='node-a', name='GPU Node A', status='online'),
        ),
    )

    response = _get(Client(), '/api/plugins/training-core/gpu-inventory', token)

    assert response.status_code == 200
    data = response.json()['data']
    node = next(item for item in data['nodes'] if item['node_id'] == 'node-a')
    device = node['devices'][0]
    assert isinstance(device['memory_gb'], (int, float)), f"memory_gb 应为数字，实际 {type(device['memory_gb']).__name__}"
    assert float(device['memory_gb']) == 16.0
    assert isinstance(node['total_gpus'], int)
    assert isinstance(node['idle_gpus'], int)
    assert isinstance(data['last_sync_at'], str) and data['last_sync_at']


@pytest.mark.security
def test_queue_detail_link_requires_job_read_and_project_membership():
    """Real queue and detail HTTP routes: global job read and resource ACL are both mandatory."""
    from decimal import Decimal
    from django.utils import timezone

    scheduler_read = 'plugin.training-core.training.scheduler.read'
    job_read = 'plugin.training-core.job.read'
    member_token = _token_with_permissions('queue-link-member', (scheduler_read, job_read))
    scheduler_only_token = _token_with_permissions('queue-link-scheduler-only', (scheduler_read,))
    outsider_token = _token_with_permissions('queue-link-outsider', (scheduler_read, job_read))
    member = _user('queue-link-member')
    scheduler_only = _user('queue-link-scheduler-only')
    admin = _user('queue-link-system-admin')
    group, _ = PermissionGroup.objects.get_or_create(key='super_admin', defaults={'name': 'super_admin', 'builtin': True, 'disable': False})
    UserGroupMembership.objects.get_or_create(user=admin, group=group)
    invalidate_user_permissions(admin.id)
    admin_token = generate_access_token(admin.id, admin.userName)
    project = _model('Project').objects.create(name='queue link', slug='queue-link-test', owner_user_id=member.id,
        budget_source_user_id=member.id, created_by_id=member.id)
    _model('ProjectMember').objects.create(project_id=project.id, user_id=member.id, role='owner')
    _model('ProjectMember').objects.create(project_id=project.id, user_id=scheduler_only.id, role='viewer')
    exp = _model('Experiment').objects.create(project_id=project.id, name='queue link', created_by_id=member.id)
    env = _model('EnvPreset').objects.create(project_id=project.id, name='queue link environment')
    version = _model('EnvPresetVersion').objects.create(preset_id=env.id, project_id=project.id, version=1,
        kind='docker', spec_json={'kind':'docker','docker_image':'python:3.13'}, created_by_id=member.id)
    job = _model('TrainingJob').objects.create(id=uuid.uuid4(), experiment_id=exp.id, project_id=project.id,
        submitted_by_user_id=member.id, state='queued', gpu_request_json={'kind':'gpu','count':1,'vendor':'nvidia','model':'Tesla P4','min_memory_gb':0},
        estimated_gpu_hours=Decimal('1'), reserved_gpu_hours=Decimal('1'), max_runtime_seconds=3600,
        env_preset_version_id=version.id, dataset_version_ids_json=[], entrypoint='train.py', args_json=[], env_vars_json={},
        repro_bundle_json={}, assigned_node_uuids_json=[], assigned_gpu_alloc_ids_json=[], state_changed_at=timezone.now(),
        idempotency_key=f'queue-link-{uuid.uuid4().hex}')
    _model('QueueEntry').objects.create(job_id=job.id, state=_model('QueueEntry').STATE_WAITING, priority=7)
    client = Client()
    for token, allowed in ((admin_token, True), (member_token, True), (scheduler_only_token, False)):
        response = _get(client, '/api/plugins/training-core/queue', token)
        assert response.status_code == 200, response.content
        row, = response.json()['data']['list']
        assert row['job_id'] == str(job.id)
        assert row['can_open_job_detail'] is allowed, row
        detail = _get(client, f'/api/plugins/training-core/jobs/{job.id}', token)
        assert detail.status_code == (200 if allowed else 403), detail.content
    outsider_queue = _get(client, '/api/plugins/training-core/queue', outsider_token)
    assert outsider_queue.status_code == 200 and outsider_queue.json()['data']['list'] == []
    outsider_detail = _get(client, f'/api/plugins/training-core/jobs/{job.id}', outsider_token)
    assert outsider_detail.status_code == 403
    # A queue-only observer must never receive user-controlled names, commands, raw diagnostics or project IDs.
    observer = _get(client, '/api/plugins/training-core/queue', scheduler_only_token).json()['data']['list'][0]
    assert not {'entrypoint','job_name','project_name','project_id','experiment_name','experiment_id','last_error','args','env_vars','repro_bundle'} & observer.keys()
    assert observer['gpu_request'] == {'kind':'gpu','count':1,'vendor':'nvidia','model':'Tesla P4'}
    for token in (member_token, scheduler_only_token, outsider_token):
        assert _post(client, f'/api/plugins/training-core/queue/{job.id}/priority', {'priority': 1}, token).status_code == 403
        assert _post(client, f'/api/plugins/training-core/queue/{job.id}/requeue', {}, token).status_code == 403
        assert _post(client, f'/api/plugins/training-core/queue/{job.id}/cancel', {}, token).status_code == 403


@pytest.mark.security
def test_queue_stream_ticket_real_sse_user_scope_and_default_hidden_dashboard():
    from urllib.parse import urlsplit
    from src.apps.plugin.core.realtime_stream_policy import compile_effective_stream_policies
    from training_core_manifest_utils import effective_manifest
    scheduler_read='plugin.training-core.training.scheduler.read'
    reader_token = _token_with_permissions('queue-sse-reader', (scheduler_read,))
    denied_token = _token_with_permissions('queue-sse-denied', ('plugin.training-core.job.read',))
    admin = _user('queue-sse-admin')
    group, _ = PermissionGroup.objects.get_or_create(key='super_admin', defaults={'name':'super_admin','builtin':True,'disable':False})
    UserGroupMembership.objects.get_or_create(user=admin,group=group)
    invalidate_user_permissions(admin.id)
    admin_token = generate_access_token(admin.id,admin.userName)
    queue_path='/api/plugins/training-core/queue/telemetry-stream-ticket'
    client=Client()
    assert _post(client,queue_path,{},denied_token).status_code==403
    assert _post(client,queue_path,{'user_id':admin.id},reader_token).status_code==400
    assert _post(client,queue_path+'?project_id=x',{},reader_token).status_code==400
    reader_response=_post(client,queue_path,{},reader_token)
    assert reader_response.status_code==200, reader_response.content
    ticket=reader_response.json()['data']; own_id=_user('queue-sse-reader').id
    assert ticket['stream_id']==f'users/{own_id}/queue-telemetry'
    parsed=urlsplit(ticket['url']); assert 'ws_ticket=' in parsed.query
    bad_path=parsed.path.replace(f'users/{own_id}/queue-telemetry',f'users/{admin.id}/queue-telemetry')
    assert client.get(bad_path+'?'+parsed.query).status_code==403
    assert client.get(parsed.path+'?'+parsed.query).status_code==403
    parsed=urlsplit(_post(client,queue_path,{},reader_token).json()['data']['url'])
    response=client.get(parsed.path+'?'+parsed.query, HTTP_ACCEPT='text/event-stream')
    assert response.status_code==200 and response.streaming
    response.close()
    # A stream is owner/path bound; consuming its ticket a second time fails.
    assert client.get(parsed.path+'?'+parsed.query, HTTP_ACCEPT='text/event-stream').status_code==403
    admin_response=_post(client,queue_path,{},admin_token)
    assert admin_response.status_code==200, admin_response.content
    assert admin_response.json()['data']['stream_id']=='queue/admin-telemetry'
    parsed=urlsplit(admin_response.json()['data']['url'])
    response=client.get(parsed.path+'?'+parsed.query, HTTP_ACCEPT='text/event-stream')
    assert response.status_code==200 and response.streaming
    response.close()
    # Legacy dashboard metadata agrees with the modern opt-in grid. Actual HTTP loader/registry.
    dashboard=_get(client,'/api/plugins/dashboard/layout',admin_token)
    assert dashboard.status_code==200,dashboard.content
    data=dashboard.json()['data']
    widget,=[item for item in data['modules'] if item.get('component_name')=='PersonalQuotaCard' or 'PersonalQuotaCard' in item.get('module_id','')]
    assert widget['dashboard']['default_hidden'] is True
    layout,=[item for item in data['layout'] if item['module_id']==widget['module_id']]
    assert layout['hidden'] is True
    # Explicit saved choice overrides the newly hidden default without losing users' configurations.
    update=client.put('/api/plugins/dashboard/layout',data=json.dumps({'modules':[{'module_id':widget['module_id'],'hidden':False,'size':layout['size'],'order':layout['order']}]}),content_type='application/json',HTTP_AUTHORIZATION=f'Bearer {admin_token}')
    assert update.status_code==200,update.content
    reloaded=_get(client,'/api/plugins/dashboard/layout',admin_token).json()['data']
    assert next(item for item in reloaded['layout'] if item['module_id']==widget['module_id'])['hidden'] is False


def test_persisted_v2_stream_contract_upgrade_real_loader_and_old_ticket(monkeypatch):
    """A production-like upgrade starts with an existing v2 DB fence, not a clean DB."""
    from copy import deepcopy
    from urllib.parse import urlsplit
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor
    from src.apps.plugin import startup
    from src.apps.plugin.core.realtime_stream_contract import assert_stream_contract_current, persist_stream_contract
    from src.apps.plugin.core.realtime_stream_policy import compile_effective_stream_policies, StreamPolicyError
    from src.apps.plugin.core.realtime_stream_adapter import RealtimeStreamPortAdapter
    from src.apps.plugin.models import PluginStreamAuthorizationContract
    from src.apps.plugin.ports.command import ActorContext
    from src.apps.plugin.ports.realtime import StreamSpec
    migration_module = import_module('src.apps.plugin.migrations.0037_training_log_stream_authorization_contract')
    # Transactional fixtures may flush durable rows between tests while the
    # in-process plugin registry stays loaded. Restore this fixture through the
    # real cold loader rather than fabricating a current contract.
    if not PluginStreamAuthorizationContract.objects.filter(plugin__name='training-core').exists():
        plugin_manager._loader.unload_plugin('training-core', sandbox_disabled=False)
        PluginModel.objects.filter(name='training-core').update(status='enabled', error_message='')
        plugin_manager.load_plugin('training-core')
    registry = plugin_manager.registry
    ctx = registry.get_context('training-core')
    candidate_manifest = ctx.manifest
    candidate_policy = registry.get_stream_authorization('training-core')
    old_manifest = deepcopy(candidate_manifest)
    old_manifest['stream_authorization'] = [dict(rule) for rule in old_manifest['stream_authorization']
        if rule['path'] not in ('users/<positive_int:user_id>/queue-telemetry', 'queue/admin-telemetry',
                               'jobs/<uuid:job_id>/stdout', 'jobs/<uuid:job_id>/stderr')]
    for rule in old_manifest['stream_authorization']:
        if rule['path'] == 'jobs/<uuid:job_id>/all':
            rule['binding'] = 'bound_only'
    old_policy = compile_effective_stream_policies('training-core', old_manifest,
        effective_permissions=frozenset(ctx.permissions),
        registered_api_names=frozenset(registry.get_all_plugin_apis()['training-core']))
    assert set(old_policy.contract_fingerprints()) == migration_module._V2
    assert set(candidate_policy.contract_fingerprints()) == migration_module._V3
    contract = PluginStreamAuthorizationContract.objects.get(plugin__name='training-core')
    # The fixture begins with current source loaded; roll only this disposable DB
    # and pinned context back to the exact archived v2 state before testing upgrade.
    contract.fingerprints = list(old_policy.contract_fingerprints())
    contract.save(update_fields=['fingerprints'])
    ctx.manifest = old_manifest
    ctx._stream_authorization = old_policy
    monkeypatch.setattr(startup, '_plugins_loaded', True)
    assert_stream_contract_current(old_policy)
    with pytest.raises(StreamPolicyError, match='removed or changed'):
        persist_stream_contract(candidate_policy)
    job_id = str(uuid.uuid4())
    local = f'jobs/{job_id}/all'
    assert old_policy.resolve(local) is None
    assert old_policy.resolve(local, has_binding=True) == candidate_policy.resolve(local, has_binding=True)
    user = _user('old-stream-unprivileged')
    adapter = RealtimeStreamPortAdapter()
    stream = 'plugin/training-core/' + local
    actor = ActorContext(user_id=user.id)
    adapter.open_stream('training-core', StreamSpec(stream, actor, transport='sse', shared=True))
    try:
        # A genuine unbound pre-upgrade ticket has no stream policy fingerprint.
        old_ticket = adapter.issue_subscription_ticket('training-core', stream, actor)
        before_ticket = adapter.issue_subscription_ticket('training-core', stream, actor)
        before = urlsplit(before_ticket.url)
        response = Client().get(before.path+'?'+before.query, HTTP_ACCEPT='text/event-stream')
        assert response.status_code == 200 and response.streaming
        response.close()
        # Execute the actual RunPython migration on historical 0036 apps through
        # Django's migration operation, rather than editing the successor fence.
        executor = MigrationExecutor(connection)
        historical = executor.loader.project_state([('plugin', '0036_host_grant_installation')])
        migration = executor.loader.get_migration('plugin', '0037_training_log_stream_authorization_contract')
        with connection.schema_editor() as editor:
            migration.apply(historical, editor)
        contract.refresh_from_db()
        assert contract.fingerprints == list(candidate_policy.contract_fingerprints())
        with pytest.raises(StreamPolicyError, match='contract changed'):
            assert_stream_contract_current(old_policy)
        with pytest.raises(StreamPolicyError, match='removed or changed'):
            persist_stream_contract(old_policy)
        # The real new loader admits the persisted successor and the HTTP path
        # reauthorizes an unconsumed old ordinary ticket, refusing this actor.
        ctx.manifest = candidate_manifest
        ctx._stream_authorization = candidate_policy
        plugin_manager._loader.unload_plugin('training-core', sandbox_disabled=False)
        PluginModel.objects.filter(name='training-core').update(status='enabled', error_message='')
        plugin_manager.load_plugin('training-core')
        assert_stream_contract_current(registry.get_stream_authorization('training-core'))
        parsed = urlsplit(old_ticket.url)
        denied = Client().get(parsed.path+'?'+parsed.query, HTTP_ACCEPT='text/event-stream')
        assert denied.status_code == 403 and b'stream authorization denied' in denied.content
        token = _token_with_permissions('new-queue-stream-reader', ('plugin.training-core.training.scheduler.read',))
        fresh = _post(Client(), '/api/plugins/training-core/queue/telemetry-stream-ticket', {}, token)
        assert fresh.status_code == 200, fresh.content
        parsed = urlsplit(fresh.json()['data']['url'])
        response = Client().get(parsed.path+'?'+parsed.query, HTTP_ACCEPT='text/event-stream')
        assert response.status_code == 200 and response.streaming
        response.close()
    finally:
        ctx.manifest = candidate_manifest
        ctx._stream_authorization = candidate_policy
        adapter.close_stream('training-core', stream)
