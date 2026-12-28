"""任务日志流票据接口的输入校验、权限门与流标识契约测试。"""

from __future__ import annotations

import json
import uuid

import pytest
from django.test import Client
import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, bootstrap_super_admin, grant_permissions, post_json

pytestmark = [pytest.mark.security, pytest.mark.django_db(transaction=True)]


@pytest.fixture(autouse=True)
def declared_plugin(monkeypatch: pytest.MonkeyPatch) -> None:
    """沿用声明式数据和工作队列测试适配器。"""
    F.bind_declared_worker_plugin(monkeypatch)


@pytest.mark.parametrize('body', [{'unknown': True}, [], 'invalid', 2])
def test_ticket_rejects_unknown_or_non_object_body_before_service(body: object) -> None:
    """畸形输入必须返回统一400且不能申请票据或写任务。"""
    _, token = bootstrap_super_admin('p05-log-parser')
    jobs = F.get_model('TrainingJob')
    before = jobs.objects.count()
    response = Client().post(
        f'/api/plugins/training-core/jobs/{uuid.uuid4()}/log-stream-ticket',
        data=json.dumps(body), content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {token}',
    )
    assert response.status_code == 400
    assert response.json()['status'] in {0, -1}
    assert response.json()['message']
    assert 'data' not in response.json() or not response.json()['data']
    if isinstance(body, dict):
        assert response.json()['code'] == 'training.unknown_fields'
    assert jobs.objects.count() == before


def test_ticket_rejects_query_and_preserves_permission_gate() -> None:
    """未知查询被拒绝，无权限身份在服务调用前保持403。"""
    _, admin = bootstrap_super_admin('p05-log-query')
    _, denied = bootstrap_plain_user('p05-log-denied')
    url = f'/api/plugins/training-core/jobs/{uuid.uuid4()}/log-stream-ticket'
    response = post_json(Client(), url + '?unknown=1', {}, token=admin)
    assert response.status_code == 400
    assert response.json()['code'] == 'training.unknown_fields'
    assert post_json(Client(), url, {}, token=denied).status_code == 403


def test_ticket_empty_body_keeps_authenticated_actor_and_job_id() -> None:
    """合法空对象继续传递最终用户身份与任务ID，重复读取不写任务。"""
    from backend.services.submission import SubmissionService
    owner, admin = bootstrap_super_admin('p05-log-owner')
    user, token = bootstrap_plain_user('p05-log-member')
    outsider, outsider_token = bootstrap_plain_user('p05-log-outsider')
    for actor in (user, outsider):
        grant_permissions(actor, ('plugin.training-core.job.read',))
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=owner.id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=owner.id)
    F.get_model('ProjectMember').objects.create(project_id=project.id, user_id=user.id, role='viewer')
    result = SubmissionService.submit(F.actor(owner.id), F.make_job_spec(project_id=project.id, experiment_id=experiment.id, env_version_id=env.id))
    job_id = result.job_id
    url = f'/api/plugins/training-core/jobs/{job_id}/log-stream-ticket'
    for stream in ('stdout', 'stderr', 'all'):
        for credential in (admin, token, token):
            response = post_json(Client(), url, {} if stream == 'stdout' else {'stream': stream}, token=credential)
            assert response.status_code == 200
            assert response.json()['status'] == 1
            assert response.json()['data']['stream_id'] == f'jobs/{job_id}/{stream}'
        forbidden = post_json(Client(), url, {'stream': stream}, token=outsider_token)
        assert forbidden.status_code == 403
        assert forbidden.json()['code'] == 'training.idor'
    for stream in ('terminal', True, [], 2):
        invalid = post_json(Client(), url, {'stream': stream}, token=admin)
        assert invalid.status_code == 400
        assert invalid.json()['code'] == 'training.validation_error'
    missing = post_json(Client(), f'/api/plugins/training-core/jobs/{uuid.uuid4()}/log-stream-ticket', {}, token=admin)
    assert missing.status_code == 404
