"""Runner 日志续传偏移必须绑定 runner 类型与当前执行句柄。"""

import pytest
import training_core_test_factories as F


@pytest.mark.django_db(transaction=True)
def test_log_resume_offsets_are_bound_to_runner_kind_and_execution(monkeypatch):
    """偏移只按当前执行句柄累计，换执行或跨 runner 类型即拒绝。"""
    F.bind_declared_worker_plugin(monkeypatch)
    from backend.services import log_ingest
    from backend.exceptions import IDORError

    project = F.make_project(owner_user_id=701)
    experiment = F.make_experiment(project_id=project.id, created_by_id=701)
    version = F.make_env_preset_version(project_id=project.id, created_by_id=701)
    job = F.get_model('TrainingJob').objects.create(project_id=project.id, experiment_id=experiment.id,
        submitted_by_user_id=701, env_preset_version_id=version.id,
        runner_kind='docker', runner_exec_handle='execution-1', max_runtime_seconds=60)
    Chunk = F.get_model('TrainingJobLogChunk')
    Chunk.objects.create(job_id=job.id, project_id=project.id, seq=1, level='stdout',
        object_key=f'jobs/{job.id}/executions/execution-1/logs/stdout/00000000000000000000.bin', byte_size=40)
    Chunk.objects.create(job_id=job.id, project_id=project.id, seq=2, level='stdout',
        object_key=f'jobs/{job.id}/executions/execution-1/logs/stdout/00000000000000000040.bin', byte_size=12)
    Chunk.objects.create(job_id=job.id, project_id=project.id, seq=3, level='stdout',
        object_key=f'jobs/{job.id}/executions/older-execution/logs/stdout/00000000000000100000.bin', byte_size=100)
    with F.sdk_call_context(caller_plugin_id='training-runner-docker', callable_name='training.logs.resume_offsets'):
        assert log_ingest.api_runner_log_resume_offsets(str(job.id), exec_handle_id='execution-1') == {'stdout': 52, 'stderr': 0}
        F.get_model('TrainingJob').objects.filter(id=job.id).update(runner_exec_handle='new-execution')
        assert log_ingest.api_runner_log_resume_offsets(str(job.id), exec_handle_id='new-execution') == {'stdout': 0, 'stderr': 0}
        with pytest.raises(IDORError):
            log_ingest.api_runner_log_resume_offsets(str(job.id), exec_handle_id='other')
    with F.sdk_call_context(caller_plugin_id='training-runner-venv', callable_name='training.logs.resume_offsets'):
        with pytest.raises(IDORError):
            log_ingest.api_runner_log_resume_offsets(str(job.id), exec_handle_id='execution-1')
