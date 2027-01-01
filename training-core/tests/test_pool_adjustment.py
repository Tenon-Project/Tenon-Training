"""资源池调整一致性测试。"""
from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

import pytest

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def _bind_project_declared_data(monkeypatch: pytest.MonkeyPatch):
    return F.bind_declared_worker_plugin(monkeypatch)


def _stub_gate_approved():
    from backend.services import approval_gate as G
    from backend.services.approval_gate import DecisionResult
    return patch.object(G, 'request_approval', return_value=DecisionResult(status='approved', approval_id='APP-1', reason=''))


@pytest.mark.django_db(transaction=True)
def test_admin_lowering_pool_below_committed_is_rejected():
    F.make_user_pool(user_id=200, total=None)
    project = F.make_project(owner_user_id=200, pool_total='100', pool_used='10', pool_reserved='50')

    from backend.exceptions import Conflict
    from backend.services.project import update_project_pool

    with pytest.raises(Conflict):
        update_project_pool(F.actor(200, is_superuser=True), str(project.id), new_pool_total_gpu_hours=Decimal('59'))

    project.refresh_from_db()
    assert project.pool_total_gpu_hours == Decimal('100.000000')
    assert project.over_committed is False

    JobOutboxEvent = F.get_model('JobOutboxEvent')
    events = list(JobOutboxEvent.objects.filter(event_type='training.project.over_committed'))
    assert not any(str(e.aggregate_id) == str(project.id) for e in events)


@pytest.mark.django_db(transaction=True)
def test_admin_raising_pool_clears_over_committed_when_math_allows():
    F.make_user_pool(user_id=201, total=None)
    project = F.make_project(
        owner_user_id=201,
        pool_total='10',
        pool_reserved='50',
        over_committed=True,
    )

    from backend.services.project import update_project_pool

    dto = update_project_pool(F.actor(201, is_superuser=True), str(project.id), new_pool_total_gpu_hours=Decimal('100'))

    assert dto.over_committed is False


@pytest.mark.django_db(transaction=True)
def test_admin_raising_pool_still_below_committed_is_rejected():
    F.make_user_pool(user_id=202, total=None)
    project = F.make_project(
        owner_user_id=202,
        pool_total='10',
        pool_reserved='50',
        over_committed=True,
    )

    from backend.exceptions import Conflict
    from backend.services.project import update_project_pool

    with pytest.raises(Conflict):
        update_project_pool(F.actor(202, is_superuser=True), str(project.id), new_pool_total_gpu_hours=Decimal('20'))

    project.refresh_from_db()
    assert project.over_committed is True


@pytest.mark.django_db(transaction=True)
def test_settle_auto_clears_over_committed_when_reserved_drops(monkeypatch):
    F.bind_declared_worker_plugin(monkeypatch)
    F.make_user_pool(user_id=203, total=None, reserved='2')
    project = F.make_project(owner_user_id=203, pool_total='1', pool_reserved='2', over_committed=True)
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)

    import uuid as uuid_mod
    TrainingJob = F.get_model('TrainingJob')
    job = TrainingJob.objects.create(
        id=uuid_mod.uuid4(),
        experiment_id=exp.id,
        project_id=project.id,
        submitted_by_user_id=203,
        state='running',
        gpu_request_json={'count': 2, 'kind': 'gpu'},
        estimated_gpu_hours=Decimal('2'),
        reserved_gpu_hours=Decimal('2'),
        max_runtime_seconds=3600,
        env_preset_version_id=env.id,
        dataset_version_ids_json=[],
        entrypoint='train.py',
        args_json=[],
        env_vars_json={},
        repro_bundle_json={},
        assigned_node_uuids_json=[],
        assigned_gpu_alloc_ids_json=[],
    )

    from backend.dtos import ActorContext
    from backend.services.settlement import SettlementService

    SettlementService.settle(
        caller_plugin_id='training-scheduler',
        actor=ActorContext(user_id=203),
        job_id=str(job.id),
        actual_gpu_hours=Decimal('0.5'),
        outcome='completed',
    )

    project.refresh_from_db()
    assert project.over_committed is False


@pytest.mark.django_db(transaction=True)
def test_submission_refused_while_over_committed(monkeypatch):
    F.bind_declared_worker_plugin(monkeypatch)
    F.make_user_pool(user_id=204, total=None)
    project = F.make_project(owner_user_id=204, pool_total='1000', over_committed=True)
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    spec = F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id)

    from backend.exceptions import OverCommittedError
    from backend.services.submission import SubmissionService

    with pytest.raises(OverCommittedError):
        SubmissionService.submit(F.actor(204), spec)


@pytest.mark.django_db(transaction=True)
def test_non_admin_cannot_adjust_pool():
    F.make_user_pool(user_id=205, total=None)
    F.make_user_pool(user_id=206, total=None)
    project = F.make_project(owner_user_id=205, pool_total='100')
    F.add_member(project.id, 206, role='developer')

    from backend.exceptions import Forbidden
    from backend.services.project import update_project_pool

    with pytest.raises(Forbidden):
        update_project_pool(F.actor(206), str(project.id), new_pool_total_gpu_hours=Decimal('50'))


@pytest.mark.django_db(transaction=True)
def test_preview_project_pool_update_reports_inflight_budget_impact():
    F.make_user_pool(user_id=211, total='100', reserved='10', used='20')
    project = F.make_project(owner_user_id=211, pool_total='80', pool_used='5', pool_reserved='30')

    from backend.services.project import preview_project_pool_update

    preview = preview_project_pool_update(
        F.actor(211, is_superuser=True),
        str(project.id),
        new_pool_total_gpu_hours=Decimal('20'),
    )

    assert preview['previous_pool_total_gpu_hours'] == '80.000000'
    assert preview['new_pool_total_gpu_hours'] == '20'
    assert preview['pool_reserved_gpu_hours'] == '30.000000'
    assert preview['will_be_over_committed'] is True
    assert preview['would_affect_inflight_budget_consistency'] is True
    assert preview['would_be_rejected'] is True
    assert preview['minimum_safe_pool_total_gpu_hours'] == '35.000000'
    assert preview['budget_source_user_id'] == 211
    assert preview['user_pool_unlimited'] is False


@pytest.mark.django_db(transaction=True)
def test_pool_adjustment_emits_only_over_commit_event_when_flag_changes():
    F.make_user_pool(user_id=207, total=None)
    project = F.make_project(owner_user_id=207, pool_total='100', pool_reserved='10')

    from backend.services.project import update_project_pool

    update_project_pool(F.actor(207, is_superuser=True), str(project.id), new_pool_total_gpu_hours=Decimal('50'))

    JobOutboxEvent = F.get_model('JobOutboxEvent')
    over = JobOutboxEvent.objects.filter(event_type='training.project.over_committed', aggregate_id=project.id)
    cleared = JobOutboxEvent.objects.filter(event_type='training.project.over_commit_cleared', aggregate_id=project.id)
    assert over.count() == 0
    assert cleared.count() == 0


@pytest.mark.django_db(transaction=True)
def test_update_user_pool_rejects_limit_below_used_plus_reserved():
    """管理员不能把用户池月度额度降到已使用与在飞预留之和以下。"""
    F.make_user_pool(user_id=212, total='100', used='20', reserved='5')

    from backend.exceptions import Conflict
    from backend.services.project import update_user_pool

    with pytest.raises(Conflict):
        update_user_pool(
            F.actor(1, is_superuser=True),
            target_user_id=212,
            new_total_gpu_hours_per_month=Decimal('24.999999'),
        )

    UserResourcePool = F.get_model('UserResourcePool')
    row = UserResourcePool.objects.get(user_id=212)
    assert row.total_gpu_hours_per_month == Decimal('100.000000')


@pytest.mark.django_db(transaction=True)
def test_update_user_pool_stores_resource_limits():
    """用户池更新必须持久化 CPU、内存、存储与 runner 限制。"""
    F.make_user_pool(user_id=216, total='100')

    from backend.services.project import get_user_pool_status, update_user_pool

    result = update_user_pool(
        F.actor(1, is_superuser=True),
        target_user_id=216,
        new_total_gpu_hours_per_month=Decimal('200'),
        cpu_cores_limit=16,
        cpu_model='AMD EPYC 9654',
        memory_gb_limit=Decimal('256'),
        storage_gb_limit=Decimal('2048'),
        runner_kind_limit='docker',
    )

    assert result['cpu_cores_limit'] == 16
    assert result['cpu_model'] == 'AMD EPYC 9654'
    assert Decimal(result['memory_gb_limit']) == Decimal('256')
    assert Decimal(result['storage_gb_limit']) == Decimal('2048')
    assert result['runner_kind_limit'] == 'docker'

    status = get_user_pool_status(F.actor(1, is_superuser=True), 216)
    assert status['cpu_cores_limit'] == 16
    assert status['runner_kind_limit'] == 'docker'

    UserResourcePool = F.get_model('UserResourcePool')
    row = UserResourcePool.objects.get(user_id=216)
    assert row.cpu_cores_limit == 16
    assert row.cpu_model == 'AMD EPYC 9654'
    assert row.memory_gb_limit == Decimal('256.000000')
    assert row.storage_gb_limit == Decimal('2048.000000')
    assert row.runner_kind_limit == 'docker'

    # A separate monthly or concurrency edit must not unset the finite store
    # allowance. Exercise the real HTTP parser and persisted repository,
    # not a mocked call or a blanket full-field form payload.
    import json
    from types import SimpleNamespace
    from django.test import RequestFactory
    from backend.api.pools import update_user_pool as update_user_pool_http

    def post_quota(body):
        request = RequestFactory().post('/pools/users/216/update', data=json.dumps(body),
                                        content_type='application/json')
        # The plugin HTTP dispatcher supplies the decoded JSON as request.data.
        request.data = json.loads(request.body)
        request.context = SimpleNamespace(principal=SimpleNamespace(
            is_anonymous=False, user_id=1, username='admin', is_superuser=True,
        ))
        response = update_user_pool_http(request, 216)
        assert response.status_code == 200, response.content
        row.refresh_from_db()

    post_quota({'total_gpu_hours_per_month': '250', 'workspace_concurrency_limit': 2})
    assert row.storage_gb_limit == Decimal('2048.000000')
    assert row.total_gpu_hours_per_month == Decimal('250.000000')
    assert row.workspace_concurrency_limit == 2
    # Explicit clearing remains an explicit administrative action, not an
    # implicit consequence of editing another resource dimension.
    post_quota({'storage_gb_limit': None})
    assert row.storage_gb_limit is None
    assert row.total_gpu_hours_per_month == Decimal('250.000000')


@pytest.mark.django_db(transaction=True)
def test_submission_rejects_runner_kind_outside_user_pool_limit(monkeypatch):
    """提交任务时必须执行用户池 runner 类型限制。"""
    F.bind_declared_worker_plugin(monkeypatch)
    F.make_user_pool(user_id=217, total='100', reserved='0', used='0')
    project = F.make_project(owner_user_id=217, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=217)
    env = F.make_env_preset_version(
        project_id=project.id,
        created_by_id=217,
        kind='venv',
        spec={'kind': 'venv', 'image_digest': 'sha256:abcd' + '0' * 60,
              'venv_archive_url': 'https://example.test/venv.tar.gz'},
    )

    from backend.exceptions import ValidationError
    from backend.services.project import update_user_pool
    from backend.services.submission import SubmissionService

    update_user_pool(
        F.actor(1, is_superuser=True),
        target_user_id=217,
        new_total_gpu_hours_per_month=Decimal('100'),
        runner_kind_limit='docker',
    )

    with pytest.raises(ValidationError):
        SubmissionService.submit(
            F.actor(217),
            F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id),
        )


@pytest.mark.django_db(transaction=True)
def test_manual_user_pool_cycle_reset_preserves_reserved_budget():
    """手动月度重置只清 used，保留未结算任务的 reserved。"""
    F.make_user_pool(user_id=213, total='100', used='12.5', reserved='3.25')

    from backend.services.project import reset_user_pool_cycle

    result = reset_user_pool_cycle(
        F.actor(1, is_superuser=True),
        target_user_id=213,
    )

    assert result['used_this_cycle'] == '0'
    assert result['reserved_this_cycle'] == '3.250000'

    UserResourcePool = F.get_model('UserResourcePool')
    row = UserResourcePool.objects.get(user_id=213)
    assert row.used_this_cycle == Decimal('0.000000')
    assert row.reserved_this_cycle == Decimal('3.250000')

    JobOutboxEvent = F.get_model('JobOutboxEvent')
    event = JobOutboxEvent.objects.get(event_type='training.user_pool.cycle_reset')
    assert event.payload_json['carried_reserved_this_cycle'] == '3.250000'


@pytest.mark.django_db(transaction=True)
def test_auto_user_pool_cycle_reset_preserves_reserved_budget():
    """自动月度重置同样保留在飞任务预留额度。"""
    F.make_user_pool(user_id=214, total='100', used='9', reserved='4')

    from backend.services.project import auto_reset_expired_user_pools

    result = auto_reset_expired_user_pools({})

    assert result['reset_count'] == 1
    UserResourcePool = F.get_model('UserResourcePool')
    row = UserResourcePool.objects.get(user_id=214)
    assert row.used_this_cycle == Decimal('0.000000')
    assert row.reserved_this_cycle == Decimal('4.000000')


def test_auto_user_pool_cycle_reset_rejects_unknown_worker_payload():
    from backend.exceptions import ValidationError
    from backend.services.project import auto_reset_expired_user_pools

    with pytest.raises(ValidationError, match='未知字段'):
        auto_reset_expired_user_pools({'unexpected': True})


@pytest.mark.django_db(transaction=True)
def test_pool_adjustment_rejects_negative():
    F.make_user_pool(user_id=208, total=None)
    project = F.make_project(owner_user_id=208, pool_total='100')

    from backend.exceptions import ValidationError
    from backend.services.project import update_project_pool

    with pytest.raises(ValidationError):
        update_project_pool(F.actor(208, is_superuser=True), str(project.id), new_pool_total_gpu_hours=Decimal('-1'))


@pytest.mark.django_db(transaction=True)
def test_create_project_auto_created_user_pool_defaults_to_zero_quota():
    from backend.services.project import create_project, get_user_pool_status

    dto = create_project(
        F.actor(209),
        name='quota-default-project',
        pool_total_gpu_hours=Decimal('0'),
    )

    UserResourcePool = F.get_model('UserResourcePool')
    row = UserResourcePool.objects.get(user_id=209)
    assert row.total_gpu_hours_per_month == Decimal('0.000000')

    status = get_user_pool_status(F.actor(209), 209)
    assert status['unlimited'] is False
    assert status['total_gpu_hours_per_month'] == '0.000000'
    assert dto.budget_source_user_id == 209


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('bad_name', ['bad\u0001name', 'bad<script>', 'bad\nname', 'bad\u200bname'])
def test_project_name_rejects_control_and_markup_characters(bad_name):
    from backend.exceptions import ValidationError
    from backend.services.project import create_project, update_project_meta

    with pytest.raises(ValidationError, match='控制字符'):
        create_project(F.actor(210), name=bad_name, pool_total_gpu_hours=Decimal('0'))

    project = F.make_project(owner_user_id=210, pool_total='100')
    with pytest.raises(ValidationError, match='控制字符'):
        update_project_meta(F.actor(210), str(project.id), name=bad_name)


@pytest.mark.django_db(transaction=True)
def test_project_name_accepts_cjk_and_spaces():
    from backend.services.project import create_project

    dto = create_project(
        F.actor(211),
        name='训练项目 2026 验收',
        pool_total_gpu_hours=Decimal('0'),
    )
    assert dto.name == '训练项目 2026 验收'


@pytest.mark.django_db(transaction=True)
def test_missing_user_pool_status_is_zero_quota_not_implicit_unlimited():
    from backend.services.project import get_user_pool_status

    status = get_user_pool_status(F.actor(210), 210)

    assert status['unlimited'] is False
    assert status['total_gpu_hours_per_month'] == '0'
    assert status['remaining_this_cycle'] == '0'


@pytest.mark.django_db(transaction=True)
def test_transfer_budget_source_to_another_member():
    """管理员可以将预算源用户转移到另一个项目成员。"""
    F.make_user_pool(user_id=300, total=None)
    F.make_user_pool(user_id=301, total=None)
    project = F.make_project(owner_user_id=300, pool_total='100')
    F.add_member(project.id, 301)

    from backend.services.project import transfer_budget_source

    with _stub_gate_approved():
        dto = transfer_budget_source(F.actor(300), str(project.id), new_user_id=301)
    assert int(dto.budget_source_user_id) == 301


@pytest.mark.django_db(transaction=True)
def test_transfer_budget_source_rejects_non_member():
    """转移到非项目成员应拒绝。"""
    F.make_user_pool(user_id=302, total=None)
    F.make_user_pool(user_id=303, total=None)
    project = F.make_project(owner_user_id=302, pool_total='100')

    from backend.services.project import transfer_budget_source
    from backend.exceptions import ValidationError

    with pytest.raises(ValidationError, match='不是项目成员'):
        transfer_budget_source(F.actor(302), str(project.id), new_user_id=303)


@pytest.mark.django_db(transaction=True)
def test_transfer_budget_source_rejects_same_user():
    """转移到相同的预算源用户应拒绝。"""
    F.make_user_pool(user_id=304, total=None)
    project = F.make_project(owner_user_id=304, pool_total='100')

    from backend.services.project import transfer_budget_source
    from backend.exceptions import ValidationError

    with pytest.raises(ValidationError, match='与当前相同'):
        transfer_budget_source(F.actor(304), str(project.id), new_user_id=304)


@pytest.mark.django_db(transaction=True)
def test_transfer_budget_source_rejects_non_admin():
    """非管理员不能转移预算源。"""
    F.make_user_pool(user_id=305, total=None)
    F.make_user_pool(user_id=306, total=None)
    project = F.make_project(owner_user_id=305, pool_total='100')
    F.add_member(project.id, 306)

    from backend.services.project import transfer_budget_source
    from backend.exceptions import IDORError

    with pytest.raises(IDORError):
        transfer_budget_source(F.actor(306), str(project.id), new_user_id=306)


@pytest.mark.django_db(transaction=True)
def test_budget_precheck_cpu_negative_pool_does_not_admit_gpu():
    import json
    from types import SimpleNamespace
    from django.test import RequestFactory
    from backend.api.pools import budget_precheck

    F.make_user_pool(user_id=220, total="0", used="1")
    project = F.make_project(owner_user_id=220, pool_total="0", pool_used="0.000278", over_committed=True)

    def precheck(request_gpu):
        body = {"gpu_request": request_gpu, "max_runtime_seconds": 120}
        request = RequestFactory().post('/budget-precheck', data=json.dumps(body), content_type='application/json')
        request.data = body
        request.context = SimpleNamespace(principal=SimpleNamespace(
            user_id=220, username='quota-user', is_anonymous=False, is_superuser=False,
        ))
        response = budget_precheck(request, project.id)
        assert response.status_code == 200, response.content
        return json.loads(response.content)['data']

    cpu = precheck({"kind": "cpu", "count": 1, "vendor": "cpu", "min_memory_gb": 0})
    assert cpu["estimated_gpu_hours"] == "0.000000"
    assert cpu["project_remaining_gpu_hours"] == "-0.000278"
    assert cpu["user_pool_remaining_gpu_hours"] == "-1.000000"
    assert cpu["over_committed"] is True
    assert cpu["sufficient"] and cpu["project_sufficient"] and cpu["user_pool_sufficient"]
    gpu = precheck({"kind": "gpu", "count": 1, "vendor": "nvidia", "min_memory_gb": 0})
    assert not gpu["sufficient"] and not gpu["project_sufficient"] and not gpu["user_pool_sufficient"]


@pytest.mark.django_db(transaction=True)
def test_budget_precheck_requires_existing_resource_pool_for_cpu():
    import json
    from types import SimpleNamespace
    from django.test import RequestFactory
    from backend.api.pools import budget_precheck

    project = F.make_project(owner_user_id=221, pool_total="0")
    body = {"gpu_request": {"kind": "cpu", "count": 1, "vendor": "cpu", "min_memory_gb": 0},
            "max_runtime_seconds": 120}
    request = RequestFactory().post('/budget-precheck', data=json.dumps(body), content_type='application/json')
    request.data = body
    request.context = SimpleNamespace(principal=SimpleNamespace(
        user_id=221, username='quota-user', is_anonymous=False, is_superuser=False,
    ))
    response = budget_precheck(request, project.id)
    assert response.status_code == 200
    result = json.loads(response.content)['data']
    assert result["project_sufficient"] is True
    assert result["user_pool_sufficient"] is False
    assert result["sufficient"] is False
