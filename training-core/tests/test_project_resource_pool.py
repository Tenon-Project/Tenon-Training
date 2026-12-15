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
