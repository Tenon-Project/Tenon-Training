"""告警列表/摘要/解决 API 的服务层测试：过滤、分页、权限与项目隔离。"""
from __future__ import annotations

import uuid
import json
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from django.test import RequestFactory

import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, bootstrap_super_admin


@pytest.fixture(autouse=True)
def declared_notification_data(monkeypatch):
    """绑定已声明的 worker 插件。"""
    F.bind_declared_worker_plugin(monkeypatch)


def _make_alert_state(
    *,
    project_id,
    alert_type='gpu.low_utilization',
    entity_id='ent-1',
    status='active',
    level='warning',
    title='GPU 利用率过低',
    content='平均利用率 3.5% 低于阈值 10%',
    payload=None,
    job_id=None,
):
    """创建一条 TrainingAlertState 记录。"""
    AlertState = F.get_model('TrainingAlertState')
    return AlertState.objects.create(
        id=uuid.uuid4(),
        project_id=project_id,
        job_id=job_id,
        alert_type=alert_type,
        entity_id=entity_id,
        status=status,
        title=title,
        content=content,
        level=level,
        payload_json=payload or {'avg': 3.5},
    )


def _api_request(path: str, *, user_id: int, is_superuser: bool = False):
    """构造带 principal 上下文的 GET 请求。"""
    request = RequestFactory().get(path)
    request.context = SimpleNamespace(principal=SimpleNamespace(
        user_id=user_id,
        username=f'user{user_id}',
        is_superuser=is_superuser,
        is_anonymous=False,
    ))
    return request


@pytest.mark.django_db(transaction=True)
def test_list_alerts_returns_empty_for_new_project():
    """验证新项目告警列表返回空分页包络。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='alerts-list-empty-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')

    from backend.services import notifications
    result = notifications.list_alerts(F.actor(owner.id, is_superuser=True), str(project.id))
    assert result['items'] == []
    assert result['total'] == 0
    assert result['page'] == 1
    assert result['page_size'] == 50


@pytest.mark.django_db(transaction=True)
def test_list_alerts_returns_active_and_resolved():
    """验证列表同时返回 active 与 resolved 告警。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='alerts-list-multi-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')

    _make_alert_state(
        project_id=project.id,
        alert_type='gpu.low_utilization',
        entity_id='gpu-1',
        status='active',
        level='warning',
        title='Alert A',
    )
    _make_alert_state(
        project_id=project.id,
        alert_type='budget.project_over_committed',
        entity_id='budget-1',
        status='resolved',
        level='error',
        title='Alert B',
    )

    from backend.services import notifications
    result = notifications.list_alerts(F.actor(owner.id, is_superuser=True), str(project.id))
    assert result['total'] == 2
    titles = {item['title'] for item in result['items']}
    assert titles == {'Alert A', 'Alert B'}


@pytest.mark.django_db(transaction=True)
def test_alert_summary_returns_exact_project_scoped_status_and_level_counts():
    """验证告警摘要按项目精确统计状态与级别计数。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='alerts-summary-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    _make_alert_state(project_id=project.id, entity_id='summary-active-error', status='active', level='error')
    _make_alert_state(project_id=project.id, entity_id='summary-active-warning', status='active', level='warning')
    _make_alert_state(project_id=project.id, entity_id='summary-resolved-error', status='resolved', level='error')

    from backend.services import notifications
    result = notifications.summarize_alerts(F.actor(owner.id, is_superuser=True), str(project.id))

    assert result == {'active': 2, 'resolved': 1, 'error': 2, 'total': 3}


@pytest.mark.django_db(transaction=True)
def test_list_alerts_searches_only_authorized_title_and_summary_fields():
    """验证搜索只命中授权可查的标题与摘要字段。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='alerts-search-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    _make_alert_state(project_id=project.id, entity_id='search-title', title='镜像拉取失败', content='训练任务启动前失败')
    _make_alert_state(project_id=project.id, entity_id='search-content', title='训练异常', content='gpu-node-02 访问镜像仓库失败')
    _make_alert_state(project_id=project.id, entity_id='search-hidden', title='其它告警', content='无关内容')

    from backend.services import notifications
    title_result = notifications.list_alerts(
        F.actor(owner.id, is_superuser=True), str(project.id), search='镜像拉取',
    )
    summary_result = notifications.list_alerts(
        F.actor(owner.id, is_superuser=True), str(project.id), search='gpu-node-02',
    )

    assert [item['title'] for item in title_result['items']] == ['镜像拉取失败']
    assert [item['title'] for item in summary_result['items']] == ['训练异常']


@pytest.mark.django_db(transaction=True)
def test_list_alerts_filter_by_status():
    """验证按状态过滤告警列表。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='alerts-filter-status-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')

    _make_alert_state(project_id=project.id, entity_id='e1', status='active', title='Active')
    _make_alert_state(project_id=project.id, entity_id='e2', status='resolved', title='Resolved')

    from backend.services import notifications
    result = notifications.list_alerts(
        F.actor(owner.id, is_superuser=True), str(project.id), status='active',
    )
    assert result['total'] == 1
    assert result['items'][0]['title'] == 'Active'
    assert result['items'][0]['status'] == 'active'


@pytest.mark.django_db(transaction=True)
def test_list_alerts_filter_by_alert_type():
    """验证按告警类型过滤列表。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='alerts-filter-type-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')

    _make_alert_state(project_id=project.id, alert_type='gpu.low_utilization', entity_id='e1', title='GPU')
    _make_alert_state(project_id=project.id, alert_type='budget.project_over_committed', entity_id='e2', title='Budget')

    from backend.services import notifications
    result = notifications.list_alerts(
        F.actor(owner.id, is_superuser=True), str(project.id), alert_type='gpu.low_utilization',
    )
    assert result['total'] == 1
    assert result['items'][0]['title'] == 'GPU'


@pytest.mark.django_db(transaction=True)
def test_list_alerts_filter_by_level():
    """验证按级别过滤列表。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='alerts-filter-level-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')

    _make_alert_state(project_id=project.id, entity_id='e1', level='error', title='Err')
    _make_alert_state(project_id=project.id, entity_id='e2', level='warning', title='Warn')

    from backend.services import notifications
    result = notifications.list_alerts(
        F.actor(owner.id, is_superuser=True), str(project.id), level='error',
    )
    assert result['total'] == 1
    assert result['items'][0]['title'] == 'Err'


@pytest.mark.django_db(transaction=True)
def test_list_alerts_pagination():
    """验证分页参数正确切片与回显。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='alerts-pagination-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')

    for i in range(5):
        _make_alert_state(project_id=project.id, entity_id=f'ent-{i}', title=f'Alert-{i}')

    from backend.services import notifications
    result = notifications.list_alerts(
        F.actor(owner.id, is_superuser=True), str(project.id), page=2, page_size=2,
    )
    assert result['total'] == 5
    assert len(result['items']) == 2
    assert result['page'] == 2
    assert result['page_size'] == 2


@pytest.mark.django_db(transaction=True)
def test_list_alerts_http_exposes_authorized_total_and_pagination_metadata():
    """验证 HTTP 列表透出授权 total 与分页元数据。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='alerts-http-payload-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    _make_alert_state(project_id=project.id, entity_id='http-a', title='HTTP A')
    _make_alert_state(project_id=project.id, entity_id='http-b', title='HTTP B')

    from backend.api.notifications import list_alerts

    response = list_alerts(
        _api_request('/?page=1&pageSize=1', user_id=owner.id, is_superuser=True),
        str(project.id),
    )

    assert response.status_code == 200
    body = json.loads(response.content.decode('utf-8'))
    assert body['status'] == 1
    assert len(body['data']['list']) == 1
    assert body['data']['total'] == 2
    assert body['data']['currentPage'] == 1
    assert body['data']['maxPage'] == 2


@pytest.mark.django_db(transaction=True)
def test_alert_summary_http_rejects_query_fields_and_keeps_project_scope():
    """验证摘要 HTTP 端点拒绝未知查询字段并保持项目作用域。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='alerts-summary-http-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    _make_alert_state(project_id=project.id, entity_id='summary-http-active', status='active', level='error')

    from backend.api.notifications import summarize_alerts

    response = summarize_alerts(
        _api_request('/', user_id=owner.id, is_superuser=True),
        str(project.id),
    )
    payload = json.loads(response.content.decode('utf-8'))
    assert response.status_code == 200
    assert payload['data'] == {'active': 1, 'resolved': 0, 'error': 1, 'total': 1}

    invalid_response = summarize_alerts(
        _api_request('/?unexpected=1', user_id=owner.id, is_superuser=True),
        str(project.id),
    )
    assert invalid_response.status_code == 400


@pytest.mark.django_db(transaction=True)
def test_list_alerts_http_rejects_unknown_and_invalid_query_parameters():
    """验证 HTTP 列表拒绝未知字段、非法枚举与重复参数。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='alerts-http-query-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')

    from backend.api.notifications import list_alerts

    unknown_response = list_alerts(
        _api_request('/?unexpected=1', user_id=owner.id, is_superuser=True),
        str(project.id),
    )
    invalid_response = list_alerts(
        _api_request('/?level=critical', user_id=owner.id, is_superuser=True),
        str(project.id),
    )
    duplicate_response = list_alerts(
        _api_request('/?status=active&status=resolved', user_id=owner.id, is_superuser=True),
        str(project.id),
    )

    unknown_body = json.loads(unknown_response.content.decode('utf-8'))
    invalid_body = json.loads(invalid_response.content.decode('utf-8'))
    duplicate_body = json.loads(duplicate_response.content.decode('utf-8'))
    assert unknown_response.status_code == 400
    assert unknown_body['code'] == 'training.unknown_fields'
    assert invalid_response.status_code == 400
    assert invalid_body['code'] == 'training.validation_error'
    assert duplicate_response.status_code == 400
    assert duplicate_body['code'] == 'training.validation_error'


@pytest.mark.django_db(transaction=True)
def test_list_alerts_non_member_denied():
    """验证非项目成员列告警被拒绝。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='alerts-member-owner')
    outsider, _ = bootstrap_plain_user(username='alerts-outsider')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')

    from backend.services import notifications
    with pytest.raises(Exception):
        notifications.list_alerts(F.actor(outsider.id), str(project.id))


@pytest.mark.django_db(transaction=True)
def test_resolve_alert_success():
    """验证解决告警后状态与 resolved_at 正确落库。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='alerts-resolve-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')

    row = _make_alert_state(project_id=project.id, entity_id='resolve-1', status='active')

    from backend.services import notifications
    result = notifications.resolve_alert(F.actor(owner.id, is_superuser=True), str(project.id), str(row.id))
    assert result['status'] == 'resolved'
    assert result['resolved_at'] is not None

    AlertState = F.get_model('TrainingAlertState')
    refreshed = AlertState.objects.get(id=row.id)
    assert refreshed.status == 'resolved'
    assert refreshed.resolved_at is not None


@pytest.mark.django_db(transaction=True)
def test_resolve_alert_already_resolved_is_idempotent():
    """验证重复解决已 resolved 的告警幂等返回。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='alerts-resolve-idem-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')

    row = _make_alert_state(project_id=project.id, entity_id='resolve-idem-1', status='resolved')

    from backend.services import notifications
    result = notifications.resolve_alert(F.actor(owner.id, is_superuser=True), str(project.id), str(row.id))
    assert result['status'] == 'resolved'


@pytest.mark.django_db(transaction=True)
def test_resolve_alert_not_found():
    """验证解决不存在的告警返回 NotFound。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='alerts-resolve-notfound-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')

    from backend.services import notifications
    with pytest.raises(notifications.NotFound):
        notifications.resolve_alert(F.actor(owner.id, is_superuser=True), str(project.id), str(uuid.uuid4()))


@pytest.mark.django_db(transaction=True)
def test_resolve_alert_cross_project_denied():
    """验证跨项目解决告警被 NotFound 拒绝。"""
    cache.clear()
    owner_a, _ = bootstrap_super_admin(username='alerts-cross-a')
    owner_b, _ = bootstrap_super_admin(username='alerts-cross-b')
    F.make_user_pool(user_id=owner_a.id, total=None)
    F.make_user_pool(user_id=owner_b.id, total=None)
    project_a = F.make_project(owner_user_id=owner_a.id, pool_total='100')
    project_b = F.make_project(owner_user_id=owner_b.id, pool_total='100')

    row = _make_alert_state(project_id=project_a.id, entity_id='cross-1')

    from backend.services import notifications
    with pytest.raises(notifications.NotFound):
        notifications.resolve_alert(
            F.actor(owner_b.id, is_superuser=True), str(project_b.id), str(row.id),
        )


@pytest.mark.django_db(transaction=True)
def test_resolve_alert_non_admin_denied():
    """验证普通成员（非管理员）解决告警被拒绝。"""
    cache.clear()
    owner, _ = bootstrap_super_admin(username='alerts-resolve-admin-owner')
    member, _ = bootstrap_plain_user(username='alerts-resolve-member')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    F.add_member(project.id, member.id, role='developer')

    row = _make_alert_state(project_id=project.id, entity_id='resolve-nonadmin-1')

    from backend.services import notifications
    with pytest.raises(Exception):
        notifications.resolve_alert(F.actor(member.id), str(project.id), str(row.id))


@pytest.mark.django_db(transaction=True)
def test_list_alerts_cross_project_isolation():
    """验证两个项目的告警列表相互隔离。"""
    cache.clear()
    owner_a, _ = bootstrap_super_admin(username='alerts-iso-a')
    owner_b, _ = bootstrap_super_admin(username='alerts-iso-b')
    F.make_user_pool(user_id=owner_a.id, total=None)
    F.make_user_pool(user_id=owner_b.id, total=None)
    project_a = F.make_project(owner_user_id=owner_a.id, pool_total='100')
    project_b = F.make_project(owner_user_id=owner_b.id, pool_total='100')

    _make_alert_state(project_id=project_a.id, entity_id='iso-a-1', title='A-Alert')
    _make_alert_state(project_id=project_b.id, entity_id='iso-b-1', title='B-Alert')

    from backend.services import notifications
    result_a = notifications.list_alerts(F.actor(owner_a.id, is_superuser=True), str(project_a.id))
    assert result_a['total'] == 1
    assert result_a['items'][0]['title'] == 'A-Alert'

    result_b = notifications.list_alerts(F.actor(owner_b.id, is_superuser=True), str(project_b.id))
    assert result_b['total'] == 1
    assert result_b['items'][0]['title'] == 'B-Alert'


@pytest.mark.django_db(transaction=True)
def test_all_alerts_scopes_membership_and_real_job_link():
    from backend.services import notifications
    from backend.services.job_query import get_job
    from backend.exceptions import IDORError

    owner, _ = bootstrap_super_admin(username='alerts-all-owner')
    member, _ = bootstrap_plain_user(username='alerts-all-member')
    outsider, _ = bootstrap_plain_user(username='alerts-all-outsider')
    F.make_user_pool(user_id=owner.id, total=None)
    projects = [F.make_project(owner_user_id=owner.id, pool_total='100') for _ in range(3)]
    F.add_member(projects[0].id, member.id, role='viewer')
    F.add_member(projects[1].id, member.id, role='admin')
    job = F.make_completed_cache_source(projects[0])
    job.name = '实际任务名'
    job.save(update_fields=['name'])
    for idx, project in enumerate(projects):
        _make_alert_state(project_id=project.id, entity_id=f'all-{idx}', alert_type='job.failed',
                          level='error', title=f'错误告警 {idx}',
                          content=f'训练任务 旧名称（UUID：{job.id}）运行失败。',
                          job_id=job.id)
    first = notifications.list_alerts(F.actor(member.id), search='错误', page_size=1)
    assert first['total'] == 2 and len(first['items']) == 1
    second = notifications.list_alerts(F.actor(member.id), page=2, page_size=1)
    rows = first['items'] + second['items']
    by_project = {row['project_id']: row for row in rows}
    assert set(by_project) == {str(projects[0].id), str(projects[1].id)}
    row = by_project[str(projects[0].id)]
    assert row['job_name'] == '实际任务名'
    assert row['job_content'] == '运行失败。'
    assert row['can_resolve'] is False
    F.get_model('TrainingAlertState').objects.filter(id=row['id']).update(
        content=f'训练任务 {job.id.hex} 已运行 10 秒，未检测到新的日志分片。')
    scanned = notifications.list_alerts(F.actor(member.id), str(projects[0].id))['items'][0]
    assert scanned['job_name'] == '实际任务名'
    assert scanned['job_content'] == '已运行 10 秒，未检测到新的日志分片。'
    restricted = notifications.list_alerts(F.actor(member.id), str(projects[0].id), include_job_link=False)['items'][0]
    assert 'job_name' not in restricted
    assert job.id.hex not in restricted['job_content']
    other = by_project[str(projects[1].id)]
    assert 'job_name' not in other
    assert str(job.id) not in other['job_content']
    assert other['can_resolve'] is True
    assert notifications.summarize_alerts(F.actor(member.id)) == {'active': 2, 'resolved': 0, 'error': 2, 'total': 2}
    assert notifications.summarize_alerts(F.actor(owner.id, is_superuser=True))['total'] == 3
    assert notifications.summarize_alerts(F.actor(outsider.id))['total'] == 0
    assert notifications.list_alerts(F.actor(outsider.id))['items'] == []
    selected = tuple(str(project.id) for project in projects[:2])
    assert notifications.list_alerts(F.actor(member.id), project_ids=selected)['total'] == 2
    with pytest.raises(IDORError):
        notifications.list_alerts(F.actor(member.id), project_ids=(str(projects[2].id),))
    with pytest.raises(IDORError):
        notifications.summarize_alerts(F.actor(member.id), project_ids=selected + (str(projects[2].id),))
    with pytest.raises(IDORError):
        get_job(F.actor(outsider.id), str(job.id))
    assert get_job(F.actor(member.id), str(job.id)).name == '实际任务名'
    with pytest.raises(IDORError):
        notifications.resolve_alert(F.actor(member.id), str(projects[0].id), row['id'])
    assert notifications.resolve_alert(F.actor(member.id), str(projects[1].id), other['id'])['status'] == 'resolved'
    members = F.get_model('ProjectMember')
    members.objects.filter(project_id=projects[0].id, user_id=member.id).delete()
    assert notifications.summarize_alerts(F.actor(member.id))['total'] == 1
    with pytest.raises(IDORError):
        get_job(F.actor(member.id), str(job.id))


@pytest.mark.django_db(transaction=True)
def test_all_alerts_http_project_filter_rejects_invalid_and_unauthorized_ids():
    from backend.api.notifications import list_alerts, summarize_alerts, list_alert_projects
    owner, _ = bootstrap_super_admin(username='alerts-filter-owner')
    outsider, _ = bootstrap_plain_user(username='alerts-filter-outsider')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    _make_alert_state(project_id=project.id)
    assert list_alerts(_api_request('/?project_ids=bad', user_id=owner.id, is_superuser=True)).status_code == 400
    assert list_alerts(_api_request('/?project_ids=', user_id=owner.id, is_superuser=True)).status_code == 400
    assert list_alerts(_api_request(f'/?project_ids={project.id}', user_id=outsider.id)).status_code == 403
    assert summarize_alerts(_api_request(f'/?project_ids={project.id}', user_id=outsider.id)).status_code == 403
    body = json.loads(list_alert_projects(_api_request('/', user_id=outsider.id)).content)
    assert body['data']['list'] == []
