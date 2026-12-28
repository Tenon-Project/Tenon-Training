"""API 边界契约：分页参数、父子资源 id 匹配、未知字段与统一错误包络。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from django.test import RequestFactory

import training_core_test_factories as F


def _principal(user_id: int, *, is_superuser: bool = False):
    """构造 SimpleNamespace 形式的请求主体。"""
    return SimpleNamespace(
        user_id=user_id,
        username=f'user{user_id}',
        is_superuser=is_superuser,
        is_anonymous=False,
    )


def _request(method: str, path: str, *, user_id: int, is_superuser: bool = False, data=None):
    """构造带 principal 上下文的 RequestFactory 请求。"""
    factory = RequestFactory()
    if method == 'post':
        req = factory.post(path, data=json.dumps(data or {}), content_type='application/json')
    else:
        req = factory.get(path)
    req.context = SimpleNamespace(principal=_principal(user_id, is_superuser=is_superuser))
    return req


@pytest.mark.django_db
def test_list_datasets_rejects_invalid_page_instead_of_500():
    """验证非法分页参数 page 返回 400 校验错误而非 500。"""
    F.make_user_pool(user_id=701, total=None)
    project = F.make_project(owner_user_id=701)

    from backend.api.datasets import list_datasets

    resp = list_datasets(_request('get', '/?page=abc', user_id=701), str(project.id))

    assert resp.status_code == 400
    body = json.loads(resp.content.decode('utf-8'))
    assert body['code'] == 'training.validation_error'
    assert 'page 必须是整数' in body['message']


@pytest.mark.django_db
def test_get_dataset_version_rejects_cross_parent_dataset_id():
    """验证数据集版本 id 与父数据集不匹配时返回 400。"""
    F.make_user_pool(user_id=702, total=None)
    project = F.make_project(owner_user_id=702)
    version_a = F.make_dataset_version(project_id=project.id, version='v1')
    version_b = F.make_dataset_version(project_id=project.id, version='v1')

    from backend.api.datasets import get_dataset_version

    resp = get_dataset_version(
        _request('get', '/', user_id=702),
        str(version_b.dataset_id),
        str(version_a.id),
    )

    assert resp.status_code == 400
    body = json.loads(resp.content.decode('utf-8'))
    assert body['code'] == 'training.validation_error'


@pytest.mark.django_db
def test_get_env_preset_version_rejects_cross_parent_preset_id():
    """验证环境预设版本 id 与父预设不匹配时返回 400。"""
    F.make_user_pool(user_id=703, total=None)
    project = F.make_project(owner_user_id=703)
    version_a = F.make_env_preset_version(project_id=project.id)
    version_b = F.make_env_preset_version(project_id=project.id)

    from backend.api.envpresets import get_preset_version

    resp = get_preset_version(
        _request('get', '/', user_id=703),
        str(version_b.preset_id),
        str(version_a.id),
    )

    assert resp.status_code == 400
    body = json.loads(resp.content.decode('utf-8'))
    assert body['code'] == 'training.validation_error'


@pytest.mark.django_db
def test_delete_env_preset_version_rejects_cross_parent_preset_id():
    """验证删除预设版本时父子 id 不匹配返回 400。"""
    F.make_user_pool(user_id=704, total=None)
    project = F.make_project(owner_user_id=704)
    version_a = F.make_env_preset_version(project_id=project.id)
    version_b = F.make_env_preset_version(project_id=project.id)

    from backend.api.envpresets import delete_preset_version

    resp = delete_preset_version(
        _request('post', '/', user_id=704, data={}),
        str(version_b.preset_id),
        str(version_a.id),
    )

    assert resp.status_code == 400
    body = json.loads(resp.content.decode('utf-8'))
    assert body['code'] == 'training.validation_error'


@pytest.mark.django_db
def test_job_log_history_rejects_unknown_query_field():
    """验证作业日志历史端点拒绝未知查询字段。"""
    from backend.api.jobs import get_job_log_history

    resp = get_job_log_history(
        _request('get', '/?stream=stdout&unexpected=1', user_id=705),
        '11111111-1111-1111-1111-111111111111',
    )

    assert resp.status_code == 400
    body = json.loads(resp.content.decode('utf-8'))
    assert body['code'] == 'training.unknown_fields'


@pytest.mark.django_db
def test_job_log_history_rejects_invalid_limit():
    """验证非法 limit 参数返回 400 校验错误。"""
    from backend.api.jobs import get_job_log_history

    resp = get_job_log_history(
        _request('get', '/?limit=invalid', user_id=706),
        '11111111-1111-1111-1111-111111111111',
    )

    assert resp.status_code == 400
    body = json.loads(resp.content.decode('utf-8'))
    assert body['code'] == 'training.validation_error'


@pytest.mark.django_db(transaction=True)
def test_list_project_runs_api_contract(monkeypatch):
    """list_project_runs HTTP 直调：limit/offset 越界或类型错 400、非成员 403、正常包络与真实 total。

    回归（2026-09-17 P12 轮）：该端点曾复用有界单页 repo.list()，命中总数超声明上限 20
    抛 ValueError 逃逸为 500；改 list_runs_page 真分页后 maxPage 应反映真实 total。
    """
    F.bind_declared_worker_plugin(monkeypatch)
    from backend.api import tracking as tracking_api
    from backend.services import tracking as tracking_service

    F.make_user_pool(user_id=701, total=None)
    project = F.make_project(owner_user_id=701)
    exp = F.make_experiment(project_id=project.id, created_by_id=701)

    # limit/offset 越界或类型错 → 400 validation_error
    for bad in ('limit=0', 'limit=201', 'limit=abc', 'offset=-1', 'offset=1000001', 'offset=xyz'):
        resp = tracking_api.list_project_runs(_request('get', f'/?{bad}', user_id=701), str(project.id))
        assert resp.status_code == 400, bad
        body = json.loads(resp.content.decode('utf-8'))
        assert body['status'] == 0
        assert body['code'] == 'training.validation_error'

    # 非成员 → 403 idor
    resp = tracking_api.list_project_runs(_request('get', '/', user_id=999), str(project.id))
    assert resp.status_code == 403
    body = json.loads(resp.content.decode('utf-8'))
    assert body['status'] == 0
    assert body['code'] == 'training.idor'

    # 空项目 → 200 空包络（maxPage=0）
    resp = tracking_api.list_project_runs(_request('get', '/', user_id=701), str(project.id))
    assert resp.status_code == 200
    body = json.loads(resp.content.decode('utf-8'))
    assert body['status'] == 1
    assert body['data'] == {'list': [], 'maxPage': 0, 'currentPage': 1}

    # 25 runs（超声明单页上限 20）：limit=20 第 1 页 → 20 条 + maxPage=2（真实 total 25）
    actor = F.actor(701)
    for i in range(25):
        tracking_service.start_run(
            actor, str(project.id), str(exp.id),
            name=f'api-boundary-{i:02d}', framework='pytorch',
        )

    resp = tracking_api.list_project_runs(_request('get', '/?limit=20', user_id=701), str(project.id))
    assert resp.status_code == 200
    body = json.loads(resp.content.decode('utf-8'))
    assert len(body['data']['list']) == 20
    assert body['data']['maxPage'] == 2
    assert body['data']['currentPage'] == 1

    # offset=20 → 第 2 页 → 5 条（offset 按 offset // limit 换算页码）
    resp = tracking_api.list_project_runs(
        _request('get', '/?limit=20&offset=20', user_id=701), str(project.id),
    )
    body = json.loads(resp.content.decode('utf-8'))
    assert len(body['data']['list']) == 5
    assert body['data']['currentPage'] == 2

    # experiment_id 过滤 → 只命中本实验
    resp = tracking_api.list_project_runs(
        _request('get', f'/?experiment_id={exp.id}', user_id=701), str(project.id),
    )
    body = json.loads(resp.content.decode('utf-8'))
    assert body['data']['maxPage'] == 2
    assert all(row['experiment_id'] == str(exp.id) for row in body['data']['list'])
