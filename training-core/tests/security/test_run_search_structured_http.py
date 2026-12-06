"""Pydantic 结构化运行搜索真实 HTTP 安全测试。"""
from __future__ import annotations

import importlib
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

from django.test import Client, override_settings
import pytest

import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, bootstrap_super_admin, get_with_token, grant_permissions, post_json


@pytest.mark.django_db(transaction=True)
@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache', 'LOCATION': 'run-search-http'}})
def test_structured_run_search_http_validates_and_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    """POST 搜索必须经过真实路由、Pydantic 校验和数据库过滤。"""
    user, token = bootstrap_plain_user(username='run-search-structured')
    grant_permissions(user, ('plugin.training-core.tracking.read',))
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=user.id)
    env_version = F.make_env_preset_version(project_id=project.id, created_by_id=user.id)
    api_module = importlib.import_module('plugins.training-core.backend.api.tracking')
    audit = MagicMock()
    monkeypatch.setattr(api_module.experiment_service, '_get_plugin', lambda: SimpleNamespace(write_audit=audit))

    from backend.services.submission import SubmissionService
    from backend.services import tracking

    with F.sdk_call_context(
        caller_plugin_id='training-core',
        target_plugin_id='training-core',
        capability='worker',
        callable_name='test.run_search.seed',
    ):
        submitted = SubmissionService.submit(
            F.actor(user.id),
            F.make_job_spec(
                project_id=project.id,
                experiment_id=experiment.id,
                env_version_id=env_version.id,
            ),
        )
        run = tracking.start_run(
            F.actor(user.id),
            str(project.id),
            str(experiment.id),
            job_id=str(submitted.job_id),
            name='structured-http-run',
            framework='pytorch',
            params={'lr': 0.01},
            tags={'stage': 'prod'},
        )
        tracking.flush_run(
            F.actor(user.id),
            str(run['id']),
            batch_id='structured-http-batch',
            metrics=[{'name': 'loss', 'value': '0.25', 'step': 10, 'rank': 0}],
        )

    response = post_json(
        Client(),
        f'/api/plugins/training-core/projects/{project.id}/runs/search',
        {
            'frameworks': ['pytorch'],
            'params': {'lr': {'operator': 'gte', 'value': 0.01}},
            'metrics': {'loss': {'operator': 'lt', 'value': 0.5, 'aggregation': 'last'}},
            'tags': {'stage': {'operator': 'eq', 'value': 'prod'}},
        },
        token=token,
    )

    assert response.status_code == 200, response.content
    data = response.json()['data']
    assert data['total'] == 1
    assert data['items'][0]['id'] == str(run['id'])

    list_response = get_with_token(
        Client(),
        f'/api/plugins/training-core/projects/{project.id}/runs/search'
        f'?experiment_id={experiment.id}&text=STRUCTURED&limit=1&offset=0',
        token=token,
    )
    assert list_response.status_code == 200, list_response.content
    list_data = list_response.json()['data']
    assert list_data['total'] == 1
    assert list_data['limit'] == 1
    assert list_data['offset'] == 0
    assert list_data['items'][0]['id'] == str(run['id'])

    context_path = f'/api/plugins/training-core/experiments/{experiment.id}/tracking-context'
    context = get_with_token(Client(), context_path, token=token)
    assert context.status_code == 200, context.content
    assert context.json()['data'] == {'id': str(experiment.id), 'project_id': str(project.id), 'name': experiment.name}
    audit.assert_called_once_with(user.id, 'training.tracking.context.read', 'TrainingTracking', f'project_id={project.id}; experiment_id={experiment.id}')
    assert get_with_token(Client(), f'/api/plugins/training-core/experiments/{experiment.id}', token=token).status_code == 403
    assert get_with_token(Client(), context_path, token=token).status_code == 200
    assert get_with_token(Client(), context_path + '?extra=1', token=token).status_code == 400
    invalid_context_body = Client().generic('GET', context_path, data='[]', content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {token}')
    assert invalid_context_body.status_code == 400, invalid_context_body.content
    assert get_with_token(Client(), f'/api/plugins/training-core/experiments/{uuid4()}/tracking-context', token=token).status_code == 404

    _, admin_token = bootstrap_super_admin('run-search-admin')
    admin_read = get_with_token(Client(), f'/api/plugins/training-core/projects/{project.id}/runs/search', token=admin_token)
    assert admin_read.status_code == 200, admin_read.content
    assert any(item['id'] == str(run['id']) for item in admin_read.json()['data']['items'])
    assert get_with_token(Client(), context_path, token=admin_token).status_code == 200
    assert audit.call_count == 3

    no_permission, no_permission_token = bootstrap_plain_user('run-search-no-permission')
    F.add_member(project.id, user_id=no_permission.id, role='viewer')
    outsider, outsider_token = bootstrap_plain_user('run-search-outsider')
    grant_permissions(outsider, ('plugin.training-core.tracking.read',))
    for denied_token in (no_permission_token, outsider_token):
        denied = get_with_token(Client(), f'/api/plugins/training-core/projects/{project.id}/runs/search', token=denied_token)
        assert denied.status_code == 403, denied.content
        assert denied.json()['status'] == 0
        assert str(run['id']) not in denied.content.decode()
        denied_context = get_with_token(Client(), context_path, token=denied_token)
        assert denied_context.status_code == 403, denied_context.content
        assert denied_context.json()['status'] == 0
        assert experiment.name not in denied_context.content.decode()
    assert audit.call_count == 3
    assert F.get_model('TrackingRun').objects.count() == 1

    for query in (
        'unexpected=true', 'limit=1&limit=2', 'experiment_id=bad-id',
        'limit=abc', 'limit=1.5', 'limit=0', 'limit=201', 'offset=-1',
        'sort_desc=maybe', 'sort_by=unknown',
    ):
        invalid_query = get_with_token(
            Client(),
            f'/api/plugins/training-core/projects/{project.id}/runs/search?{query}',
            token=token,
        )
        assert invalid_query.status_code == 400, (query, invalid_query.content)
        assert invalid_query.json()['status'] == 0
        assert invalid_query.json()['code'] in {'training.validation_error', 'training.unknown_fields'}

    sorted_list = get_with_token(
        Client(),
        f'/api/plugins/training-core/projects/{project.id}/runs/search?sort_by=name&sort_desc=false&limit=1',
        token=token,
    )
    assert sorted_list.status_code == 200, sorted_list.content
    assert sorted_list.json()['data']['sort_desc'] is False

    invalid_text = get_with_token(
        Client(),
        f'/api/plugins/training-core/projects/{project.id}/runs/search?text={"x" * 201}',
        token=token,
    )
    assert invalid_text.status_code == 400, invalid_text.content
    assert 'text' in str(invalid_text.json().get('message'))

    invalid = post_json(
        Client(),
        f'/api/plugins/training-core/projects/{project.id}/runs/search',
        {'params': {'lr': {'operator': 'gte', 'value': 0.01, 'unexpected': True}}},
        token=token,
    )
    assert invalid.status_code == 400, invalid.content
    assert 'unexpected' in str(invalid.json().get('message'))
