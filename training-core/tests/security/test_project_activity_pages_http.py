"""项目活动分页、排序及身份边界的真实 HTTP 回归。"""
from __future__ import annotations

import pytest
from django.test import Client

import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, bootstrap_super_admin, grant_permissions, get_with_token

pytestmark = [pytest.mark.security, pytest.mark.django_db(transaction=True)]
ActivityRoles = tuple[int, str, str, str, str, str]


@pytest.fixture(autouse=True)
def declared_plugin(monkeypatch: pytest.MonkeyPatch) -> None:
    """保持沙箱声明数据与实际路由权限测试。"""
    F.bind_declared_worker_plugin(monkeypatch)


@pytest.fixture
def roles() -> ActivityRoles:
    """准备项目成员、外部用户与无权限账号。"""
    owner, root = bootstrap_super_admin('p02-page-owner')
    member, reader = bootstrap_plain_user('p02-page-reader')
    outsider, foreign = bootstrap_plain_user('p02-page-foreign')
    _, denied = bootstrap_plain_user('p02-page-denied')
    for user in (member, outsider):
        grant_permissions(user, ('plugin.training-core.experiment.read', 'plugin.training-core.job.read'))
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    F.get_model('ProjectMember').objects.create(project_id=project.id, user_id=member.id, role='viewer')
    return owner.id, str(project.id), root, reader, foreign, denied


def test_experiment_pages_sort_total_and_large_collection(roles: ActivityRoles) -> None:
    """二百条以上数据只返回请求页，排序在服务端完成。"""
    owner, project, root, reader, foreign, denied = roles
    for index in range(205):
        F.make_experiment(project_id=project, created_by_id=owner, name=f'Experiment {index:03}')
    client = Client()
    base = f'/api/plugins/training-core/projects/{project}/experiments'
    first = get_with_token(client, base + '?page=1&pageSize=200&sortBy=name&sortDesc=false', token=root)
    assert first.status_code == 200
    data = first.json()['data']
    assert data['total'] == 205 and data['pageSize'] == 200 and data['maxPage'] == 2
    assert len(data['list']) == 200 and data['list'][0]['name'] == 'Experiment 000'
    second = get_with_token(client, base + '?page=2&pageSize=200&sortBy=name&sortDesc=false', token=reader)
    assert second.status_code == 200
    assert second.json()['data']['currentPage'] == 2
    assert [row['name'] for row in second.json()['data']['list']] == [f'Experiment {index:03}' for index in range(200, 205)]
    reverse = get_with_token(client, base + '?page=1&pageSize=5&sortBy=name&sortDesc=true', token=root)
    assert reverse.json()['data']['list'][0]['name'] == 'Experiment 204'
    assert get_with_token(client, base, token=foreign).status_code == 403
    assert get_with_token(client, base, token=denied).status_code == 403
    assert F.get_model('Experiment').objects.filter(project_id=project).count() == 205


def test_experiment_identity_projection_reuses_page_snapshot(roles: ActivityRoles, monkeypatch: pytest.MonkeyPatch) -> None:
    """投影单元检查与沙箱 HTTP 验收分开，避免进程间补丁误当端口证据。"""
    from backend.api import experiments as api
    from backend.services import experiment as service, identity
    import backend

    owner, project, _, _, _, _ = roles
    row = F.make_experiment(project_id=project, created_by_id=owner)
    dto = service.get_experiment(F.actor(owner), str(row.id))
    reads: list[tuple[int, ...]] = []

    def summaries(user_ids: list[int]) -> dict[int, dict[str, object]]:
        """记录页内重复用户的摘要查询次数。"""
        reads.append(tuple(user_ids))
        return {user_id: {'id': user_id, 'realName': 'Reader'} for user_id in user_ids}

    monkeypatch.setattr(backend, 'get_user_summaries', summaries)
    snapshots = identity.user_summary_map([owner] * 200)
    assert reads == [(owner,)]

    def unexpected(_user_id: int) -> dict[str, object]:
        """已有页内身份时禁止逐条重新读取。"""
        raise AssertionError('Unexpected identity read')

    monkeypatch.setattr(api, 'user_summary', unexpected)
    for _ in range(200):
        assert api._exp_to_response(dto, created_by=snapshots[owner])['created_by'] == snapshots[owner]


@pytest.mark.parametrize('query', ['unknown=1', 'page=1&page=2', 'page=bad', 'pageSize=201', 'pageSize=0', 'sortBy=project_id', 'sortDesc=maybe', 'sortDesc=true&sortDesc=false'])
def test_experiment_query_rejects_invalid_fields(roles: ActivityRoles, query: str) -> None:
    """未知、重复和畸形查询在服务前拒绝。"""
    _, project, root, _, _, _ = roles
    response = get_with_token(Client(), f'/api/plugins/training-core/projects/{project}/experiments?{query}', token=root)
    assert response.status_code == 400
    assert response.json()['status'] != 1


def test_job_pages_sort_membership_and_read_only_repeat(roles: ActivityRoles) -> None:
    """任务实际总数、全局排序与只读重复请求不改变业务数据。"""
    from backend.services.submission import SubmissionService

    owner, project, root, reader, foreign, denied = roles
    experiment = F.make_experiment(project_id=project, created_by_id=owner)
    env = F.make_env_preset_version(project_id=project, created_by_id=owner)
    for name in ('charlie.py', 'alpha.py', 'bravo.py'):
        result = SubmissionService.submit(F.actor(owner), F.make_job_spec(project_id=project, experiment_id=experiment.id, env_version_id=env.id))
        F.get_model('TrainingJob').objects.filter(id=result.job_id).update(entrypoint=name)
    url = f'/api/plugins/training-core/jobs?project_id={project}&page=1&pageSize=2&sortBy=entrypoint&sortDesc=false'
    client = Client()
    for credential in (root, reader):
        response = get_with_token(client, url, token=credential)
        assert response.status_code == 200
        data = response.json()['data']
        assert data['total'] == 3 and data['pageSize'] == 2 and data['maxPage'] == 2
        assert [row['entrypoint'] for row in data['list']] == ['alpha.py', 'bravo.py']
    next_page = get_with_token(client, url.replace('page=1', 'page=2'), token=root)
    assert next_page.json()['data']['list'][0]['entrypoint'] == 'charlie.py'
    repeated = get_with_token(client, url, token=root)
    assert repeated.json()['data']['list'] == get_with_token(client, url, token=root).json()['data']['list']
    assert get_with_token(client, url, token=foreign).json()['data']['total'] == 0
    assert get_with_token(client, url, token=denied).status_code == 403
    assert F.get_model('TrainingJob').objects.filter(project_id=project).count() == 3


@pytest.mark.parametrize('query', ['sortBy=project_id', 'sortBy=state&sortBy=entrypoint', 'sortDesc=maybe'])
def test_job_sort_query_rejects_invalid_fields(roles: ActivityRoles, query: str) -> None:
    """任务排序禁止未知字段、重复字段与非布尔方向。"""
    _, project, root, _, _, _ = roles
    response = get_with_token(Client(), f'/api/plugins/training-core/jobs?project_id={project}&{query}', token=root)
    assert response.status_code == 400
