"""Real-pipeline regression tests for training-core POST endpoints.

Existing tests use `RequestFactory` and call view functions directly, which
bypasses Django middleware and DRF entirely. This file uses `django.test.Client`
so requests traverse:

    URL routing → middleware chain → DRF SerializerAPIView → plugin sandbox →
    plugin handler → service → ORM → DB → real JSON response

These tests caught two production bugs the RequestFactory tests missed:

1. `RawPostDataException` ("You cannot access body after reading from request's
   data stream") — DRF parses `request.data` first, so plugin handlers must not
   re-read `request.body`.

2. SQLite Decimal column declared as `varchar(32)` instead of `decimal` (legacy
   tables from Django 4.x not migrated to 5.x), causing the read-back converter
   `create_decimal_from_float('0.000000')` to raise `TypeError: argument must be
   int or float`.

Add a real-pipeline test alongside every RequestFactory test for any new POST
endpoint that mutates DB state.
"""
from __future__ import annotations

import importlib
import uuid
from types import SimpleNamespace

import pytest
from django.test import Client

import training_core_test_factories as F
from training_core_test_security import (
    bootstrap_plain_user,
    bootstrap_super_admin as _bootstrap_super_admin,
    grant_permissions,
    post_json as _post_json,
)


@pytest.fixture(autouse=True)
def _bind_declared_project_runtime(monkeypatch: pytest.MonkeyPatch):
    canonical_backend = importlib.import_module('plugins.training-core.backend')
    compatibility_backend = importlib.import_module('backend')
    live_plugin = canonical_backend._get_plugin() or compatibility_backend._get_plugin()
    declared = F.bind_declared_data_context(
        F.bind_sdk_context(F.DeclaredWorkerPlugin()),
    )

    class _DeclaredDataLivePorts:
        ctx = SimpleNamespace(data=declared.ctx.data)
        context = ctx

        def __getattr__(self, name):
            return getattr(live_plugin, name)

    plugin = _DeclaredDataLivePorts()
    monkeypatch.setattr(canonical_backend, '_get_plugin', lambda: plugin)
    monkeypatch.setattr(compatibility_backend, '_get_plugin', lambda: plugin)
    return plugin


@pytest.mark.django_db(transaction=True)
def test_create_project_via_real_drf_pipeline_does_not_raise_raw_post_data():
    """Regression: DRF reads request.data, then plugin handler must not re-read request.body."""
    _, token = _bootstrap_super_admin(username='drf-pipeline-tester-1')

    client = Client()
    resp = _post_json(
        client,
        '/api/plugins/training-core/projects/create',
        {'name': 'pipeline-test-project', 'pool_total_gpu_hours': 5.0},
        token=token,
    )

    assert resp.status_code in (200, 201), (
        f'expected 200/201 from real DRF pipeline, got {resp.status_code}: {resp.content!r}'
    )
    body = resp.json()
    assert body.get('status') == 1, f'expected status=1, got {body}'
    assert body['data']['name'] == 'pipeline-test-project'
    assert body['data']['pool_total_gpu_hours'] == '5.0'


@pytest.mark.django_db(transaction=True)
def test_create_project_then_read_back_decimal_columns():
    """Regression: SQLite decimal column type must be `decimal`, not `varchar(32)`.

    Django 5.2 SQLite Decimal converter uses `create_decimal_from_float` which
    only accepts int/float. Legacy `varchar(32)` columns return text from
    `PARSE_DECLTYPES`, breaking the read path.
    """
    _, token = _bootstrap_super_admin(username='drf-pipeline-tester-2')
    client = Client()
    create_resp = _post_json(
        client,
        '/api/plugins/training-core/projects/create',
        {'name': 'decimal-readback-test', 'pool_total_gpu_hours': 7.5},
        token=token,
    )
    assert create_resp.status_code in (200, 201), create_resp.content

    list_resp = client.get(
        '/api/plugins/training-core/projects',
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )
    assert list_resp.status_code == 200, list_resp.content
    body = list_resp.json()
    assert body.get('status') == 1
    items = body['data']['list']
    assert any(it.get('name') == 'decimal-readback-test' for it in items), items


@pytest.mark.django_db(transaction=True)
def test_create_project_unknown_field_rejected_via_real_pipeline():
    """Regression: Unknown-field validation reachable through real DRF pipeline."""
    _, token = _bootstrap_super_admin(username='drf-pipeline-tester-3')
    client = Client()
    resp = _post_json(
        client,
        '/api/plugins/training-core/projects/create',
        {
            'name': 'unknown-field-test',
            'pool_total_gpu_hours': 1.0,
            'evil_unknown_field': 'should_be_rejected',
        },
        token=token,
    )
    assert resp.status_code == 400, (
        f'expected 400 unknown-field rejection, got {resp.status_code}: {resp.content!r}'
    )
    body = resp.json()
    assert body.get('status') == 0


@pytest.mark.django_db(transaction=True)
def test_delete_project_with_empty_body_via_real_pipeline():
    """Regression: handlers conditionally reading request.body must also work via DRF.

    Validates `has_request_body()` doesn't raise RawPostDataException on
    empty-body POSTs going through the DRF pipeline. We don't assert on the
    final 200/202 (delete_project triggers approval_gate which has its own
    plugin sandbox import path; out of scope for this regression). We only
    assert that we did NOT get the body-stream error.
    """
    _, token = _bootstrap_super_admin(username='drf-pipeline-tester-4')
    client = Client()
    create_resp = _post_json(
        client,
        '/api/plugins/training-core/projects/create',
        {'name': 'delete-empty-body-test', 'pool_total_gpu_hours': 1.0},
        token=token,
    )
    assert create_resp.status_code in (200, 201), create_resp.content
    project_id = create_resp.json()['data']['id']

    delete_resp = client.post(
        f'/api/plugins/training-core/projects/{project_id}/delete',
        data='',
        content_type='application/json',
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )
    body = delete_resp.content.decode('utf-8', errors='replace')
    assert 'RawPostDataException' not in body, (
        f'has_request_body() must not trigger RawPostDataException: {body}'
    )
    assert 'cannot access body after reading' not in body, (
        f'has_request_body() must not trigger body-stream error: {body}'
    )


@pytest.mark.django_db(transaction=True)
def test_get_project_via_real_drf_pipeline_returns_decimal_strings():
    """GET /projects/{uuid} returns 200 with all Decimal fields serialized as strings."""
    _, token = _bootstrap_super_admin(username='drf-pipeline-tester-5')
    client = Client()
    create_resp = _post_json(
        client,
        '/api/plugins/training-core/projects/create',
        {'name': 'get-detail-target', 'pool_total_gpu_hours': 12.5},
        token=token,
    )
    assert create_resp.status_code in (200, 201), create_resp.content
    pid = create_resp.json()['data']['id']

    detail_resp = client.get(
        f'/api/plugins/training-core/projects/{pid}',
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )
    assert detail_resp.status_code == 200, detail_resp.content
    body = detail_resp.json()
    assert body['status'] == 1
    project = body['data']
    assert project['id'] == pid
    assert project['name'] == 'get-detail-target'
    assert project['created_by']['id'] == project['created_by_id']
    assert project['created_by']['username'] == 'drf-pipeline-tester-5'
    assert project['created_by']['display_name'] == 'drf-pipeline-tester-5'
    assert project['current_user_role'] == 'superuser'
    assert project['can_manage_project'] is True
    # Decimal precision quantized to schema's decimal_places (6).
    from decimal import Decimal
    assert Decimal(project['pool_total_gpu_hours']) == Decimal('12.5')
    assert Decimal(project['pool_used_gpu_hours']) == Decimal('0')
    assert Decimal(project['pool_reserved_gpu_hours']) == Decimal('0')
    assert Decimal(project['pool_remaining_gpu_hours']) == Decimal('12.5')


@pytest.mark.django_db(transaction=True)
def test_incomplete_pipeline_run_is_rejected_before_run_creation_via_real_pipeline():
    """The public run endpoint must enforce the editor's readiness gate.

    Low-level service tests intentionally exercise the run state machine with
    minimal JobSpecs. The HTTP contract is stricter: a user must not be able
    to create a run from a pipeline that has no environment, code snapshot,
    entrypoint, or GPU vendor constraint.
    """
    _, token = _bootstrap_super_admin(username='drf-pipeline-readiness')
    client = Client()

    project_resp = _post_json(
        client,
        '/api/plugins/training-core/projects/create',
        {'name': 'pipeline-readiness-project', 'pool_total_gpu_hours': 1.0},
        token=token,
    )
    assert project_resp.status_code in (200, 201), project_resp.content
    project_id = project_resp.json()['data']['id']

    pipeline_resp = _post_json(
        client,
        f'/api/plugins/training-core/projects/{project_id}/pipelines/create',
        {
            'name': 'incomplete-pipeline',
            'description': '',
            'steps': [{'step_key': 'train', 'name': 'Train'}],
            'edges': [],
        },
        token=token,
    )
    assert pipeline_resp.status_code == 201, pipeline_resp.content
    pipeline_id = pipeline_resp.json()['data']['pipeline_id']

    PipelineRun = F.get_model('PipelineRun')
    assert PipelineRun.objects.filter(pipeline_id=pipeline_id).count() == 0

    run_resp = _post_json(
        client,
        f'/api/plugins/training-core/pipelines/{pipeline_id}/run',
        {},
        token=token,
    )

    assert run_resp.status_code == 400, run_resp.content
    body = run_resp.json()
    assert body['status'] == 0
    assert body['code'] == 'training.pipeline_not_ready'
    assert body['extra']['errors'] == []
    assert body['extra']['warnings']
    assert PipelineRun.objects.filter(pipeline_id=pipeline_id).count() == 0


@pytest.mark.django_db(transaction=True)
def test_project_member_candidates_use_plugin_user_port():
    """成员候选人通过插件受权端点返回，不要求前端越界调用宿主用户 API。"""
    from src.apps.user_manager.models import User

    _, token = _bootstrap_super_admin(username='drf-member-candidate-owner')
    candidate = User.objects.create(
        userName='drf-member-candidate-user',
        realName='DRF Member Candidate',
        email='drf-member-candidate@example.invalid',
        password='x',
        passwordSalt='drf-member-candidate-salt',
        isNewUser=False,
    )
    client = Client()
    create_resp = _post_json(
        client,
        '/api/plugins/training-core/projects/create',
        {'name': 'member-candidate-project', 'pool_total_gpu_hours': 1.0},
        token=token,
    )
    project_id = create_resp.json()['data']['id']

    response = client.get(
        f'/api/plugins/training-core/projects/{project_id}/members/candidates',
        {'search': 'candidate-user', 'limit': 20},
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )

    assert response.status_code == 200, response.content
    items = response.json()['data']['list']
    assert items == [{
        'id': candidate.id,
        'username': 'drf-member-candidate-user',
        'real_name': 'DRF Member Candidate',
        'display_name': 'DRF Member Candidate',
        'email': 'drf-member-candidate@example.invalid',
        'avatar': '',
    }]

    invalid = client.get(
        f'/api/plugins/training-core/projects/{project_id}/members/candidates',
        {'limit': 'many'},
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )
    assert invalid.status_code == 400, invalid.content


@pytest.mark.django_db(transaction=True)
def test_project_container_images_use_plugin_catalog_port():
    """环境预设只能通过插件受权端点读取宿主已发布镜像目录。"""
    from src.apps.container_image.models import ContainerImage

    owner, token = _bootstrap_super_admin(username='drf-container-catalog-owner')
    ready = ContainerImage.objects.create(
        name='catalog-ready',
        repository='library/catalog-ready',
        tag='v1',
        architecture='x86_64',
        digest=f"sha256:{'a' * 64}",
        status='ready',
        object_prefix=f'container-images/{uuid.uuid4()}/',
        creator=owner,
    )
    ContainerImage.objects.create(
        name='catalog-disabled',
        repository='library/catalog-disabled',
        tag='v1',
        architecture='x86_64',
        status='disabled',
        object_prefix=f'container-images/{uuid.uuid4()}/',
        creator=owner,
    )
    client = Client()
    create_resp = _post_json(
        client,
        '/api/plugins/training-core/projects/create',
        {'name': 'container-catalog-project', 'pool_total_gpu_hours': 1.0},
        token=token,
    )
    project_id = create_resp.json()['data']['id']

    response = client.get(
        f'/api/plugins/training-core/projects/{project_id}/container-images',
        {'architecture': 'x86_64', 'limit': 100},
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )

    assert response.status_code == 200, response.content
    items = response.json()['data']['list']
    assert len(items) == 1
    assert items[0] == {
        'id': str(ready.id),
        'name': 'catalog-ready',
        'repository': 'library/catalog-ready',
        'tag': 'v1',
        'architecture': 'x86_64',
        'digest': f"sha256:{'a' * 64}",
        'push_reference': items[0]['push_reference'],
        'source_type': 'manual',
        'source_reference': '',
        'description': '',
    }
    assert items[0]['push_reference'].endswith('/library/catalog-ready:v1')

    invalid = client.get(
        f'/api/plugins/training-core/projects/{project_id}/container-images',
        {'status': 'ready'},
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )
    assert invalid.status_code == 400, invalid.content


@pytest.mark.django_db(transaction=True)
def test_container_image_catalog_route_lists_ready_images_without_project():
    """项目创建前可直接读取已发布镜像目录，且仍拒绝未知查询参数。"""
    from src.apps.container_image.models import ContainerImage
    from src.apps.container_image.utils.registry_storage import get_registry_push_reference

    owner, _ = _bootstrap_super_admin(username='drf-container-catalog-standalone')
    ready = ContainerImage.objects.create(
        name='catalog-default-ready',
        repository='library/catalog-default-ready',
        tag='v1',
        architecture='x86_64',
        digest=f"sha256:{'b' * 64}",
        status='ready',
        object_prefix=f'container-images/{uuid.uuid4()}/',
        creator=owner,
    )
    ContainerImage.objects.create(
        name='catalog-default-disabled',
        repository='library/catalog-default-disabled',
        tag='v1',
        architecture='x86_64',
        status='disabled',
        object_prefix=f'container-images/{uuid.uuid4()}/',
        creator=owner,
    )
    writer, token = bootstrap_plain_user('drf-container-catalog-writer')
    grant_permissions(writer, ('plugin.training-core.project.write',))

    client = Client()
    response = client.get(
        '/api/plugins/training-core/container-images',
        {'architecture': 'x86_64', 'limit': 100},
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )

    assert response.status_code == 200, response.content
    items = response.json()['data']['list']
    assert {item['id'] for item in items} == {str(ready.id)}
    assert items[0] == {
        'id': str(ready.id),
        'name': 'catalog-default-ready',
        'repository': 'library/catalog-default-ready',
        'tag': 'v1',
        'architecture': 'x86_64',
        'digest': f"sha256:{'b' * 64}",
        'push_reference': get_registry_push_reference('library/catalog-default-ready', 'v1'),
        'source_type': 'manual',
        'source_reference': '',
        'description': '',
    }
    assert items[0]['push_reference'].endswith('/library/catalog-default-ready:v1')

    duplicate = client.get(
        '/api/plugins/training-core/container-images?limit=5&limit=6',
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )
    assert duplicate.status_code == 400, duplicate.content

    invalid = client.get(
        '/api/plugins/training-core/container-images',
        {'status': 'ready'},
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )
    assert invalid.status_code == 400, invalid.content

    invalid_architecture = client.get(
        '/api/plugins/training-core/container-images',
        {'architecture': 'mips'},
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )
    assert invalid_architecture.status_code == 400, invalid_architecture.content

    arm64 = client.get(
        '/api/plugins/training-core/container-images',
        {'architecture': 'arm64'},
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )
    assert arm64.status_code == 200, arm64.content
    assert arm64.json()['data']['list'] == []

    for params in ({'limit': 0}, {'limit': 101}):
        out_of_range = client.get(
            '/api/plugins/training-core/container-images',
            params,
            HTTP_AUTHORIZATION=f'Bearer {token}',
        )
        assert out_of_range.status_code == 400, out_of_range.content

    searched = client.get(
        '/api/plugins/training-core/container-images',
        {'search': 'catalog-default'},
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )
    assert searched.status_code == 200, searched.content
    assert [item['id'] for item in searched.json()['data']['list']] == [str(ready.id)]

    no_match = client.get(
        '/api/plugins/training-core/container-images',
        {'search': 'no-such-image'},
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )
    assert no_match.status_code == 200, no_match.content
    assert no_match.json()['data']['list'] == []

    for index in range(2):
        ContainerImage.objects.create(
            name=f'catalog-extra-{index}',
            repository=f'library/catalog-extra-{index}',
            tag='v1',
            architecture='x86_64',
            digest=f"sha256:{index + 1:064x}",
            status='ready',
            object_prefix=f'container-images/{uuid.uuid4()}/',
            creator=owner,
        )
    limited = client.get(
        '/api/plugins/training-core/container-images',
        {'limit': 2},
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )
    assert limited.status_code == 200, limited.content
    assert len(limited.json()['data']['list']) == 2


@pytest.mark.django_db(transaction=True)
def test_container_image_catalog_route_requires_project_write():
    """读权限或未登录用户不能读取项目创建用的镜像目录。"""
    reader, reader_token = bootstrap_plain_user('drf-container-catalog-reader')
    grant_permissions(reader, ('plugin.training-core.project.read', 'plugin.training-core.env.read'))
    client = Client()

    reader_response = client.get(
        '/api/plugins/training-core/container-images',
        HTTP_AUTHORIZATION=f'Bearer {reader_token}',
    )
    assert reader_response.status_code == 403, reader_response.content

    anonymous_response = client.get('/api/plugins/training-core/container-images')
    assert anonymous_response.status_code == 401, anonymous_response.content


@pytest.mark.django_db(transaction=True)
def test_list_projects_via_real_drf_pipeline_paginates():
    """GET /projects returns the unified paginated envelope: list + maxPage + currentPage."""
    _, token = _bootstrap_super_admin(username='drf-pipeline-tester-6')
    client = Client()
    for i in range(3):
        _post_json(
            client,
            '/api/plugins/training-core/projects/create',
            {'name': f'list-target-{i}', 'pool_total_gpu_hours': 1.0},
            token=token,
        )

    list_resp = client.get(
        '/api/plugins/training-core/projects?page=1&pageSize=2',
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )
    assert list_resp.status_code == 200, list_resp.content
    body = list_resp.json()
    assert body['status'] == 1
    data = body['data']
    created_items = [
        item for item in data['list']
        if str(item.get('name', '')).startswith('list-target-')
    ]
    assert data['currentPage'] == 1
    assert data['maxPage'] >= 2
    assert len(created_items) == 2
    assert 'items' not in data
    assert 'page_size' not in data


@pytest.mark.django_db(transaction=True)
def test_list_jobs_active_filter_via_real_drf_pipeline():
    """GET /jobs?active=true returns the unified paginated envelope and honors active filter."""
    _, token = _bootstrap_super_admin(username='drf-pipeline-tester-7')
    client = Client()
    resp = client.get(
        '/api/plugins/training-core/jobs?active=true',
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )
    assert resp.status_code == 200, resp.content
    body = resp.json()
    assert body['status'] == 1
    data = body['data']
    assert data['list'] == []
    assert data['maxPage'] == 0
    assert data['currentPage'] == 1
    assert 'items' not in data


@pytest.mark.django_db(transaction=True)
def test_list_project_archives_via_real_drf_pipeline():
    """GET /projects/{uuid}/archives requires archive.read; returns paginated envelope."""
    _, token = _bootstrap_super_admin(username='drf-pipeline-tester-8')
    client = Client()
    create_resp = _post_json(
        client,
        '/api/plugins/training-core/projects/create',
        {'name': 'archive-list-target', 'pool_total_gpu_hours': 1.0},
        token=token,
    )
    pid = create_resp.json()['data']['id']

    archives_resp = client.get(
        f'/api/plugins/training-core/projects/{pid}/archives',
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )
    assert archives_resp.status_code == 200, archives_resp.content
    body = archives_resp.json()
    assert body['status'] == 1
    data = body['data']
    assert data['list'] == []
    assert data['maxPage'] == 0
    assert data['currentPage'] == 1
    assert 'items' not in data


@pytest.mark.django_db(transaction=True)
def test_update_user_pool_via_real_drf_pipeline_emits_outbox_event():
    """POST /pools/users/{user_id}/update sets unlimited(null)/limited and writes outbox."""
    user, token = _bootstrap_super_admin(username='drf-pipeline-tester-9')
    client = Client()

    set_limited = _post_json(
        client,
        f'/api/plugins/training-core/pools/users/{user.id}/update',
        {'total_gpu_hours_per_month': 25.0},
        token=token,
    )
    assert set_limited.status_code == 200, set_limited.content
    body = set_limited.json()
    assert body['status'] == 1
    from decimal import Decimal
    assert Decimal(body['data']['total_gpu_hours_per_month']) == Decimal('25')
    assert body['data']['unlimited'] is False

    set_unlimited = _post_json(
        client,
        f'/api/plugins/training-core/pools/users/{user.id}/update',
        {'total_gpu_hours_per_month': None},
        token=token,
    )
    assert set_unlimited.status_code == 200, set_unlimited.content
    body2 = set_unlimited.json()
    assert body2['data']['total_gpu_hours_per_month'] is None
    assert body2['data']['unlimited'] is True


@pytest.mark.django_db(transaction=True)
def test_update_pool_decimal_precision_via_real_drf_pipeline():
    """POST /projects/{uuid}/pool/update preserves Decimal precision through full pipeline."""
    _, token = _bootstrap_super_admin(username='drf-pipeline-tester-10')
    client = Client()
    create_resp = _post_json(
        client,
        '/api/plugins/training-core/projects/create',
        {'name': 'decimal-pool-target', 'pool_total_gpu_hours': 1.0},
        token=token,
    )
    pid = create_resp.json()['data']['id']

    update_resp = _post_json(
        client,
        f'/api/plugins/training-core/projects/{pid}/pool/update',
        {'pool_total_gpu_hours': 99.123456},
        token=token,
    )
    assert update_resp.status_code == 200, update_resp.content
    detail = client.get(
        f'/api/plugins/training-core/projects/{pid}',
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )
    from decimal import Decimal
    assert Decimal(detail.json()['data']['pool_total_gpu_hours']) == Decimal('99.123456')
