"""HPO 真实 HTTP 路由的参数校验、状态机与项目隔离测试。"""

from __future__ import annotations

import importlib

import pytest
from django.test import Client

import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, get_with_token, grant_permissions, post_json


def _bind_runtime(monkeypatch: pytest.MonkeyPatch):
    """把 HPO 服务与控制器绑定到声明数据上下文的 worker 插件。

    Args:
        monkeypatch: pytest 打桩夹具。

    Returns:
        已绑定的 worker 插件实例。
    """
    plugin = F.bind_declared_data_context(F.bind_sdk_context(F.DeclaredWorkerPlugin()))
    service = importlib.import_module('plugins.training-core.backend.services.hpo')
    controller = importlib.import_module('plugins.training-core.backend.services.hpo_controller')
    monkeypatch.setattr(service, '_get_plugin', lambda: plugin)
    monkeypatch.setattr(controller, '_get_plugin', lambda: plugin)
    return plugin


@pytest.mark.django_db(transaction=True)
def test_hpo_routes_validate_state_and_enforce_project_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未知字段与错误类型 400，跨项目访问 403/404，状态迁移按序生效。"""
    owner, owner_token = bootstrap_plain_user('hpo-http-owner')
    outsider, outsider_token = bootstrap_plain_user('hpo-http-outsider')
    no_permission, no_permission_token = bootstrap_plain_user('hpo-http-no-permission')
    permissions = (
        'plugin.training-core.hpo.read',
        'plugin.training-core.hpo.write',
    )
    grant_permissions(owner, permissions, role_key=f'hpo-http-owner-{owner.id}')
    grant_permissions(outsider, permissions, role_key=f'hpo-http-outsider-{outsider.id}')
    project = F.make_project(owner_user_id=owner.id, pool_total='100', threshold='100')
    F.add_member(project.id, no_permission.id)
    other = F.make_project(owner_user_id=outsider.id, pool_total='100', threshold='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=owner.id)
    _bind_runtime(monkeypatch)
    base = f'/api/plugins/training-core/projects/{project.id}/hpo-studies'

    unauthenticated = get_with_token(Client(), base)
    assert unauthenticated.status_code in {401, 403}
    permission_denied = get_with_token(Client(), base, token=no_permission_token)
    assert permission_denied.status_code == 403, permission_denied.content

    invalid = post_json(
        Client(), f'{base}/create',
        {
            'experiment_id': str(experiment.id), 'name': 'http-study-invalid',
            'search_space': {'lr': {'type': 'const', 'val': 0.1}},
            'job_template': {'entrypoint': 'train.py'}, 'unknown': True,
        },
        token=owner_token,
    )
    assert invalid.status_code == 400, invalid.content
    wrong_type = post_json(
        Client(), f'{base}/create',
        {
            'experiment_id': str(experiment.id), 'name': 'http-study-wrong-type',
            'max_trials': True,
            'search_space': {'lr': {'type': 'const', 'val': 0.1}},
            'job_template': {'entrypoint': 'train.py'},
        },
        token=owner_token,
    )
    assert wrong_type.status_code == 400, wrong_type.content

    template = F.make_hpo_job_template(project_id=project.id, created_by_id=owner.id)
    template.pop('code_snapshot_id', None)
    created_response = post_json(
        Client(), f'{base}/create',
        {
            'experiment_id': str(experiment.id), 'name': 'http-study',
            'max_trials': 2, 'max_concurrent_trials': 1,
            'search_space': {'lr': {'type': 'const', 'val': 0.1}},
            'job_template': template,
        },
        token=owner_token,
    )
    assert created_response.status_code == 201, created_response.content
    study = created_response.json()['data']
    study_base = f'{base}/{study["id"]}'

    listed = get_with_token(Client(), base, token=owner_token)
    assert listed.status_code == 200, listed.content
    assert listed.json()['data'][0]['id'] == study['id']

    detail = get_with_token(Client(), study_base, token=owner_token)
    assert detail.status_code == 200, detail.content
    assert detail.json()['data']['project_id'] == str(project.id)
    missing = get_with_token(
        Client(), f'{base}/00000000-0000-4000-8000-000000000099', token=owner_token,
    )
    assert missing.status_code == 404, missing.content

    cross_member = get_with_token(Client(), study_base, token=outsider_token)
    assert cross_member.status_code == 403, cross_member.content
    forged_project = get_with_token(
        Client(),
        f'/api/plugins/training-core/projects/{other.id}/hpo-studies/{study["id"]}',
        token=outsider_token,
    )
    assert forged_project.status_code == 404, forged_project.content

    started = post_json(Client(), f'{study_base}/start', {}, token=owner_token)
    assert started.status_code == 200, started.content
    assert started.json()['data']['state'] == 'running'
    paused = post_json(Client(), f'{study_base}/pause', {}, token=owner_token)
    assert paused.status_code == 200, paused.content
    assert paused.json()['data']['state'] == 'paused'
    trials = get_with_token(Client(), f'{study_base}/trials', token=owner_token)
    assert trials.status_code == 200, trials.content
    assert trials.json()['data'] == []
    cancelled = post_json(Client(), f'{study_base}/cancel', {}, token=owner_token)
    assert cancelled.status_code == 200, cancelled.content
    assert cancelled.json()['data']['state'] == 'cancelled'
