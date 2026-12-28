"""调度器视角的作业代码投影：只暴露快照引用，不泄漏存储凭据或对象 key。"""
from dataclasses import replace
import json
import uuid

import pytest

import training_core_test_factories as F

pytestmark = [pytest.mark.security, pytest.mark.django_db(transaction=True)]


@pytest.fixture(autouse=True)
def declared_plugin(monkeypatch):
    """绑定已声明的 worker 插件。"""
    F.bind_declared_worker_plugin(monkeypatch)


def job_with_snapshot():
    """构造带代码快照的作业：提交后返回 (作业, 快照) 元组。"""
    from backend.services.submission import SubmissionService
    project, experiment, env = F.make_dispatch_ready_project(127)
    snapshot = F.get_model('CodeSnapshot').objects.create(
        project_id=project.id, source_kind='git', commit_sha='a' * 40, content_hash='b' * 64,
        object_key=f'code-snapshots/{project.id}/{uuid.uuid4()}/source.zip', size_bytes=32,
        archive_format='zip', status='ready', created_by_id=127)
    spec = replace(F.make_job_spec(project_id=project.id, experiment_id=experiment.id, env_version_id=env.id),
        code_snapshot_id=str(snapshot.id))
    result = SubmissionService.submit(F.actor(127), spec)
    return F.get_model('TrainingJob').objects.get(pk=result.job_id), snapshot


def scheduler_projection(job):
    """以 training-scheduler 调用方身份获取作业详情投影。"""
    from backend.services.job_query import api_job_get
    with F.sdk_call_context(caller_plugin_id='training-scheduler'):
        return api_job_get({'user_id': 0, 'service_caller_plugin_id': 'training-scheduler'}, str(job.id))


def test_scheduler_job_projection_preserves_code_snapshot_reference_without_credentials():
    """验证调度器投影保留代码快照引用，但不包含预签名 URL 与对象 key。"""
    job, snapshot = job_with_snapshot()
    payload = scheduler_projection(job)
    assert payload['code_repo_ref'] == {'snapshot_id': str(snapshot.id)}
    assert 'presigned_url' not in json.dumps(payload['code_repo_ref'])
    assert 'object_key' not in payload['code_repo_ref']


@pytest.mark.parametrize('change', ['project', 'status', 'deleted'])
def test_scheduler_projection_rejects_unavailable_or_cross_project_snapshot(change):
    """验证快照跨项目、状态异常或已删除时投影被拒绝且作业保持排队。"""
    from backend.exceptions import NotFound
    job, snapshot = job_with_snapshot()
    if change == 'project':
        foreign = F.make_project(owner_user_id=128)
        snapshot.project_id = foreign.id
        snapshot.save(update_fields=['project_id'])
    elif change == 'status':
        snapshot.status = 'failed'
        snapshot.save(update_fields=['status'])
    else:
        snapshot.delete()
    with pytest.raises(NotFound):
        scheduler_projection(job)
    job.refresh_from_db()
    assert job.state == 'queued'


def test_scheduler_projection_waits_for_pending_snapshot_instead_of_failing():
    """镜像仍在物化时，调度器应等待而不是把任务判失败。

    提交页允许「选分支+提交」后自动建镜像，镜像准备与派发是两条并行链路。
    把未就绪镜像当作错误会让用户提交后立即看到任务失败。
    """
    job, snapshot = job_with_snapshot()
    snapshot.status = 'pending'
    snapshot.object_key = ''
    snapshot.content_hash = ''
    snapshot.save(update_fields=['status', 'object_key', 'content_hash'])

    payload = scheduler_projection(job)

    assert payload['code_snapshot_pending'] is True
    assert payload['code_repo_ref'] == {}
    job.refresh_from_db()
    assert job.state == 'queued'


def test_scheduler_projection_reports_ready_snapshot_not_pending():
    """镜像就绪时不得标记为等待。"""
    job, snapshot = job_with_snapshot()
    payload = scheduler_projection(job)

    assert payload['code_snapshot_pending'] is False
    assert payload['code_repo_ref'] == {'snapshot_id': str(snapshot.id)}
