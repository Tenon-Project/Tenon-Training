"""在显式目标上验证真实认证、项目写入、幂等和权限边界。"""
from __future__ import annotations

from uuid import uuid4
from concurrent.futures import ThreadPoolExecutor

import pytest

from .conftest import CORE, LiveActors, OwnedProject, delete_owned_project, project_record
from .live_http import ApiClient, record


def projects(client: ApiClient) -> list[dict[str, object]]:
    """读取完整分页，拒绝不完整或重复的项目列表。"""
    rows: list[dict[str, object]] = []
    page = 1
    while page <= 100:
        data = record(client.request('GET', f'{CORE}/projects?page={page}&pageSize=100').success())
        values, maximum, current = data.get('list'), data.get('maxPage'), data.get('currentPage')
        if (type(values) is not list or type(maximum) is not int or maximum < 0
            or type(current) is not int or current != page or maximum > 100):
            raise AssertionError('Project pagination contract differs')
        rows.extend(project_record(value) for value in values)
        if page >= maximum:
            if len({row['id'] for row in rows}) != len(rows):
                raise AssertionError('Project pagination contains duplicates')
            return rows
        page += 1
    raise AssertionError('Project pagination exceeds its acceptance bound')


def member_ids(actors: LiveActors, project: OwnedProject) -> set[int]:
    """核对专属项目成员列表的真实用户身份。"""
    data = record(actors.admin.request('GET', f'{CORE}/projects/{project.id}/members').success())
    rows = data.get('list')
    if type(rows) is not list:
        raise AssertionError('Project member list is unavailable')
    result = set()
    for value in rows:
        user_id = record(value).get('user_id')
        if type(user_id) is not int:
            raise AssertionError('Project member identity is invalid')
        result.add(user_id)
    if len(result) != len(rows):
        raise AssertionError('Project member list contains duplicates')
    return result


def test_project_creation_read_and_idempotent_replay(live_actors: LiveActors, owned_project: OwnedProject) -> None:
    """相同创建请求重放只保留一个真实项目和一个所有者。"""
    path = f'{CORE}/projects/{owned_project.id}'
    initial = project_record(live_actors.admin.request('GET', path).success())
    assert initial['name'] == owned_project.name and initial['owner_user_id'] == live_actors.admin_id
    for _ in range(2):
        replay = project_record(live_actors.admin.request('POST', CORE + '/projects/create', body={
            'name': owned_project.name, 'slug': owned_project.slug, 'description': '训练功能验收',
            'pool_total_gpu_hours': '0'}, headers={'Idempotency-Key': owned_project.slug}).success(201))
        assert replay['id'] == owned_project.id
    matching = [row for row in projects(live_actors.admin) if row['slug'] == owned_project.slug]
    assert len(matching) == 1 and matching[0]['id'] == owned_project.id
    assert member_ids(live_actors, owned_project) == {live_actors.admin_id}


def test_project_metadata_update_persists(live_actors: LiveActors, owned_project: OwnedProject) -> None:
    """修改项目元数据后重新读取，保留原项目归属。"""
    path = f'{CORE}/projects/{owned_project.id}'
    updated = project_record(live_actors.admin.request('POST', path + '/update',
        body={'name': owned_project.name + '-updated', 'description': '更新后的训练项目'}).success())
    reread = project_record(live_actors.admin.request('GET', path).success())
    assert reread['id'] == updated['id'] == owned_project.id
    assert reread['name'] == updated['name'] == owned_project.name + '-updated'
    assert reread['description'] == updated['description'] == '更新后的训练项目'
    assert reread['slug'] == owned_project.slug and reread['owner_user_id'] == live_actors.admin_id


def test_concurrent_project_create_replay_does_not_duplicate_rows(live_actors: LiveActors, owned_project: OwnedProject) -> None:
    """并发重放已提交的创建请求仍指向同一项目。"""
    peers = [live_actors.admin.authenticated_peer() for _ in range(2)]

    def replay(client: ApiClient) -> dict[str, object]:
        """通过独立连接提交相同已提交幂等意图。"""
        return project_record(client.request('POST', CORE + '/projects/create', body={
            'name': owned_project.name, 'slug': owned_project.slug, 'description': '训练功能验收',
            'pool_total_gpu_hours': '0'}, headers={'Idempotency-Key': owned_project.slug}).success(201))

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = [future.result(timeout=40) for future in [executor.submit(replay, client) for client in peers]]
        assert all(result['id'] == owned_project.id for result in results)
        assert len([row for row in projects(live_actors.admin) if row['slug'] == owned_project.slug]) == 1
        assert member_ids(live_actors, owned_project) == {live_actors.admin_id}
    finally:
        for client in peers:
            client.close()


def test_project_idempotency_key_cannot_change_its_original_intent(live_actors: LiveActors, owned_project: OwnedProject) -> None:
    """同一创建幂等键不能被用来覆盖项目元数据。"""
    path = f'{CORE}/projects/{owned_project.id}'
    before = live_actors.admin.request('GET', path).success()
    for _ in range(2):
        live_actors.admin.request('POST', CORE + '/projects/create', body={
            'name': 'changed-intent', 'slug': owned_project.slug, 'pool_total_gpu_hours': '0'},
            headers={'Idempotency-Key': owned_project.slug}).denied(409, 'training.conflict')
    assert live_actors.admin.request('GET', path).success() == before


@pytest.mark.parametrize(('body', 'code'), (
    ({}, 'training.missing_fields'),
    ({'name': 'invalid'}, 'training.missing_fields'),
    ({'name': True, 'pool_total_gpu_hours': '0'}, 'training.validation_error'),
    ({'name': 'invalid', 'pool_total_gpu_hours': '-1'}, 'training.validation_error'),
    ({'name': 'invalid', 'pool_total_gpu_hours': {}}, 'training.validation_error'),
    ({'name': 'invalid', 'pool_total_gpu_hours': '0', 'is_admin': True}, 'training.unknown_fields'),
))
def test_project_create_rejects_invalid_input_without_new_rows(live_actors: LiveActors,
        owned_project: OwnedProject, body: dict[str, object], code: str) -> None:
    """错误创建请求重复执行仍失败，专属资源集合不变。"""
    payload = dict(body)
    if type(payload.get('name')) is str:
        payload['name'] = owned_project.slug + '-invalid'
    before = projects(live_actors.admin)
    for _ in range(2):
        live_actors.admin.request('POST', CORE + '/projects/create', body=payload).denied(400, code)
    after = projects(live_actors.admin)
    assert {row['id'] for row in after} == {row['id'] for row in before}
    assert [row for row in after if row['id'] == owned_project.id] == [row for row in before if row['id'] == owned_project.id]


def test_unknown_update_cannot_change_project(live_actors: LiveActors, owned_project: OwnedProject) -> None:
    """未知及越权字段被拒绝且项目持久字段保持原值。"""
    path = f'{CORE}/projects/{owned_project.id}'
    before = live_actors.admin.request('GET', path).success()
    for _ in range(2):
        live_actors.admin.request('POST', path + '/update', body={
            'name': 'forbidden change', 'owner_user_id': live_actors.member_id}).denied(400, 'training.unknown_fields')
    assert live_actors.admin.request('GET', path).success() == before


def test_member_access_requires_both_project_membership_and_platform_permission(live_actors: LiveActors,
        owned_project: OwnedProject) -> None:
    """平台读取权限不能替代项目成员关系，成员角色也不授予平台写权限。"""
    path = f'{CORE}/projects/{owned_project.id}'
    live_actors.member.request('GET', path).denied(403, 'training.idor')
    live_actors.noperm.request('GET', path).denied(403, 'PERMISSION_DENIED')
    added = record(live_actors.admin.request('POST', path + '/members/add',
        body={'user_id': live_actors.member_id, 'role': 'viewer'}).success(201))
    assert added['user_id'] == live_actors.member_id
    assert project_record(live_actors.member.request('GET', path).success())['id'] == owned_project.id
    before = live_actors.admin.request('GET', path).success()
    live_actors.member.request('POST', path + '/update', body={'name': 'unauthorized'}).denied(403, 'PERMISSION_DENIED')
    assert live_actors.admin.request('GET', path).success() == before
    changed = record(live_actors.admin.request('POST', path + f'/members/{live_actors.member_id}/update-role',
        body={'role': 'developer'}).success())
    assert changed['role'] == 'developer'
    live_actors.member.request('POST', path + '/update', body={'name': 'unauthorized'}).denied(403, 'PERMISSION_DENIED')
    assert member_ids(live_actors, owned_project) == {live_actors.admin_id, live_actors.member_id}
    removed = record(live_actors.admin.request('POST', path + f'/members/{live_actors.member_id}/remove', body={}).success())
    assert removed['removed'] is True
    live_actors.member.request('GET', path).denied(403, 'training.idor')
    assert member_ids(live_actors, owned_project) == {live_actors.admin_id}


def test_invalid_member_role_leaves_members_unchanged(live_actors: LiveActors, owned_project: OwnedProject) -> None:
    """拒绝非法角色，不写入新的成员关系。"""
    path = f'{CORE}/projects/{owned_project.id}'
    before = member_ids(live_actors, owned_project)
    for _ in range(2):
        live_actors.admin.request('POST', path + '/members/add', body={
            'user_id': live_actors.member_id, 'role': 'superuser'}).denied(400, 'training.validation_error')
    assert member_ids(live_actors, owned_project) == before


def test_anonymous_and_missing_project_errors_are_precise(live_actors: LiveActors) -> None:
    """未登录和资源不存在使用各自的真实状态及错误码。"""
    live_actors.anonymous.request('GET', CORE + '/projects').denied(403, 'TOKEN_MISSING')
    live_actors.admin.request('GET', CORE + '/projects/' + str(uuid4())).denied(404, 'training.not_found')


def test_project_delete_uses_real_approval_and_is_terminal(live_actors: LiveActors, owned_project: OwnedProject) -> None:
    """审批后真实删除项目，再次删除返回不存在而非重复执行。"""
    delete_owned_project(live_actors, owned_project)
    live_actors.admin.request('POST', f'{CORE}/projects/{owned_project.id}/delete', body={}).denied(404, 'training.not_found')


def test_environment_versions_are_immutable_and_project_scoped(live_actors: LiveActors, owned_project: OwnedProject) -> None:
    """创建两个真实环境版本，并验证旧版本及项目列表不会被新版本覆盖。"""
    first_spec = {'python_version': '3.11', 'description': '初始环境版本', 'environment_variable_names': ['TRAINING_SEED']}
    first = record(live_actors.admin.request('POST', f'{CORE}/projects/{owned_project.id}/env-presets/create',
        body={'name': owned_project.slug + '-env', 'kind': 'venv', 'spec_json': first_spec},
        headers={'Idempotency-Key': owned_project.slug + '-env-1'}).success(201))
    preset_id = first['preset_id']
    assert first['project_id'] == owned_project.id and first['version'] == 1
    first_path = f'{CORE}/env-presets/{preset_id}/versions/{first["id"]}'
    before = live_actors.admin.request('GET', first_path).success()
    second_spec = {**first_spec, 'description': '后续环境版本'}
    second = record(live_actors.admin.request('POST', f'{CORE}/env-presets/{preset_id}/versions/create',
        body={'kind': 'venv', 'spec_json': second_spec},
        headers={'Idempotency-Key': owned_project.slug + '-env-2'}).success(201))
    assert second['id'] != first['id'] and second['preset_id'] == preset_id and second['version'] == 2
    assert live_actors.admin.request('GET', first_path).success() == before
    versions = record(live_actors.admin.request('GET', f'{CORE}/projects/{owned_project.id}/env-presets/{preset_id}/versions').success())
    rows = versions.get('list')
    assert type(rows) is list and {record(row)['id'] for row in rows} == {first['id'], second['id']}
    listing = record(live_actors.admin.request('GET', f'{CORE}/projects/{owned_project.id}/env-presets?search={owned_project.slug}').success())
    presets = listing.get('list')
    assert type(presets) is list and len(presets) == 1
    assert record(presets[0])['latest_version'] == 2 and record(presets[0])['version_count'] == 2


def test_pipeline_draft_crud_and_unready_run_rejection(live_actors: LiveActors, owned_project: OwnedProject) -> None:
    """真实草稿可读写删除，未配置步骤不得生成运行记录。"""
    created = record(live_actors.admin.request('POST', f'{CORE}/projects/{owned_project.id}/pipelines/create',
        body={'name': owned_project.slug + '-pipeline', 'steps': [], 'edges': []}).success(201))
    pipeline_id = created['pipeline_id']
    path = f'{CORE}/pipelines/{pipeline_id}'
    initial = record(live_actors.admin.request('GET', path).success())
    assert initial['project_id'] == owned_project.id
    readiness = record(live_actors.admin.request('POST', path + '/validate', body={}).success())
    assert readiness['ready_to_run'] is False
    live_actors.admin.request('POST', path + '/run', body={}).denied(400, 'training.pipeline_not_ready')
    run_listing = live_actors.admin.request('GET', f'{CORE}/projects/{owned_project.id}/pipeline-runs').success()
    assert run_listing == []
    updated = record(live_actors.admin.request('POST', path + '/update',
        body={'name': owned_project.slug + '-pipeline-updated', 'description': '修改后的流水线草稿'}).success())
    reread = record(live_actors.admin.request('GET', path).success())
    assert updated['name'] == reread['name'] == owned_project.slug + '-pipeline-updated'
    assert reread['description'] == '修改后的流水线草稿'
    deleted = record(live_actors.admin.request('POST', path + '/delete', body={}).success())
    assert deleted == {'deleted': True, 'pipeline_id': pipeline_id}
    live_actors.admin.request('GET', path).denied(404, 'training.not_found')


def test_resource_catalog_and_job_pagination_use_declared_routes(live_actors: LiveActors) -> None:
    """只验证真实资源目录和任务分页，不把空库存认定为GPU运行证明。"""
    catalog = record(live_actors.admin.request('GET', '/api/plugins/training-scheduler/gpu-pools').success())
    assert type(catalog.get('list')) is list and type(catalog.get('maxPage')) is int
    quota = record(live_actors.admin.request('GET', CORE + '/pools/me').success())
    assert quota['user_id'] == live_actors.admin_id and type(quota['unlimited']) is bool
    jobs = record(live_actors.admin.request('GET', CORE + '/jobs?page=1&pageSize=2').success())
    assert type(jobs.get('list')) is list and len(jobs['list']) <= 2
    assert type(jobs.get('total')) is int and jobs['total'] >= len(jobs['list'])
    assert jobs.get('pageSize') == 2 and type(jobs.get('maxPage')) is int
