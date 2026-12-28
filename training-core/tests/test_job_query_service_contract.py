"""任务查询服务契约测试，覆盖引用标签投影与失败诊断摘要的边界。"""
from __future__ import annotations

import uuid

import pytest

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def _declared_data_plugin(monkeypatch):
    """绑定已声明的 worker 插件数据网关。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。

    Returns:
        None: 不返回夹具产物，仅在测试期间完成绑定。
    """
    F.bind_declared_worker_plugin(monkeypatch)


@pytest.mark.django_db(transaction=True)
def test_scheduler_job_get_returns_none_for_missing_job():
    """调度器查询不存在的任务时返回 None 而不是抛异常。"""
    from backend.services.job_query import api_job_get

    with F.sdk_call_context(caller_plugin_id='training-scheduler'):
        result = api_job_get(
            {
                'user_id': 0,
                'service_caller_plugin_id': 'training-scheduler',
            },
            str(uuid.uuid4()),
        )

    assert result is None


def test_job_record_key_candidates_cover_sqlite_hex_and_route_uuid_forms():
    """记录键候选同时覆盖 SQLite 十六进制与路由 UUID 两种形态。"""
    from backend.repositories.job_queries import _canonical_record_id, _record_key_candidates

    canonical = "c2500000-0000-0000-0000-000000000004"

    assert _record_key_candidates(canonical) == (
        canonical,
        "c2500000000000000000000000000004",
    )
    assert _canonical_record_id("c2500000000000000000000000000004") == canonical


@pytest.mark.django_db(transaction=True)
def test_job_get_projects_safe_reference_labels_without_exposing_ids():
    """任务详情投影安全的引用标签，标签文本中不含内部 ID。"""
    import training_core_test_factories as F

    project = F.make_project(owner_user_id=1)
    experiment = F.make_experiment(project_id=project.id, created_by_id=1, name='reference-labels')
    env_version = F.make_env_preset_version(
        project_id=project.id, created_by_id=1, spec={'docker_image': 'pytorch:fixture'},
    )
    dataset_version = F.make_dataset_version(
        project_id=project.id, created_by_id=1, version='v7',
    )
    CodeSnapshot = F.get_model('CodeSnapshot')
    snapshot = CodeSnapshot.objects.create(
        id=uuid.uuid4(), project_id=project.id, source_kind='git',
        commit_sha='a' * 40, content_hash='b' * 64,
        object_key='plugin/training-core/fixture.tar.gz', size_bytes=12,
        branch='main', ref='release-fixture', archive_format='tar.gz',
        credential_ref='', status='ready', error_message='', created_by_id=1,
    )
    TrainingJob = F.get_model('TrainingJob')
    job = TrainingJob.objects.create(
        id=uuid.uuid4(), experiment_id=experiment.id, project_id=project.id,
        submitted_by_user_id=1, env_preset_version_id=env_version.id,
        code_snapshot_id=snapshot.id,
        dataset_version_ids_json=[str(dataset_version.id)],
        secret_refs_json=['fixture-secret'],
        secret_bindings_json=[{'env_name': 'FIXTURE_TOKEN', 'secret_ref': 'fixture-secret'}],
        entrypoint='train.py',
    )

    from backend.services.job_query import api_job_get
    from src.plugin_sdk.system.users import CurrentUserProfile

    F.make_host_actor_user(1)
    with F.sdk_call_context(
        caller_plugin_id='training-core',
        actor_user_id=1,
        current_user_profile=CurrentUserProfile(
            user_id=1, username='training-core-fixture-1', real_name='', email='',
            avatar='', role_id=None, is_superuser=False,
        ),
    ):
        result = api_job_get(
            {'user_id': 1},
            str(job.id),
        )

    assert result['env_preset_version_label'].endswith('v1')
    assert 'code_snapshot_label' not in result
    assert result['dataset_version_labels'][0].endswith('v7')
    assert 'env_preset_version_id' in result
    assert str(env_version.id) not in result['env_preset_version_label']


def _make_diagnosis(job, *, code: str, severity: str, resolved_at=None):
    """写入一条持久化失败诊断行，用于验证诊断摘要投影。"""
    TrainingFailureDiagnosis = F.get_model('TrainingFailureDiagnosis')
    return TrainingFailureDiagnosis.objects.create(
        id=uuid.uuid4(),
        job_id=job.id,
        project_id=job.project_id,
        code=code,
        title=f'fixture {code}',
        severity=severity,
        summary='fixture summary',
        suggestion='fixture suggestion',
        requires_approval=False,
        source='timeline',
        resolved_at=resolved_at,
    )


def _fixture_job(*, state: str = 'failed', project=None):
    """建一个最小可查询的任务；可复用已有项目以便在同一项目内比较多个任务。"""
    if project is None:
        project = F.make_project(owner_user_id=1)
    experiment = F.make_experiment(project_id=project.id, created_by_id=1, name='diagnosis-summary')
    env_version = F.make_env_preset_version(project_id=project.id, created_by_id=1)
    TrainingJob = F.get_model('TrainingJob')
    job = TrainingJob.objects.create(
        id=uuid.uuid4(), experiment_id=experiment.id, project_id=project.id,
        submitted_by_user_id=1, env_preset_version_id=env_version.id,
        entrypoint='train.py', state=state,
        # idempotency_key 唯一，同一事务内建多个任务时必须各自不同
        idempotency_key=str(uuid.uuid4()),
    )
    return project, job


def _list_payloads(project_id: str) -> list:
    """读取列表并把每条 DTO 走 API 响应投影，返回前端实际拿到的载荷。"""
    from backend.api.jobs import _dto_to_response
    from backend.services.job_query import list_jobs

    rows, _total = list_jobs(F.actor(user_id=1, is_superuser=True), project_id=project_id)
    return [_dto_to_response(row) for row in rows]


@pytest.mark.django_db(transaction=True)
def test_job_list_projects_unresolved_diagnosis_availability():
    """列表响应投影返回未解决诊断的条数与最高级别；已解决的诊断不计入。"""
    import datetime as dt

    project, job = _fixture_job()
    _make_diagnosis(job, code='no_logs', severity='warning')
    _make_diagnosis(job, code='nonzero_exit', severity='error')
    _make_diagnosis(job, code='resolved_one', severity='error', resolved_at=dt.datetime(2026, 1, 1))

    payloads = _list_payloads(str(project.id))

    assert len(payloads) == 1
    payload = payloads[0]
    assert payload['diagnosis_available'] is True
    assert payload['diagnosis_count'] == 2
    assert payload['diagnosis_severity'] == 'error'
    # 只投影摘要，不把诊断正文或内部 id 带到列表
    assert 'nonzero_exit' not in payload
    assert str(job.id) not in str(payload['diagnosis_severity'])


@pytest.mark.django_db(transaction=True)
def test_job_list_reports_no_diagnosis_for_non_terminal_or_clean_jobs():
    """非终态任务不做诊断读取；终态但无诊断的任务报告为不可用。"""
    project, running_job = _fixture_job(state='running')
    _make_diagnosis(running_job, code='no_logs', severity='warning')
    _, clean_job = _fixture_job(state='completed', project=project)

    by_id = {payload['id']: payload for payload in _list_payloads(str(project.id))}

    assert by_id[str(running_job.id)]['diagnosis_available'] is False
    assert by_id[str(running_job.id)]['diagnosis_count'] == 0
    assert by_id[str(running_job.id)]['diagnosis_severity'] is None
    assert by_id[str(clean_job.id)]['diagnosis_available'] is False
    assert by_id[str(clean_job.id)]['diagnosis_severity'] is None


@pytest.mark.django_db(transaction=True)
def test_job_diagnosis_summary_ignores_rows_from_another_project():
    """诊断行的 project_id 与任务不一致时不得计入（跨项目防御纵深）。"""
    project, job = _fixture_job()
    _make_diagnosis(job, code='no_logs', severity='warning')

    other_project, other_job = _fixture_job()
    TrainingFailureDiagnosis = F.get_model('TrainingFailureDiagnosis')
    stale = _make_diagnosis(other_job, code='foreign', severity='error')
    TrainingFailureDiagnosis.objects.filter(id=stale.id).update(
        job_id=job.id, project_id=other_project.id,
    )

    payload = next(item for item in _list_payloads(str(project.id)) if item['id'] == str(job.id))

    assert payload['diagnosis_count'] == 1
    assert payload['diagnosis_severity'] == 'warning'


@pytest.mark.django_db(transaction=True)
def test_job_diagnosis_severity_ranking_prefers_error_over_warning_and_info():
    """最高级别按 error > warning > info 取值。"""
    from backend import _get_plugin
    from backend.repositories.job_queries import JobQueryRepository
    from backend.services.job_query import job_diagnosis_summaries

    project, job = _fixture_job()
    _make_diagnosis(job, code='info_one', severity='info')
    _make_diagnosis(job, code='warning_one', severity='warning')

    repository = JobQueryRepository(_get_plugin().ctx.data)
    assert job_diagnosis_summaries((repository.get(str(job.id)),))[str(job.id)] == {
        'diagnosis_available': True, 'diagnosis_count': 2, 'diagnosis_severity': 'warning',
    }

    _make_diagnosis(job, code='error_one', severity='error')
    assert job_diagnosis_summaries((repository.get(str(job.id)),))[str(job.id)]['diagnosis_severity'] == 'error'


@pytest.mark.django_db(transaction=True)
def test_job_diagnosis_counts_include_more_than_one_record_page():
    """诊断条数超过单页记录上限时仍完整计数，级别取未解决项的最高值。"""
    from backend.api.jobs import _dto_to_response
    from backend import _get_plugin
    from backend.repositories.job_queries import JobQueryRepository

    project, job = _fixture_job()
    Diagnosis = F.get_model('TrainingFailureDiagnosis')
    Diagnosis.objects.bulk_create([
        Diagnosis(id=uuid.uuid4(), job_id=job.id, project_id=project.id, code=f'case-{index}', title='Diagnosis', severity='warning')
        for index in range(501)
    ])
    dto = JobQueryRepository(_get_plugin().ctx.data).get(str(job.id))
    payload = _dto_to_response(dto)
    assert payload['diagnosis_count'] == 501
    assert payload['diagnosis_severity'] == 'warning'


@pytest.mark.django_db(transaction=True)
def test_job_diagnosis_batches_current_page_and_skips_active_jobs(monkeypatch):
    """诊断计数按批查询当前页任务，运行中的任务直接跳过不查库。"""
    from dataclasses import replace
    from backend import _get_plugin
    from backend.repositories.job_observability import DiagnosisCount, JobObservabilityRepository
    from backend.repositories.job_queries import JobQueryRepository
    from backend.services.job_query import job_diagnosis_summaries

    project, job = _fixture_job()
    dto = JobQueryRepository(_get_plugin().ctx.data).get(str(job.id))
    jobs = tuple(replace(dto, id=str(uuid.uuid4())) for _ in range(201))
    calls = []

    def counts(_repository, ids):
        """记录每批查询的任务标识并返回固定的诊断计数。

        Args:
            _repository: 未被使用的可观测性仓储。
            ids: 本批待统计的任务标识元组。

        Returns:
            tuple[DiagnosisCount, ...]: 只含首个任务的 error 级计数。
        """
        calls.append(ids)
        return (DiagnosisCount(ids[0], str(project.id), 'error', 2),)

    monkeypatch.setattr(JobObservabilityRepository, 'diagnosis_counts', counts)
    summaries = job_diagnosis_summaries(jobs)
    assert [len(ids) for ids in calls] == [100, 100, 1]
    assert sum(item['diagnosis_count'] for item in summaries.values()) == 6
    calls.clear()
    assert job_diagnosis_summaries((replace(dto, state='running'),))[dto.id]['diagnosis_count'] == 0
    assert calls == []


@pytest.mark.django_db(transaction=True)
def test_job_list_reports_diagnostics_only_to_project_members():
    """项目成员可读本项目的诊断摘要；非成员被成员过滤挡住，拿不到任何行与摘要。"""
    from backend.api.jobs import _dto_to_response
    from backend.services.job_query import list_jobs

    project, job = _fixture_job()
    _make_diagnosis(job, code='no_logs', severity='warning')
    ProjectMember = F.get_model('ProjectMember')
    ProjectMember.objects.create(project_id=project.id, user_id=42, role='viewer')

    rows, total = list_jobs(F.actor(user_id=42, is_superuser=False), project_id=str(project.id))
    assert total == 1
    payload = _dto_to_response(rows[0])
    assert payload['diagnosis_available'] is True
    assert payload['diagnosis_count'] == 1

    # 非成员：服务层按成员关系过滤，返回空集，诊断摘要不会随之泄漏
    outsider_rows, outsider_total = list_jobs(
        F.actor(user_id=777, is_superuser=False), project_id=str(project.id),
    )
    assert outsider_total == 0
    assert outsider_rows == []
