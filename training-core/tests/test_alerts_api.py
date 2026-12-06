"""Alert list/resolve API service tests."""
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
    cache.clear()
    owner, _ = bootstrap_super_admin(username='alerts-resolve-notfound-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')

    from backend.services import notifications
    with pytest.raises(notifications.NotFound):
        notifications.resolve_alert(F.actor(owner.id, is_superuser=True), str(project.id), str(uuid.uuid4()))


@pytest.mark.django_db(transaction=True)
def test_resolve_alert_cross_project_denied():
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
