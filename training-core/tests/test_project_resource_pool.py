"""项目默认资源池与 training-scheduler 的真实边界测试。"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def _bind_project_declared_data(monkeypatch: pytest.MonkeyPatch):
    return F.bind_declared_worker_plugin(monkeypatch)


def _option(*, slug: str = 'preset-v12', name: str = 'preset v12', enabled: bool = True):
    from backend.services.scheduler_contract import ResourcePoolAssignmentOption

    return ResourcePoolAssignmentOption(
        slug=slug,
        name=name,
        enabled=enabled,
        accelerator_backend='cuda',
        vendor='nvidia',
    )


def _operations():
    """先完成 project facade 初始化，避免 project ↔ operations 循环导入。"""
    from backend.services import project as _project  # noqa: F401
    from backend.services import project_operations

    return project_operations


@pytest.mark.django_db(transaction=True)
def test_project_threshold_update_clear_and_replay():
    from decimal import Decimal
    from backend.exceptions import Conflict, IDORError, ValidationError

    F.make_user_pool(user_id=730, total=None)
    project = F.make_project(owner_user_id=730)
    F.add_member(project.id, 731, role='developer')
    operations = _operations()
    pid = str(project.id)

    def change(before, after, user=730):
        return operations.update_project_meta(
            F.actor(user), pid, agent_auto_approve_threshold_gpu_hours=after,
            expected_agent_threshold=before,
        ).agent_auto_approve_threshold_gpu_hours

    with pytest.raises(IDORError):
        change(None, 5, 731)
    for invalid in (-1, Decimal('0.0000001'), Decimal('1e12')):
        with pytest.raises(ValidationError):
            change(None, invalid)
    assert change(None, 5) == 5
    version = operations.repo().project(pid).version
    assert change(None, 5) == 5
    assert operations.repo().project(pid).version == version
    with pytest.raises(Conflict):
        change(None, 10)
    assert operations.update_project_meta(F.actor(730), pid, name='updated').agent_auto_approve_threshold_gpu_hours == 5
    assert change(5, 0) == 0
    assert change(0, None) is None


def test_scheduler_contract_rejects_unknown_fields_and_invalid_types():
    from backend.exceptions import ValidationError
    from backend.services.scheduler_contract import _parse_options

    with pytest.raises(ValidationError, match='字段无效'):
        _parse_options([{
            'slug': 'preset-v12',
            'name': 'preset v12',
            'enabled': True,
            'accelerator_backend': 'cuda',
            'vendor': 'nvidia',
            'node_uuids': ['hidden-node'],
        }])

    with pytest.raises(ValidationError, match='内容无效'):
        _parse_options([{
            'slug': 'preset-v12',
            'name': 'preset v12',
            'enabled': 1,
            'accelerator_backend': 'cuda',
            'vendor': 'nvidia',
        }])


@pytest.mark.django_db(transaction=True)
def test_project_admin_binds_and_unbinds_scheduler_pool_with_snapshot(monkeypatch):
    F.make_user_pool(user_id=720, total=None)
    project = F.make_project(owner_user_id=720)

    operations = _operations()

    monkeypatch.setattr(
        operations,
        'list_resource_pool_assignment_options',
        lambda _actor: (_option(),),
    )

    bound = operations.update_project_resource_pool(
        F.actor(720), str(project.id), resource_pool_slug='preset-v12',
    )

    assert bound.default_resource_pool_slug == 'preset-v12'
    assert bound.default_resource_pool_name == 'preset v12'
    project.refresh_from_db()
    assert project.default_resource_pool_slug == 'preset-v12'
    assert project.default_resource_pool_name == 'preset v12'

    JobOutboxEvent = F.get_model('JobOutboxEvent')
    event = JobOutboxEvent.objects.filter(
        aggregate_id=project.id,
        event_type='training.project.resource_pool.updated',
    ).latest('created_at')
    assert event.payload_json['resource_pool_slug'] == 'preset-v12'

    unbound = operations.update_project_resource_pool(
        F.actor(720), str(project.id), resource_pool_slug=None,
    )
    assert unbound.default_resource_pool_slug == ''
    assert unbound.default_resource_pool_name == ''
    project.refresh_from_db()
    assert project.default_resource_pool_slug == ''
    assert project.default_resource_pool_name == ''


@pytest.mark.django_db(transaction=True)
def test_project_resource_pool_requires_project_admin_before_scheduler_call(monkeypatch):
    F.make_user_pool(user_id=721, total=None)
    F.make_user_pool(user_id=722, total=None)
    project = F.make_project(owner_user_id=721)
    F.add_member(project.id, 722, role='developer')

    from backend.exceptions import IDORError
    operations = _operations()

    scheduler_call = patch.object(
        operations,
        'list_resource_pool_assignment_options',
        side_effect=AssertionError('越权用户不应调用 Scheduler'),
    )
    with scheduler_call:
        with pytest.raises(IDORError):
            operations.project_resource_pool_options(F.actor(722), str(project.id))
        with pytest.raises(IDORError):
            operations.update_project_resource_pool(
                F.actor(722), str(project.id), resource_pool_slug='preset-v12',
            )


@pytest.mark.django_db(transaction=True)
def test_scheduler_unavailable_does_not_change_project_binding(monkeypatch):
    F.make_user_pool(user_id=723, total=None)
    project = F.make_project(owner_user_id=723)

    from backend.exceptions import UpstreamUnavailable
    operations = _operations()

    monkeypatch.setattr(
        operations,
        'list_resource_pool_assignment_options',
        lambda _actor: (_ for _ in ()).throw(
            UpstreamUnavailable('训练调度资源池暂不可用')
        ),
    )

    with pytest.raises(UpstreamUnavailable):
        operations.update_project_resource_pool(
            F.actor(723), str(project.id), resource_pool_slug='preset-v12',
        )

    project.refresh_from_db()
    assert project.default_resource_pool_slug == ''
    assert project.default_resource_pool_name == ''
    JobOutboxEvent = F.get_model('JobOutboxEvent')
    assert not JobOutboxEvent.objects.filter(
        aggregate_id=project.id,
        event_type='training.project.resource_pool.updated',
    ).exists()


@pytest.mark.django_db(transaction=True)
def test_project_binding_rejects_pool_not_returned_by_scheduler(monkeypatch):
    F.make_user_pool(user_id=724, total=None)
    project = F.make_project(owner_user_id=724)

    from backend.exceptions import NotFound
    operations = _operations()

    monkeypatch.setattr(operations, 'list_resource_pool_assignment_options', lambda _actor: ())

    with pytest.raises(NotFound, match='资源池不存在'):
        operations.update_project_resource_pool(
            F.actor(724), str(project.id), resource_pool_slug='missing-pool',
        )


@pytest.mark.django_db(transaction=True)
def test_resource_pool_update_api_preserves_access_summary_and_rejects_unknown_fields(monkeypatch):
    F.make_user_pool(user_id=725, total=None)
    project = F.make_project(owner_user_id=725)
    operations = _operations()
    monkeypatch.setattr(operations, 'list_resource_pool_assignment_options', lambda _actor: (_option(),))

    from backend.api import projects

    actor = F.actor(725)
    request = SimpleNamespace(
        data={'slug': 'preset-v12'},
        body=b'',
        context=SimpleNamespace(principal=actor),
    )
    response = projects.update_resource_pool(request, project.id)
    body = json.loads(response.content.decode('utf-8'))
    assert response.status_code == 200
    assert body['data']['default_resource_pool']['slug'] == 'preset-v12'
    assert body['data']['can_manage_project'] is True

    unknown_request = SimpleNamespace(
        data={'slug': 'preset-v12', 'unexpected': True},
        body=b'',
        context=SimpleNamespace(principal=actor),
    )
    unknown_response = projects.update_resource_pool(unknown_request, project.id)
    unknown_body = json.loads(unknown_response.content.decode('utf-8'))
    assert unknown_response.status_code == 400
    assert unknown_body['code'] == 'training.unknown_fields'


@pytest.mark.django_db(transaction=True)
def test_scheduler_job_projection_carries_project_default_resource_pool():
    F.make_user_pool(user_id=726, total='100')
    project = F.make_project(owner_user_id=726)
    project.default_resource_pool_slug = 'preset-v12'
    project.default_resource_pool_name = 'preset v12'
    project.save(update_fields=('default_resource_pool_slug', 'default_resource_pool_name'))
    experiment = F.make_experiment(project_id=project.id, created_by_id=726)
    environment = F.make_env_preset_version(project_id=project.id, created_by_id=726)
    spec = F.make_job_spec(
        project_id=project.id,
        experiment_id=experiment.id,
        env_version_id=environment.id,
    )

    from backend.services.submission import SubmissionService
    from backend.services.job_query import api_job_get

    submitted = SubmissionService.submit(F.actor(726), spec)
    with F.sdk_call_context(caller_plugin_id='training-scheduler'):
        payload = api_job_get(
            {'user_id': 0, 'service_caller_plugin_id': 'training-scheduler'},
            submitted.job_id,
        )

    assert payload['default_resource_pool_slug'] == 'preset-v12'


@pytest.mark.django_db(transaction=True)
def test_resource_settings_atomic_update_and_idempotent_replay(monkeypatch):
    from decimal import Decimal
    ops = _operations()
    F.make_user_pool(user_id=746, total=None)
    p = F.make_project(owner_user_id=746, pool_total='100', pool_used='20', pool_reserved='5')
    monkeypatch.setattr(ops, 'list_resource_pool_assignment_options', lambda _: (_option(),))
    before = ops.repo().project(str(p.id)).version
    fields = dict(resource_pool_slug='preset-v12', expected_resource_pool_slug=None,
                  agent_auto_approve_threshold_gpu_hours=Decimal('10'), expected_agent_threshold=None,
                  new_pool_total_gpu_hours=Decimal('150'), expected_pool_total_gpu_hours=Decimal('100'))
    updated = ops.update_project_resource_settings(F.actor(746, is_superuser=True), str(p.id), **fields)
    assert (updated.default_resource_pool_slug, updated.agent_auto_approve_threshold_gpu_hours, updated.pool_total_gpu_hours) == ('preset-v12', 10, 150)
    assert ops.repo().project(str(p.id)).version == before + 1
    events = F.get_model('JobOutboxEvent').objects.filter(aggregate_id=p.id, event_type__in=['training.project.resource_pool.updated','training.project.agent_threshold.updated'])
    assert events.count() == 2
    ops.update_project_resource_settings(F.actor(746, is_superuser=True), str(p.id), **fields)
    assert ops.repo().project(str(p.id)).version == before + 1
    assert events.count() == 2


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('invalid', ['quota', 'pool', 'threshold', 'stale', 'unauthorized'])
def test_resource_settings_failure_never_partially_commits(monkeypatch, invalid):
    from decimal import Decimal
    from backend.exceptions import Conflict, Forbidden, IDORError, NotFound, ValidationError
    ops = _operations()
    F.make_user_pool(user_id=747, total=None)
    p = F.make_project(owner_user_id=747, pool_total='100', pool_used='20', pool_reserved='5')
    F.add_member(p.id, 748, role='developer')
    monkeypatch.setattr(ops, 'list_resource_pool_assignment_options', lambda _: (_option(),))
    original = ops.repo().project(str(p.id))
    fields = dict(resource_pool_slug='preset-v12', expected_resource_pool_slug=None,
                  agent_auto_approve_threshold_gpu_hours=Decimal('10'), expected_agent_threshold=None,
                  new_pool_total_gpu_hours=Decimal('150'), expected_pool_total_gpu_hours=Decimal('100'))
    if invalid == 'quota': fields['new_pool_total_gpu_hours'] = Decimal('24')
    if invalid == 'pool': fields['resource_pool_slug'] = 'unavailable'
    if invalid == 'threshold': fields['agent_auto_approve_threshold_gpu_hours'] = Decimal('-1')
    if invalid == 'stale': fields['expected_pool_total_gpu_hours'] = Decimal('90')
    with pytest.raises((Conflict, Forbidden, IDORError, NotFound, ValidationError)):
        ops.update_project_resource_settings(F.actor(748 if invalid == 'unauthorized' else 747, is_superuser=invalid != 'unauthorized'), str(p.id), **fields)
    current=ops.repo().project(str(p.id))
    assert current.version == original.version
    assert (current.default_resource_pool_slug, current.agent_auto_approve_threshold_gpu_hours, current.pool_total_gpu_hours) == (original.default_resource_pool_slug, original.agent_auto_approve_threshold_gpu_hours, original.pool_total_gpu_hours)
    assert not F.get_model('JobOutboxEvent').objects.filter(aggregate_id=p.id, event_type__in=['training.project.resource_pool.updated','training.project.agent_threshold.updated']).exists()


@pytest.mark.django_db(transaction=True)
def test_resource_settings_threshold_permission_rejects_whole_request(monkeypatch):
    from backend.api import projects
    F.make_user_pool(user_id=749, total=None)
    p = F.make_project(owner_user_id=749, pool_total='100')
    actor=F.actor(749)
    monkeypatch.setattr(projects.H,'require_actor',lambda _:actor)
    monkeypatch.setattr(projects.H,'has_permission',lambda *_:False)
    req=SimpleNamespace(data={'agent_auto_approve_threshold_gpu_hours':'5','expected_agent_threshold':None,'pool_total_gpu_hours':'150','expected_pool_total_gpu_hours':'100'}, body=b'', context=SimpleNamespace(principal=actor))
    response=projects.update_resource_settings(req,p.id)
    assert response.status_code==403
    p.refresh_from_db()
    assert p.pool_total_gpu_hours==100
    assert p.agent_auto_approve_threshold_gpu_hours is None
    req.data={'pool_total_gpu_hours':'150'}
    assert projects.update_resource_settings(req,p.id).status_code==400


@pytest.mark.django_db(transaction=True)
def test_only_system_admin_can_configure_project_quota_and_preview(monkeypatch):
    from decimal import Decimal
    from backend.exceptions import Forbidden
    ops = _operations()
    F.make_user_pool(user_id=750, total='200', used='20', reserved='10')
    p = F.make_project(owner_user_id=750, pool_total='100')
    F.add_member(p.id, 751, role='admin')
    before = ops.repo().project(str(p.id)).version
    for uid in (750, 751):
        actor=F.actor(uid)
        with pytest.raises(Forbidden):
            ops.update_project_pool(actor, str(p.id), new_pool_total_gpu_hours=Decimal('120'))
        with pytest.raises(Forbidden):
            ops.preview_project_pool_update(actor, str(p.id), new_pool_total_gpu_hours=Decimal('120'))
        with pytest.raises(Forbidden):
            ops.update_project_resource_settings(actor, str(p.id), new_pool_total_gpu_hours=Decimal('120'),
                expected_pool_total_gpu_hours=Decimal('100'), agent_auto_approve_threshold_gpu_hours=Decimal('4'), expected_agent_threshold=None)
    assert ops.repo().project(str(p.id)).version == before
    sysadmin = F.actor(752, is_superuser=True)
    updated=ops.update_project_resource_settings(sysadmin,str(p.id),new_pool_total_gpu_hours=Decimal('120'),expected_pool_total_gpu_hours=Decimal('100'))
    assert updated.pool_total_gpu_hours==120
    assert ops.preview_project_pool_update(sysadmin,str(p.id),new_pool_total_gpu_hours=Decimal('130'))['user_pool_remaining_gpu_hours']=='170.000000'


@pytest.mark.django_db(transaction=True)
def test_project_admin_can_save_other_settings_without_quota(monkeypatch):
    ops = _operations()
    p=F.make_project(owner_user_id=753,pool_total='100')
    monkeypatch.setattr(ops, 'list_resource_pool_assignment_options', lambda _: (_option(),))
    dto=ops.update_project_resource_settings(F.actor(753),str(p.id),
        resource_pool_slug='preset-v12',expected_resource_pool_slug=None,
        agent_auto_approve_threshold_gpu_hours=10,expected_agent_threshold=None)
    assert (dto.default_resource_pool_slug,dto.agent_auto_approve_threshold_gpu_hours,dto.pool_total_gpu_hours)==('preset-v12',10,100)


@pytest.mark.django_db(transaction=True)
def test_project_quota_visibility_is_scope_limited():
    ops=_operations()
    F.make_user_pool(user_id=754,total='100',used='20',reserved='5')
    p=F.make_project(owner_user_id=754,pool_total='40')
    F.add_member(p.id,755,role='admin')
    owner=ops.project_access_summary(F.actor(754),str(p.id))
    member=ops.project_access_summary(F.actor(755),str(p.id))
    admin=ops.project_access_summary(F.actor(756,is_superuser=True),str(p.id))
    assert owner['can_configure_project_quota'] is False and member['can_configure_project_quota'] is False
    assert owner['budget_source_quota']=={'state':'limited','remaining_gpu_hours':'75.000000'}
    assert 'budget_source_quota' not in member
    assert admin['can_configure_project_quota'] is True and admin['budget_source_quota']==owner['budget_source_quota']


@pytest.mark.django_db(transaction=True)
def test_initial_quota_can_only_be_assigned_by_system_admin():
    from decimal import Decimal
    from backend.exceptions import Forbidden
    ops = _operations()
    F.make_user_pool(user_id=757,total='100')
    with pytest.raises(Forbidden):
        ops.create_project(F.actor(757),name='ordinary',pool_total_gpu_hours=Decimal('10'))
    assert ops.create_project(F.actor(757),name='zero',pool_total_gpu_hours=Decimal('0')).pool_total_gpu_hours==0
    assert ops.create_project(F.actor(758,is_superuser=True),name='allocated',pool_total_gpu_hours=Decimal('10')).pool_total_gpu_hours==10


@pytest.mark.django_db(transaction=True)
def test_multi_pool_binding_migrates_legacy_singleton_atomically(monkeypatch):
    from backend.exceptions import Conflict, NotFound, ValidationError
    ops=_operations()
    p=F.make_project(owner_user_id=760, pool_total='100')
    p.default_resource_pool_slug='p4'
    p.default_resource_pool_name='Tesla P4'
    p.save(update_fields=['default_resource_pool_slug','default_resource_pool_name'])
    assert ops.repo().project(str(p.id)).resource_pool_slugs==('p4',)
    monkeypatch.setattr(ops,'list_resource_pool_assignment_options',lambda _:(_option(slug='p4',name='Tesla P4'),_option(slug='v100',name='Tesla V100')))
    before=ops.repo().project(str(p.id)).version
    result=ops.update_project_resource_settings(F.actor(760),str(p.id),resource_pool_slugs=['v100','p4'],expected_resource_pool_slugs=['p4'])
    assert result.resource_pool_slugs==('p4','v100')
    assert [x.name for x in result.resource_pool_bindings]==['Tesla P4','Tesla V100']
    p.refresh_from_db()
    assert p.default_resource_pools_json==[{'slug':'p4','name':'Tesla P4'},{'slug':'v100','name':'Tesla V100'}]
    assert ops.repo().project(str(p.id)).version==before+1
    # Replays and permutations are idempotent; retired singleton callers cannot drop the second pool.
    ops.update_project_resource_settings(F.actor(760),str(p.id),resource_pool_slugs=['p4','v100'],expected_resource_pool_slugs=['p4'])
    assert ops.repo().project(str(p.id)).version==before+1
    with pytest.raises(Conflict):
        ops.update_project_resource_pool(F.actor(760),str(p.id),resource_pool_slug='p4')
    with pytest.raises(Conflict):
        ops.update_project_resource_settings(F.actor(760),str(p.id),resource_pool_slugs=['p4'],expected_resource_pool_slugs=['p4'])
    with pytest.raises(NotFound):
        ops.update_project_resource_settings(F.actor(760),str(p.id),resource_pool_slugs=['p4','foreign'],expected_resource_pool_slugs=['p4','v100'])
    with pytest.raises(ValidationError):
        ops.update_project_resource_settings(F.actor(760),str(p.id),resource_pool_slugs=['p4','p4'],expected_resource_pool_slugs=['p4','v100'])
    assert ops.repo().project(str(p.id)).resource_pool_slugs==('p4','v100')
    cleared=ops.update_project_resource_settings(F.actor(760),str(p.id),resource_pool_slugs=[],expected_resource_pool_slugs=['v100','p4'])
    assert cleared.resource_pool_slugs==()
    p.refresh_from_db()
    assert p.default_resource_pool_slug=='' and p.default_resource_pools_json==[]


@pytest.mark.django_db(transaction=True)
def test_multi_pool_api_validates_array_and_returns_all_bindings(monkeypatch):
    from backend.api import projects
    p=F.make_project(owner_user_id=761)
    ops=_operations()
    monkeypatch.setattr(ops,'list_resource_pool_assignment_options',lambda _:(_option(slug='p4',name='Tesla P4'),_option(slug='v100',name='Tesla V100')))
    actor=F.actor(761)
    request=SimpleNamespace(data={'resource_pool_slugs':['v100','p4'],'expected_resource_pool_slugs':[]},body=b'',context=SimpleNamespace(principal=actor))
    response=projects.update_resource_settings(request,p.id)
    assert response.status_code==200
    assert json.loads(response.content)['data']['default_resource_pools']==[{'slug':'p4','name':'Tesla P4'},{'slug':'v100','name':'Tesla V100'}]
    request.data={'resource_pool_slugs':'v100','expected_resource_pool_slugs':['p4','v100']}
    assert projects.update_resource_settings(request,p.id).status_code==400


def test_malformed_pool_scope_fails_closed():
    from backend.resource_pool_bindings import stored_pool_bindings, scoped_pool_slugs
    with pytest.raises(ValueError):
        stored_pool_bindings([{'slug':'v100','name':'Tesla V100'}],'p4','Tesla P4')
    with pytest.raises(ValueError):
        scoped_pool_slugs([], 'p4')
    with pytest.raises(ValueError):
        scoped_pool_slugs(['p4','p4'])
