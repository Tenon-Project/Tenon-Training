"""项目活动分页、排序及身份边界的真实 HTTP 回归。"""
from __future__ import annotations

import uuid
from dataclasses import replace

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


def test_experiment_running_job_counts_scoped_and_job_read_gated() -> None:
    """实验列表运行中任务数按项目过滤、仅计未归档在途任务，并按 job.read 权限门控。"""
    from backend.services.submission import SubmissionService
    from training_core_test_security import bootstrap_plain_user, bootstrap_super_admin, grant_permissions, get_with_token

    owner, root = bootstrap_super_admin('p02-exp-running-owner')
    exp_reader, exp_reader_token = bootstrap_plain_user('p02-exp-running-reader')
    grant_permissions(exp_reader, ('plugin.training-core.experiment.read',))
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    other_project = F.make_project(owner_user_id=owner.id, pool_total='100')
    F.get_model('ProjectMember').objects.create(project_id=project.id, user_id=exp_reader.id, role='viewer')
    experiment_a = F.make_experiment(project_id=project.id, created_by_id=owner.id, name='exp-a')
    experiment_b = F.make_experiment(project_id=project.id, created_by_id=owner.id, name='exp-b')
    experiment_c = F.make_experiment(project_id=project.id, created_by_id=owner.id, name='exp-c')
    F.make_experiment(project_id=other_project.id, created_by_id=owner.id, name='exp-foreign')
    env = F.make_env_preset_version(project_id=project.id, created_by_id=owner.id)
    TrainingJob = F.get_model('TrainingJob')
    states_by_job: dict[str, str] = {}
    for state in ('running', 'allocating', 'dispatching', 'queued', 'completed', 'failed'):
        submitted = SubmissionService.submit(F.actor(owner.id), F.make_job_spec(
            project_id=project.id, experiment_id=experiment_a.id, env_version_id=env.id,
        ))
        states_by_job[str(submitted.job_id)] = state
    archived = SubmissionService.submit(F.actor(owner.id), F.make_job_spec(
        project_id=project.id, experiment_id=experiment_a.id, env_version_id=env.id,
    ))
    states_by_job[str(archived.job_id)] = 'running'
    foreign_job = SubmissionService.submit(F.actor(owner.id), F.make_job_spec(
        project_id=project.id, experiment_id=experiment_b.id, env_version_id=env.id,
    ))
    states_by_job[str(foreign_job.job_id)] = 'running'
    for job_id, state in states_by_job.items():
        TrainingJob.objects.filter(id=job_id).update(state=state)
    TrainingJob.objects.filter(id=archived.job_id).update(archived_at='2026-12-01T00:00:00Z')

    url = f'/api/plugins/training-core/projects/{project.id}/experiments?page=1&pageSize=10'
    client = Client()
    response = get_with_token(client, url, token=root)
    assert response.status_code == 200
    rows = {row['name']: row for row in response.json()['data']['list']}
    assert rows['exp-a']['running_job_count'] == 3
    assert rows['exp-b']['running_job_count'] == 1
    assert rows['exp-c']['running_job_count'] == 0
    assert 'exp-foreign' not in rows

    limited = get_with_token(client, url, token=exp_reader_token)
    assert limited.status_code == 200
    assert all('running_job_count' not in row for row in limited.json()['data']['list'])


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


def test_job_list_experiment_name_requires_experiment_read_and_same_project() -> None:
    """任务所属实验名称仅在同项目且有实验读取权限时返回。"""
    from backend.services.submission import SubmissionService

    owner, root = bootstrap_super_admin('p02-job-exp-owner')
    member, member_token = bootstrap_plain_user('p02-job-exp-member')
    job_only, job_only_token = bootstrap_plain_user('p02-job-exp-jobonly')
    outsider, outsider_token = bootstrap_plain_user('p02-job-exp-outsider')
    grant_permissions(member, ('plugin.training-core.project.read', 'plugin.training-core.experiment.read', 'plugin.training-core.job.read'))
    grant_permissions(job_only, ('plugin.training-core.job.read',))
    grant_permissions(outsider, ('plugin.training-core.experiment.read', 'plugin.training-core.job.read'))
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    F.get_model('ProjectMember').objects.create(project_id=project.id, user_id=member.id, role='viewer')
    F.get_model('ProjectMember').objects.create(project_id=project.id, user_id=job_only.id, role='viewer')
    experiment = F.make_experiment(project_id=project.id, created_by_id=owner.id, name='ResNet 基线')
    env = F.make_env_preset_version(project_id=project.id, created_by_id=owner.id)
    result = SubmissionService.submit(F.actor(owner.id), F.make_job_spec(project_id=project.id, experiment_id=experiment.id, env_version_id=env.id))
    url = f'/api/plugins/training-core/jobs?project_id={project.id}'
    client = Client()
    for credential in (root, member_token):
        response = get_with_token(client, url, token=credential)
        assert response.status_code == 200
        row = response.json()['data']['list'][0]
        assert row['experiment_name'] == 'ResNet 基线'
    no_experiment_read = get_with_token(client, url, token=job_only_token)
    assert no_experiment_read.status_code == 200
    assert no_experiment_read.json()['data']['list'][0]['experiment_name'] is None
    hidden = get_with_token(client, url, token=outsider_token)
    assert hidden.status_code == 200
    assert hidden.json()['data']['list'] == []
    detail_url = f'/api/plugins/training-core/jobs/{result.job_id}'
    assert get_with_token(client, detail_url, token=root).json()['data']['experiment_name'] == 'ResNet 基线'
    assert get_with_token(client, detail_url, token=job_only_token).json()['data']['experiment_name'] is None
    assert get_with_token(client, detail_url, token=outsider_token).status_code == 403


@pytest.mark.django_db(transaction=True)
def test_job_experiment_names_drops_missing_or_foreign_project_experiment() -> None:
    """缺失或跨项目实验关联不泄漏实验名称。"""
    from backend.services.job_query import job_experiment_names, list_jobs

    owner, _ = bootstrap_super_admin('p02-job-exp-scope-owner')
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    other_project = F.make_project(owner_user_id=owner.id, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=owner.id, name='Own Experiment')
    foreign_experiment = F.make_experiment(project_id=other_project.id, created_by_id=owner.id, name='Foreign Experiment')
    env = F.make_env_preset_version(project_id=project.id, created_by_id=owner.id)
    from backend.services.submission import SubmissionService

    own_job = SubmissionService.submit(F.actor(owner.id), F.make_job_spec(project_id=project.id, experiment_id=experiment.id, env_version_id=env.id))
    foreign_job = SubmissionService.submit(F.actor(owner.id), F.make_job_spec(project_id=project.id, experiment_id=experiment.id, env_version_id=env.id))
    missing_job = SubmissionService.submit(F.actor(owner.id), F.make_job_spec(project_id=project.id, experiment_id=experiment.id, env_version_id=env.id))
    TrainingJob = F.get_model('TrainingJob')
    TrainingJob.objects.filter(id=foreign_job.job_id).update(experiment_id=foreign_experiment.id)
    TrainingJob.objects.filter(id=missing_job.job_id).update(experiment_id=uuid.uuid4())

    rows, _ = list_jobs(F.actor(owner.id, is_superuser=True), project_id=str(project.id))
    names = job_experiment_names(rows)
    assert names[str(own_job.job_id)] == 'Own Experiment'
    assert names[str(foreign_job.job_id)] is None
    assert names[str(missing_job.job_id)] is None

    malformed = [replace(rows[0], id=str(uuid.uuid4()), experiment_id=value) for value in (None, '', 'invalid')]
    assert job_experiment_names(malformed) == {item.id: None for item in malformed}
    batch = [replace(rows[0], id=str(uuid.uuid4()), experiment_id=str(uuid.uuid4())) for _ in range(200)]
    batch.append(replace(rows[0], id=str(uuid.uuid4()), experiment_id=str(experiment.id)))
    assert job_experiment_names(batch)[batch[-1].id] == 'Own Experiment'


def test_project_job_list_dataset_refs_are_exact_and_permission_gated() -> None:
    owner, root = bootstrap_super_admin('overview-dataset-owner')
    member, token = bootstrap_plain_user('overview-dataset-member')
    limited, limited_token = bootstrap_plain_user('overview-dataset-limited')
    outsider, outsider_token = bootstrap_plain_user('overview-dataset-outsider')
    for user in (member, outsider):
        grant_permissions(user, ('plugin.training-core.job.read', 'plugin.training-core.dataset.read'))
    grant_permissions(limited, ('plugin.training-core.job.read',))
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    foreign = F.make_project(owner_user_id=owner.id, pool_total='100')
    for user in (member, limited):
        F.get_model('ProjectMember').objects.create(project_id=project.id, user_id=user.id, role='viewer')
    experiment = F.make_experiment(project_id=project.id, created_by_id=owner.id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=owner.id)
    version = F.make_dataset_version(project_id=project.id, created_by_id=owner.id, version='v2')
    foreign_version = F.make_dataset_version(project_id=foreign.id, created_by_id=owner.id, version='v9')
    # Explicitly seed a stale/cross-project historical ref to ensure it cannot become a link.
    job = F.get_model('TrainingJob').objects.create(
        id=uuid.uuid4(), experiment_id=experiment.id, project_id=project.id,
        submitted_by_user_id=owner.id, env_preset_version_id=env.id, entrypoint='train.py',
        state='completed', idempotency_key=str(uuid.uuid4()),
        dataset_version_ids_json=[str(version.id), str(foreign_version.id)],
    )
    client = Client()
    url = f'/api/plugins/training-core/jobs?project_id={project.id}'
    for credential in (root, token):
        response = get_with_token(client, url, token=credential)
        assert response.status_code == 200, response.content
        row = response.json()['data']['list'][0]
        assert row['id'] == str(job.id)
        refs = row['dataset_version_refs']
        assert refs[0]['version_id'] == str(version.id)
        assert refs[0]['dataset_id'] == str(version.dataset_id)
        assert refs[0]['label'].endswith(':v2')
        assert refs[1]['dataset_id'] is None and refs[1]['label'] is None
        assert str(foreign_version.dataset_id) not in str(refs)
    limited_row = get_with_token(client, url, token=limited_token).json()['data']['list'][0]
    assert 'dataset_version_refs' not in limited_row
    assert limited_row['dataset_version_labels'][0].endswith(':v2')
    assert limited_row['dataset_version_labels'][1] is None
    assert get_with_token(client, url, token=outsider_token).json()['data']['list'] == []
    unscoped = get_with_token(client, '/api/plugins/training-core/jobs', token=root).json()['data']['list']
    assert all('dataset_version_refs' not in row for row in unscoped)
