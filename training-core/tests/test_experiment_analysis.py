from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from django.utils import timezone as dj_timezone

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def _declared_data_plugin(monkeypatch):
    F.bind_declared_worker_plugin(monkeypatch)


def _make_job(*, project, exp, env, user_id: int, state='completed', entrypoint='train.py', gpu_count=1, actual='1.0', image='sha256:a'):
    TrainingJob = F.get_model('TrainingJob')
    now = dj_timezone.now()
    return TrainingJob.objects.create(
        id=uuid.uuid4(),
        experiment_id=exp.id,
        project_id=project.id,
        submitted_by_user_id=user_id,
        state=state,
        gpu_request_json={'count': gpu_count, 'kind': 'gpu'},
        estimated_gpu_hours=Decimal('2.0'),
        reserved_gpu_hours=Decimal('2.0'),
        actual_gpu_hours=Decimal(actual),
        max_runtime_seconds=3600,
        env_preset_version_id=env.id,
        dataset_version_ids_json=[],
        entrypoint=entrypoint,
        args_json=[],
        env_vars_json={},
        repro_bundle_json={'git_commit_sha': 'a' * 40, 'image_digest_at_submit': image, 'seed': 42},
        assigned_node_uuids_json=[],
        assigned_gpu_alloc_ids_json=[],
        idempotency_key=f'test-analysis-{uuid.uuid4().hex}',
        submitted_at=now,
        started_at=now,
        finished_at=now,
    )


def _add_metrics(job, *, name='loss', values=(0.9, 0.5, 0.3)):
    TrainingJobMetric = F.get_model('TrainingJobMetric')
    for step, value in enumerate(values):
        TrainingJobMetric.objects.create(
            job_id=job.id,
            project_id=job.project_id,
            step=step,
            name=name,
            value=Decimal(str(value)),
        )


@pytest.mark.django_db(transaction=True)
def test_experiment_analysis_compares_metrics_diffs_and_checkpoints():
    user_id = 810
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    job_a = _make_job(project=project, exp=exp, env=env, user_id=user_id, entrypoint='train-a.py', gpu_count=1, actual='1.5')
    job_b = _make_job(project=project, exp=exp, env=env, user_id=user_id, entrypoint='train-b.py', gpu_count=2, actual='0.5')
    _add_metrics(job_a, name='loss', values=(0.9, 0.4, 0.2))
    _add_metrics(job_b, name='loss', values=(0.8, 0.5, 0.3))
    artifact = F.make_artifact(job=job_a, object_key=f'checkpoints/{job_a.id}/best.pt', created_by_user_id=user_id)
    F.make_checkpoint(artifact=artifact, step=3, is_best=True)

    from backend.services import experiment

    result = experiment.experiment_analysis(
        F.actor(user_id),
        str(exp.id),
        job_ids=[str(job_a.id), str(job_b.id)],
        metric_names=['loss'],
        max_points_per_series=20,
    )

    assert result['selected_job_ids'] == [str(job_a.id), str(job_b.id)]
    assert len(result['metric_series']) == 2
    assert result['rankings']['by_metric']['loss']['direction'] == 'minimize'
    assert result['rankings']['by_metric']['loss']['best_job_id'] == str(job_a.id)
    assert any(diff['field'] == 'entrypoint' for diff in result['diffs'])
    assert result['checkpoint_recommendations'][str(job_a.id)]['is_best'] is True
    assert result['rankings']['by_gpu_hours'][0]['job_id'] == str(job_b.id)


@pytest.mark.django_db(transaction=True)
def test_experiment_analysis_rejects_cross_experiment_job_id():
    user_id = 811
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp_a = F.make_experiment(project_id=project.id, created_by_id=user_id)
    exp_b = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    job_b = _make_job(project=project, exp=exp_b, env=env, user_id=user_id)
    from backend.exceptions import IDORError
    from backend.services import experiment

    with pytest.raises(IDORError):
        experiment.experiment_analysis(F.actor(user_id), str(exp_a.id), job_ids=[str(job_b.id)])


@pytest.mark.django_db(transaction=True)
def test_experiment_analysis_accepts_uuid_format_variants():
    user_id = 813
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    exp_other = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    job_a = _make_job(project=project, exp=exp, env=env, user_id=user_id, entrypoint='train-a.py')
    job_b = _make_job(project=project, exp=exp, env=env, user_id=user_id, entrypoint='train-b.py')
    foreign = _make_job(project=project, exp=exp_other, env=env, user_id=user_id, entrypoint='train-x.py')
    _add_metrics(job_a)
    _add_metrics(job_b)
    from backend.exceptions import IDORError
    from backend.services import experiment

    # 无连字符或大写 UUID 应与规范形式等价。
    result = experiment.experiment_analysis(
        F.actor(user_id),
        str(exp.id),
        job_ids=[str(job_a.id).replace('-', '').upper(), str(job_b.id).replace('-', '')],
        metric_names=['loss'],
    )
    assert result['selected_job_ids'] == [str(job_a.id), str(job_b.id)]

    # 其他实验任务的变体 id 仍被 IDOR 拒绝（归一化不放宽实验边界）
    with pytest.raises(IDORError):
        experiment.experiment_analysis(
            F.actor(user_id), str(exp.id),
            job_ids=[str(foreign.id).replace('-', '').upper()],
        )


@pytest.mark.django_db(transaction=True)
def test_job_list_filters_by_experiment_id():
    user_id = 812
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp_a = F.make_experiment(project_id=project.id, created_by_id=user_id)
    exp_b = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    job_a = _make_job(project=project, exp=exp_a, env=env, user_id=user_id)
    _make_job(project=project, exp=exp_b, env=env, user_id=user_id)
    from backend.services import job_query

    rows, total = job_query.list_jobs(F.actor(user_id), experiment_id=str(exp_a.id))

    assert total == 1
    assert rows[0].id == str(job_a.id)


@pytest.mark.django_db(transaction=True)
def test_experiment_analysis_includes_tracking_param_diffs_and_checkpoint_logical_path():
    user_id = 814
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    # 两个任务静态配置完全一致，仅 TrackingParam (seed / carrier) 不同（U-26）
    job_a = _make_job(project=project, exp=exp, env=env, user_id=user_id, entrypoint='train.py', gpu_count=1)
    job_b = _make_job(project=project, exp=exp, env=env, user_id=user_id, entrypoint='train.py', gpu_count=1)
    TrackingRun = F.get_model('TrackingRun')
    TrackingParam = F.get_model('TrackingParam')
    run_a = TrackingRun.objects.create(
        id=uuid.uuid4(), project_id=project.id, experiment_id=exp.id, job_id=job_a.id,
        name='run-a', status='finished', source='sdk', created_by_user_id=user_id,
        tags_json={}, offline_resume_key=f'u26-a-{uuid.uuid4().hex}',
    )
    run_b = TrackingRun.objects.create(
        id=uuid.uuid4(), project_id=project.id, experiment_id=exp.id, job_id=job_b.id,
        name='run-b', status='finished', source='sdk', created_by_user_id=user_id,
        tags_json={}, offline_resume_key=f'u26-b-{uuid.uuid4().hex}',
    )
    for run, seed, carrier in ((run_a, '42', 'v4'), (run_b, '7', 'v5')):
        TrackingParam.objects.create(
            id=uuid.uuid4(), run_id=run.id, project_id=project.id, experiment_id=exp.id,
            key='seed', value_text=seed, value_type='int', source='sdk',
        )
        TrackingParam.objects.create(
            id=uuid.uuid4(), run_id=run.id, project_id=project.id, experiment_id=exp.id,
            key='carrier', value_text=carrier, value_type='str', source='sdk',
        )
        TrackingParam.objects.create(
            id=uuid.uuid4(), run_id=run.id, project_id=project.id, experiment_id=exp.id,
            key='epochs', value_text='10', value_type='int', source='sdk',
        )
    # Checkpoint 携带逻辑路径与名称（U-27）
    artifact = F.make_artifact(
        job=job_a,
        object_key=f'jobs/{job_a.id}/verified/abc123/{"f" * 64}',
        created_by_user_id=user_id,
    )
    artifact.name = 'best.pt'
    artifact.metadata_json = {'logical_path': 'outputs/weights/best.pt'}
    artifact.save(update_fields=['name', 'metadata_json'])
    F.make_checkpoint(artifact=artifact, step=5, is_best=True)

    from backend.services import experiment

    result = experiment.experiment_analysis(
        F.actor(user_id), str(exp.id), job_ids=[str(job_a.id), str(job_b.id)],
    )
    diffs_by_field = {item['field']: item['values'] for item in result['diffs']}
    assert diffs_by_field['param.seed'] == {str(job_a.id): '42', str(job_b.id): '7'}
    assert diffs_by_field['param.carrier'] == {str(job_a.id): 'v4', str(job_b.id): 'v5'}
    assert 'param.epochs' not in diffs_by_field

    rec = result['checkpoint_recommendations'][str(job_a.id)]
    assert rec['name'] == 'best.pt'
    assert rec['logical_path'] == 'outputs/weights/best.pt'
