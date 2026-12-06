"""任务生命周期入口的真实路由、权限与幂等验证。"""
from __future__ import annotations

import json
import uuid
from decimal import Decimal

import pytest
from django.test import Client

import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, bootstrap_super_admin, get_with_token, grant_permissions, post_json

pytestmark = [pytest.mark.security, pytest.mark.django_db(transaction=True)]


def test_lifecycle_routes_roles_resubmission_replay_and_cancel_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    """隔离库核对管理员与成员重试/克隆、跨项目拒绝及停止空请求体契约。"""
    F.bind_declared_worker_plugin(monkeypatch)
    from backend.services.submission import SubmissionService
    from backend.services.settlement import SettlementService

    owner, admin = bootstrap_super_admin('p05-lifecycle-admin')
    member, member_token = bootstrap_plain_user('p05-lifecycle-member')
    outsider, outsider_token = bootstrap_plain_user('p05-lifecycle-outsider')
    denied, denied_token = bootstrap_plain_user('p05-lifecycle-denied')
    for user in (member, outsider):
        grant_permissions(user, ('plugin.training-core.job.read', 'plugin.training-core.job.submit', 'plugin.training-core.job.cancel'))
        F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=owner.id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=owner.id)
    for user in (member, denied):
        F.add_member(project.id, user.id, 'viewer')
    source = SubmissionService.submit(F.actor(owner.id, is_superuser=True), F.make_job_spec(
        project_id=project.id, experiment_id=experiment.id, env_version_id=env.id,
    ))
    jobs = F.get_model('TrainingJob')
    jobs.objects.filter(id=source.job_id).update(state='running')
    SettlementService.settle(caller_plugin_id='training-scheduler', actor=F.actor(owner.id, is_superuser=True),
                             job_id=source.job_id, actual_gpu_hours=Decimal('0.5'), outcome='failed')
    base = f'/api/plugins/training-core/jobs/{source.job_id}'
    before = jobs.objects.count()
    for kind in ('retry', 'clone'):
        forbidden = post_json(Client(), f'{base}/{kind}', {}, token=outsider_token)
        assert forbidden.status_code == 403 and forbidden.json()['code'] == 'training.idor'
        assert post_json(Client(), f'{base}/{kind}', {}, token=denied_token).status_code == 403
        missing = post_json(Client(), f'/api/plugins/training-core/jobs/{uuid.uuid4()}/{kind}', {}, token=admin)
        assert missing.status_code == 404
    assert jobs.objects.count() == before

    member_child = ''
    for kind in ('retry', 'clone'):
        for identity, token in (('admin', admin), ('member', member_token)):
            body = {'idempotency_key': f'p05-{kind}-{identity}'}
            if kind == 'clone':
                body['entrypoint'] = 'clone.py'
            first = post_json(Client(), f'{base}/{kind}', body, token=token)
            again = post_json(Client(), f'{base}/{kind}', body, token=token)
            assert first.status_code == 201, first.content
            assert again.status_code == 200, again.content
            child = first.json()['data']['job_id']
            assert again.json()['data']['job_id'] == child
            assert again.json()['data']['idempotency_replay'] is True
            detail = get_with_token(Client(), f'/api/plugins/training-core/jobs/{child}', token=token)
            assert detail.status_code == 200
            payload = detail.json()['data']
            assert payload['project_id'] == str(project.id)
            assert payload['experiment_id'] == str(experiment.id)
            assert payload['derived_from_job_id'] == source.job_id
            assert payload['lineage_kind'] == kind
            if identity == 'member':
                member_child = child
    assert jobs.objects.count() == before + 4
    events = F.get_model('JobOutboxEvent')
    assert events.objects.filter(event_type='training.job.submitted').count() == before + 4

    cancel = f'/api/plugins/training-core/jobs/{member_child}/cancel'
    for body in ({'user_id': owner.id}, [], 'bad', 1):
        response = Client().post(cancel, data=json.dumps(body), content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {member_token}')
        assert response.status_code == 400, response.content
        assert response.json()['status'] == (0 if isinstance(body, dict) else -1)
        if isinstance(body, dict):
            assert response.json()['code'] == 'training.unknown_fields'
        assert response.json()['message']
    assert jobs.objects.get(id=member_child).state == 'queued'
    assert post_json(Client(), cancel, {}, token=denied_token).status_code == 403
    forbidden = post_json(Client(), cancel, {}, token=outsider_token)
    assert forbidden.status_code == 403 and forbidden.json()['code'] == 'training.idor'
    for _ in range(2):
        response = post_json(Client(), cancel, {}, token=member_token)
        assert response.status_code == 200, response.content
        assert response.json()['data']['state'] == 'cancelled'
    assert jobs.objects.get(id=member_child).state == 'cancelled'
    assert events.objects.filter(aggregate_id=member_child, event_type='training.job.cancelled').count() == 1
    assert jobs.objects.count() == before + 4
