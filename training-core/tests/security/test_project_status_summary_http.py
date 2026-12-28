"""项目状态摘要 HTTP 边界：状态计数跨页准确、权限裁剪与未知查询字段拒绝。"""
from __future__ import annotations

from datetime import timedelta

import pytest
from django.test import Client
from django.utils import timezone

import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, bootstrap_super_admin, grant_permissions, get_with_token
from test_project_list_summaries import _make_job

pytestmark = [pytest.mark.security, pytest.mark.django_db(transaction=True)]


@pytest.fixture(autouse=True)
def declared_plugin(monkeypatch: pytest.MonkeyPatch) -> None:
    """绑定已声明的 worker 插件，供作业状态聚合读取插件配置。"""
    F.bind_declared_worker_plugin(monkeypatch)


def test_detail_status_counts_include_jobs_beyond_the_first_page() -> None:
    """验证项目详情的作业状态计数覆盖分页之外的作业，且无权限用户被拒绝。"""
    owner, root = bootstrap_super_admin('project-status-owner')
    member, reader = bootstrap_plain_user('project-status-reader')
    outsider, foreign = bootstrap_plain_user('project-status-foreign')
    _, denied = bootstrap_plain_user('project-status-denied')
    for user in (member, outsider):
        grant_permissions(user, ('plugin.training-core.project.read', 'plugin.training-core.job.read'))
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    F.add_member(project.id, member.id, role='viewer')
    experiment = F.make_experiment(project_id=project.id, created_by_id=owner.id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=owner.id)
    running = _make_job(project=project, exp=experiment, env=env, user_id=owner.id, state='running')
    F.get_model('TrainingJob').objects.filter(id=running.id).update(submitted_at=timezone.now() - timedelta(days=1))
    for _ in range(204):
        _make_job(project=project, exp=experiment, env=env, user_id=owner.id, state='completed')
    client = Client()
    url = f'/api/plugins/training-core/projects/{project.id}'
    for token in (root, reader):
        result = get_with_token(client, url, token=token)
        assert result.status_code == 200
        assert result.json()['data']['job_status_counts'] == {'running': 1, 'queued': 0, 'completed': 204, 'error': 0}
        assert result.json()['data']['project_status'] == 'running'
        list_data = get_with_token(client, '/api/plugins/training-core/projects', token=token).json()['data']['list']
        assert next(row for row in list_data if row['id'] == str(project.id))['project_status'] == 'running'
    page = get_with_token(client, f'/api/plugins/training-core/jobs?project_id={project.id}&pageSize=10', token=reader)
    assert page.status_code == 200 and page.json()['data']['total'] == 205
    assert all(row['state'] == 'completed' for row in page.json()['data']['list'])
    assert get_with_token(client, url, token=foreign).status_code == 403
    assert get_with_token(client, url, token=denied).status_code == 403
    assert get_with_token(client, url, token=reader).json()['data']['job_status_counts']['running'] == 1
    assert F.get_model('TrainingJob').objects.filter(project_id=project.id).count() == 205


def test_project_only_reader_has_no_job_counts_and_unknown_queries_are_rejected() -> None:
    """验证仅有项目读权限的用户不返回作业计数，且未知查询字段被拒绝。"""
    owner, root = bootstrap_super_admin('project-status-limited-owner')
    member, token = bootstrap_plain_user('project-status-limited-reader')
    grant_permissions(member, ('plugin.training-core.project.read',))
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    F.add_member(project.id, member.id, role='viewer')
    url = f'/api/plugins/training-core/projects/{project.id}'
    result = get_with_token(Client(), url, token=token)
    assert result.status_code == 200
    assert result.json()['data']['job_status_counts'] is None
    assert result.json()['data']['project_status'] is None
    rows = get_with_token(Client(), '/api/plugins/training-core/projects', token=token).json()['data']['list']
    assert next(row for row in rows if row['id'] == str(project.id))['project_status'] is None
    assert get_with_token(Client(), url, token=root).json()['data']['job_status_counts'] == {'running': 0, 'queued': 0, 'completed': 0, 'error': 0}
    invalid = get_with_token(Client(), url + '?include_jobs=true', token=root)
    assert invalid.status_code == 400
    assert invalid.json()['code'] == 'training.unknown_fields'
