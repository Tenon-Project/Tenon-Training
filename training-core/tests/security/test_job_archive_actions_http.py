"""任务列表能力位与归档接口的角色边界、幂等及状态机校验。"""

from __future__ import annotations

import uuid
import pytest
from django.test import Client
import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, bootstrap_super_admin, grant_permissions, get_with_token, post_json

pytestmark = [pytest.mark.security, pytest.mark.django_db(transaction=True)]

@pytest.fixture(autouse=True)
def declared_plugin(monkeypatch: pytest.MonkeyPatch) -> None:
    """把插件绑定为声明式数据的工作队列适配器形态。"""
    F.bind_declared_worker_plugin(monkeypatch)

def resources():
    """构造超管、项目成员、外部用户与无权限用户，并提交一个训练任务。

    Returns:
        (所有者, 成员, 三个令牌, 项目, 实验, 任务 ID) 九元组。
    """
    from backend.services.submission import SubmissionService
    owner, admin_token = bootstrap_super_admin('p03-job-owner')
    member, member_token = bootstrap_plain_user('p03-job-member')
    outsider, outsider_token = bootstrap_plain_user('p03-job-outsider')
    _, denied_token = bootstrap_plain_user('p03-job-denied')
    for user in [member, outsider]:
        grant_permissions(user, ('plugin.training-core.job.read', 'plugin.training-core.job.submit'))
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=owner.id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=owner.id)
    F.get_model('ProjectMember').objects.create(project_id=project.id, user_id=member.id, role='viewer')
    result = SubmissionService.submit(F.actor(owner.id), F.make_job_spec(project_id=project.id, experiment_id=experiment.id, env_version_id=env.id))
    return owner, member, admin_token, member_token, outsider_token, denied_token, project, experiment, result.job_id

def test_list_capability_matches_owner_member_terminal_and_archive() -> None:
    """列表的归档能力位与诊断摘要按所有者、终态、项目角色逐级判定且不泄漏正文。"""
    from backend.models import JobState
    _, member, admin, token, outsider, denied, project, exp, job_id = resources()
    model = F.get_model('TrainingJob')
    url = f'/api/plugins/training-core/jobs?experiment_id={exp.id}'
    for severity in ('error', 'warning'):
        F.get_model('TrainingFailureDiagnosis').objects.create(
            id=uuid.uuid4(), job_id=job_id, project_id=project.id,
            code=f'private-{severity}', title='Private diagnosis', severity=severity, summary='private-diagnosis-body',
        )
    for credential in [admin, token]:
        response = get_with_token(Client(), url, token=credential)
        assert response.status_code == 200
        assert response.json()['data']['list'][0]['can_archive'] is False
        assert response.json()['data']['list'][0]['diagnosis_count'] == 0
    model.objects.filter(id=job_id).update(state=JobState.FAILED)
    for credential in (admin, token):
        response = get_with_token(Client(), url, token=credential)
        row = response.json()['data']['list'][0]
        assert row['diagnosis_available'] is True and row['diagnosis_count'] == 2 and row['diagnosis_severity'] == 'error'
        assert b'private-diagnosis-body' not in response.content
        detail = get_with_token(Client(), f'/api/plugins/training-core/jobs/{job_id}', token=credential)
        assert detail.status_code == 200 and detail.json()['data']['diagnosis_count'] == 2
    assert get_with_token(Client(), f'/api/plugins/training-core/jobs/{job_id}?diagnosis_count=0', token=admin).status_code == 400
    assert get_with_token(Client(), url, token=admin).json()['data']['list'][0]['can_archive'] is True
    assert get_with_token(Client(), url, token=token).json()['data']['list'][0]['can_archive'] is False
    model.objects.filter(id=job_id).update(submitted_by_user_id=member.id)
    assert get_with_token(Client(), url, token=token).json()['data']['list'][0]['can_archive'] is True
    F.get_model('ProjectMember').objects.filter(project_id=project.id, user_id=member.id).update(role='admin')
    model.objects.filter(id=job_id).update(submitted_by_user_id=99999)
    assert get_with_token(Client(), url, token=token).json()['data']['list'][0]['can_archive'] is True
    hidden = get_with_token(Client(), url, token=outsider)
    assert hidden.status_code == 200
    assert hidden.json()['data']['list'] == []
    assert hidden.json()['data']['maxPage'] == 0
    assert get_with_token(Client(), url, token=denied).status_code == 403

def test_archive_unknown_body_and_three_role_boundaries() -> None:
    """归档接口拒绝未知请求体与非授权角色，管理员重复归档幂等。"""
    from backend.models import JobState
    _, _, admin, member, outsider, denied, _, _, job_id = resources()
    model = F.get_model('TrainingJob')
    model.objects.filter(id=job_id).update(state=JobState.FAILED)
    url = f'/api/plugins/training-core/jobs/{job_id}/archive'
    client = Client()
    invalid = post_json(client, url, {'unexpected': True}, token=admin)
    assert invalid.status_code == 400
    assert invalid.json()['code'] == 'training.unknown_fields'
    for token in [member, outsider, denied]:
        assert post_json(client, url, {}, token=token).status_code == 403
    assert model.objects.get(id=job_id).archived_at is None
    assert post_json(client, f'/api/plugins/training-core/jobs/{uuid.uuid4()}/archive', {}, token=admin).status_code == 404
    first = post_json(client, url, {}, token=admin)
    assert first.status_code == 200
    stamp = first.json()['data']['archived_at']
    repeated = post_json(client, url, {}, token=admin)
    assert repeated.status_code == 200
    assert repeated.json()['data']['archived_at'] == stamp
    assert model.objects.filter(id=job_id).count() == 1

def test_active_archive_rejected_without_mutation() -> None:
    """任务仍在运行时归档被拒（409），且不留任何字段变更。"""
    _, _, admin, _, _, _, _, _, job_id = resources()
    response = post_json(Client(), f'/api/plugins/training-core/jobs/{job_id}/archive', {}, token=admin)
    assert response.status_code == 409
    assert F.get_model('TrainingJob').objects.get(id=job_id).archived_at is None

@pytest.mark.parametrize('query', ['extra=1', 'page=1&page=2', 'page=bad', 'pageSize=201', 'state=future', 'active=maybe', 'include_archived=maybe', 'project_id=bad', 'experiment_id=bad', 'node_uuid=bad'])
def test_job_list_query_rejects_untyped_values(query: str) -> None:
    """任务列表查询的未知字段与未定型取值一律 400。"""
    _, token = bootstrap_super_admin('p03-query-owner')
    response = get_with_token(Client(), '/api/plugins/training-core/jobs?' + query, token=token)
    assert response.status_code == 400
    assert response.json()['status'] == 0
    assert response.json()['code'] in {'training.unknown_fields', 'training.validation_error'}
