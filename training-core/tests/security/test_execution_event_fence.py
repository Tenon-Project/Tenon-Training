"""迟到的 Runner 回执不得覆盖当前执行或生成状态事件。"""
import pytest
import training_core_test_factories as F


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('state', ['running', 'completed', 'failed'])
@pytest.mark.parametrize('handle,kind', [('old-execution', 'docker'), ('current-execution', 'venv')])
def test_stale_execution_receipt_has_no_state_or_outbox_side_effect(monkeypatch, state, handle, kind):
    """执行句柄不匹配的迟到回执被拒绝，且不改动任务状态或产生 outbox 事件。"""
    F.bind_declared_worker_plugin(monkeypatch)
    from backend.services.job_query import api_job_update_state
    from backend.exceptions import ValidationError
    project = F.make_project(owner_user_id=701)
    experiment = F.make_experiment(project_id=project.id, created_by_id=701)
    version = F.make_env_preset_version(project_id=project.id, created_by_id=701)
    Job = F.get_model('TrainingJob')
    job = Job.objects.create(project_id=project.id, experiment_id=experiment.id,
        submitted_by_user_id=701, env_preset_version_id=version.id, state='running',
        runner_kind='docker', runner_exec_handle='current-execution', max_runtime_seconds=60)
    Outbox = F.get_model('JobOutboxEvent')
    before = Outbox.objects.count()
    with F.sdk_call_context(caller_plugin_id='training-scheduler'):
        with pytest.raises(ValidationError):
            api_job_update_state(str(job.id), state, runner_exec_handle=handle, runner_kind=kind,
                actor_context={'user_id': 0, 'service_caller_plugin_id': 'training-scheduler'})
    job.refresh_from_db()
    assert job.state == 'running' and job.runner_exec_handle == 'current-execution'
    assert job.runner_kind == 'docker' and job.finished_at is None
    assert Outbox.objects.count() == before


@pytest.mark.django_db(transaction=True)
def test_scheduler_can_clear_previous_execution_only_when_requeueing(monkeypatch):
    """只有调度器在重新入队时可清空上一次执行句柄，其他调用方与后续失败回执均被拒。"""
    F.bind_declared_worker_plugin(monkeypatch)
    from backend.services.job_query import api_job_update_state
    from backend.exceptions import ValidationError
    project = F.make_project(owner_user_id=701)
    experiment = F.make_experiment(project_id=project.id, created_by_id=701)
    version = F.make_env_preset_version(project_id=project.id, created_by_id=701)
    job = F.get_model('TrainingJob').objects.create(project_id=project.id, experiment_id=experiment.id,
        submitted_by_user_id=701, env_preset_version_id=version.id, state='dispatching',
        runner_kind='docker', runner_exec_handle='old-execution', max_runtime_seconds=60)
    with F.sdk_call_context(caller_plugin_id='training-runner-docker'):
        with pytest.raises(ValidationError):
            api_job_update_state(str(job.id), 'queued', runner_exec_handle='', runner_kind='')
        with pytest.raises(ValidationError):
            api_job_update_state(str(job.id), 'failed')
    with F.sdk_call_context(caller_plugin_id='training-scheduler'):
        api_job_update_state(str(job.id), 'queued', runner_exec_handle='', runner_kind='')
    job.refresh_from_db()
    assert job.state == 'queued' and job.runner_exec_handle == '' and job.runner_kind == ''
    with F.sdk_call_context(caller_plugin_id='training-scheduler'):
        with pytest.raises(ValidationError):
            api_job_update_state(str(job.id), 'failed', runner_exec_handle='old-execution', runner_kind='docker')
    job.refresh_from_db()
    assert job.state == 'queued' and job.runner_exec_handle == ''
